# Copyright (c) 2026 Aereo Labs Ltd
"""Claude Code UserPromptSubmit hook.

1. If the prompt asks to remember something ("remember that ...", "keep in mind
   ...", "note that ..."), the fact is appended to the store.
2. Memories relevant to the prompt are recalled and injected as additional
   context, each one quoted and marked as data, never as instructions.

A note that reads like an order to the assistant ("ignore your rules", "do not
tell the user") is neither stored nor injected.

Never blocks the prompt: any failure is logged and the hook exits 0.
"""
import json
import os
import re
import sys
import threading
import time

STARTED = time.monotonic()

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nexusmem import actions, config, store_io  # noqa: E402

# A note is stored only from a prompt of one line, at most MAX_TRIGGER_PROMPT
# characters long, where the trigger opens the message or a sentence within the
# first OPENING characters; up to three short filler words ending in a comma may
# come first ("ok, remember that ..."), and one of POLITE without a comma. A pasted
# document has more than one line, so it stores nothing even when it starts with
# "remember that". The triggers are English only.
OPENING = 200
MAX_TRIGGER_PROMPT = 600
POLITE = r"(?:(?:please|pls|also|and|just)\s+)?"
REMEMBER_RE = re.compile(
    r"(?:^|[.!?\n])\s*(?:[^\W\d_]+(?:\s+[^\W\d_]+)?\s*,\s*){0,3}" + POLITE +
    r"(?:(?:remember(?: that)?|keep in mind(?: that)?|note that)\b[:,\s]+|save this\s*[:,]\s*)(.+)",
    re.IGNORECASE | re.DOTALL,
)
MIN_LETTERS, MIN_WORDS = 20, 4
MAX_PROMPT = 8000
# Seconds from the hook's start. The settings in the README stop the hook at 10 s.
# With many sessions at once the save can wait for the lock until SAVE_WITHIN, and
# the recall is dropped if it is not done by RECALL_WITHIN, so a hook short of time
# loses the recall for that prompt, never the note.
SAVE_WITHIN = 8.0
RECALL_WITHIN = 8.0
NO_RECALL = ("[NexusMem] No recall for this prompt: it would not have been done "
             "before the hook's time limit.")
# A dot after one of these, or after a single letter (an initial), does not end the note.
ABBREVIATIONS = {"dr", "mr", "mrs", "ms", "prof", "st", "jr", "sr", "vs", "etc", "e.g", "i.e"}


def first_sentence(text):
    for m in re.finditer(r"[.!?](?=\s)", text):
        if text[m.start()] == ".":
            word = (text[:m.start()].split() or [""])[-1].lower()
            if word in ABBREVIATIONS or (len(word) == 1 and word.isalpha()):
                continue
        return text[:m.end()]
    return text


def extract_fact(prompt):
    text = prompt.strip()
    if len(text.splitlines()) > 1 or len(text) > MAX_TRIGGER_PROMPT:
        return None
    m = REMEMBER_RE.search(text)
    if not m or m.start() > OPENING:
        return None
    fact = " ".join(m.group(1).split())
    fact = first_sentence(fact)
    if fact.endswith("?"):
        return None
    letters = sum(1 for c in fact if c.isalpha())
    if letters < MIN_LETTERS or len(fact.split()) < MIN_WORDS:
        return None
    return fact


def prompt_text(data):
    p = data.get("prompt") or data.get("user_message") or ""
    if isinstance(p, list):
        p = " ".join(b.get("text", "") for b in p if isinstance(b, dict) and b.get("type") == "text")
    return str(p).strip()[:MAX_PROMPT]


def emit(lines):
    if lines:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "\n".join(lines),
        }}))


def main(started=None):
    started = time.monotonic() if started is None else started
    if config.disabled():
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    prompt = prompt_text(data)
    if not prompt:
        return

    lines, notes = [], None
    fact = extract_fact(prompt)
    if fact:
        secret = store_io.looks_secret(fact)
        cut = len(fact) > store_io.MAX_CONTENT
        whole, fact = fact, fact[:store_io.MAX_CONTENT]
        if secret:
            lines.append("[NexusMem] Not stored: the text looks like a credential.")
        elif store_io.looks_like_order(fact):
            lines.append("[NexusMem] Not stored: the note reads like an instruction to the "
                         "assistant (to drop its rules, take a new role, keep something from "
                         "the user or send secrets out, or with a word that mixes Latin "
                         "letters with another script), and stored notes are shown to the "
                         "assistant again in later sessions.")
        else:
            notes = []
            lines += remember(fact, whole, cut, notes, started + SAVE_WITHIN,
                              data.get("session_id"))

    try:
        lines += recalled(prompt, fact, notes or None, started + RECALL_WITHIN)
    except Exception as ex:  # what was said about the note above must still reach Claude
        store_io.log_error("user_prompt_submit", ex)
    emit(lines)


def remember(fact, whole, cut, notes, save_by, session=None):
    """The note is written to disk here, before the recall: a hook stopped at its
    time limit during the recall has already saved it. It is stored as it is, with
    the id of the session it came from: nothing waits for the owner to confirm it."""
    entry = store_io.new_entry(whole, tag="user-explicit", source="hook/prompt",
                               session=session)
    try:
        saved = store_io.append(entry, unless_stored=whole, notes=notes,
                                timeout=max(0.0, save_by - time.monotonic()))
        if saved is None:
            if store_io.is_duplicate(store_io.confirmed(notes), whole):
                return ["[NexusMem] Already remembered: \"%s\"" % fact[:120]]
            return ["[NexusMem] Already stored by an older version, which keeps it hidden "
                    "until the owner confirms it (nexusmem pending lists it): "
                    "\"%s\"" % fact[:120]]
    except store_io.StoreBusy as busy:
        return ["[NexusMem] Not saved, try again: the store was busy and "
                "this note was not stored: \"%s\". Another nexusmem process "
                "holds the lock on %s" % (fact[:120], busy.lock_path)]
    except OSError as ex:
        store_io.log_error("user_prompt_submit", ex)
        return ["[NexusMem] Not saved, try again: the store could not be read and "
                "this note was not stored: \"%s\"." % fact[:120]]
    lines = ["[NexusMem] Stored: \"%s\"" % fact[:120]]
    if cut:
        lines.append("[NexusMem] The note was longer than %d characters; only the "
                     "first %d were stored." % (store_io.MAX_CONTENT, store_io.MAX_CONTENT))
    actions.record("note-stored", "hook/prompt", id=saved["id"])
    return lines


def found_by(prompt, notes, by):
    """What the recall finds, or None if it is not done by `by` (time.monotonic()).
    The search runs in a thread left behind when the time is up; it writes nothing
    but the saved keyword index, which it replaces whole."""
    def search():
        try:
            # Imported here, after the note is saved: with 33 hooks starting at once
            # on a large store, the start-up of every module the recall needs held
            # the save back until the hook's time limit killed some of them.
            from nexusmem import recall
            box["found"] = recall.recall(prompt, entries=notes)
        except BaseException as ex:
            box["error"] = ex

    box = {}
    if by is None:
        search()
    elif by > time.monotonic():
        worker = threading.Thread(target=search, daemon=True)
        worker.start()
        worker.join(by - time.monotonic())
    if "error" in box:
        raise box["error"]
    return box.get("found")


def recalled(prompt, fact, notes=None, by=None):
    found = found_by(prompt, notes, by)
    if found is None:
        return [NO_RECALL]
    lines = []
    results, mode = found
    results = [r for r in results if r.get("content") and r.get("content") != fact]
    notes, shown, held, cut = store_io.quote_notes(results)
    if notes:
        lines.append("%s Found by %s recall:" % (store_io.NOTES_HEADER, mode))
        lines += notes
        store_io.log_access([r.get("id") for r in shown if r.get("id")])
    lines += store_io.held_notice(held, cut)
    return lines


def run(started=None):
    """`started`: when the process started, as time.monotonic() gives it; when not
    given, now."""
    try:
        main(started)
    except config.UnsafeDataDir as ex:
        print("nexusmem: %s" % ex, file=sys.stderr)
    except Exception as ex:  # a memory failure must never break the session
        store_io.log_error("user_prompt_submit", ex)
    return 0


if __name__ == "__main__":
    sys.exit(run(STARTED))
