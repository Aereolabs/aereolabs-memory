# Copyright (c) 2026 Aereo Labs Ltd
"""The action log: one line in actions.log, in the data folder, for every action
that changes something (a note stored, removed, pinned or cleared, a backup made
or pushed, --accept-shrink, anchors set aside with --accept-log-gap, the service
starting and stopping).

Each line is a JSON object with the time, the action, what launched it (the
command or the hook) and the ids and counts involved. Never the text of a note.
Each line also holds the SHA-256 of the line before it, so a line changed or
removed in the middle no longer follows the one before. The file is only ever
appended to, until it passes MAX_BYTES: then it becomes actions.log.1, replacing
the older part, and the new log starts with a log-rotated line that follows the
last line of the old one and says how many lines came before it, so the chain
and the line numbers the anchors keep go on across the two parts.

This detects changes; it does not prevent them. Someone who can write the file
can delete it or write a whole new chain. Lines removed from the end, or a
change to the last line, leave the chain whole: only the fingerprint each backup
keeps of the log (a <copy>.anchor file next to the copy) shows those.

AEREOLABS_MEMORY_ACTIONS_LOG=0 turns it off.
"""
import contextlib
import hashlib
import json
import os
import time

from . import config, store_io

GENESIS = "0" * 64
RECORD_TIMEOUT = 2.0
ANCHOR_SUFFIX = config.ANCHOR_SUFFIX
MAX_BYTES = 4 * 1024 * 1024
OLDER = store_io.OLDER
ROTATED = "log-rotated"
_FIELDS = ("at", "action", "by", "details", "prev")


def enabled():
    return (os.environ.get("AEREOLABS_MEMORY_ACTIONS_LOG") or "").strip().lower() not in (
        "0", "off", "false", "no")


def log_path():
    return os.path.join(config.data_dir(), config.ACTIONS_LOG)


def fingerprint(raw):
    return hashlib.sha256(raw).hexdigest()


def _last_line(f):
    """The bytes of the last line of the open file, without its line break, or
    None when the file is empty."""
    f.seek(0, os.SEEK_END)
    end = f.tell()
    if end == 0:
        return None
    f.seek(end - 1)
    if f.read(1) == b"\n":
        end -= 1
    buf, pos = b"", end
    while pos > 0:
        step = min(65536, pos)
        pos -= step
        f.seek(pos)
        buf = f.read(step) + buf
        cut = buf.rfind(b"\n")
        if cut >= 0:
            return buf[cut + 1:]
    return buf


def _line(action, by, details, prev):
    return json.dumps({
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": action,
        "by": by,
        "details": details,
        "prev": prev,
    }, separators=(",", ":")).encode("ascii")


def _offset(lines):
    """How many lines came before `lines`: what its first line says when it is a
    log-rotated line, else 0."""
    first = parse(lines[0]) if lines else None
    if first is None or first["action"] != ROTATED:
        return 0
    before = first["details"].get("before")
    return before if type(before) is int and before >= 1 else 0


def _ends(path):
    """(lines up to the end of this part, its last line), or None when it is empty."""
    lines = read_lines(path)
    if not lines:
        return None
    return _offset(lines) + len(lines), lines[-1]


def record(action, by, **details):
    """Appends one line. Returns False (and writes errors.log) when the line could
    not be written; the action itself has already happened by then."""
    if not enabled():
        return True
    try:
        path = log_path()
        with store_io.store_lock(path, RECORD_TIMEOUT) as have:
            if not have:
                raise store_io.StoreBusy(path)
            try:
                size = os.path.getsize(path)
            except FileNotFoundError:
                size = 0
            ends = None
            if size >= MAX_BYTES:
                ends = _ends(path)
                try:
                    store_io._replace(path, path + OLDER)
                except PermissionError:  # held open by another process on Windows
                    ends = None
            elif size == 0:
                # Moved to the older part, then stopped before its first line was written.
                ends = _ends(path + OLDER)
            with open(path, "a+b", opener=store_io.owner_only) as f:
                last = _last_line(f)
                head = b""
                if last is None and ends is not None:
                    head = _line(ROTATED, by, {"before": ends[0]}, fingerprint(ends[1]))
                    last, head = head, head + b"\n"
                line = head + _line(action, by, details,
                                    GENESIS if last is None else fingerprint(last))
                f.seek(0, os.SEEK_END)
                if f.tell() > 0:
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        line = b"\n" + line
                    f.seek(0, os.SEEK_END)
                f.write(line + b"\n")
                f.flush()
                synced = os.dup(f.fileno())
        try:
            os.fsync(synced)
        finally:
            os.close(synced)
        return True
    except (OSError, ValueError, store_io.StoreBusy, config.UnsafeDataDir) as ex:
        store_io.log_error("actions", "%s was not written to the action log: %s" % (action, ex))
        return False


def read_lines(path=None):
    """The raw lines of the log, or None when there is no log."""
    path = path or log_path()
    try:
        with open(path, "rb", opener=store_io.owner_only) as f:
            data = f.read()
    except FileNotFoundError:
        return None
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def read_kept(path=None):
    """(lines that came before them, the lines of the older part and the log), or
    (0, None) when there is neither."""
    path = path or log_path()
    older = read_lines(path + OLDER) or []
    newer = read_lines(path)
    if newer is None and not older:
        return 0, None
    lines = older + (newer or [])
    return _offset(lines), lines


def parse(raw):
    try:
        e = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(e, dict) or any(k not in e for k in _FIELDS):
        return None
    if not isinstance(e["details"], dict) or not isinstance(e["prev"], str):
        return None
    return e


def check(lines, offset=0):
    """[(line number, problem)] for every place the chain breaks; [] when whole.
    `offset` lines came before `lines` and were dropped at a rotation: the first
    line then follows one that is gone."""
    problems = []
    prev = None if offset else GENESIS
    for n, raw in enumerate(lines, offset + 1):
        e = parse(raw)
        if e is None:
            problems.append((n, "line %d is damaged: it is not a complete record" % n))
        elif prev is not None and e["prev"] != prev:
            if n == 1:
                problems.append((1, "line 1 is not the start of a log: lines were removed "
                                    "from the start, or it was changed"))
            else:
                problems.append((n, "line %d does not follow line %d: line %d was changed, "
                                    "or lines were removed between them" % (n, n - 1, n - 1)))
        elif e["action"] == ROTATED and e["details"].get("before") != n - 1:
            problems.append((n, "line %d says a different number of lines came before it: "
                                "lines were removed or added before it" % n))
        prev = fingerprint(raw)
    return problems


def anchor():
    """What a backup keeps of the log: its number of lines, the last fingerprint and
    how many lines had been dropped at a rotation by then."""
    offset, lines = read_kept() if enabled() else (0, None)
    if not lines:
        return None
    return {"lines": offset + len(lines), "last": fingerprint(lines[-1]), "offset": offset}


def write_anchor(folder, copy_name):
    """Writes <copy>.anchor next to a backup copy. Returns its name, or None when
    there is no log to anchor."""
    a = anchor()
    if a is None:
        return None
    a = dict(a, copy=copy_name, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    name = copy_name + ANCHOR_SUFFIX
    path = os.path.join(folder, name)
    tmp = store_io.temp_path_for(path)
    try:
        with open(tmp, "x", encoding="ascii", opener=store_io.owner_only) as f:
            json.dump(a, f)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    store_io.replace_atomically(tmp, path)
    return name


def check_anchors(lines, folder, offset=0):
    """(anchors read, [(anchor name, problem)], anchors not checked) for the anchors
    in `folder`: a problem for every one the log does not match.

    One whose last line was among the `offset` lines dropped at a rotation can not
    be checked, and one that ends on the last of them only against the first kept
    line, which holds its fingerprint. Either only counts as dropped when another
    anchor still matches a line after them: the chain from there back to the first
    kept line, which says how many lines came before it, was then already written.
    Otherwise nothing shows that those lines were ever dropped, rather than written
    in a new log that claims a rotation, so it is a problem."""
    problems, dropped, edge, kept = [], [], [], False
    total = offset + len(lines or [])
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(ANCHOR_SUFFIX)
                       and config.COPY_NAME_RE.match(n[:-len(ANCHOR_SUFFIX)]))
    except OSError as ex:
        return 0, [(folder, "the backup folder can not be read: %s" % ex)], 0
    for name in names:
        path = os.path.join(folder, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="ascii", opener=store_io.as_given) as f:
                a = json.load(f)
            count, last = int(a["lines"]), str(a["last"])
            then = int(a.get("offset", 0))
            if not 0 <= then < count:
                raise ValueError(then)
        except (OSError, ValueError, KeyError, TypeError):
            problems.append((name, "%s can not be read" % name))
            continue
        if not lines:
            problems.append((name, "the log is missing, but %s says it had %d lines"
                                   % (name, count)))
        elif total < count:
            problems.append((name, "the log has %d lines, but when %s was made it had %d: "
                                   "lines were removed" % (total, name, count)))
        elif then > offset:
            problems.append((name, "when %s was made the %d lines before line %d had been "
                                   "dropped, but the log now keeps lines from line %d: it was "
                                   "written again" % (name, then, then + 1, offset + 1)))
        elif count == offset:
            first = parse(lines[0])
            if first is None or first["prev"] != last:
                problems.append((name, "line %d does not follow the line %s ends on: the log "
                                       "was changed or written again" % (offset + 1, name)))
            else:
                edge.append(name)
        elif count < offset:
            dropped.append(name)
        elif fingerprint(lines[count - offset - 1]) != last:
            problems.append((name, "line %d is not the line it was when %s was made: "
                                   "the log was changed or written again" % (count, name)))
        else:
            kept = True
    if not kept:
        problems += [(name, "%s ends on a line dropped at a rotation, and no anchor made "
                            "since then matches the log to show it was dropped: the log may "
                            "have been written again" % name) for name in sorted(dropped + edge)]
        dropped = []
    return len(names), problems, len(dropped)
