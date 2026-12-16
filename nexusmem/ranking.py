# Copyright (c) 2026 Aereo Labs Ltd
"""Ranking helpers. Pure logic: no file or network I/O.

Semantic score = raw cosine similarity + small additive bonuses. Similarity
dominates; tag and freshness only break ties between similarly relevant items.
The relevance cut-off is applied to the RAW similarity so bonuses never pull an
irrelevant memory into the results.

The lexical side is a small BM25 index, used for hybrid search (fused with the
semantic list by reciprocal rank fusion) and as the fallback when the embedding
service is not running.
"""
import math
import re
import time
import unicodedata
from collections import Counter, defaultdict

THRESHOLD = 0.30
PIN_BONUS = 0.05
RRF_K = 60
# A note that shares a single word with the prompt is noise: measured on 30 prompts
# that no note answers, every note keyword recall brought shared exactly one word,
# and every right answer to 30 answerable prompts shared two or more.
MIN_MATCH = 2
# Two notes are on the same subject when this share of the distinct words of the
# shorter one, and at least SUBJECT_WORDS of them, are in the other. Of 30 notes on
# different subjects no two share more than 0.4; "The deploy script now needs Node 24"
# shares 0.8 with the older note on the deploy script.
SAME_SUBJECT = 0.6
SUBJECT_WORDS = 3
# With the service, a prompt no note answers still finds notes that are close in
# meaning by chance. Such a match counts only when it is close enough on its own, or
# when one of the closest AGREE_TOP notes also shares AGREE_WORDS words with the
# prompt. Measured on 560 notes, 185 prompts they answer and 30 they do not, ES and
# EN: prompts with no answer that brought notes went from 24 to 8 of 30, and those
# with the right note first from 143 to 142 of 185.
AGREE = 0.49
AGREE_WORDS = 2
AGREE_TOP = 3

TYPE_BONUS = {
    "lesson": 0.06,
    "feedback": 0.05,
    "preference": 0.05,
    "user-explicit": 0.05,
    "fact": 0.0,
    "manual": 0.0,
    "session-summary": -0.08,
}

_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")

# Common words that would otherwise make every memory match every prompt.
STOPWORDS = frozenset("""
the and for are but not you all any can had her was one our out has him his how its
who did get may use that this with from have they will what when where which there
their them then than been were your into just also some more most only over such
very about after again before being both each other should could would while does
del que para una las los como cual cuales con por mas sus este esta esto ese esa eso
pero hay son fue ser sin sobre entre cuando donde quien quienes cuanto cuantos cuanta
cuantas tiene tienen hace muy todo todos nos les fueron era han desde hasta segun
tras durante cada otro otra
""".split())


def tokens(text):
    plain = unicodedata.normalize("NFKD", (text or "").lower()).encode("ascii", "ignore").decode("ascii")
    return [t for t in _TOKEN_RE.findall(plain) if t not in STOPWORDS]


def type_bonus(tag):
    return TYPE_BONUS.get((tag or "").lower(), 0.0)


AHEAD = 86400  # how far ahead of this clock a note may be dated: another machine's clock


def freshness_bonus(updated_at, now=None, max_bonus=0.04, half_life_days=45.0):
    """The whole bonus for a note updated now, halving every `half_life_days`. Like
    `recency`, a date up to AHEAD ahead counts as now and one further ahead, or not a
    finite time, gets nothing."""
    now = time.time() if now is None else now
    try:
        ts = float(updated_at)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(ts) or ts > now + AHEAD:
        return 0.0
    age_days = max(0.0, (now - ts) / 86400.0)
    return max_bonus * (0.5 ** (age_days / half_life_days))


def recency(updated_at, now, days=30):
    """1 for a note updated now, falling to 0 at `days` old. A date up to AHEAD ahead
    of `now` counts as now; one further ahead, or not a finite time, counts as 0, so
    a note dated decades ahead can not keep the top place while real ones fade."""
    try:
        ts = float(updated_at)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(ts) or ts > now + AHEAD:
        return 0.0
    return max(0.0, 1 - (now - min(max(ts, 0.0), now)) / (days * 86400))


def dated_by(updated_at, now):
    """True for a finite time no later than `now`."""
    try:
        ts = float(updated_at)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(ts) and ts <= now


def semantic_score(raw_similarity, entry, now=None):
    score = raw_similarity + type_bonus(entry.get("tag")) + freshness_bonus(entry.get("updated_at"), now)
    if entry.get("pinned"):
        score += PIN_BONUS
    return score


class BM25:
    def __init__(self, entries, k1=1.2, b=0.75):
        self.k1, self.b = k1, b
        self.postings = defaultdict(list)  # word -> [note, count, note, count, ...]
        self.lens = {}
        self.words = {}
        self._checked = None  # built here: every list is right
        for i, e in enumerate(entries):
            if (e.get("tag") or "") == "session-summary":
                continue
            toks = tokens(e.get("content", ""))
            self.lens[i] = len(toks)
            counts = Counter(toks)
            self.words[i] = len(counts)
            for w, tf in counts.items():
                self.postings[w] += (i, tf)
        self._sizes()

    def _sizes(self):
        self.n = len(self.lens) or 1
        self.avg = (sum(self.lens.values()) / self.n) or 1.0

    def state(self):
        """The index as plain JSON values, for saved()."""
        return {"lens": [x for i in sorted(self.lens) for x in (i, self.lens[i], self.words[i])],
                "postings": dict(self.postings)}

    @classmethod
    def saved(cls, state, count, k1=1.2, b=0.75):
        """The index of a list of `count` notes from its state(). Raises ValueError
        when `state` is not one. The word lists are checked when a search first
        reads them: checking all of them costs nearly as much as building the index."""
        try:
            flat, postings = state["lens"], state["postings"]
        except (TypeError, KeyError):
            raise ValueError("not a keyword index") from None
        if type(flat) is not list or len(flat) % 3 or type(postings) is not dict \
                or any(type(x) is not int for x in flat):
            raise ValueError("not a keyword index")
        idx = cls.__new__(cls)
        idx.k1, idx.b, idx.postings, idx.lens, idx.words = k1, b, postings, {}, {}
        for p in range(0, len(flat), 3):
            i, n, w = flat[p:p + 3]
            if not 0 <= i < count or not 0 <= w <= n or i in idx.lens:
                raise ValueError("not a keyword index")
            idx.lens[i], idx.words[i] = n, w
        idx._checked = set()
        idx._sizes()
        return idx

    def _pairs(self, w):
        """[(note, count)] of the word `w`; ValueError if a saved list is wrong."""
        pl = self.postings.get(w)
        if not pl:
            return []
        if self._checked is not None and w not in self._checked:
            if type(pl) is not list or len(pl) % 2 or any(type(x) is not int for x in pl) \
                    or any(not 1 <= tf <= self.lens.get(i, 0) for i, tf in zip(pl[0::2], pl[1::2])) \
                    or len(set(pl[0::2])) != len(pl) // 2:
                raise ValueError("a word of the keyword index is damaged")
            self._checked.add(w)
        return list(zip(pl[0::2], pl[1::2]))

    def search(self, query, k=15):
        """Indices of the notes that hold at least MIN_MATCH distinct words of the
        query (all of them, if it has fewer), best first."""
        words = set(tokens(query))
        need = min(MIN_MATCH, len(words))
        scores = defaultdict(float)
        matched = Counter()
        for w in words:
            plist = self._pairs(w)
            if not plist:
                continue
            idf = math.log(1 + (self.n - len(plist) + 0.5) / (len(plist) + 0.5))
            for i, tf in plist:
                norm = self.k1 * (1 - self.b + self.b * self.lens[i] / self.avg)
                scores[i] += idf * tf * (self.k1 + 1) / (tf + norm)
                matched[i] += 1
        kept = [i for i in scores if matched[i] >= need]
        return sorted(kept, key=lambda i: -scores[i])[:k]

    def alike(self, text):
        """Indices of the notes on the same subject as `text` (see SAME_SUBJECT)."""
        mine = set(tokens(text))
        shared = Counter()
        for w in mine:
            for j, _ in self._pairs(w):
                shared[j] += 1
        out = []
        for j, k in shared.items():
            fewer = min(len(mine), self.words[j])
            if fewer >= SUBJECT_WORDS and k >= SAME_SUBJECT * fewer:
                out.append(j)
        return out


def written_at(entry):
    """When the note was written: a pin changes updated_at, not what the note says."""
    for key in ("created_at", "updated_at"):
        try:
            return float(entry[key])
        except (KeyError, TypeError, ValueError):
            continue
    return 0.0


def newest_on_subject(order, entries, index, held=None):
    """`order` with the newest note of the store on the same subject as each note put
    just before it: of two notes that may contradict each other the newer one is read
    first, and the one that matched is never dropped, since a note on the same subject
    can say something else. A newer note does not go in front when `held(entry)` is
    true (the hook would not show it) or when all its words are already in the note it
    would go in front of. Each note appears once; session summaries are left as they are."""
    out, seen = [], set()

    def add(k):
        if k not in seen:
            seen.add(k)
            out.append(k)

    for i in order:
        if (entries[i].get("tag") or "") != "session-summary":
            mine = set(tokens(entries[i].get("content", "")))
            best = i
            for j in index.alike(entries[i].get("content", "")):
                if (written_at(entries[j]) > written_at(entries[best])
                        and not (held and held(entries[j]))
                        and not set(tokens(entries[j].get("content", ""))) <= mine):
                    best = j
            add(best)
        add(i)
    return out


def rrf(*ranked_lists, k=RRF_K):
    """Reciprocal rank fusion of several lists of indices."""
    fused = defaultdict(float)
    for lst in ranked_lists:
        for pos, i in enumerate(lst):
            fused[i] += 1.0 / (k + pos)
    return sorted(fused, key=lambda i: -fused[i])


if __name__ == "__main__":
    now = 1_000_000.0
    day = 86400.0
    fresh = {"tag": "fact", "updated_at": now}
    old = {"tag": "fact", "updated_at": now - 90 * day}
    lesson = {"tag": "lesson", "updated_at": now}
    summary = {"tag": "session-summary", "updated_at": now}
    assert semantic_score(0.6, fresh, now) > semantic_score(0.6, old, now)
    assert semantic_score(0.6, lesson, now) > semantic_score(0.6, summary, now)
    assert semantic_score(0.74, summary, now) > semantic_score(0.48, lesson, now)
    docs = [{"content": "the deploy script needs node 22"},
            {"content": "prefer tabs over spaces in makefiles"},
            {"content": "session recap", "tag": "session-summary"}]
    assert BM25(docs).search("which node version for deploy")[:1] == [0]
    assert BM25(docs).search("which node version") == []
    assert BM25(docs).search("makefiles") == [1]
    assert rrf([1, 2], [2, 0])[0] == 2
    pair = [{"content": "never deploy on fridays", "created_at": 1},
            {"content": "we deploy on fridays now", "created_at": 2},
            {"content": "prefer tabs over spaces in makefiles", "created_at": 3}]
    assert newest_on_subject([0, 2, 1], pair, BM25(pair)) == [1, 0, 2]
    assert newest_on_subject([0, 2, 1], pair, BM25(pair), lambda e: "now" in e["content"]) == [0, 2, 1]
    import json
    again = BM25.saved(json.loads(json.dumps(BM25(docs).state())), len(docs))
    assert again.search("which node version for deploy") == BM25(docs).search("which node version for deploy")
    print("ranking self-test OK")
