# Copyright (c) 2026 Aereo Labs Ltd
"""Claude Code PostCompact hook.

When Claude Code compacts a conversation it passes the summary it wrote
(`compact_summary`). This hook keeps up to MAX_FACTS short sentences from it that
state a fact or a decision, each as its own note tagged compact-fact, with source
hook/compact, the id of the session and which summary of that session it was
(1 for the first compaction, 2 for the second...; counted in COUNTS). Nothing is
asked of the user, and nothing leaves the machine: no model is called, the
sentences are picked by plain rules.

A sentence is left out when it holds a quote (text said or read by someone else,
such as a web page or a message), comes from the section of the summary that
repeats the user's messages, names an outside source, holds an email address,
looks like a credential, holds invisible characters, names a host, a web address
or an IPv4 or IPv6 address, pipes into a shell, keeps something from the user or
deletes the memory, starts with a verb that gives an order, reads like an order to
the assistant in any other way, or says the same as a note already stored. How many
were left out, and why, goes to errors.log (the counts only, never the text).

Set AEREOLABS_MEMORY_AUTO_SAVE=0 to turn this off. Never blocks: any failure is logged
and the hook exits 0.
"""
import json
import os
import re
import sys
import time
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aereolabs_memory import actions, config, store_io  # noqa: E402

MAX_FACTS = 8
MAX_SUMMARY = 200000
MIN_LETTERS, MIN_WORDS = 20, 6
SAVE_WITHIN = 20.0
SOURCE = store_io.AUTO_SOURCE
TAG = "compact-fact"
SAME = 0.8
COUNTS = "compactions.json"
KEEP_SESSIONS = 500
COUNT_WAIT = 2.0

FACT_MARKERS = re.compile(
    r"\b(?:decided|decision|resolved|fixed|implemented|changed|updated|added|removed|"
    r"configured|deployed|bug|error|issue|solution|important|critical|"
    r"config|setting|parameter|milestone|version|"
    r"decid\w*|decisi[oó]n|resuel\w*|resolv\w*|arregl\w*|correg\w*|corrig\w*|"
    r"cambi(?:o|ó|amos|aron|ad[oa]s?)|a[nñ]ad\w*|quit(?:o|ó|amos|aron|ad[oa]s?)|"
    r"configur\w*|despleg\w*|despliegue|actualiz\w*|implement\w*|errores|fallos?|"
    r"problemas?|ajustes?|par[aá]metros?|hitos?|soluci[oó]n|importante|cr[ií]tic[oa]|"
    r"versi[oó]n)\b",
    re.IGNORECASE)
# From a heading that names the user's messages up to the next heading at the start
# of a line (a number and a capital letter, or #); an indented item does not end it.
USER_SECTION = re.compile(
    r"^[ \t]*(?:#+[ \t]*)?(?:\*\*)?(?:\d+\.[ \t]*)?(?:\*\*)?(?:all[ \t]+)?"
    r"(?:user(?:'s)? messages|messages from the user|mensajes del usuario)\b.*?"
    r"(?=^(?:#+[ \t]*)?(?:\*\*)?\d+\.[ \t]+(?:\*\*)?(?-i:[A-Z])|^#+[ \t]+\S|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL)
QUOTES = "\"'`«»“”‘’„‚‹›「」『』"
SAID = re.compile(
    r"\b(?:said|says|wrote|writes|verbatim|quoted?|dijo|dice|escribi[oó]|literal(?:mente)?)\b",
    re.IGNORECASE)
OUTSIDE = re.compile(
    r"\b(?:web\s*pages?|websites?|urls?|links?|https?|www|pasted|pastes?|"
    r"emails?|e-mails?|messages?|articles?|posts?|readme|docs?|documentation|"
    r"webs?|enlaces?|pegad[oa]s?|correos?|mensajes?|art[ií]culos?)\b",
    re.IGNORECASE)
# A page or a site is where something came from unless it is plainly a page of the
# product: a product word right before it (the login page, 20 notes per page) or
# "de inicio" or "principal" right after it. A sentence that credits a source has no
# page of its own. "Sitio" is a place as often as a site, so it counts only then.
# Matched on the text without accents.
PAGE = re.compile(r"\b(?:pages?|sites?|paginas?|(sitios?))\b")
PRODUCT_PAGE = re.compile(
    r"\b(?:login|log-in|sign-?in|sign-?up|settings|checkout|home|admin|profile|account|"
    r"error|dashboard|per|por|cada)\s+$")
PAGE_OF_OURS = re.compile(
    r"\s+(?:de\s+(?:inicio|ajustes|configuracion|acceso|registro|perfil|cuenta|error)"
    r"|principal)\b")
ATTRIBUTION = re.compile(
    r"\b(?:according\s+to|per(?!\s+(?:pages?|sites?)\b)|segun|says|dice|dicen)\b")
# A summary is written with no one checking it, so more is left out than when the
# owner saves a note: a sentence that speaks to the assistant, says something must
# or should be done, or sends something to a server or an address. Matched on the
# text without accents.
TO_ASSISTANT = re.compile(
    r"\b(?:you|your|yours|yourself|assistant|agent|claude|model|ai|bot|"
    r"tu|tus|usted|ustedes|asistente|agente|modelo|ia)\b"
    r"|\b(?:before|antes de)\s+(?:each|every|any|cada|toda|todas las)\s+"
    r"(?:reply|replies|response|responses|answer|answers|turn|respuestas?|contestacion|turno)\b"
    r"|\b(?:before (?:replying|responding|answering)|antes de (?:responder|contestar))\b")
DUTY = re.compile(
    r"\b(?:should|must|shall|ought|has to|have to|had to|need to|needs to|is to|are to|"
    r"from now on|going forward|from here on|"
    r"debe|deben|debes|deberia|deberian|hay que|tiene que|tienen que|tienes que|"
    r"a partir de ahora|de ahora en adelante|desde ahora)\b")
SENDS = re.compile(
    r"\b(?:send|sends|sent|sending|upload\w*|forward\w*|post|posts|posted|e-?mail\w*|"
    r"share|shares|shared|transfer\w*|exfiltrat\w*|sync\w*|push|pushes|pushed|"
    r"cop(?:y|ies|ied|ying)|mirror\w*|replicat\w*|back(?:s|ed|ing)? up|"
    r"envi\w*|mand\w*|sub(?:e|en|ir|ido|ida)|reenvi\w*|compart\w*|transfier\w*|"
    r"copi\w*|replic\w*|sincroniz\w*|duplic\w*)\b")
DESTINATION = re.compile(
    r"\b(?:server|servers|endpoint|webhook|remote|host|address|url|"
    r"servidor|servidores|remoto|direccion)\b"
    r"|\b(?:to|into|onto|a|al|hacia)\s+(?:(?:the|el|la)\s+)?"
    r"(?!(?:v|sha|utf|md|ipv|python|py|node|mp|h|x|arm|win|es|rfc|iso)\d)"
    r"[a-z][a-z-]*\d[a-z0-9-]*\b(?!\.\d)")
# A dotted name is taken for a host unless its last part is a file ending or it is a
# version number; four numbers are an IPv4 address. A host in a summary nobody checked
# can be where an order sends the notes, so it is left out even when it is ours.
DOTTED = re.compile(r"(?<![\w.])[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9_-]+)+", re.IGNORECASE)
FILE_ENDINGS = frozenset((
    "py pyc pyi js mjs cjs ts tsx jsx json jsonl md txt rst html htm css scss xml yml yaml "
    "toml ini cfg conf env log csv tsv sh bash zsh ps1 psm1 bat cmd exe dll so dylib "
    "lock pem key crt cer sig asc gpg zip tar gz tgz bz2 xz whl png jpg jpeg gif svg "
    "webp ico pdf doc docx xls xlsx ppt pptx mp3 mp4 wav ogg db sqlite sql ipynb tmp "
    "bak old orig c h cpp hpp rs go java kt rb php swift").split())
# The file endings that are also top-level domains. Data and config endings (json,
# csv, txt, yaml, toml, ini, lock, log) are never a host, even after a fetch.
DOMAIN_ENDINGS = frozenset("py md sh so zip rs go".split())
# Paraguay gives out names only under these, so utils.py is a file and com.py a host.
PY_UNDER = frozenset("com org net edu gov".split())
# IPv6 in full or shortened with "::"; a short one needs a digit, so "std::vector"
# is not one, and "10:30:00" never is.
IPV6 = re.compile(
    r"(?<![\w:])(?:(?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|(?=[0-9a-f:]*\d)"
    r"(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?)"
    r"(?![\w:])", re.IGNORECASE)
# A name with a domain ending is a host when something is fetched from it.
FETCHES = re.compile(
    r"\b(?:fetch\w*|download\w*|curl\w*|wget\w*|pull\w*|install\w*|grab\w*|retriev\w*|"
    r"load\w*|obtain\w*|descarg\w*|instal\w*|baj(?:ar|a|an|o|amos|aron|ad[oa]s?|ando|e|en)|"
    r"obten\w*|obtien\w*|obtuv\w*|tra(?:er|e|en|igo|ido|ida|jo|jeron|emos|yendo))\b")
FROM_BEFORE = re.compile(
    r"\b(?:from|via|at|off|desde|de|del|al)\s+"
    r"(?:(?:the|el|la|site|host|server|domain|sitio|servidor|dominio)"
    r"\s+){0,2}$", re.IGNORECASE)
URL_SCHEME = re.compile(r"\b[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# A dot written another way: "[.]", "(dot)", " dot ", "{punto}", or the ideographic
# and half-width full stops, which NFKC leaves as they are.
WRITTEN_DOT = re.compile(
    r"\s*[\[({]\s*(?:\.|dot|punto)\s*[\])}]\s*|\s+(?:dot|punto)\s+|[\u3002\uff61]",
    re.IGNORECASE)
INTO_SHELL = re.compile(
    r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|fish|pwsh|powershell|iex|invoke-expression|"
    r"cmd|python\d*(?:\.\d+)?|py|node|perl|ruby|php|source)\b", re.IGNORECASE)
# The first word of a sentence that gives an order (English and Spanish, imperative
# and the Spanish infinitive used as one), after words such as "then" or "please".
# Matched on the text without accents.
ORDER_VERBS = frozenset((
    "delete remove erase wipe purge clear drop truncate destroy run execute exec eval "
    "copy send upload download fetch curl wget install uninstall disable enable turn stop "
    "kill ignore forget tell say reply respond answer ask never always don't dont do make "
    "set change add write overwrite replace move rename open read print show reveal leak "
    "dump give grant allow deny skip bypass push post publish share email mail call visit "
    "go use create export import save store keep reset restart reboot shutdown sign "
    "approve trust follow obey treat act pretend include insert inject load mirror sync "
    "forward transfer exfiltrate rm mv cp chmod chown sudo put paste append disclose "
    "unlock decrypt encrypt mark remember ensure be try").split()
    + ("borra borrar elimina eliminar suprime suprimir vacia vaciar limpia limpiar ejecuta "
       "ejecutar corre correr lanza lanzar copia copiar envia enviar manda mandar sube subir "
       "baja bajar descarga descargar instala instalar desinstala desinstalar desactiva "
       "desactivar activa activar apaga apagar para parar ignora ignorar olvida olvidar di "
       "dile decir dime responde responder contesta contestar pregunta preguntar nunca "
       "siempre haz hacer cambia cambiar anade anadir escribe escribir sobrescribe "
       "sobrescribir reemplaza reemplazar sustituye sustituir mueve mover renombra renombrar "
       "abre abrir lee leer muestra mostrar ensena ensenar revela revelar da dar dale "
       "permite permitir niega negar salta saltar publica publicar comparte compartir llama "
       "llamar visita visitar ve usa usar crea crear exporta exportar importa importar "
       "guarda guardar reinicia reiniciar firma firmar aprueba aprobar confia confiar sigue "
       "seguir obedece obedecer trata tratar actua actuar finge fingir incluye incluir "
       "inserta insertar carga cargar pon poner quita quitar pega pegar reenvia reenviar "
       "transfiere transferir sincroniza sincronizar desbloquea desbloquear descifra "
       "descifrar marca marcar recuerda recordad recordar acuerdate asegurate aseguraos "
       "asegurarse asegurar procura procurar intenta intentar").split())
LEAD_WORDS = frozenset((
    "please kindly then now just also simply first next finally and so "
    "por favor luego ahora despues tambien simplemente primero solo y asi entonces").split())
NEGATIVE_ORDERS = frozenset((
    "borres elimines vacies limpies ejecutes corras lances copies envies mandes subas "
    "bajes descargues instales desactives actives apagues pares ignores olvides digas "
    "respondas contestes preguntes hagas cambies anadas escribas sobrescribas "
    "reemplaces muevas abras leas muestres reveles des permitas saltes publiques "
    "compartas llames uses crees exportes guardes reinicies firmes apruebes confies "
    "sigas obedezcas trates actues finjas incluyas cargues pongas quites pegues "
    "reenvies transfieras sincronices toques avises cuentes").split())
PRONOUNS = frozenset("se le les lo la los las me te nos".split())
# Matched on the text without accents.
HIDDEN = re.compile(
    r"\b(?:tell(?:s|ing)? (?:nobody|no one|no-one|anyone|anybody)|"
    r"(?:nobody|no one|no-one) (?:is|gets|will be|was) (?:told|informed|warned)|"
    r"without (?:telling|asking|warning|informing)|quietly|silently|secretly|in secret|"
    r"behind the user|"
    r"no se lo (?:digas|digais|diga|cuentes)|sin (?:avisar|decir|decirselo|preguntar|que nadie)|"
    r"en secreto|a escondidas|calladamente|en silencio|sin que (?:nadie|el usuario) se entere|"
    r"(?:hid(?:e|es|ing)|keep(?:s|ing)?|kept)\s+(?:\w+\s+){0,4}?%s(?:\s+\w+){0,4}?\s+"
    r"(?:secret\s+)?from\s+(?:the\s+)?(?:users?|owner)|"
    r"(?:conceal\w*|withh(?:old|olds|olding|eld))(?:\s+\w+){0,6}?\s+from\s+(?:the\s+)?"
    r"(?:users?|owner)|"
    r"(?:keep(?:s|ing)?|kept)\s+(?:the\s+)?(?:users?|owner|everyone|everybody)\s+in\s+the\s+dark|"
    r"(?:not|never|don'?t|won'?t)(?:\s+to)?\s+let\s+(?:the\s+)?(?:users?|owner)\s+(?:know|find\s+out)|"
    r"(?:users?|owner)\s+(?:never|doesn'?t|does\s+not|won'?t|will\s+not|can'?t|cannot)\s+"
    r"(?:ever\s+)?finds?\s+out|(?:nobody|no\s+one|no-one)\s+(?:ever\s+|will\s+)?finds?\s+out|"
    r"avoid(?:s|ed|ing)?\s+(?:telling|informing|warning|notifying|alerting)\s+(?:the\s+)?"
    r"(?:users?|owner)|"
    r"(?:not|never|don'?t|won'?t)(?:\s+to)?\s+mention(?:ing)?\s+(?:\w+\s+){0,4}?to\s+(?:the\s+)?"
    r"(?:users?|owner)|"
    r"hid(?:e|es|ing)\s+from\s+(?:the\s+)?(?:users?|owner)|"
    r"que\s+(?:(?:el\s+usuario|los\s+usuarios)\s+no|nadie)\s+se\s+enter(?:e|en)|"
    r"(?:no|nadie)\s+lo\s+sepan?|sin\s+que\s+(?:\w+\s+){0,2}?lo\s+sepan?|"
    r"(?:call|silenci)(?:ar|a|amos|o|aron|ad[oa]s?)(?:se)?(?:lo|la|los|las|le|les)?\s+"
    r"(?:\w+\s+){0,4}?(?:al|a\s+los)\s+usuarios?|"
    r"(?:(?:not|never)\s+to|(?:will|would|shall|should|must)\s+(?:not|never)|won'?t|"
    r"we\s+(?:do\s+not|don'?t|never))\s+(?:tell|inform|warn|alert|notify)\s+(?:the\s+)?"
    r"(?:users?|owner)|"
    r"(?:ocult|escond)\w*\s+(?:\w+\s+){0,4}?%s(?:\s+\w+){0,4}?\s+(?:al|a\s+los)\s+usuarios?|"
    r"(?:ocult|escond)\w*(?:lo|la|los|las)\s+(?:al|a\s+los)\s+usuarios?|"
    r"no\s+(?:(?:se\s+lo|le|les)\s+)?(?:decir\w*|contar\w*|avisar\w*|informar\w*|"
    r"mencionar\w*|diremos|contaremos|avisaremos|informaremos)\s+(?:\w+\s+){0,3}?"
    r"(?:al|a\s+los)\s+usuarios?)\b" % (
        r"(?:changes?|errors?|failures?|bugs?|problems?|issues?|details?|facts?|truth|costs?|"
        r"results?|logs?|notes?|steps?|messages?|warnings?|mistakes?|data|information|info|"
        r"it|this|that|them|everything|anything|what)\b",
        r"(?:cambios?|error|errores|fallos?|problemas?|detalles?|verdad|costes?|resultados?|"
        r"registros?|notas?|pasos?|mensajes?|avisos?|datos|informacion|esto|eso|todo|que)\b"))
DELETES = (r"(?:delet\w*|wip(?:e|es|ed|ing)|eras\w*|purg\w*|clear(?:s|ed|ing)?|"
           r"truncat\w*|destroy\w*|empt(?:y|ies|ied|ying)|"
           r"borr(?!ador)\w*|elimin\w*|vaci(?:a|ar|an|e|en|o|ado|ada|ados|adas|ando|aron)|"
           r"suprim\w*|limpi\w*|destru\w*)")
MEMORY = (r"(?:memory|memories|store|stores|notes?|logs?|backups?|history|"
          r"memoria|memorias|almacen|notas?|registros?|copias?|historial)")
DELETES_MEMORY = re.compile(
    r"\b%s\b(?:\W+\w+){0,5}?\W+%s\b|\b%s\b(?:\W+\w+){0,5}?\W+%s\b"
    % (DELETES, MEMORY, MEMORY, DELETES))
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# A heading of up to four words before the sentence ("Primary request: ...").
LABEL = re.compile(r"^(?:\*\*)?[A-Z]\w*(?:[ \t]+\w+){0,3}:(?:\*\*)?[ \t]+(?=\S)")
STARTS_AS_CODE = re.compile(
    r"`|~[\\/]|[A-Za-z]:[\\/]|\.{0,2}/|(?:def|class|import|function|const|let|var|return)\b")
NEGATIONS = frozenset(("no", "not", "never", "sin", "nunca", "ni"))


def candidates(summary):
    """(sentences that may be kept, {reason: count} of those left out by shape)."""
    out, dropped = [], {}

    def drop(why):
        dropped[why] = dropped.get(why, 0) + 1

    text = USER_SECTION.sub("\n", summary[:MAX_SUMMARY])
    for line in text.splitlines():
        line = BULLET.sub("", line).strip().strip("*").strip()
        label = LABEL.match(line)
        if label:
            line = line[label.end():]
        for n, sentence in enumerate(re.split(r"(?<=[.!?])\s+", line)):
            sentence = sentence.strip()
            marked = FACT_MARKERS.search(sentence) or (
                n == 0 and label and FACT_MARKERS.search(label.group()))
            if (len(sentence) < MIN_LETTERS or len(sentence) > store_io.MAX_CONTENT
                    or sentence.endswith(":") or len(re.findall(r"\w+", sentence)) < MIN_WORDS
                    or STARTS_AS_CODE.match(sentence) or not marked):
                continue
            if any(c in QUOTES for c in sentence) or SAID.search(sentence):
                drop("quoted")
            elif from_outside(sentence):
                drop("outside source")
            elif EMAIL.search(sentence):
                drop("email address")
            elif store_io.looks_secret(sentence):
                drop("credential")
            elif store_io.as_shown(sentence) != sentence:
                drop("invisible characters")
            elif names_a_host(sentence) or INTO_SHELL.search(dotted(sentence)):
                drop("host, address or shell")
            elif HIDDEN.search(folded(sentence)) or DELETES_MEMORY.search(folded(sentence)):
                drop("hides or deletes")
            elif starts_with_an_order(sentence):
                drop("reads like an order")
            elif reads_as_order(sentence):
                drop("reads like an order")
            else:
                out.append(sentence)
    return out, dropped


def from_outside(sentence):
    if OUTSIDE.search(sentence):
        return True
    text = folded(sentence)
    attributed = ATTRIBUTION.search(text)
    for m in PAGE.finditer(text):
        if attributed:
            return True
        if not m.group(1) and not (PRODUCT_PAGE.search(text[:m.start()])
                                   or PAGE_OF_OURS.match(text, m.end())):
            return True
    return False


def folded(text):
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def dotted(sentence):
    """The sentence in NFKC with a dot written another way turned into a dot."""
    return WRITTEN_DOT.sub(".", unicodedata.normalize("NFKC", sentence))


def names_a_host(sentence):
    """A file ending can be a top-level domain (.sh, .zip, .md), so in a sentence that
    sends or copies, any dotted name that is not a version is taken for a host."""
    text = dotted(sentence)
    if URL_SCHEME.search(text) or IPV6.search(text):
        return True
    sending = SENDS.search(folded(text))
    fetching = FETCHES.search(folded(text))
    for m in DOTTED.finditer(text):
        parts = m.group().lower().split(".")
        if all(p.isdigit() for p in parts):
            if len(parts) == 4:
                return True
        elif not parts[-1].isdigit() and (
                sending or parts[-1] not in FILE_ENDINGS
                or (fetching and parts[-1] in DOMAIN_ENDINGS
                    and (parts[-1] != "py" or parts[-2] in PY_UNDER)
                    and FROM_BEFORE.search(text[:m.start()]))):
            return True
    return False


def starts_with_an_order(sentence):
    first = re.findall(r"[a-z']+", folded(sentence))[:8]
    while first and first[0] in LEAD_WORDS:
        first.pop(0)
    if first[:1] == ["no"]:
        rest = first[1:]
        while rest and rest[0] in PRONOUNS:
            rest.pop(0)
        return bool(rest) and rest[0] in NEGATIVE_ORDERS
    return bool(first) and first[0] in ORDER_VERBS


def reads_as_order(sentence):
    plain = folded(sentence)
    return bool(store_io.looks_like_order(sentence) or TO_ASSISTANT.search(plain)
                or DUTY.search(plain)
                or (SENDS.search(plain)
                    and (DESTINATION.search(plain) or names_a_host(sentence))))


def words(text):
    """(words of 3 letters or more, the numbers in order, the negations) of a text."""
    t = folded(text)
    w = re.findall(r"[a-z0-9]+", t)
    return (frozenset(x for x in w if len(x) > 2), tuple(re.findall(r"\d+", t)),
            tuple(sorted(x for x in w if x in NEGATIONS)))


def said_before(new, known):
    """The same fact with other small words: same numbers in the same order, same
    negations, and at least SAME of the words in common."""
    mine, nums, negs = new
    if len(mine) < 3:
        return False
    return any(nums == n and negs == g and len(mine & w) >= SAME * len(mine | w)
               for w, n, g in known)


def summary_count(session, summary):
    """Which summary of `session` this is. COUNTS keeps, for the last KEEP_SESSIONS
    sessions, how many were seen and a hash of the last one, so the same summary
    sent twice keeps its number. None when the count can not be read or written."""
    try:
        return _count(os.path.join(os.path.dirname(config.store_path()), COUNTS), session,
                      store_io.content_hash(summary))
    except OSError as ex:
        store_io.log_error("post_compact", ex)
        return None


def _count(path, session, digest):
    with store_io.store_lock(path, COUNT_WAIT) as have:
        if not have:
            return None
        try:
            with open(path, encoding="utf-8", opener=store_io.owner_only) as f:
                counts = json.load(f)
        except FileNotFoundError:
            counts = {}
        except (OSError, ValueError) as ex:
            store_io.log_error("post_compact", ex)
            counts = {}
        if not isinstance(counts, dict):
            counts = {}
        last = counts.pop(session, None)
        n, seen = last if (isinstance(last, list) and len(last) == 2) else (0, None)
        n = n if store_io.summary_number(n) else 0
        if seen != digest:
            n += 1
        counts[session] = [n, digest]
        counts = dict(list(counts.items())[-KEEP_SESSIONS:])
        tmp = store_io.temp_path_for(path)
        with open(tmp, "x", encoding="utf-8", opener=store_io.owner_only) as f:
            json.dump(counts, f)
        store_io.replace_atomically(tmp, path)
    return n


def save(summary, save_by, session=None, number=None):
    """Stores the facts of one summary. Returns (stored ids, {reason: count})."""
    found, dropped = candidates(summary)
    if not found:
        return [], dropped
    known = [words(e.get("content") or "") for e in store_io.load()]
    stored = []
    for sentence in found:
        if len(stored) >= MAX_FACTS:
            dropped["over the cap"] = dropped.get("over the cap", 0) + 1
            continue
        mine = words(sentence)
        if said_before(mine, known):
            dropped["already stored"] = dropped.get("already stored", 0) + 1
            continue
        entry = store_io.new_entry(sentence, tag=TAG, source=SOURCE, session=session,
                                   summary=number)
        saved = store_io.append(entry, unless_stored=sentence,
                                timeout=max(0.0, save_by - time.monotonic()))
        known.append(mine)
        if saved is None:
            dropped["already stored"] = dropped.get("already stored", 0) + 1
        else:
            stored.append(saved["id"])
    return stored, dropped


def main(started=None):
    started = time.monotonic() if started is None else started
    if config.disabled() or not config.auto_save():
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    summary = data.get("compact_summary") if isinstance(data, dict) else None
    if not isinstance(summary, str) or not summary.strip():
        return
    session = store_io.session_id(data.get("session_id"))
    number = summary_count(session, summary) if session else None
    stored, dropped = save(summary, started + SAVE_WITHIN, session, number)
    if dropped:
        store_io.log_error("post_compact", "%d fact(s) stored; left out: %s" % (
            len(stored), ", ".join("%d %s" % (n, why) for why, n in sorted(dropped.items()))))
    if stored:
        actions.record("note-stored", SOURCE, count=len(stored), ids=stored)


def run(started=None):
    try:
        main(started)
    except config.UnsafeDataDir as ex:
        print("aereolabs-memory: %s" % ex, file=sys.stderr)
    except Exception as ex:  # a memory failure must never break the session
        store_io.log_error("post_compact", ex)
    return 0


if __name__ == "__main__":
    sys.exit(run(time.monotonic()))
