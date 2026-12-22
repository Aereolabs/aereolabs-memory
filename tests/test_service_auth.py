# Copyright (c) 2026 Aereo Labs Ltd
"""The embedding service answers only requests signed with the installation key,
and the hooks believe only answers signed with the same key.

Run from the repository root:  python -m unittest discover -s tests
The service tests need numpy (the embedding service's dependency); the model is
never loaded. No real network: servers listen on 127.0.0.1 on a free port.
"""
import contextlib
import http.client
import http.server
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from aereolabs_memory import auth, config, recall  # noqa: E402

try:
    import numpy  # noqa: F401
    from aereolabs_memory import embed_service
except ImportError:
    embed_service = None

POSIX = os.name != "nt"


class _DataDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": self._tmp.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _write_key_file(self, text):
        # Owner-only like a real key: with the usual umask 022 an open() file is
        # readable by others, and the permission check would answer first.
        fd = os.open(auth.key_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(text)


class KeyFile(_DataDir):
    def test_the_service_makes_the_key_once(self):
        key = auth.load_key(create=True)
        self.assertRegex(key.decode("ascii"), r"^[0-9a-f]{64}$")
        self.assertEqual(auth.load_key(create=True), key)
        self.assertEqual(auth.load_key(), key)

    def test_two_installations_get_different_keys(self):
        first = auth.load_key(create=True)
        os.remove(auth.key_path())
        self.assertNotEqual(auth.load_key(create=True), first)

    def test_the_hooks_never_make_a_key(self):
        self.assertIsNone(auth.load_key())
        self.assertFalse(os.path.exists(auth.key_path()))

    def test_a_damaged_key_is_refused(self):
        for text in ("not a key\n", "A" * 64, "0" * 63, "0" * 65):
            self._write_key_file(text)
            for create in (False, True):
                with self.assertRaisesRegex(auth.UnsafeKey, "is damaged"):
                    auth.load_key(create=create)

    def test_an_empty_key_is_refused_by_the_service(self):
        # The hooks may read it while the service is still writing it: no key yet.
        self._write_key_file("")
        self.assertIsNone(auth.load_key())
        with self.assertRaisesRegex(auth.UnsafeKey, "is empty"):
            auth.load_key(create=True)

    def test_a_second_service_waits_for_the_key_the_first_one_is_writing(self):
        self._write_key_file("")
        key = "ab" * 32
        writer = threading.Timer(0.2, self._write_key_file, args=(key + "\n",))
        writer.start()
        self.addCleanup(writer.join)
        self.assertEqual(auth.load_key(create=True), key.encode("ascii"))

    def test_a_folder_in_place_of_the_key_is_refused(self):
        os.mkdir(auth.key_path())
        for create in (False, True):
            with self.assertRaises(auth.UnsafeKey):
                auth.load_key(create=create)

    def test_a_folder_that_opens_like_a_file_is_refused_and_closed(self):
        # Linux lets os.open open a folder, and fdopen of it then raises
        # IsADirectoryError; this runs that path on every system.
        with open(auth.key_path(), "w", encoding="ascii") as f:
            f.write("0" * 64)
        folder = os.stat(self._tmp.name)
        opened = []
        real_open = os.open

        def tracked_open(*a, **kw):
            fd = real_open(*a, **kw)
            opened.append(fd)
            return fd

        with mock.patch.object(auth.os, "open", tracked_open), \
                mock.patch.object(auth.os, "fstat", return_value=folder), \
                mock.patch.object(auth.os, "fdopen", side_effect=IsADirectoryError(21, "Is a directory")):
            for create in (False, True):
                with self.assertRaisesRegex(auth.UnsafeKey, "not a regular file"):
                    auth.load_key(create=create)
        for fd in opened:
            with self.assertRaises(OSError):
                os.fstat(fd)

    @unittest.skipUnless(POSIX, "file modes are POSIX only")
    def test_the_key_is_readable_by_its_owner_only(self):
        old = os.umask(0)
        try:
            auth.load_key(create=True)
        finally:
            os.umask(old)
        self.assertEqual(os.stat(auth.key_path()).st_mode & 0o777, 0o600)

    @unittest.skipUnless(POSIX, "file modes are POSIX only")
    def test_a_key_open_to_other_users_is_refused(self):
        auth.load_key(create=True)
        for mode in (0o640, 0o604, 0o666):
            os.chmod(auth.key_path(), mode)
            for create in (False, True):
                with self.assertRaisesRegex(auth.UnsafeKey, "open to other users"):
                    auth.load_key(create=create)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "O_NOFOLLOW exists only on POSIX")
    def test_a_link_in_place_of_the_key_is_refused(self):
        real = os.path.join(self._tmp.name, "elsewhere")
        with open(real, "w", encoding="ascii") as f:
            f.write("0" * 64)
        os.chmod(real, 0o600)
        os.symlink(real, auth.key_path())
        for create in (False, True):
            with self.assertRaisesRegex(auth.UnsafeKey, "can not be opened"):
                auth.load_key(create=create)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs exist only on POSIX")
    def test_a_fifo_in_place_of_the_key_is_refused_without_hanging(self):
        os.mkfifo(auth.key_path(), 0o600)
        result = []

        def run():
            try:
                auth.load_key()
            except Exception as ex:
                result.append(ex)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        self.assertFalse(t.is_alive(), "load_key hung on a FIFO")
        self.assertIsInstance(result[0], auth.UnsafeKey)


class Signatures(unittest.TestCase):
    KEY = b"1" * 64

    def test_a_signed_request_passes_once(self):
        headers, nonce = auth.sign_request(self.KEY, "POST", "/search", b"{}")
        v = auth.Verifier(self.KEY)
        self.assertEqual(v.check("POST", "/search", headers, b"{}"), nonce)
        self.assertIsNone(v.check("POST", "/search", headers, b"{}"))

    def test_a_changed_request_is_refused(self):
        headers, _ = auth.sign_request(self.KEY, "POST", "/search", b'{"query": "a"}')
        v = auth.Verifier(self.KEY)
        self.assertIsNone(v.check("POST", "/search", headers, b'{"query": "b"}'))
        self.assertIsNone(v.check("POST", "/other", headers, b'{"query": "a"}'))
        self.assertIsNone(v.check("GET", "/search", headers, b'{"query": "a"}'))
        self.assertIsNone(auth.Verifier(b"2" * 64).check("POST", "/search", headers,
                                                         b'{"query": "a"}'))

    def test_missing_or_malformed_headers_are_refused(self):
        headers, _ = auth.sign_request(self.KEY, "GET", "/health")
        v = auth.Verifier(self.KEY)
        for name in (auth.H_TIME, auth.H_NONCE, auth.H_SIG):
            partial = dict(headers)
            del partial[name]
            self.assertIsNone(v.check("GET", "/health", partial), name)
        for name, value in ((auth.H_TIME, "-5"), (auth.H_TIME, "1e9"), (auth.H_NONCE, "zz" * 16),
                            (auth.H_SIG, headers[auth.H_SIG].upper()), (auth.H_SIG, "")):
            self.assertIsNone(v.check("GET", "/health", dict(headers, **{name: value})), name)
        self.assertIsNone(v.check("GET", "/health", {}))

    def test_an_old_or_future_request_is_refused(self):
        now = time.time()
        v = auth.Verifier(self.KEY)
        for shift in (-auth.WINDOW - 2, auth.WINDOW + 2):
            with mock.patch.object(auth.time, "time", return_value=now + shift):
                headers, _ = auth.sign_request(self.KEY, "GET", "/health")
            self.assertIsNone(v.check("GET", "/health", headers), shift)

    def test_a_replay_after_the_nonce_is_forgotten_is_still_refused(self):
        now = time.time()
        v = auth.Verifier(self.KEY)
        with mock.patch.object(auth.time, "time", return_value=now):
            old, nonce = auth.sign_request(self.KEY, "GET", "/health")
            self.assertEqual(v.check("GET", "/health", old), nonce)
        later = now + 2 * auth.WINDOW + 1
        with mock.patch.object(auth.time, "time", return_value=later):
            fresh, _ = auth.sign_request(self.KEY, "GET", "/health")
            self.assertIsNotNone(v.check("GET", "/health", fresh))
            self.assertNotIn(nonce, v._seen)
            self.assertIsNone(v.check("GET", "/health", old))

    def test_the_answer_is_bound_to_its_request_port_and_body(self):
        body = b'{"results": []}'
        sig = auth.sign_reply(self.KEY, "a" * 32, 5057, body)
        self.assertTrue(auth.reply_ok(self.KEY, "a" * 32, 5057, body, sig))
        self.assertFalse(auth.reply_ok(self.KEY, "b" * 32, 5057, body, sig))
        self.assertFalse(auth.reply_ok(self.KEY, "a" * 32, 5058, body, sig))
        self.assertFalse(auth.reply_ok(self.KEY, "a" * 32, 5057, b'{"results": [1]}', sig))
        self.assertFalse(auth.reply_ok(b"2" * 64, "a" * 32, 5057, body, sig))
        for bad in (None, "", "x" * 64, sig.upper()):
            self.assertFalse(auth.reply_ok(self.KEY, "a" * 32, 5057, body, bad), bad)


RESULT = {"id": "id0", "content": "a stored note", "tag": "nota", "agent": "shared"}


class _CountingServer(ThreadingHTTPServer):
    accepted = 0

    def get_request(self):
        self.accepted += 1
        return super().get_request()


@unittest.skipIf(embed_service is None, "numpy is not installed")
class Service(_DataDir):
    server_class = None  # the service's own server, counting connections

    def setUp(self):
        super().setUp()
        self.key = auth.load_key(create=True)
        self.searches = []

        def fake_search(query, top_n=5, hybrid=False):
            self.searches.append(query)
            return [RESULT]

        self._patches = [mock.patch.object(embed_service, "_verifier", auth.Verifier(self.key)),
                         mock.patch.object(embed_service, "search", fake_search)]
        for p in self._patches:
            p.start()
        server_class = self.server_class or type("CountingServer", (embed_service.Server, _CountingServer), {})
        self.server = server_class(("127.0.0.1", 0), embed_service.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for p in reversed(self._patches):
            p.stop()
        super().tearDown()

    def _send(self, method, path, body=b"", key=None, headers=None, host=None):
        """(status, headers, raw body, nonce). Unsigned when key is False."""
        nonce = None
        h = dict(headers or {})
        if key is not False:
            signed, nonce = auth.sign_request(key or self.key, method, path, body)
            h.update(signed)
        if host:
            h["Host"] = host
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body or None, headers=h)
            r = conn.getresponse()
            return r.status, r, r.read(), nonce
        finally:
            conn.close()

    def test_without_the_key_nothing_is_answered(self):
        query = json.dumps({"query": "where is the staging server"}).encode()
        for method, path, body in (("GET", "/health", b""), ("POST", "/search", query),
                                   ("POST", "/other", query), ("GET", "/other", b"")):
            for key in (False, b"2" * 64):
                status, r, raw, _ = self._send(method, path, body, key=key)
                self.assertEqual(status, 401, (method, path, key))
                self.assertEqual(json.loads(raw), {"error": "unauthorized"})
                self.assertIsNone(r.getheader(auth.H_SIG))
        self.assertEqual(self.searches, [])

    def test_a_signed_search_gets_a_signed_answer(self):
        body = json.dumps({"query": "staging", "top_n": 3}).encode()
        status, r, raw, nonce = self._send("POST", "/search", body)
        self.assertEqual(status, 200)
        self.assertTrue(auth.reply_ok(self.key, nonce, self.port, raw, r.getheader(auth.H_SIG)))
        self.assertEqual(json.loads(raw), {"service": config.SERVICE_ID, "results": [RESULT]})
        self.assertEqual(self.searches, ["staging"])

    def test_health_is_signed_too(self):
        status, r, raw, nonce = self._send("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(auth.reply_ok(self.key, nonce, self.port, raw, r.getheader(auth.H_SIG)))
        self.assertEqual(json.loads(raw)["service"], config.SERVICE_ID)

    def test_a_captured_request_can_not_be_replayed(self):
        body = json.dumps({"query": "staging"}).encode()
        headers, _ = auth.sign_request(self.key, "POST", "/search", body)
        first = self._send("POST", "/search", body, key=False, headers=headers)
        again = self._send("POST", "/search", body, key=False, headers=headers)
        self.assertEqual((first[0], again[0]), (200, 401))
        self.assertEqual(self.searches, ["staging"])

    def test_an_unknown_path_is_told_apart_only_with_the_key(self):
        self.assertEqual(self._send("POST", "/other", b"{}")[0], 404)
        self.assertEqual(self._send("GET", "/other")[0], 404)

    def test_a_host_that_is_not_local_is_refused_first(self):
        status, r, _, _ = self._send("GET", "/health", host="evil.example")
        self.assertEqual(status, 403)
        self.assertIsNone(r.getheader(auth.H_SIG))

    def test_an_ipv6_host_is_refused_because_the_service_is_ipv4_only(self):
        for host in ("[::1]:%d" % self.port, "[::1]"):
            with self.subTest(host):
                self.assertEqual(self._send("GET", "/health", host=host)[0], 403)

    def test_the_service_will_not_start_on_ipv6(self):
        for host in ("::1", "[::1]"):
            with self.subTest(host), mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_HOST": host}), \
                    mock.patch.object(embed_service.store_io, "sweep_orphan_temps") as swept, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(embed_service.main(), 1)
            swept.assert_not_called()
            self.assertIn("refusing to start on %s" % host, out.getvalue())

    def test_a_body_too_large_is_refused_unread(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/search")
            conn.putheader("Content-Length", str(embed_service.MAX_BODY + 1))
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 413)
        finally:
            conn.close()
        self.assertEqual(self.searches, [])

    def test_an_unsigned_request_writes_nothing_to_the_error_log(self):
        for length in ("abc\x1b[2J", "-1", "\u00b2", "1e3"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.putrequest("POST", "/search")
                conn.putheader("Content-Length", length.encode("utf-8").decode("latin-1"))
                conn.endheaders()
                status = conn.getresponse().status
            finally:
                conn.close()
            with self.subTest(length):
                self.assertEqual(status, 400)
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, config.ERROR_LOG)))
        self.assertEqual(self.searches, [])

    def test_until_the_key_is_loaded_everything_is_refused(self):
        with mock.patch.object(embed_service, "_verifier", None):
            self.assertEqual(self._send("GET", "/health")[0], 401)

    def test_the_hooks_use_the_service_on_one_connection(self):
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_HOST": "127.0.0.1",
                                          "AEREOLABS_MEMORY_EMBED_PORT": str(self.port)}):
            res = recall.via_service("where is the staging server", 5, lambda: [RESULT])
        self.assertEqual([r["id"] for r in (res or [])], ["id0"])
        self.assertEqual(self.searches, ["where is the staging server"])
        self.assertEqual(self.server.accepted, 1)

    def test_a_program_that_relays_the_real_service_never_gets_the_prompt(self):
        # It holds the port the hooks use and passes each request on to the real
        # service, which runs on another port with the same data folder.
        upstream_port, seen = self.port, []

        class Relay(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _relay(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, body))
                up = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=5)
                try:
                    up.request(self.command, self.path, body=body or None,
                               headers={k: v for k, v in self.headers.items()})
                    r = up.getresponse()
                    data = r.read()
                    self.send_response(r.status)
                    for k, v in r.getheaders():
                        if k.lower() != "connection":
                            self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)
                finally:
                    up.close()

            do_GET = do_POST = _relay

        relay = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        self.addCleanup(relay.server_close)
        self.addCleanup(relay.shutdown)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_HOST": "127.0.0.1",
                                          "AEREOLABS_MEMORY_EMBED_PORT": str(relay.server_address[1])}):
            self.assertIsNone(recall.via_service("where is the staging server", 5, lambda: [RESULT]))
        self.assertEqual([m for m, _ in seen], ["GET"])
        self.assertEqual(self.searches, [])

    def test_forty_connections_that_send_nothing_do_not_slow_health(self):
        opened = time.monotonic()
        for _ in range(40):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(s.close)
        time.sleep(0.3)
        fast = 0
        for _ in range(10):
            start = time.monotonic()
            try:
                status = self._send("GET", "/health")[0]
            except OSError:
                status = None
            fast += status == 200 and time.monotonic() - start < 1
        self.assertGreaterEqual(fast, 9)
        # All ten tries were made while the forty were still open.
        self.assertLess(time.monotonic() - opened, embed_service.Server.header_wait)

    def test_a_connection_whose_headers_do_not_come_is_closed_in_seconds(self):
        for sent in (b"", b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n"):
            with self.subTest(sent):
                s = socket.create_connection(("127.0.0.1", self.port), timeout=9)
                self.addCleanup(s.close)
                start = time.monotonic()
                s.sendall(sent)
                with contextlib.suppress(OSError):
                    self.assertEqual(s.recv(1), b"")
                self.assertLess(time.monotonic() - start, embed_service.Server.header_wait + 1)

    def test_hooks_with_another_data_folder_get_nothing(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_DIR": other.name,
                                          "AEREOLABS_MEMORY_EMBED_HOST": "127.0.0.1",
                                          "AEREOLABS_MEMORY_EMBED_PORT": str(self.port)}):
            auth.load_key(create=True)
            self.assertIsNone(recall.via_service("where is the staging server", 5, lambda: [RESULT]))
        self.assertEqual(self.searches, [])


@unittest.skipIf(embed_service is None, "numpy is not installed")
class Crowd(Service):
    """Connections without the key that send nothing, or a byte at a time, can not
    hang the service: it keeps a few open and serves a few requests at once, makes
    the rest wait, and recall falls back to keywords while it is full."""
    slots = 4
    open_cap = 8

    def setUp(self):
        self.server_class = type("SmallServer", (embed_service.Server, _CountingServer), {
            "max_connections": self.slots, "max_open": self.open_cap, "queue_wait": 0.2,
            "max_seconds": 3.0})
        super().setUp()

    def _busy(self, n):
        """Connections whose request is in and whose body never comes: each holds a slot."""
        socks = []
        for _ in range(n):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(s.close)
            s.sendall(b"POST /search HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 100\r\n\r\n")
            socks.append(s)
        time.sleep(0.5)
        return socks

    def _connect(self, n):
        socks = []
        for _ in range(n):
            s = socket.socket()
            s.setblocking(False)
            s.connect_ex(("127.0.0.1", self.port))
            self.addCleanup(s.close)
            socks.append(s)
        time.sleep(0.5)
        return socks

    def _recall(self):
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_HOST": "127.0.0.1",
                                          "AEREOLABS_MEMORY_EMBED_PORT": str(self.port)}):
            start = time.monotonic()
            res = recall.via_service("where is the staging server", 5, lambda: [RESULT])
            return res, time.monotonic() - start

    def _answers_again(self):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            res, _ = self._recall()
            if res is not None:
                return [r["id"] for r in res]
            time.sleep(0.2)
        return None

    # Forty is past this server's cap; Service runs that test with the real one.
    test_forty_connections_that_send_nothing_do_not_slow_health = None

    def test_while_full_recall_gives_up_in_time_and_works_once_freed(self):
        socks = self._busy(self.slots)
        res, took = self._recall()
        self.assertIsNone(res)
        self.assertLess(took, 3)
        with mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_HOST": "127.0.0.1",
                                          "AEREOLABS_MEMORY_EMBED_PORT": str(self.port)}):
            self.assertEqual(recall.recall("where is the staging server")[1], "keyword")
        for s in socks:
            s.close()
        self.assertEqual(self._answers_again(), ["id0"])

    def test_many_connections_without_the_key_take_only_the_slots(self):
        before = threading.active_count()
        socks = self._connect(200)
        # One thread serves each open connection, with two timers that cut it off.
        self.assertLessEqual(threading.active_count() - before, 3 * self.open_cap)
        self.assertIsNone(self._recall()[0])
        for s in socks:
            s.close()
        self.assertEqual(self._answers_again(), ["id0"])
        self.assertEqual(self.searches, ["where is the staging server"])

    def test_a_connection_sending_a_byte_at_a_time_is_cut_off(self):
        for sent in (b"GET /health HTTP/1.1\r\nX-Slow: ",
                     b"POST /search HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 4000\r\n\r\n"):
            with self.subTest(sent[:4]):
                s = socket.create_connection(("127.0.0.1", self.port), timeout=0.3)
                self.addCleanup(s.close)
                s.sendall(sent)
                start, closed = time.monotonic(), False
                while not closed and time.monotonic() - start < 9:
                    try:
                        closed = s.recv(1) == b""
                    except socket.timeout:
                        with contextlib.suppress(OSError):
                            s.sendall(b"a")
                    except OSError:
                        closed = True
                self.assertTrue(closed)
                self.assertLess(time.monotonic() - start, 6)


@unittest.skipIf(embed_service is None, "numpy is not installed")
@unittest.skipIf(embed_service is None, "numpy is not installed")
class PortNotShared(unittest.TestCase):
    """A second program can not listen on the service's port while it runs."""

    def test_a_second_bind_to_the_port_fails(self):
        server = embed_service.Server(("127.0.0.1", 0), embed_service.Handler)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        options = [("SO_REUSEADDR", socket.SO_REUSEADDR)]
        if hasattr(socket, "SO_REUSEPORT"):
            options.append(("SO_REUSEPORT", socket.SO_REUSEPORT))
        for name, option in options:
            with self.subTest(name), socket.socket() as other:
                other.setsockopt(socket.SOL_SOCKET, option, 1)
                with self.assertRaises(OSError):
                    other.bind(("127.0.0.1", port))
                    other.listen()


class ServiceStart(_DataDir):
    def _main(self):
        server = mock.MagicMock()
        patches = [mock.patch.dict(os.environ, {"AEREOLABS_MEMORY_EMBED_HOST": "127.0.0.1"}),
                   mock.patch.object(embed_service, "_verifier", None),
                   mock.patch.object(embed_service, "Server", return_value=server),
                   mock.patch.object(embed_service, "get_model"),
                   mock.patch.object(embed_service, "refresh"),
                   mock.patch.object(embed_service, "_load_vector_cache"),
                   mock.patch.object(embed_service.store_io, "sweep_orphan_temps",
                                     return_value=(0, 0))]
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with contextlib.redirect_stdout(out):
                code = embed_service.main()
            verifier = embed_service._verifier
        return code, server, verifier, out.getvalue()

    def test_the_first_start_makes_the_key(self):
        code, server, verifier, _ = self._main()
        self.assertIsNone(code)
        server.serve_forever.assert_called_once()
        self.assertEqual(verifier.key, auth.load_key())

    def test_an_unsafe_key_stops_the_start(self):
        self._write_key_file("not a key\n")
        code, server, verifier, out = self._main()
        self.assertEqual(code, 1)
        self.assertIn("is damaged", out)
        server.serve_forever.assert_not_called()
        server.server_close.assert_called_once()
        self.assertIsNone(verifier)


if __name__ == "__main__":
    unittest.main()
