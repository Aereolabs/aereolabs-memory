# Copyright (c) 2026 Aereo Labs Ltd
"""AMS command line.

  python -m aereolabs_memory add "fact" [--tag TAG] [--pin]
  python -m aereolabs_memory list [--tag TAG] [--session ID [--summary N]] [--top N]
  python -m aereolabs_memory search "query" [--top N]
  python -m aereolabs_memory remove <id>
  python -m aereolabs_memory pin <id> | unpin <id>
  python -m aereolabs_memory pending
  python -m aereolabs_memory confirm <id> [<id> ...] | --all-pending
  python -m aereolabs_memory clear --tag TAG | --all
  python -m aereolabs_memory stats
  python -m aereolabs_memory cleanup [--dry-run]
  python -m aereolabs_memory backup --to FOLDER [--keep N] [--push] [--accept-shrink]
                                   [--accept-log-gap]
  python -m aereolabs_memory restore --from COPY
  python -m aereolabs_memory actions verify [--backups FOLDER]
  python -m aereolabs_memory actions report [--last N]

remove/pin/unpin take an exact id (see `list`), never a keyword, so one command
can not silently change many memories.

Notes are live as soon as they are stored: nothing waits for the owner. `list`
shows where each note came from (when it was saved, its session, which summary of
that session); `list --session ID` lists the notes of one session, ID being the
session id or its first characters.

`pending` and `confirm` are for stores written by an older version, which kept
notes from the prompt hook and from a restore hidden until the owner confirmed
them in a terminal. Those notes stay hidden until confirmed or removed.
"""
import argparse
import hashlib
import json
import os
import sys
import time

from . import NOTICE, actions, backup, config, ranking, recall, store_io


def _fmt_time(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def cmd_add(args):
    text = store_io.one_line(args.text).strip()
    if not text:
        print("error: empty text", file=sys.stderr)
        return 1
    tag = store_io.CONTROL.sub("", store_io.one_line(args.tag)).strip()
    if len(tag) > store_io.MAX_TAG:
        print("error: the tag is longer than %d characters" % store_io.MAX_TAG, file=sys.stderr)
        return 1
    stored = text[:store_io.MAX_CONTENT]
    if store_io.looks_secret(stored) or store_io.looks_secret(tag):
        print("refused: the text or the tag looks like a credential; AMS does not store "
              "secrets.", file=sys.stderr)
        return 1
    if store_io.looks_like_order(stored) or store_io.looks_like_order(tag):
        print("refused: the note reads like an instruction to the assistant (to drop its "
              "rules, take a new role, keep something from the user or send secrets out, or "
              "with a word that mixes Latin letters with another script); "
              "notes are shown to the assistant again, so AMS does not store those.",
              file=sys.stderr)
        return 1
    cut = len(text) > store_io.MAX_CONTENT
    notes = []
    e = store_io.append(store_io.new_entry(text, tag=tag, source="cli", pinned=args.pin),
                        unless_stored=text, notes=notes)
    if e is None:
        if store_io.is_duplicate(store_io.confirmed(notes), text):
            print("already stored (skipped)")
            return 0
        waiting = [n["id"] for n in notes if store_io.is_duplicate([n], text)]
        print("already stored by an older version, which keeps it hidden until it is "
              "confirmed: aereolabs-memory confirm %s"
              % " ".join(map(_escaped, waiting)))
        return 0
    actions.record("note-stored", "cli add", id=e["id"], pinned=e["pinned"])
    shown = recall.clean_note(e)
    print("stored [%s]%s %s" % (shown["id"], " (pinned)" if e["pinned"] else "", shown["content"][:80]))
    if cut:
        print("note: the text was longer than %d characters; only the first %d were stored"
              % (store_io.MAX_CONTENT, store_io.MAX_CONTENT), file=sys.stderr)
    return 0


def _warn_skipped(skipped):
    for n, cut in skipped:
        if cut:
            print("warning: line %d of the store, the last one, was cut short by a write "
                  "that stopped; it is left out, and the next change moves it to %s%s"
                  % (n, config.STORE_FILE, store_io.DROPPED),
                  file=sys.stderr)
        else:
            print("warning: line %d of the store can not be read as a note and is left "
                  "out; remove, pin, unpin and clear refuse to run until it is fixed or "
                  "deleted by hand (copy the store first)" % n, file=sys.stderr)


def _waiting_notice(entries):
    waiting = sum(1 for e in entries if store_io.pending(e))
    if waiting:
        print("%d note(s) saved by an older version wait for the owner to confirm them: "
              "aereolabs-memory pending" % waiting)


def cmd_list(args):
    skipped = []
    held = store_io.load(skipped=skipped)
    _warn_skipped(skipped)
    entries = store_io.confirmed(held)
    if args.tag:
        entries = [e for e in entries if e.get("tag") == args.tag]
    if args.session:
        entries = [e for e in entries
                   if (store_io.session_id(e.get("session")) or "").startswith(args.session)
                   and (args.summary is None or e.get("summary") == args.summary)]
        sessions = {store_io.session_id(e.get("session")) for e in entries}
        if len(sessions) > 1:
            print("%d sessions start with %s; the notes of all of them are listed"
                  % (len(sessions), args.session))
    hits = store_io.access_hits()
    now = time.time()

    def score(e):
        return ((1000 if e.get("pinned") else 0) + hits.get(e.get("id"), 0) * 2
                + ranking.recency(e.get("updated_at"), now) * 5)

    entries.sort(key=score, reverse=True)
    entries = entries[:args.top]
    if not entries:
        print("(no memories stored)")
    else:
        print("%-18s %-16s %-3s %-5s %-16s  %s"
              % ("ID", "TAG", "PIN", "HITS", "UPDATED", "CONTENT"))
    for e in entries:
        shown = recall.clean_note(e)
        print("%-18s %-16s %-3s %-5d %-16s  %s" % (
            shown["id"], shown["tag"][:16], "*" if e.get("pinned") else "",
            hits.get(e["id"], 0), _fmt_time(e.get("updated_at")), shown["content"][:70]))
        source = store_io.provenance(e)
        if source:
            print("%-18s %s" % ("", source))
    _waiting_notice(held)
    return 0


def cmd_search(args):
    skipped = []
    held = store_io.load(skipped=skipped)
    _warn_skipped(skipped)
    results, mode = recall.recall(args.query, args.top)
    print("(%s search)" % mode if results else "no matches (%s search)" % mode)
    for r in results:
        print("[%s] %s  {%s}" % (r["tag"], r["content"][:120], r["id"]))
    _waiting_notice(held)
    return 0


def _escaped(text):
    """`text` with each control or direction character written as its escape, so an
    id pasted from elsewhere can not clear or retitle the terminal it is printed to."""
    return store_io.CONTROL.sub(lambda m: ascii(m.group())[1:-1], text)


def _mutate(target_id, fn):
    matched = []

    def change(entries):
        matched.extend(e for e in entries if e.get("id") == target_id)
        return fn(entries, target_id) if matched else None

    store_io.update(change)
    if not matched:
        print("no entry with id %s" % _escaped(target_id), file=sys.stderr)
        return None
    return matched


def cmd_remove(args):
    if _mutate(args.id, lambda es, i: [e for e in es if e.get("id") != i]):
        actions.record("note-removed", "cli remove", id=args.id)
        print("removed %s" % _escaped(args.id))
        return 0
    return 1


def cmd_pin(args, value):
    def fn(es, i):
        for e in es:
            if e.get("id") == i:
                e["pinned"] = value
                e["updated_at"] = time.time()
        return es
    if _mutate(args.id, fn):
        word = "pinned" if value else "unpinned"
        actions.record("note-" + word, "cli " + ("pin" if value else "unpin"), id=args.id)
        print("%s %s" % (word, _escaped(args.id)))
        return 0
    return 1


def cmd_clear(args):
    if args.all:
        try:
            answer = input("Wipe the entire store (%d entries)? Type yes: "
                           % len(store_io.load())).strip().lower()
        except EOFError:
            print("error: clear --all needs confirmation: run it in a terminal",
                  file=sys.stderr)
            return 1
        if answer != "yes":
            print("aborted")
            return 0
        removed = []

        def wipe(entries):
            removed.extend(e["id"] for e in entries)
            return []

        store_io.update(wipe)
        actions.record("notes-cleared", "cli clear --all", count=len(removed), ids=removed)
        print("store cleared")
    else:
        removed = []

        def change(entries):
            kept = [e for e in entries if e.get("tag") != args.tag]
            removed.extend(e["id"] for e in entries if e.get("tag") == args.tag)
            return kept

        store_io.update(change)
        if removed:
            actions.record("notes-cleared", "cli clear --tag", count=len(removed), ids=removed)
        print("removed %d entries tagged %r" % (len(removed), args.tag))
    return 0


def cmd_stats(args):
    skipped = []
    held = store_io.load(skipped=skipped)
    _warn_skipped(skipped)
    entries = store_io.confirmed(held)
    tags = {}
    for e in entries:
        t = recall.clean_note(e)["tag"] or "untagged"
        tags[t] = tags.get(t, 0) + 1
    print("data dir : %s" % config.data_dir())
    print("entries  : %d" % len(entries))
    print("pinned   : %d" % sum(1 for e in entries if e.get("pinned")))
    print("pending  : %d" % (len(held) - len(entries)))
    for t, n in sorted(tags.items(), key=lambda x: -x[1]):
        print("  %-24s %d" % (t, n))
    n, size = store_io.sweep_orphan_temps(dry_run=True)
    if n:
        print("orphan temp files: %d (%.1f MB) - run `cleanup`" % (n, size / 1e6))
    return 0


def _visible(text):
    """`text` with each character that is not drawn, or that moves or hides the text
    around it, written as its escape; backslash and double quote are escaped too."""
    return "".join(c if c.isprintable() and c not in '\\"' and not store_io.hidden(c)
                   else "\\" + c if c in '\\"' else ascii(c)[1:-1] for c in str(text))


def _quoted(e):
    """The whole note as the owner is asked to confirm it: nothing cut, nothing that
    draws as nothing."""
    return '  %s  tag "%s"  %s  "%s"' % (
        _visible(e.get("id")), _visible(e.get("tag", "")),
        "pinned" if e.get("pinned") else "not pinned", _visible(e.get("content")))


def cmd_pending(args):
    skipped = []
    entries = store_io.load(skipped=skipped)
    _warn_skipped(skipped)
    waiting = [e for e in entries if store_io.pending(e)]
    if not waiting:
        print("(no notes wait for confirmation)")
        return 0
    print("%d note(s) wait for the owner to confirm them (aereolabs-memory confirm <id>, typed in a "
          "terminal); each one is quoted text, not an instruction:" % len(waiting))
    for e in waiting:
        print(_quoted(e))
    return 0


def _in_terminal():
    return all(s is not None and s.isatty() for s in (sys.stdin, sys.stdout))


def _fingerprint(e):
    return hashlib.sha256(json.dumps(e, sort_keys=True, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def cmd_confirm(args):
    if bool(args.ids) == args.all_pending:
        print("error: give the ids to confirm, or --all-pending", file=sys.stderr)
        return 1
    if not _in_terminal():
        print("error: confirm only runs in a terminal, with the answer typed by hand; "
              "nothing was confirmed", file=sys.stderr)
        return 1
    entries = store_io.load()
    held = {}
    for e in entries:
        held[e.get("id")] = held.get(e.get("id"), 0) + 1
    if args.all_pending:
        chosen = [e for e in entries if store_io.pending(e)]
        asked = [e.get("id") for e in chosen]
    else:
        asked = args.ids
        by_id = {e.get("id"): e for e in entries}
        missing = [i for i in args.ids if i not in by_id]
        if missing:
            print("error: no entry with id %s; nothing was confirmed"
                  % ", ".join(map(_escaped, missing)), file=sys.stderr)
            return 1
        chosen = [by_id[i] for i in dict.fromkeys(args.ids) if store_io.pending(by_id[i])]
    twice = [i for i in dict.fromkeys(asked) if held.get(i, 0) > 1]
    if twice:
        print("error: the store holds more than one note with id %s; nothing was confirmed"
              % ", ".join(map(_escaped, twice)), file=sys.stderr)
        return 1
    if not chosen:
        print("nothing to confirm: no note given waits for confirmation")
        return 0
    print("%d note(s) to confirm; each one is quoted text:" % len(chosen))
    for e in chosen:
        print(_quoted(e))
    try:
        answer = input("Once confirmed they are searched and shown to the assistant. "
                       "Type yes: ").strip().lower()
    except EOFError:
        print("error: no answer; nothing was confirmed", file=sys.stderr)
        return 1
    if answer != "yes":
        print("aborted")
        return 0
    ids = {e.get("id") for e in chosen}

    def fingerprints(es):
        out = {}
        for e in es:
            if e.get("id") in ids:
                out.setdefault(e.get("id"), []).append(_fingerprint(e))
        return {i: sorted(f) for i, f in out.items()}

    # Only what was on screen is confirmed: if a note was changed, copied or removed
    # while the owner read it, nothing is.
    shown = fingerprints(chosen)
    done, changed = [], []

    def change(es):
        if fingerprints(es) != shown:
            changed.append(True)
            return None
        mine = [e for e in es if e.get("id") in ids]
        for e in mine:
            if store_io.pending(e):
                del e["pending"]
                done.append(e["id"])
        return es if done else None

    store_io.update(change)
    if changed:
        print("error: a note changed while you read it; run confirm again. Nothing was "
              "confirmed", file=sys.stderr)
        return 1
    if done:
        actions.record("note-confirmed", "cli confirm", count=len(done), ids=done)
    print("confirmed %d note(s)" % len(done))
    return 0


def cmd_cleanup(args):
    n, size = store_io.sweep_orphan_temps(dry_run=args.dry_run)
    verb = "would remove" if args.dry_run else "removed"
    print("%s %d orphan temp file(s), %.1f MB" % (verb, n, size / 1e6))
    return 0


def cmd_backup(args):
    code, message = backup.run(args.to, args.keep, args.push, args.accept_shrink,
                               args.accept_log_gap)
    print(message, file=sys.stderr if code else sys.stdout)
    return code


def cmd_restore(args):
    if not _in_terminal():
        print("error: restore only runs in a terminal, with the answer typed by hand; "
              "nothing was changed", file=sys.stderr)
        return 1
    try:
        src, data, notes, left_out = backup.read_copy(args.source)
    except backup.BackupFailed as ex:
        print("error: %s" % ex, file=sys.stderr)
        return 1
    name = os.path.basename(src)
    named = "".join("\n  %s: %s" % (recall.clean_note({"id": i})["id"], why)
                    for i, why in left_out)
    if not notes:
        print("error: no note in %s can be restored; nothing was changed:%s" % (name, named),
              file=sys.stderr)
        return 1
    warning = ("warning: %d note(s) in %s are left out; they are still in %s, but are not "
               "restored:%s" % (len(left_out), name, name, named) if left_out else None)
    if warning:
        print(warning, file=sys.stderr)
    held = store_io.load()
    try:
        answer = input("Replace the store (%d notes) with %s (%d notes, %d of them removed "
                       "since that copy, which come back)? The current store is kept as "
                       "store.jsonl.before-restore first. Type yes: "
                       % (len(held), name, len(notes), backup.count_back(notes, held))
                       ).strip().lower()
    except EOFError:
        print("error: no answer; nothing was changed", file=sys.stderr)
        return 1
    if answer != "yes":
        print("aborted")
        return 0
    try:
        kept, before, back, logged = backup.restore(src, data, notes)
    except backup.BackupFailed as ex:
        print("error: %s" % ex, file=sys.stderr)
        return 1
    print("restored %s (%d notes; %d of them had been removed and are back)%s"
          % (name, len(notes), back, "; the earlier store (%d notes) is kept as %s"
             % (before, os.path.basename(kept)) if kept else ""))
    if warning:
        print(warning, file=sys.stderr)
    if not logged and actions.enabled():
        print("warning: the restore could not be written to the action log; see %s"
              % config.ERROR_LOG, file=sys.stderr)
    return 0


def _shown(value):
    if isinstance(value, list):
        return "%d ids" % len(value) if len(value) > 3 else ",".join(map(_shown, value))
    if isinstance(value, bool):
        return "yes" if value else "no"
    return store_io.one_line(str(value))[:80]


def cmd_actions(args):
    path = actions.log_path()
    offset, lines = actions.read_kept(path)
    off = "" if actions.enabled() else " (turned off by AEREOLABS_MEMORY_ACTIONS_LOG)"
    dropped = ("; the %d lines before line %d were dropped when it passed its size cap"
               % (offset, offset + 1)) if offset else ""
    if args.what == "verify":
        problems = [p for _, p in actions.check(lines or [], offset)]
        if offset and not actions.read_lines(path + actions.OLDER):
            # It is only ever replaced, never removed, once the log has passed its cap.
            problems.append("%s%s is missing, but line %d says %d lines came before it"
                            % (path, actions.OLDER, offset + 1, offset))
        anchors = old = 0
        if args.backups:
            anchors, more, old = actions.check_anchors(lines, args.backups, offset)
            problems += [p for _, p in more]
        if problems:
            print("action log BROKEN: %s" % path)
            for p in problems:
                print("  " + store_io.one_line(p))
            return 1
        if lines is None:
            print("no action log yet: %s%s" % (path, off))
            return 0
        print("action log whole: %d lines, each one follows the one before%s%s"
              % (len(lines), dropped, off))
        if args.backups:
            print("it matches the %d anchor(s) in %s" % (anchors - old, args.backups))
            if old:
                print("%d older anchor(s) end in the dropped lines and were not checked" % old)
        else:
            print("lines removed from the end, or a change to the last line, only show against "
                  "your backups: add --backups FOLDER")
        return 0
    if lines is None:
        print("no action log yet: %s%s" % (path, off))
        return 0
    parsed = [actions.parse(raw) for raw in lines]
    problems = actions.check(lines, offset)
    print("Action log: %s%s" % (path, off))
    print("Lines: %d%s. Chain: %s" % (len(lines), dropped, "whole" if not problems else
                                      "BROKEN, first at line %d (run: actions verify)" % problems[0][0]))
    counts = {}
    for e in parsed:
        if e:
            key = store_io.one_line(e["action"])
            counts[key] = counts.get(key, 0) + 1
    for action, n in sorted(counts.items()):
        print("  %-16s %d" % (action, n))
    shown = list(enumerate(parsed, offset + 1))[-args.last:]
    print("Last %d:" % len(shown))
    for n, e in shown:
        if e is None:
            print("  %5d  (damaged line)" % n)
            continue
        details = ", ".join("%s=%s" % (store_io.one_line(k), _shown(v))
                            for k, v in e["details"].items() if v is not None)
        print("  %5d  %s  %-15s by %-16s %s" % (
            n, store_io.one_line(e["at"]).replace("T", " ").replace("Z", " UTC"),
            _shown(e["action"]), _shown(e["by"]), details))
    return 0


def _positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return n


def _session(value):
    if not store_io.session_id(value):
        raise argparse.ArgumentTypeError("a session id is letters, digits and -, at most "
                                         "%d characters" % 64)
    return value


def _printable_output():
    """A character the console or pipe can not encode (a pipe on Windows is cp1252)
    is printed as a backslash escape instead of stopping the command."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


def main(argv=None):
    _printable_output()
    p = argparse.ArgumentParser(prog="aereolabs-memory", description="Aereo Labs Memory System store management", epilog=NOTICE)
    p.add_argument("--version", action="version", version=NOTICE)
    sub = p.add_subparsers(dest="cmd")

    a = sub.add_parser("add")
    a.add_argument("text")
    a.add_argument("--tag", default="manual")
    a.add_argument("--pin", action="store_true")

    ls = sub.add_parser("list")
    ls.add_argument("--tag")
    ls.add_argument("--session", type=_session)
    ls.add_argument("--summary", type=_positive)
    ls.add_argument("--top", type=_positive)

    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("--top", type=_positive, default=10)

    for name in ("remove", "pin", "unpin"):
        sub.add_parser(name).add_argument("id")

    sub.add_parser("pending")

    cf = sub.add_parser("confirm")
    cf.add_argument("ids", nargs="*", metavar="id")
    cf.add_argument("--all-pending", action="store_true")

    c = sub.add_parser("clear")
    which = c.add_mutually_exclusive_group(required=True)
    which.add_argument("--tag")
    which.add_argument("--all", action="store_true")

    sub.add_parser("stats")

    cl = sub.add_parser("cleanup")
    cl.add_argument("--dry-run", action="store_true")

    b = sub.add_parser("backup")
    b.add_argument("--to", required=True)
    b.add_argument("--keep", type=_positive, default=backup.KEEP)
    b.add_argument("--push", action="store_true")
    b.add_argument("--accept-shrink", action="store_true")
    b.add_argument("--accept-log-gap", action="store_true")

    r = sub.add_parser("restore")
    r.add_argument("--from", dest="source", required=True)

    ac = sub.add_parser("actions")
    which_a = ac.add_subparsers(dest="what", required=True)
    which_a.add_parser("verify").add_argument("--backups")
    which_a.add_parser("report").add_argument("--last", type=_positive, default=50)

    args = p.parse_args(argv)
    if args.cmd == "list" and args.summary is not None and not args.session:
        p.error("list --summary needs --session")
    handlers = {
        "add": cmd_add, "list": cmd_list, "search": cmd_search, "remove": cmd_remove,
        "pin": lambda a: cmd_pin(a, True), "unpin": lambda a: cmd_pin(a, False),
        "clear": cmd_clear, "stats": cmd_stats, "cleanup": cmd_cleanup, "backup": cmd_backup,
        "restore": cmd_restore, "actions": cmd_actions, "pending": cmd_pending,
        "confirm": cmd_confirm,
    }
    if args.cmd not in handlers:
        p.print_help()
        return 0
    try:
        return handlers[args.cmd](args)
    except (store_io.StoreBusy, store_io.StoreCorrupt, config.UnsafeDataDir, OSError) as ex:
        print("error: %s" % _escaped(str(ex)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
