# Copyright (c) 2026 Aereo Labs Ltd
"""All paths and settings come from environment variables, with safe defaults.

AEREOLABS_MEMORY_DIR          data directory (store, logs, locks). Default: ~/.aereolabs-memory
AEREOLABS_MEMORY_MODEL_CACHE  where the embedding model is kept. Default: $AEREOLABS_MEMORY_DIR/models
AEREOLABS_MEMORY_MODEL        fastembed model name. Default: multilingual MiniLM (384 dims)
AEREOLABS_MEMORY_EMBED_HOST   embedding service host. Default: 127.0.0.1 (keep it local)
AEREOLABS_MEMORY_EMBED_PORT   embedding service port, 1 to 65535. Default: 5057
AEREOLABS_MEMORY_AGENT        optional label stored with each new memory. Default: shared
AEREOLABS_MEMORY_RECALL_TOP   memories injected per prompt. Default: 5
AEREOLABS_MEMORY_SESSION_TOP  memories shown at session start. Default: 10 (1 to 50)
AEREOLABS_MEMORY_DISABLED     set to 1 to make every hook a no-op
AEREOLABS_MEMORY_AUTO_SAVE    set to 0 to stop saving facts at context compaction. Default: on
AEREOLABS_MEMORY_ACTIONS_LOG  set to 0 to stop writing the action log (actions.log)
"""
import errno
import os
import re
import stat

STORE_FILE = "store.jsonl"
ACCESS_LOG = "access_log.txt"
ERROR_LOG = "errors.log"
VECTOR_CACHE = "vectors.npz"
KEYWORD_INDEX = "keyword-index.json"
ACTIONS_LOG = "actions.log"
BACKUP_STATE = "backup-state.json"
ANCHOR_SUFFIX = ".anchor"  # <backup copy>.anchor
COPY_NAME_RE = re.compile(r"^store-(\d{8}-\d{6})(?:-(\d{1,3}))?\.jsonl\Z")
SERVICE_ID = "aereolabs-memory-embed/2"  # sent by the service, checked by the hooks

LOOPBACK_HOSTS = ("127.0.0.1", "localhost")  # the service listens on IPv4 only

DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
EXPECTED_DIM = 384

# SHA-256 of every file of each model, measured on the files fastembed 0.9.1 downloads
# (Qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q, revision faf4aa42). The
# service loads nothing whose files differ from these.
MODEL_SHA256 = {
    DEFAULT_MODEL: {
        "config.json": "c8ec081fdad2df991bf5abbf18418fec7a5cdaa421f60ffb060a30040b8c376f",
        "model_optimized.onnx": "634d0f66c29dc934c8fa72b8a4fe91dd4d420a22f1d82a241058d4316e659a99",
        "special_tokens_map.json": "8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835",
        "tokenizer.json": "fa685fc160bbdbab64058d4fc91b60e62d207e8dc60b9af5c002c5ab946ded00",
        "tokenizer_config.json": "0666eebf692422757e1dddf3c9fb1ded73ba3dc726c5828671fc89e45bf3609f",
    },
}


class UnsafeDataDir(Exception):
    """The data folder is not ours, or is a link to a folder others can read."""


class UnsafeFile(UnsafeDataDir, OSError):
    """A file could not be reached without following a link, or its folder is not
    ours or can be changed by other users. An OSError too, so the code that copes
    with a file it can not open copes with this one."""


def data_dir():
    d = os.environ.get("AEREOLABS_MEMORY_DIR") or os.path.join(os.path.expanduser("~"), ".aereolabs-memory")
    return private_dir(d, "data folder", os.path.join(d, STORE_FILE))


def private_dir(d, what, log_path=None):
    """Checked on every call: a folder that passed once can be renamed and replaced
    by a link with the same name."""
    if os.name != "nt" and not os.path.isdir(d):
        _may_make_under(d, what)
    os.makedirs(d, mode=0o700, exist_ok=True)
    if os.name != "nt":
        _owner_only_dir(d, what, log_path)
    return d


def _may_make_under(d, what):
    """Through a link, a missing folder is made only inside a folder that is ours and
    already 0700, the same rule as for a folder that exists."""
    _check_the_way(d)
    above = os.path.dirname(os.path.abspath(d))
    while not os.path.lexists(above):
        above = os.path.dirname(above)
    link = _link_on_the_way(above)
    if not link:
        return
    st = os.stat(above)
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise UnsafeDataDir("the %s %s does not exist and would be made through a link (%s) "
                            "in a folder that is not ours and closed; nothing is made through "
                            "a link: make it yourself (mkdir -m 700) first" % (what, d, link))


def _owner_only_dir(d, what, log_path=None):
    """Notes, vectors and logs must not be readable by other users of the machine,
    and the model must not be swappable by them. A folder owned by someone else is
    refused, even a closed one: its owner can open it again or swap the files. A
    folder we own that is open to group or others is set to 0700. Through a link,
    at the end of the path or in any folder above it, nothing is changed: the folder
    is accepted only if it is ours and already 0700. Links owned by root, such as
    /var on macOS, are part of the system and do not count. Every check runs on every
    call, closed folder or not, and the mode is read from the folder reached without
    following any link, so a folder swapped between two checks is caught."""
    st = os.stat(d)
    if not _mine(st):
        raise UnsafeDataDir("%s belongs to another user; not using it" % d)
    _check_the_way(d)
    link = _link_on_the_way(d)
    fd = _open_without_links(os.path.realpath(d), d)
    try:
        now = os.fstat(fd)
        if (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino) or not _mine(now):
            raise UnsafeDataDir("%s changed while it was being checked; not using it" % d)
        if not now.st_mode & 0o077:
            return
        if link:
            raise UnsafeDataDir("%s is reached through a link (%s) and is open to other users; "
                                "nothing is changed through a link: close it (chmod 700) first"
                                % (d, link))
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    from . import store_io  # imported here: store_io imports this module
    store_io.log_error("permissions", "%s was open to other users; set to 0700" % what, log_path)


def _mine(st):
    return st.st_uid == os.getuid()


def _check_the_way(d):
    """Whoever can write in a folder above `d` can rename what is in it and put a
    folder or a link of their own in its place. So each folder above it, on the path
    as given and on the real one, must be ours or root's and not writable by the group
    or others, unless it has the sticky bit (as /tmp has). The folder that holds a
    link is one of them."""
    me = os.getuid()
    for path in (os.path.abspath(d), os.path.realpath(d)):
        parts = path.split(os.sep)
        for i in range(1, len(parts)):
            p = os.sep.join(parts[:i]) or os.sep
            try:
                st = os.stat(p)
            except OSError:
                break
            if st.st_uid not in (0, me):
                why = "belongs to another user"
            elif st.st_mode & 0o022 and not st.st_mode & stat.S_ISVTX:
                why = "can be written by other users"
            else:
                continue
            raise UnsafeDataDir("%s is inside %s, which %s, who could put a folder or a link "
                                "of their own in its place; not using it" % (d, p, why))


def _link_on_the_way(d):
    """The first folder of the path, the last included, that is a link not owned by root."""
    path = os.path.abspath(d)
    parts = path.split(os.sep)
    for i in range(2, len(parts) + 1):
        p = os.sep.join(parts[:i]) or os.sep
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode) and st.st_uid != 0:
            return p
    return None


def _open_without_links(real, d):
    """A descriptor of the folder `real`, reached one folder at a time without following
    any link, so that the change of permissions lands on that folder and no other."""
    step = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_PATH", 0)
    fd = os.open(os.sep, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = [p for p in real.split(os.sep) if p]
        for i, part in enumerate(parts):
            flags = step if i < len(parts) - 1 else os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as ex:
                raise UnsafeDataDir("%s could not be reached without following a link (%s); "
                                    "not using it" % (d, ex)) from None
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def store_path():
    return os.path.join(data_dir(), STORE_FILE)


def model_cache_dir():
    d = os.environ.get("AEREOLABS_MEMORY_MODEL_CACHE") or os.path.join(data_dir(), "models")
    return private_dir(d, "model folder")


def model_name():
    return os.environ.get("AEREOLABS_MEMORY_MODEL") or DEFAULT_MODEL


def embed_host():
    return os.environ.get("AEREOLABS_MEMORY_EMBED_HOST") or "127.0.0.1"


def embed_port():
    try:
        port = int(os.environ.get("AEREOLABS_MEMORY_EMBED_PORT") or 5057)
    except ValueError:
        return 5057
    return port if 1 <= port <= 65535 else 5057


def agent_label():
    return (os.environ.get("AEREOLABS_MEMORY_AGENT") or "").strip().lower() or "shared"


def recall_top():
    try:
        return max(1, min(20, int(os.environ.get("AEREOLABS_MEMORY_RECALL_TOP") or 5)))
    except ValueError:
        return 5


def disabled():
    return os.environ.get("AEREOLABS_MEMORY_DISABLED", "").strip() in ("1", "true", "yes")


def auto_save():
    return os.environ.get("AEREOLABS_MEMORY_AUTO_SAVE", "").strip().lower() not in ("0", "false", "no", "off")


def _folder_fd(path, ours):
    d = os.path.dirname(os.path.abspath(path))
    try:
        fd = _open_without_links(os.path.realpath(d), d)
    except UnsafeDataDir as ex:
        raise UnsafeFile(str(ex)) from None
    try:
        st = os.fstat(fd)
        if ours and (not _mine(st) or st.st_mode & 0o022):
            raise UnsafeFile("%s belongs to another user or can be changed by other users; "
                             "nothing in it is opened" % d)
    except BaseException:
        os.close(fd)
        raise
    return fd


def folder_fd(path):
    """POSIX: a descriptor of the folder holding `path`, reached one folder at a time
    without following any link. The folder must be ours and closed to changes by
    other users."""
    return _folder_fd(path, True)


_NO_WAIT = getattr(os, "O_NONBLOCK", 0)


def _regular_only(fd):
    """`fd`, once it is known to be a regular file; closed and refused otherwise. A
    device reads as nothing or never ends, and a FIFO would block: it is opened with
    O_NONBLOCK, so the open itself does not wait, and set back to blocking here."""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if _NO_WAIT:
            os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_ours(path, flags, mode=0o600):
    """os.open for a file aereolabs-memory keeps (store, locks, logs, key, copies, temps).
    On POSIX it is opened by name from its folder's descriptor (see folder_fd), never
    through a link at that name: a link swapped in after the folder was checked is
    not followed, the open fails. On Windows a link at that name is refused too.
    Only a regular file is opened."""
    if os.name == "nt":
        if os.path.islink(path):
            raise OSError(errno.ELOOP, "a link, not a file", path)
        return _regular_only(os.open(path, flags, mode))
    fd = folder_fd(path)
    try:
        return _regular_only(os.open(os.path.basename(path),
                                     flags | os.O_NOFOLLOW | _NO_WAIT, mode, dir_fd=fd))
    finally:
        os.close(fd)


def open_given(path, flags):
    """os.open for a file the user names or a model file: links in `path` are
    resolved once, then the file is reached without following any, so a link
    changed between the two is refused. Only a regular file is opened."""
    if os.name == "nt":
        return _regular_only(os.open(path, flags))
    real = os.path.realpath(path)
    fd = _folder_fd(real, False)
    try:
        return _regular_only(os.open(os.path.basename(real), flags | os.O_NOFOLLOW | _NO_WAIT,
                                     dir_fd=fd))
    finally:
        os.close(fd)
