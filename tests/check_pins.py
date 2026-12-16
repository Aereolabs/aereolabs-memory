# Copyright (c) 2026 Aereo Labs Ltd
"""Exit 1 unless every name==version line in the given requirements file is
installed at exactly that version. Prints one line per package."""
import sys
from importlib import metadata


def main(path):
    bad = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            name, sep, want = line.partition("==")
            if not sep:
                print("not pinned: %s" % line)
                bad += 1
                continue
            try:
                have = metadata.version(name.strip())
            except metadata.PackageNotFoundError:
                have = None
            ok = have == want.strip()
            bad += not ok
            print("%s %s: wanted %s, installed %s" % ("ok  " if ok else "FAIL", name.strip(), want.strip(), have))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
