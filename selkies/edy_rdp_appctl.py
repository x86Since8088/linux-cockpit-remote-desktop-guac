# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_appctl -- the per-session CONTROL CHANNEL of an application session (docs/APPS.md, "The application bar").
#
# One UNIX stream socket per application session, in the RUN-AS user's own runtime directory
# (<runtime>/edy-rdp-selkies-app-<id>.ctl, mode 0600), served by the launcher (edy-rdp-selkies-app-exec) and connected to ONLY by the
# root broker. Two checks keep it that way:
#   * the server refuses every peer whose SO_PEERCRED uid is not in its allow list (root only): the application itself, which runs as
#     the same user as the launcher, cannot drive it;
#   * the broker, before it sends one byte, checks that the socket's server is the run-as uid (the same check it makes for the Selkies
#     socket), so a socket swapped in by another user is never talked to.
# Wire format: ONE request per connection, one JSON object on one line (at most MAX_REQUEST bytes), one JSON line back (at most
# MAX_REPLY bytes). Commands are a fixed list (COMMANDS); the window tracker of design 9.10 adds its commands to the same table.
#
# This module also holds the file operations the commands use. They run INSIDE the launcher, i.e. as the run-as user, never as root,
# and every path is confined to the application's working folder: the walk is openat() one component at a time with O_NOFOLLOW, and
# `..`, empty components, absolute names, NUL and symlinks are refused. Standard library only.
import base64
import collections
import errno
import json
import os
import re
import secrets
import socket
import stat
import struct
import threading
import time

CTL_FMT = "edy-rdp-selkies-app-%s.ctl"
LOG_FMT = "edy-rdp-selkies-app-%s.log"
END_FMT = "edy-rdp-selkies-app-%s.end"      # the launcher's lifecycle end reason (docs/SHIMS.md, lifecycle); the broker reads it once
MAX_REQUEST = 160 * 1024            # an upload chunk (32 KiB raw -> ~44 KiB base64) and its envelope
MAX_REPLY = 1024 * 1024             # a download chunk (256 KiB raw -> ~350 KiB base64) or a log tail
CHUNK_UP = 32 * 1024
CHUNK_DOWN = 256 * 1024
DEFAULT_MAX_UPLOAD = 512 * 1024 * 1024
LOG_LINES = 2000
LOG_BYTES = 256 * 1024
MAX_LS = 2000
COMMANDS = ("ping", "close", "kill", "restart", "log", "ls", "put", "get", "windows", "win-focus", "win-close")
UPLOAD_ID_RE = re.compile(r"^[a-z0-9]{8,32}\Z")
TEMP_PREFIX = ".edy-upload-"


class CtlError(Exception):
    """A refused request: `code` is a short word for the page, `msg` a sentence."""

    def __init__(self, code, msg=""):
        super().__init__(msg or code)
        self.code, self.msg = code, msg or code


def ctl_path(runtime_dir, app):
    return os.path.join(runtime_dir, CTL_FMT % app)


def end_path(runtime_dir, app):
    return os.path.join(runtime_dir, END_FMT % app)


def log_path(runtime_dir, app):
    return os.path.join(runtime_dir, LOG_FMT % app)


def peer_uid(sock):
    pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return pid, uid


# --------------------------------------------------------------------------- the line protocol

def _read_line(sock, limit, deadline):
    buf = bytearray()
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise CtlError("timeout", "the control channel did not answer in time")
        sock.settimeout(left)
        try:
            c = sock.recv(65536)
        except socket.timeout:
            raise CtlError("timeout", "the control channel did not answer in time")
        if not c:
            break
        buf += c
        if len(buf) > limit + 1:
            raise CtlError("too-large", "message too large")
        if b"\n" in c:
            break
    if not buf:
        raise CtlError("closed", "the control channel closed without an answer")
    line = bytes(buf).split(b"\n", 1)[0]
    if len(line) > limit:
        raise CtlError("too-large", "message too large")
    try:
        obj = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise CtlError("bad-message", "not JSON")
    if not isinstance(obj, dict):
        raise CtlError("bad-message", "not an object")
    return obj


def _write_line(sock, obj):
    sock.sendall(json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n")


def request(path, run_uid, req, timeout=15.0):
    """CLIENT (the broker): one request to the control socket at `path`, which must be a socket served by `run_uid`.
    Nothing is sent before the server's identity is verified. Raises CtlError."""
    try:
        st = os.lstat(path)
    except OSError:
        raise CtlError("no-channel", "the application's control channel is not available")
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
        raise CtlError("no-channel", "the application's control channel is not available")
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(min(timeout, 5.0))
        try:
            s.connect(path)
        except OSError:
            raise CtlError("no-channel", "the application's control channel is not available")
        pid, uid = peer_uid(s)
        if uid != run_uid:
            raise CtlError("bad-peer", "the control channel is not served by the session's account")
        try:
            if os.stat("/proc/%d" % pid).st_uid != run_uid:
                raise CtlError("bad-peer", "the control channel is not served by the session's account")
        except OSError:
            raise CtlError("bad-peer", "the control channel's server is gone")
        try:
            _write_line(s, req)
        except OSError:
            pass                                    # the server already answered (a refusal) and closed: its reply is still readable
        return _read_line(s, MAX_REPLY, time.monotonic() + timeout)
    except OSError:
        raise CtlError("no-channel", "the application's control channel is not available")
    finally:
        s.close()


class Server:
    """SERVER (the launcher): listens on `path`, hands each request of an allowed peer to handler(req) -> dict, one thread
    per connection (a request is short; downloads and uploads are chunked)."""

    def __init__(self, path, handler, allowed_uids=(0,), timeout=20.0):
        self.path, self.handler, self.allowed, self.timeout = path, handler, set(allowed_uids), timeout
        self.lsock = None
        self._stop = False

    def start(self):
        try:
            st = os.lstat(self.path)
            if stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid():
                os.unlink(self.path)                   # a stale socket of a crashed run
            else:
                raise OSError(errno.EEXIST, "something else is at the control socket path")
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            self.lsock = socket.socket(socket.AF_UNIX)
            self.lsock.bind(self.path)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o600)
        self.lsock.listen(8)
        threading.Thread(target=self._loop, daemon=True, name="appctl").start()
        return self

    def stop(self):
        self._stop = True
        try:
            if self.lsock:
                self.lsock.close()
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _loop(self):
        while not self._stop:
            try:
                c, _ = self.lsock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        try:
            _pid, uid = peer_uid(c)
            if uid not in self.allowed:
                _write_line(c, {"ok": False, "error": "denied"})
                return
            try:
                req = _read_line(c, MAX_REQUEST, time.monotonic() + self.timeout)
                if req.get("cmd") not in COMMANDS:
                    raise CtlError("bad-command", "unknown command")
                rep = self.handler(req)
            except CtlError as e:
                rep = {"ok": False, "error": e.code, "message": e.msg}
            except Exception as e:                      # noqa: BLE001 -- a handler bug is an answer, never a dead channel
                rep = {"ok": False, "error": "failed", "message": type(e).__name__}
            _write_line(c, rep)
        except OSError:
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- confined file operations

def _check_component(c):
    if not isinstance(c, str) or not c or c in (".", "..") or "/" in c or "\0" in c or len(c.encode("utf-8", "surrogateescape")) > 255 \
            or any(ord(ch) < 32 for ch in c):
        raise CtlError("bad-path", "that name is not allowed")
    return c


def split_rel(rel):
    """A relative folder path ('' = the working folder) as components; absolute paths, `..`, empty and dot components are refused."""
    if rel in (None, ""):
        return []
    if not isinstance(rel, str) or rel.startswith("/") or "\0" in rel or len(rel) > 1024:
        raise CtlError("bad-path", "that path is not allowed")
    return [_check_component(c) for c in rel.split("/")]


def open_root(root):
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)


def walk_dir(root, rel):
    """An fd of the folder `rel` under `root`, opened component by component with O_NOFOLLOW. Caller closes it."""
    fd = open_root(root)
    try:
        for c in split_rel(rel):
            try:
                nfd = os.open(c, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as e:
                if e.errno in (errno.ENOENT,):
                    raise CtlError("not-found", "no such folder")
                raise CtlError("bad-path", "that folder cannot be opened")
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def list_dir(root, rel, limit=MAX_LS):
    """[{name, type: file|dir, size, mtime}] of the folder: symlinks, devices, pipes and sockets are not listed (they cannot be
    transferred)."""
    fd = walk_dir(root, rel)
    try:
        out = []
        with os.scandir(fd) as it:
            for e in it:
                if e.name.startswith(TEMP_PREFIX):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    out.append({"name": e.name, "type": "file", "size": st.st_size, "mtime": int(st.st_mtime)})
                elif stat.S_ISDIR(st.st_mode):
                    out.append({"name": e.name, "type": "dir", "size": 0, "mtime": int(st.st_mtime)})
        out.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
        return out[:limit], len(out) > limit
    finally:
        os.close(fd)


def get_chunk(root, rel, name, offset, length):
    """(bytes, total size, eof) of a regular file: opened O_NOFOLLOW and O_NONBLOCK (a pipe never blocks us), then fstat'ed."""
    _check_component(name)
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or not isinstance(length, int) or isinstance(length, bool) or length < 1:
        raise CtlError("bad-request", "bad offset or length")
    length = min(length, CHUNK_DOWN)
    dfd = walk_dir(root, rel)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        except OSError as e:
            raise CtlError("not-found" if e.errno == errno.ENOENT else "bad-path", "that file cannot be opened")
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CtlError("not-file", "that is not a regular file")
        data = os.pread(fd, length, offset)
        return data, st.st_size, offset + len(data) >= st.st_size
    finally:
        os.close(fd)


def put_chunk(root, rel, name, upload_id, offset, data, final, overwrite, max_bytes, abort=False):
    """One chunk of an upload. The bytes go to a hidden temporary file in the target folder (created O_EXCL, O_NOFOLLOW, mode 0600
    by the account's umask rules), chunks must arrive in order, the total is capped, and `final` renames it into place. A name that
    exists is refused unless `overwrite` (checked at the first chunk, so a large upload fails at once, and again at the end).
    Returns {"size": bytes so far, "done": bool}."""
    _check_component(name)
    if name.startswith(TEMP_PREFIX):
        raise CtlError("bad-path", "that name is not allowed")
    if not isinstance(upload_id, str) or not UPLOAD_ID_RE.match(upload_id):
        raise CtlError("bad-request", "bad upload id")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise CtlError("bad-request", "bad offset")
    tmp = TEMP_PREFIX + upload_id + ".part"
    dfd = walk_dir(root, rel)
    try:
        if abort:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            return {"size": 0, "done": False, "aborted": True}
        if not isinstance(data, (bytes, bytearray)):
            raise CtlError("bad-request", "bad data")
        if offset + len(data) > max_bytes:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise CtlError("too-large", "the file is larger than the upload limit (%d MiB)" % (max_bytes // (1024 * 1024)))
        if offset == 0 and not overwrite and _exists(dfd, name):
            raise CtlError("exists", "a file with that name already exists")
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC | (os.O_CREAT | os.O_EXCL if offset == 0 else 0)
        try:
            fd = os.open(tmp, flags, 0o600, dir_fd=dfd)
        except FileExistsError:
            raise CtlError("busy", "that upload id is already in use")
        except OSError as e:
            raise CtlError("failed", "cannot write there (%s)" % errno.errorcode.get(e.errno, e.errno))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size != offset:
                raise CtlError("out-of-order", "the chunks of an upload must arrive in order")
            view, written = memoryview(bytes(data)), 0
            while written < len(view):
                written += os.pwrite(fd, view[written:], offset + written)
            size = offset + len(data)
        except BaseException:
            os.close(fd)
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
        os.close(fd)
        if not final:
            return {"size": size, "done": False}
        try:
            if _exists(dfd, name):
                if not overwrite:
                    raise CtlError("exists", "a file with that name already exists")
                if not stat.S_ISREG(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                    raise CtlError("exists", "that name is a folder or a special file")
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
        return {"size": size, "done": True}
    finally:
        os.close(dfd)


def _exists(dfd, name):
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def b64(data):
    return base64.b64encode(data).decode("ascii")


def unb64(text, limit):
    if not isinstance(text, str) or len(text) > limit * 2:
        raise CtlError("bad-request", "bad data")
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        raise CtlError("bad-request", "bad data")


def new_upload_id():
    return secrets.token_hex(8)


# --------------------------------------------------------------------------- the per-session log ring

class LogRing:
    """The application's stdout/stderr: the last LOG_LINES lines or LOG_BYTES bytes, kept in memory and in a 0600 file in the run-as
    user's runtime directory (written O_NOFOLLOW; it is trimmed when it doubles). Only what the program prints goes in: the
    launcher puts nothing else of its own environment there."""

    def __init__(self, path, max_lines=LOG_LINES, max_bytes=LOG_BYTES):
        self.path, self.max_lines, self.max_bytes = path, max_lines, max_bytes
        self.lines = collections.deque()
        self.bytes = 0
        self._lock = threading.Lock()
        self._fd = None
        self._file_bytes = 0
        if path:
            try:
                self._fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except OSError:
                self._fd = None

    def add(self, text):
        """Append one line (no newline). Over-long lines are cut."""
        text = text[:4096]
        with self._lock:
            self.lines.append(text)
            self.bytes += len(text.encode("utf-8", "replace")) + 1
            while len(self.lines) > self.max_lines or self.bytes > self.max_bytes:
                self.bytes -= len(self.lines.popleft().encode("utf-8", "replace")) + 1
            if self._fd is not None:
                try:
                    b = text.encode("utf-8", "replace") + b"\n"
                    os.write(self._fd, b)
                    self._file_bytes += len(b)
                    if self._file_bytes > 2 * self.max_bytes:
                        self._rewrite()
                except OSError:
                    pass

    def _rewrite(self):
        os.ftruncate(self._fd, 0)
        os.lseek(self._fd, 0, os.SEEK_SET)
        blob = ("\n".join(self.lines) + "\n").encode("utf-8", "replace")
        os.write(self._fd, blob)
        self._file_bytes = len(blob)

    def tail(self, n):
        n = max(1, min(int(n), self.max_lines))
        with self._lock:
            return list(self.lines)[-n:]

    def close(self):
        with self._lock:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
        if self.path:
            try:
                os.unlink(self.path)
            except OSError:
                pass


SECRET_NAME_RE = re.compile(r"^(EDY_RDP_|SELKIES_).*(PASSWORD|PASSWD|KEY|TOKEN|SECRET)", re.I)


def scrub_env(env):
    """A copy of `env` without the variables that could carry a session key or token (none are set today; this keeps it so)."""
    return {k: v for k, v in env.items() if not SECRET_NAME_RE.match(k)}
