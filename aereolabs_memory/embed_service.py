# Copyright (c) 2026 Aereo Labs Ltd
"""Local embedding service for semantic recall.

Run:  python -m aereolabs_memory.embed_service
Binds to AEREOLABS_MEMORY_EMBED_HOST:AEREOLABS_MEMORY_EMBED_PORT (default 127.0.0.1:5057).

  GET  /health  -> {"ok": true, "service": SERVICE_ID, "entries": N}
  POST /search  {"query": str, "top_n": int, "hybrid": bool} -> {"service": SERVICE_ID, "results": [...]}

Every request must be signed with the installation key (see auth.py), or it gets 401
and nothing else; every answer is signed back. The key file is made on first start.

The model stays loaded in this process, so hooks get answers in milliseconds.
The store is re-read only when its modification time or size changes. Vectors are cached
by text hash in memory and in vectors.npz, so a restart does not re-embed
everything. Requests whose Host header is not local are refused (protects
against DNS rebinding from a browser page). Nothing is encrypted on the wire, so
the service refuses to start on anything but a loopback address.
"""
import contextlib
import hashlib
import json
import os
import shutil
import socket
import stat
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Lock, Timer

import numpy as np

from . import NOTICE, actions, auth, config, ranking, store_io

MAX_BODY = 64 * 1024
MAX_TOP = 50
POOL = 15

_model = None
_lock = Lock()
_state = {"sig": None, "entries": [], "vecs": None, "bm25": None}
_vec_cache = {}  # sha1(text) -> unit vector
_verifier = None  # set in main() once the key is loaded; until then every request is refused


def _text_of(e):
    return (e.get("content", "") + " " + (e.get("tag") or "")).strip()


def _sha1(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


class ModelUnavailable(Exception):
    """The model is not in the cache, or is damaged there, and the download failed."""


class ModelMismatch(Exception):
    """The model's files differ from the SHA-256 fingerprints in config.MODEL_SHA256."""


def _sha256_file(path):
    """SHA-256 of a regular file, or None for anything else (FIFO, device, socket,
    broken link). Links are followed: the Hugging Face cache links each file to a blob.
    Opening a FIFO blocks until a writer appears, so it is never opened; the O_NONBLOCK
    open and fstat cover a swap between the stat and the open."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        fd = config.open_given(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                               | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def check_model_files(name, model_dir):
    """Raise ModelMismatch unless the files in model_dir are exactly the pinned ones.
    Returns False, without checking, for a model that has no pinned fingerprints."""
    pinned = config.MODEL_SHA256.get(name)
    if pinned is None:
        return False
    found = {}
    for root, _dirs, files in os.walk(model_dir):
        for fn in files:
            full = os.path.join(root, fn)
            found[os.path.relpath(full, model_dir).replace(os.sep, "/")] = _sha256_file(full)
    problems = ["%s is not a regular file" % f for f in sorted(found) if found[f] is None]
    problems += ["%s missing" % f for f in sorted(set(pinned) - set(found))]
    problems += ["%s not expected" % f for f in sorted(set(found) - set(pinned))]
    problems += ["%s has sha256 %s, expected %s" % (f, found[f][:16], pinned[f][:16])
                 for f in sorted(set(pinned) & set(found))
                 if found[f] is not None and found[f] != pinned[f]]
    if problems:
        raise ModelMismatch("%s: %s" % (model_dir, "; ".join(problems)))
    return True


def _load_checked(text_embedding, name, cache, local_only):
    te = text_embedding(model_name=name, cache_dir=cache, local_files_only=local_only,
                        lazy_load=True)
    try:
        check_model_files(name, te.model._model_dir)
        te.model.load_onnx_model()
    except Exception:
        if local_only:
            _remove_cached_copy(cache, te.model._model_dir)
        raise
    return te


def _remove_cached_copy(cache, model_dir):
    """Delete the folder right under `cache` that holds model_dir, so the download
    that follows fetches every file again: the Hugging Face cache links a new
    snapshot to the blobs it already has, damaged or not. Nothing outside `cache`
    is touched, the cache itself is kept, and a link is never followed."""
    try:
        rel = os.path.relpath(os.path.abspath(model_dir), os.path.abspath(cache))
    except ValueError:  # another drive (Windows)
        return
    top = rel.split(os.sep)[0]
    path = os.path.join(cache, top)
    if (top in (os.curdir, os.pardir) or os.path.islink(path)
            or getattr(os.path, "isjunction", lambda p: False)(path) or not os.path.isdir(path)):
        return
    try:
        shutil.rmtree(path)
    except OSError as ex:
        store_io.log_error("model cache", ex)
    else:
        store_io.log_error("model cache", "removed %s before downloading the model again" % path)


def get_model():
    global _model
    if _model is None:
        # huggingface_hub reads this when it is imported. Off unless the user
        # set it: otherwise it fetches a list of coding agents, keeps it in the
        # user's home folder and names the agent in its requests.
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        import onnxruntime
        # On Windows onnxruntime sends telemetry events about the model it loads,
        # unless they are turned off before the first session.
        disable = getattr(onnxruntime, "disable_telemetry_events", None)
        if disable is None:
            store_io.log_error("telemetry", "onnxruntime %s can not turn off its telemetry "
                               "events; update it to turn them off"
                               % getattr(onnxruntime, "__version__", "(unknown version)"))
        else:
            disable()
        from fastembed import TextEmbedding
        name, cache = config.model_name(), config.model_cache_dir()
        try:
            # Model already in the cache: load it without any network request.
            _model = _load_checked(TextEmbedding, name, cache, True)
        except Exception as ex:
            # ValueError is the normal "not in the cache yet"; anything else is a
            # damaged copy. Either way it is downloaded once.
            if not isinstance(ex, ValueError):
                store_io.log_error("model load", ex)
            try:
                _model = _load_checked(TextEmbedding, name, cache, False)
            except ModelMismatch as ex2:
                store_io.log_error("model check", ex2)
                raise ModelUnavailable(
                    "the files of the model %s do not match the SHA-256 fingerprints AMS "
                    "ships, so the model was not loaded (%s). Delete the folder %s and start "
                    "again; if they still do not match, the files published for this model "
                    "have changed." % (name, ex2, cache)) from ex2
            except Exception as ex2:
                store_io.log_error("model download", ex2)
                raise ModelUnavailable(
                    "could not load or download the model %s (%s: %s). If the copy in %s "
                    "is damaged, delete that folder and start again."
                    % (name, type(ex2).__name__, str(ex2)[:200], cache)) from ex2
    return _model


def embed(texts):
    vecs = np.array(list(get_model().embed(list(texts))), dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    return vecs / np.clip(norms, 1e-9, None)


def _cache_path():
    return os.path.join(config.data_dir(), config.VECTOR_CACHE)


def _load_vector_cache():
    path = _cache_path()
    if not os.path.exists(path):
        return
    try:
        with open(path, "rb", opener=store_io.owner_only) as f, np.load(f, allow_pickle=False) as data:
            if data["model"].item() != config.model_name():
                return
            hashes, vecs = data["hashes"], data["vecs"]
        width = config.EXPECTED_DIM if config.model_name() == config.DEFAULT_MODEL else None
        if (vecs.ndim != 2 or len(hashes) != len(vecs) or not np.issubdtype(vecs.dtype, np.floating)
                or (width and vecs.shape[1] != width) or not np.isfinite(vecs).all()):
            raise ValueError("unexpected shape or values; the vectors will be computed again")
        for h, v in zip(hashes, vecs):
            _vec_cache[str(h)] = v.astype(np.float32)
    except Exception as ex:
        store_io.log_error("vector cache load", ex)


def _save_vector_cache():
    if not _vec_cache:
        return
    path = _cache_path()
    tmp = store_io.temp_path_for(path)
    try:
        hashes = np.array(list(_vec_cache.keys()))
        vecs = np.stack(list(_vec_cache.values())).astype(np.float32)
        with open(tmp, "xb", opener=store_io.owner_only) as f:
            np.savez(f, hashes=hashes, vecs=vecs, model=np.array(config.model_name()))
            f.flush()
            os.fsync(f.fileno())
        store_io.replace_atomically(tmp, path)
    except Exception as ex:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        store_io.log_error("vector cache save", ex)


def _model_width():
    """The length of the model's vectors: known for the default model, measured once
    for any other, so that vectors of another length are computed again."""
    if config.model_name() == config.DEFAULT_MODEL:
        return config.EXPECTED_DIM
    if not _state.get("width"):
        _state["width"] = embed(["width"]).shape[1]
    return _state["width"]


def refresh():
    path = config.store_path()
    try:
        st = os.stat(path)
        # A rewrite is a new file: its identity changes even if its size and time do not.
        sig = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev)
    except OSError:
        sig = (0, 0, 0, 0)
    if sig == _state["sig"]:
        return
    entries = store_io.confirmed(store_io.load(path))
    if not entries:
        _vec_cache.clear()
        with contextlib.suppress(FileNotFoundError):
            os.remove(_cache_path())
        _state.update(sig=sig, entries=[], vecs=None, bm25=None)
        return
    texts = [_text_of(e) for e in entries]
    hashes = [_sha1(t) for t in texts]
    width = _model_width()
    missing = [i for i, h in enumerate(hashes) if h not in _vec_cache or len(_vec_cache[h]) != width]
    if missing:
        new = embed([texts[i] for i in missing])
        for j, i in enumerate(missing):
            _vec_cache[hashes[i]] = new[j]
    live = set(hashes)
    removed = [h for h in _vec_cache if h not in live]
    for h in removed:
        del _vec_cache[h]
    _state.update(sig=sig, entries=entries,
                  vecs=np.stack([_vec_cache[h] for h in hashes]),
                  bm25=ranking.BM25(entries))
    if missing or removed:
        _save_vector_cache()


def _item(i, raw, score):
    e = _state["entries"][i]
    return {"id": e.get("id"), "content": e.get("content", ""), "tag": e.get("tag", ""),
            "score": round(raw, 3), "rank_score": round(score, 3)}


def search(query, top_n=5, hybrid=False):
    with _lock:
        refresh()
        if _state["vecs"] is None or not query.strip():
            return []
        qv = embed([query])[0]
        sims = _state["vecs"] @ qv
        now = time.time()
        ranked = []
        for i, e in enumerate(_state["entries"]):
            raw = float(sims[i])
            if raw >= ranking.THRESHOLD:
                ranked.append((ranking.semantic_score(raw, e, now), raw, i))
        ranked.sort(reverse=True)
        by_idx = {i: (raw, s) for s, raw, i in ranked}
        if not hybrid:
            order = [i for s, raw, i in ranked]
            return _newest(order, by_idx, top_n)
        sem = [t for t in ranked if _state["entries"][t[2]].get("tag") != "session-summary"]
        sem = sem[:max(POOL, top_n)]
        if not sem or not _agree(query, sem):
            return []  # nothing relevant by meaning: do not let keywords add noise
        lex = _state["bm25"].search(query, max(POOL, top_n))
        return _newest(ranking.rrf([t[2] for t in sem], lex), by_idx, top_n)


def _agree(query, sem):
    """Whether the closest notes by meaning are close enough, or share words with
    the prompt (see ranking.AGREE)."""
    closest = sorted(sem, key=lambda t: t[1], reverse=True)[:ranking.AGREE_TOP]
    if closest[0][1] >= ranking.AGREE:
        return True
    words = set(ranking.tokens(query))
    return any(len(words & set(ranking.tokens(_state["entries"][i].get("content", ""))))
               >= ranking.AGREE_WORDS for _, _, i in closest)


def _newest(order, by_idx, top_n):
    order = ranking.newest_on_subject(order, _state["entries"], _state["bm25"], store_io.withheld)
    # 0.0: matched by keywords only, or a newer note on the subject of one that matched
    return [_item(i, *by_idx.get(i, (0.0, 0.0))) for i in order[:top_n]]


def _cut(request):
    with contextlib.suppress(OSError):
        request.shutdown(socket.SHUT_RDWR)


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second program listen on the same port and take
    # connections meant for the service; SO_EXCLUSIVEADDRUSE refuses any other bind.
    allow_reuse_address = os.name != "nt"
    # Any program on the machine can connect, key or not. A request takes one of the
    # slots only once its headers are in, and they must be in within header_wait, so
    # connections that send nothing hold no slot and are soon closed. Open connections
    # are capped too; while the cap is reached new ones wait in the system's queue,
    # one that waits too long is closed, and recall falls back to keywords.
    max_connections = 32  # requests served at once
    max_open = 64
    request_queue_size = 64
    queue_wait = 1.0
    header_wait = 2.0
    max_seconds = 30.0  # longest one connection is served, however slowly it sends

    def __init__(self, *args, **kwargs):
        self._slots = BoundedSemaphore(self.max_connections)
        self._open = BoundedSemaphore(self.max_open)
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self._open.acquire(timeout=self.queue_wait):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._open.release()
            raise

    def process_request_thread(self, request, client_address):
        cut = Timer(self.max_seconds, _cut, (request,))
        cut.daemon = True
        cut.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            cut.cancel()
            self._open.release()

    def handle_error(self, request, client_address):
        # A connection that was cut off, or closed by the other end, is not an error.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 so a client can check, on one connection, that the service holds the
    # key before it sends the prompt there (see recall.via_service).
    protocol_version = "HTTP/1.1"
    timeout = 10
    _nonce = None

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        self._slot = False
        self._header_cut = Timer(self.server.header_wait, _cut, (self.connection,))
        self._header_cut.daemon = True
        self._header_cut.start()
        try:
            super().handle_one_request()
        finally:
            self._header_cut.cancel()
            if self._slot:
                self._slot = False
                self.server._slots.release()

    def parse_request(self):
        ok = super().parse_request()
        self._header_cut.cancel()
        if not ok:
            return False
        self._slot = self.server._slots.acquire(timeout=self.server.queue_wait)
        if not self._slot:
            self.close_connection = True
            self._json(503, {"error": "busy"})
        return self._slot

    def _json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        with contextlib.suppress(ConnectionError, OSError):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            if self._nonce:
                self.send_header(auth.H_SIG, _verifier.sign_reply(
                    self._nonce, self.server.server_address[1], data))
            if code != 200 or self.command != "GET":
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        self._nonce = None

    def _authorized(self, body):
        self._nonce = _verifier.check(self.command, self.path, self.headers, body) if _verifier else None
        return self._nonce is not None

    def _local_host(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in config.LOOPBACK_HOSTS

    def do_GET(self):
        if not self._local_host():
            return self._json(403, {"error": "forbidden"})
        if not self._authorized(b""):
            return self._json(401, {"error": "unauthorized"})
        if self.path != "/health":
            return self._json(404, {"error": "not found"})
        self._json(200, {"ok": True, "service": config.SERVICE_ID, "entries": len(_state["entries"])})

    def do_POST(self):
        if not self._local_host():
            return self._json(403, {"error": "forbidden"})
        # Nothing reaches errors.log before the request is authorized: an unsigned
        # caller could otherwise fill it and rotate real lines out.
        length = (self.headers.get("Content-Length") or "0").strip()
        if not (length.isascii() and length.isdigit()):
            return self._json(400, {"error": "bad request"})
        n = int(length)
        if n > MAX_BODY:
            return self._json(413, {"error": "body too large"})
        try:
            raw = self.rfile.read(n)
        except OSError:
            return
        if not self._authorized(raw):
            return self._json(401, {"error": "unauthorized"})
        if self.path != "/search":
            return self._json(404, {"error": "not found"})
        try:
            body = json.loads(raw or b"{}")
            top_n = max(1, min(MAX_TOP, int(body.get("top_n", 5))))
            query = str(body.get("query", ""))[:4000]
            self._json(200, {"service": config.SERVICE_ID,
                             "results": search(query, top_n, bool(body.get("hybrid")))})
        except Exception as ex:
            store_io.log_error("search", ex)
            self._json(500, {"error": "search failed"})


def main():
    print(NOTICE, flush=True)
    host, port = config.embed_host(), config.embed_port()
    if host.strip("[]").lower() not in config.LOOPBACK_HOSTS:
        print("refusing to start on %s: requests and answers are not encrypted, use 127.0.0.1"
              % host, flush=True)
        return 1
    removed, size = store_io.sweep_orphan_temps()
    if removed:
        print("removed %d orphan temp file(s), %.1f MB" % (removed, size / 1e6), flush=True)
    _load_vector_cache()
    try:
        get_model()
    except (ModelUnavailable, config.UnsafeDataDir) as ex:
        print("aereolabs-memory: %s" % ex, flush=True)
        return 1
    if config.model_name() not in config.MODEL_SHA256:
        print("aereolabs-memory: %s has no pinned SHA-256 fingerprints; its files were not checked"
              % config.model_name(), flush=True)
    with _lock:
        refresh()
    server = Server((host, port), Handler)
    global _verifier
    try:
        _verifier = auth.Verifier(auth.load_key(create=True))
    except (auth.UnsafeKey, OSError) as ex:
        server.server_close()
        print("aereolabs-memory: %s" % ex, flush=True)
        return 1
    print("AMS embed service on %s:%d | entries=%d" % (host, port, len(_state["entries"])), flush=True)
    actions.record("service-started", "embed_service", port=port, notes=len(_state["entries"]))
    try:
        server.serve_forever()
    finally:
        actions.record("service-stopped", "embed_service", port=port)


if __name__ == "__main__":
    raise SystemExit(main())
