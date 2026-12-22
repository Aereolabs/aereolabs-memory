# Copyright (c) 2026 Aereo Labs Ltd
"""Recall: ask the local embedding service; fall back to BM25 over the store."""
import contextlib
import http.client
import json
import socket
import threading
import time

from . import auth, config, ranking, store_io

# http.client, not urllib: it never goes through HTTP_PROXY, and the prompt goes only
# to the local service.
MAX_REPLY = 1 << 20
POOL = 15  # keyword results looked at before the older notes on a subject are dropped
_warned = False
# Control characters in id or tag could forge extra lines in the prompt or the access log.
def _one_line(value, limit):
    return store_io.CONTROL.sub("", str(value or ""))[:limit]


def clean_note(r, stored=False):
    """`stored`: r is the note as the store holds it, so where it came from (checked
    again when shown, store_io.provenance) is kept; never from the service's reply."""
    note = {"id": _one_line(r.get("id"), 64), "tag": _one_line(r.get("tag"), 32),
            "content": _one_line(store_io.one_line(r.get("content")), store_io.MAX_CONTENT)}
    if stored:
        note.update({k: r[k] for k in ("source", "created_at", "session", "summary")
                     if k in r})
    return note


def via_service(query, top_n, known, timeout=2.0):
    """List of result dicts, or None if the service is unavailable or is not ours.
    An empty list is the service's answer that no note matched, and is kept: keyword
    search is not used then. `known` is a function giving the notes that may be
    shown: the service gives only which of them and in what order, and each result is
    the stored note. An id that is not one of them, or that two of them share, is
    dropped before the first `top_n` are taken, and None is returned when the service
    named notes and every one was dropped."""
    global _warned
    host = config.embed_host().strip("[]").lower()
    # Same rule as the service: the prompt never leaves this machine.
    if host not in config.LOOPBACK_HOSTS:
        if not _warned:
            _warned = True
            store_io.log_error("recall", "AEREOLABS_MEMORY_EMBED_HOST is not loopback; keyword recall only")
        return None
    try:
        key = auth.load_key()
    except auth.UnsafeKey as ex:
        store_io.log_error("recall", ex)
        return None
    if key is None:  # the service has never run with this data folder
        return None
    payload = json.dumps({"query": query, "top_n": top_n, "hybrid": True}).encode("utf-8")
    port = config.embed_port()
    # Never by name: "localhost" can resolve to ::1 first, where the IPv4-only service
    # is not listening and any local program can take the port and relay the prompt.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    # The socket timeout counts each read on its own, so a program on the port that
    # sends a byte now and then could hold the prompt as long as it liked: the whole
    # call has one deadline, and the socket is shut when it passes. On Windows the
    # shut does not wake a read already waiting, which ends at its next byte or its
    # own timeout, so the call can take about twice `timeout`, never more.
    deadline = time.monotonic() + timeout
    timer = threading.Timer(timeout, _shut, (conn,))
    timer.daemon = True
    timer.start()
    try:
        conn.connect()
        # A shut that came before the socket existed did nothing.
        if time.monotonic() >= deadline:
            return None
        # The prompt is sent only on a connection whose other end has just proved it
        # holds the key: a program that took the port while the service was down
        # gets a signed health check and nothing else.
        if _signed(conn, key, port, "GET", "/health") is None or conn.sock is None:
            return None
        conn.auto_open = 0
        data = _signed(conn, key, port, "POST", "/search", payload)
        if data is None or data.get("service") != config.SERVICE_ID \
                or time.monotonic() >= deadline:
            return None
        results = data.get("results", [])
        if not isinstance(results, list):
            return None
        notes = {}
        for e in known():
            notes[e.get("id")] = None if e.get("id") in notes else e
        out, seen = [], set()
        for r in results:
            i = r.get("id") if isinstance(r, dict) else None
            if isinstance(i, str) and i not in seen and notes.get(i) is not None:
                seen.add(i)
                out.append(clean_note(notes[i], stored=True))
                if len(out) == top_n:
                    break
        return out if out or not results else None
    except Exception:
        return None
    finally:
        timer.cancel()
        conn.close()


def _shut(conn):
    with contextlib.suppress(AttributeError, OSError):
        conn.sock.shutdown(socket.SHUT_RDWR)


def _signed(conn, key, port, method, path, body=b""):
    """The JSON answer, or None unless it is a 200 signed with the key for this request
    by a service listening on `port`."""
    headers, nonce = auth.sign_request(key, method, path, body)
    if body:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body or None, headers=headers)
    r = conn.getresponse()
    raw = r.read(MAX_REPLY)
    if r.status != 200 or not auth.reply_ok(key, nonce, port, raw, r.getheader(auth.H_SIG)):
        return None
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else None


def via_keywords(query, top_n, entries=None):
    """Notes found by keywords, never a pending one. Without `entries`, from the
    store, with the index saved next to it while the store has not changed since."""
    def ranked(index):
        idx = ranking.newest_on_subject(index.search(query, max(POOL, top_n)), entries, index,
                                        store_io.withheld)
        return [clean_note(entries[i], stored=True) for i in idx[:top_n]]

    if entries is not None:
        entries = store_io.confirmed(entries)
        return ranked(ranking.BM25(entries))
    entries, saved, key = store_io.load_with_index()
    if saved is not None:
        try:
            return ranked(ranking.BM25.saved(saved, len(entries)))
        except ValueError:
            pass  # damaged: built again below, and saved over it
    index = ranking.BM25(entries)
    if key is not None:
        store_io.save_index(key, index.state())
    return ranked(index)


def recall(query, top_n=None, entries=None):
    """Returns (results, mode) where mode is 'semantic' or 'keyword'. Without the
    service, the notes are found in `entries` when given, else in the store."""
    top_n = top_n or config.recall_top()

    # The service is trusted with the search, not with what is shown: a service from
    # an older build, or with a bug, could answer with a pending note or other text.
    def known():
        return store_io.confirmed(store_io.load() if entries is None else entries)

    res = via_service(query, top_n, known)
    if res is not None:
        return res, "semantic"
    return via_keywords(query, top_n, entries), "keyword"
