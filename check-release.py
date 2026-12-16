"""Checks that an extracted release folder holds exactly the files listed in its
SHA256SUMS: no file more, no file less, nothing that is not a plain file or
folder (no links, junctions, named pipes or devices), the folder itself included,
and nothing left over by Python, editors or the system (__pycache__, *.pyc, *~ ...),
even when the list names it.

Usage, inside the extracted source folder, after the signature and
`sha256sum -c` checks have passed (they also check this script):

    python -I check-release.py

`sha256sum -c` checks only the files the list names. A file added to the folder,
such as hooks/json.py, would still be imported by the hooks, so it must be
refused here.
"""
import os
import re
import stat
import sys

LEFT_OUT = {"SHA256SUMS", "SHA256SUMS.sig"}
LINE = re.compile(r"[0-9a-f]{64}  (.+)")
# Left behind by Python, packaging, editors, merges or the system; never part of a
# release. .github/write-sha256sums.py holds the same two lists (a test keeps them equal).
JUNK_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv",
              ".DS_Store", "Thumbs.db", "desktop.ini"}
JUNK_ENDINGS = (".pyc", ".pyo", ".egg-info", ".orig", ".rej", ".bak", ".swp", "~")


def is_junk(name):
    return name in JUNK_NAMES or name.endswith(JUNK_ENDINGS)


def is_link(path):
    is_junction = getattr(os.path, "isjunction", lambda _: False)
    return os.path.islink(path) or is_junction(path)


def plain(path, want):
    """True when `path` itself, not what a link leads to, is a file or a folder as
    `want` (stat.S_ISREG or stat.S_ISDIR) says."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return not is_link(path) and want(st.st_mode)


def problems(root):
    root = os.path.normpath(root)
    if not plain(root, stat.S_ISDIR):
        return ["the folder given is a link or not a folder: " + ascii(root)]
    sums = os.path.join(root, "SHA256SUMS")
    if not plain(sums, stat.S_ISREG):
        return ["SHA256SUMS is a link or not a file"]
    try:
        with open(sums, "rb") as f:
            text = f.read().decode("utf-8")
    except (OSError, UnicodeDecodeError) as ex:
        return ["SHA256SUMS cannot be read: %s" % ex]
    listed, out = set(), []
    for n, line in enumerate(text.split("\n"), 1):
        if not line or line.startswith("#"):
            continue
        match = LINE.fullmatch(line)
        if not match:
            return ["SHA256SUMS line %d is not '<sha256>  <path>'" % n]
        if match.group(1) in listed:
            out.append("listed twice in SHA256SUMS: " + ascii(match.group(1)))
        listed.add(match.group(1))

    found = set()
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = os.path.join(current, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if is_link(path):
                out.append("link not in a release: " + ascii(rel))
            elif not plain(path, stat.S_ISDIR if name in dirs else stat.S_ISREG):
                out.append("not a file or folder: " + ascii(rel))
            elif is_junk(name):
                out.append("left over, never part of a release: " + ascii(rel))
            elif name in files and rel not in LEFT_OUT:
                found.add(rel)
    out += ["not in SHA256SUMS: " + ascii(rel) for rel in sorted(found - listed)]
    out += ["missing: " + ascii(rel) for rel in sorted(listed - found)]
    return out


def main():
    if len(sys.argv) > 2:
        print("usage: python -I check-release.py [folder]", file=sys.stderr)
        return 2
    root = sys.argv[1] if len(sys.argv) == 2 else "."
    found = problems(root)
    if found:
        for line in found:
            print("NO: " + line, file=sys.stderr)
        print("Do not use this folder: extract the release again into an empty folder.",
              file=sys.stderr)
        return 1
    print("OK: the folder holds exactly the files listed in SHA256SUMS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
