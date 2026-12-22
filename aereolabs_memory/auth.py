# Copyright (c) 2026 Aereo Labs Ltd
"""Signed requests between the hooks and the embedding service.

The service makes a random key once per installation, `service_key` in the data
folder, readable by its owner only. Each request carries a timestamp, a single-use
nonce and an HMAC-SHA256 of the request made with that key; each answer carries an
HMAC of the answer, of the request's nonce and of the port the service listens on.
The key itself is never sent, so a program that takes the port while the service is
down learns nothing it can use against the real service, and can not feed answers
to the hooks, not even answers it relays from the real service on another port.
The key keeps out other users of the machine only: a program running as the same
user can read the key file, as it can read the notes themselves.
"""
import hashlib
import hmac
import os
import re
import secrets
import stat
import threading
import time

from . import config

KEY_FILE = "service_key"
WINDOW = 30  # seconds a signed request stays valid
KEY_WAIT = 1.0  # seconds to wait for a key another service has just created
H_TIME, H_NONCE, H_SIG = "X-Aereolabs-Memory-Time", "X-Aereolabs-Memory-Nonce", "X-Aereolabs-Memory-Auth"
_KEY_RE = re.compile(r"[0-9a-f]{64}")
_TIME_RE = re.compile(r"[0-9]{1,12}")
_NONCE_RE = re.compile(r"[0-9a-f]{32}")
_SIG_RE = re.compile(r"[0-9a-f]{64}")


class UnsafeKey(Exception):
    """The key file belongs to someone else, is open to other users, or is damaged."""


def key_path():
    return os.path.join(config.data_dir(), KEY_FILE)


def _check(path, st):
    if not stat.S_ISREG(st.st_mode):
        raise UnsafeKey("%s is not a regular file; delete it and start the service again" % path)
    if os.name == "nt":
        return
    if st.st_uid != os.getuid():
        raise UnsafeKey("%s belongs to another user; not using it" % path)
    if st.st_mode & 0o077:
        raise UnsafeKey("%s is open to other users, so the key may be known; delete it and "
                        "start the service again to make a new one" % path)


def _read(path):
    """Text of the key file, or None if it does not exist."""
    flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = config.open_ours(path, flags)
    except FileNotFoundError:
        return None
    except OSError as ex:  # a link, where O_NOFOLLOW exists
        raise UnsafeKey("%s can not be opened (%s); delete it and start the service again"
                        % (path, ex.strerror or ex)) from ex
    try:
        # Before fdopen: on Linux a folder opens here, and fdopen of it raises.
        _check(path, os.fstat(fd))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as f:
        return f.read(200).decode("ascii", "replace").strip()


def _written_by_another(path):
    """The key of a service that started at the same moment and made the file
    first: it may not have written the key into it yet."""
    deadline = time.monotonic() + KEY_WAIT
    text = ""
    while not text and time.monotonic() < deadline:
        time.sleep(0.02)
        text = _read(path)
    return text


def load_key(create=False):
    """The installation key as bytes. Without `create`, None when the service has not
    made it yet (or is making it right now); only the service passes create=True."""
    path = key_path()
    text = _read(path)
    if text is None and create:
        try:
            fd = config.open_ours(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                  | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            text = _read(path)
        else:
            text = secrets.token_hex(32)
            with os.fdopen(fd, "wb") as f:
                f.write(text.encode("ascii") + b"\n")
                f.flush()
                os.fsync(f.fileno())
    if text == "" and create:
        text = _written_by_another(path)
    if not text:
        if create:
            raise UnsafeKey("%s is empty; delete it and start the service again" % path)
        return None
    if not _KEY_RE.fullmatch(text):
        raise UnsafeKey("%s is damaged; delete it and start the service again" % path)
    return text.encode("ascii")


def _digest(key, *parts):
    return hmac.new(key, "\n".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def _body_hash(body):
    return hashlib.sha256(body or b"").hexdigest()


def sign_request(key, method, path, body=b""):
    """(headers, nonce) for one request. The nonce is needed to check the answer."""
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    sig = _digest(key, "request", method, path, ts, nonce, _body_hash(body))
    return {H_TIME: ts, H_NONCE: nonce, H_SIG: sig}, nonce


def sign_reply(key, nonce, port, body):
    return _digest(key, "reply", nonce, str(int(port)), _body_hash(body))


def reply_ok(key, nonce, port, body, sig):
    return bool(_SIG_RE.fullmatch(sig or "")) and hmac.compare_digest(
        sig, sign_reply(key, nonce, port, body))


class Verifier:
    """Service side: accepts a request only if it is signed with the key, is recent,
    and its nonce has not been seen before (a captured request can not be replayed)."""

    def __init__(self, key):
        self.key = key
        self._seen = {}
        self._lock = threading.Lock()

    def check(self, method, path, headers, body=b""):
        """The request's nonce if the request is good, else None."""
        ts, nonce, sig = (str(headers.get(h) or "") for h in (H_TIME, H_NONCE, H_SIG))
        if not (_TIME_RE.fullmatch(ts) and _NONCE_RE.fullmatch(nonce) and _SIG_RE.fullmatch(sig)):
            return None
        now = time.time()
        if abs(now - int(ts)) > WINDOW:
            return None
        if not hmac.compare_digest(sig, _digest(self.key, "request", method, path, ts, nonce,
                                                _body_hash(body))):
            return None
        with self._lock:
            # A nonce must be remembered for as long as its timestamp is accepted.
            for old in [n for n, t in self._seen.items() if now - t > 2 * WINDOW]:
                del self._seen[old]
            if nonce in self._seen:
                return None
            self._seen[nonce] = now
        return nonce

    def sign_reply(self, nonce, port, body):
        return sign_reply(self.key, nonce, port, body)
