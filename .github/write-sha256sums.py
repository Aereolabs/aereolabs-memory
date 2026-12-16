"""Writes the SHA256SUMS of a closed release, ready to be signed.

Usage: python -I write-sha256sums.py <folder> <label>

The label is "<version> commit <40 hex>": version made of A-Z a-z 0-9 . _ - (1 to 60) and the commit in lowercase.

Writes <folder>/SHA256SUMS: first line "# <label>", then "<sha256>  <path>" per file,
with relative paths separated by /, sorted, LF line endings and UTF-8 without BOM. Leaves out SHA256SUMS
and SHA256SUMS.sig. Refuses if there is a .git, links or junctions, odd names, files left over by
Python, editors or the system (__pycache__, *.pyc, *~ ...), or an existing SHA256SUMS.
At the end it prints the sha256 of SHA256SUMS in groups of 4, to compare by eye.
"""
import hashlib
import os
import re
import sys
import unicodedata

LEFT_OUT = {"SHA256SUMS", "SHA256SUMS.sig"}
# fullmatch, because $ would let a trailing newline through
LABEL = re.compile(r"[A-Za-z0-9._-]{1,60} commit [0-9a-f]{40}")
# Left behind by Python, packaging, editors, merges or the system; never part of a
# release. check-release.py holds the same two lists (a test keeps them equal).
JUNK_NAMES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv",
              ".DS_Store", "Thumbs.db", "desktop.ini"}
JUNK_ENDINGS = (".pyc", ".pyo", ".egg-info", ".orig", ".rej", ".bak", ".swp", "~")


def is_junk(name):
    return name in JUNK_NAMES or name.endswith(JUNK_ENDINGS)


def fail(text):
    print("NO: " + text, file=sys.stderr)
    sys.exit(1)


def is_link(path):
    is_junction = getattr(os.path, "isjunction", lambda _: False)
    return os.path.islink(path) or is_junction(path)


def valid_name(name):
    if name in ("", ".", "..") or ":" in name or "\\" in name:
        return False
    return not any(unicodedata.category(c).startswith("C") for c in name)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    if len(sys.argv) != 3:
        fail("usage: write-sha256sums.py <folder> <label>")
    folder, label = sys.argv[1], sys.argv[2]
    if not LABEL.fullmatch(label):
        fail("the label must be <version> commit <40 lowercase hex>, version made of A-Z a-z 0-9 . _ - (1 to 60)")
    if not os.path.isdir(folder) or is_link(folder):
        fail("the folder does not exist or is a link")
    root = os.path.realpath(folder)
    if os.path.lexists(os.path.join(root, "SHA256SUMS")):
        fail("there is already a SHA256SUMS in the folder; not overwriting it")

    lines = []
    for current, dirs, files in os.walk(root, followlinks=False):
        if ".git" in dirs or ".git" in files:
            fail("there is a .git inside: sign a clean copy, not a repository")
        for name in dirs + files:
            path = os.path.join(current, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if not valid_name(name):
                fail("name not allowed: " + ascii(rel))
            if is_link(path):
                fail("link or junction not allowed: " + ascii(rel))
            if is_junk(name):
                fail("left over, not part of a release: " + ascii(rel))
        for name in files:
            path = os.path.join(current, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if rel in LEFT_OUT:
                continue
            if not os.path.isfile(path):
                fail("not a regular file: " + ascii(rel))
            lines.append((rel, sha256_of(path)))
    if not lines:
        fail("the folder has no files")
    lines.sort()

    text = "# " + label + "\n" + "".join(h + "  " + rel + "\n" for rel, h in lines)
    data = text.encode("utf-8")
    with open(os.path.join(root, "SHA256SUMS"), "xb") as f:
        f.write(data)

    digest = hashlib.sha256(data).hexdigest()
    print("SHA256SUMS written: " + str(len(lines)) + " files")
    print("sha256 of SHA256SUMS:")
    print(" ".join(digest[i:i + 4] for i in range(0, 64, 4)))


if __name__ == "__main__":
    main()
