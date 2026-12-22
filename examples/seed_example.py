# Copyright (c) 2026 Aereo Labs Ltd
r"""Write a few invented memories into a throwaway data folder.

Linux and macOS:

  python examples/seed_example.py /tmp/aereolabs-memory-demo
  AEREOLABS_MEMORY_DIR=/tmp/aereolabs-memory-demo python -m aereolabs_memory list

Windows (PowerShell):

  python examples\seed_example.py $env:TEMP\aereolabs-memory-demo
  $env:AEREOLABS_MEMORY_DIR = "$env:TEMP\aereolabs-memory-demo"; python -m aereolabs_memory list

Refuses to write into a folder that already has a store.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

EXAMPLES = [
    ("The staging database is read-only on Fridays after 16:00.", "fact", False),
    ("Prefer small pull requests: one change per PR, with a test when the project has a suite.", "preference", True),
    ("Lesson: run the migration on a copy of the database before the real one.", "lesson", False),
    ("The docs site builds with `make docs` and the docs preview runs on port 8000.", "fact", False),
    ("Feedback: answers should lead with the result, then the detail.", "feedback", False),
]


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 1
    target = os.path.abspath(sys.argv[1])
    os.environ["AEREOLABS_MEMORY_DIR"] = target
    from aereolabs_memory import config, store_io
    if os.path.exists(config.store_path()):
        print("refusing: %s already has a store" % target)
        return 1
    for text, tag, pinned in EXAMPLES:
        store_io.append(store_io.new_entry(text, tag=tag, source="example", pinned=pinned))
    print("wrote %d example memories to %s" % (len(EXAMPLES), config.store_path()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
