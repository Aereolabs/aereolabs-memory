<!-- Copyright (c) 2026 Aereo Labs Ltd -->
# Changelog

## v0.2.0

- NexusMem is now called Aereo Labs Memory System (AMS). On PyPI and GitHub it is `aereolabs-memory`; in Python,
  `aereolabs_memory`. The package, the command, the variables, the data folder, the service,
  the request headers and the name of the release signer change with it. The
  signing key is the same. What it does has not changed.
- Nothing is moved for you: the README says how to bring your notes, under "If
  you used NexusMem".

## v0.1.1

- NexusMem is on PyPI as a wheel only: `pip install nexusmem`. The wheel holds
  the `nexusmem` package and its metadata; the hooks, the tests and the
  documents stay in the signed source. There is no sdist on PyPI: its sha256
  cannot be known before the build.
- `PYPI-SHA256SUMS` at the root holds the sha256 of that wheel, so the signed
  `SHA256SUMS` of the release covers it.
- `.github/workflows/publish.yml` runs only on the tag `v0.1.1`. It builds the
  wheel of the tagged commit with hash-pinned `build` and `setuptools`, fixed
  file times and modes, checks it against `PYPI-SHA256SUMS`, and only then
  uploads it with PyPI Trusted Publishing. No PyPI token is stored.
- The README explains how to install from PyPI and how to check the wheel that
  pip downloads.

## v0.1.0

- First signed release.
