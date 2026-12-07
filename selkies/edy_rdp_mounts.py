# SPDX-License-Identifier: BSD-3-Clause
#
# edy_rdp_mounts -- the kernel half of the root shim verbs `idmap_mount` and `bind_ro`, and the symlink-safe directory walk every
# verb uses. Used ONLY by the one-shot root unit edy-rdp-selkies-shim@.service (never by the broker).
#
# Why the new mount API through ctypes and not `mount --bind -o X-mount.idmap=...` (which also works, checked: util-linux 2.41):
# the target lies inside the COMPANION's home, which the companion can write. A path-based mount(8) re-resolves the path, so the
# companion could swap a component for a symlink between our check and the mount and make root mount the owner's Steam folder
# (which the companion can then write, idmapped) over, say, a folder of /etc. Here every directory is opened with
# O_PATH|O_NOFOLLOW component by component, and the mount is attached to THAT file descriptor (move_mount(... MOVE_MOUNT_T_EMPTY_PATH)):
# nothing is resolved twice.
#
# Mapping: ids on disk -> ids shown through the mount: `owner_uid -> run_uid` (and gid). The user namespace the kernel wants for it
# is made by a short-lived child (unshare(CLONE_NEWUSER)) whose uid_map/gid_map root writes as "<owner> <run> 1": verified in a root
# container on ext4 (a file of uid 1000 shows as 1001; a write by uid 1001 lands on disk as 1000).
import ctypes
import os

SYS_OPEN_TREE, SYS_MOVE_MOUNT, SYS_MOUNT_SETATTR = 428, 429, 442       # the same numbers on x86_64 and aarch64
OPEN_TREE_CLONE, OPEN_TREE_CLOEXEC = 1, os.O_CLOEXEC
AT_EMPTY_PATH = 0x1000
MOVE_MOUNT_F_EMPTY_PATH, MOVE_MOUNT_T_EMPTY_PATH = 0x4, 0x40
MOUNT_ATTR_RDONLY, MOUNT_ATTR_NOSUID, MOUNT_ATTR_NODEV, MOUNT_ATTR_IDMAP = 0x1, 0x2, 0x4, 0x00100000
MNT_DETACH = 2
CLONE_NEWUSER = 0x10000000


class MountError(OSError):
    pass


def split_parts(parts):
    for p in parts:
        if p in ("", ".", "..") or "/" in p or "\0" in p:
            raise MountError(22, "bad path component %r" % p)
    return list(parts)


def open_dir_nofollow(root, parts, create=False, uid=None, gid=None, mode=0o755):
    """An O_PATH descriptor of the directory root/parts..., no component a symlink. `root` itself is the system-provided anchor
    (a home from the account database, /run/user/<uid>, /mnt/edy-rdp-shared): it is resolved with realpath once; everything
    BELOW it is opened with O_NOFOLLOW from the previous descriptor. `create`: missing components are made (owned by uid/gid)."""
    fd = os.open(os.path.realpath(root), os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for comp in split_parts(parts):
            try:
                nxt = os.open(comp, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(comp, mode, dir_fd=fd)
                nxt = os.open(comp, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)
                if uid is not None:
                    os.chown(comp, uid, gid if gid is not None else -1, dir_fd=fd, follow_symlinks=False)
            except NotADirectoryError:
                raise MountError(20, "%s is not a directory or is a symbolic link" % comp)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def fd_path(fd):
    return "/proc/self/fd/%d" % fd


class Mounts:
    """The kernel operations, each on descriptors. Replaced by a recorder in the tests."""

    def __init__(self):
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.syscall.restype = ctypes.c_long

    def _sc(self, n, *args):
        r = self.libc.syscall(ctypes.c_long(n), *args)
        if r < 0:
            e = ctypes.get_errno()
            raise MountError(e, "%s (syscall %d)" % (os.strerror(e), n))
        return r

    def open_dir(self, root, parts, **kw):
        return open_dir_nofollow(root, parts, **kw)

    def clone_tree(self, src_fd):
        """A detached bind mount of the directory src_fd (not recursive)."""
        return self._sc(SYS_OPEN_TREE, ctypes.c_int(src_fd), b"", ctypes.c_uint(OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC | AT_EMPTY_PATH))

    def _setattr(self, tree_fd, attr_set, userns_fd=0):
        attr = (ctypes.c_uint64 * 4)(attr_set, 0, 0, userns_fd)
        self._sc(SYS_MOUNT_SETATTR, ctypes.c_int(tree_fd), b"", ctypes.c_uint(AT_EMPTY_PATH), ctypes.byref(attr), ctypes.c_size_t(32))

    def set_idmap(self, tree_fd, userns_fd):
        self._setattr(tree_fd, MOUNT_ATTR_IDMAP, userns_fd)

    def set_readonly(self, tree_fd):
        self._setattr(tree_fd, MOUNT_ATTR_RDONLY | MOUNT_ATTR_NOSUID | MOUNT_ATTR_NODEV)

    def attach(self, tree_fd, target_fd):
        self._sc(SYS_MOVE_MOUNT, ctypes.c_int(tree_fd), b"", ctypes.c_int(target_fd), b"",
                 ctypes.c_uint(MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH))

    def make_userns(self, owner_uid, run_uid, owner_gid, run_gid):
        """A user namespace fd whose maps make files of owner_uid/owner_gid appear as run_uid/run_gid through a mount."""
        r, w = os.pipe()
        r2, w2 = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                ok = self.libc.unshare(CLONE_NEWUSER)
                os.write(w, b"1" if ok == 0 else b"0")
                os.read(r2, 1)
            finally:
                os._exit(0)
        try:
            if os.read(r, 1) != b"1":
                raise MountError(1, "cannot create a user namespace")
            with open("/proc/%d/uid_map" % pid, "w") as fh:
                fh.write("%d %d 1\n" % (owner_uid, run_uid))
            with open("/proc/%d/gid_map" % pid, "w") as fh:
                fh.write("%d %d 1\n" % (owner_gid, run_gid))
            return os.open("/proc/%d/ns/user" % pid, os.O_RDONLY | os.O_CLOEXEC)
        finally:
            try:
                os.write(w2, b"1")
            except OSError:
                pass
            os.waitpid(pid, 0)
            for fd in (r, w, r2, w2):
                os.close(fd)

    def mnt_id(self, fd):
        with open("/proc/self/fdinfo/%d" % fd) as fh:
            for line in fh:
                if line.startswith("mnt_id:"):
                    return int(line.split()[1])
        return None

    def detach(self, fd):
        """Lazy-unmount the mount whose root is the directory `fd` (an open O_PATH descriptor would make a plain umount EBUSY)."""
        libc = self.libc
        if libc.umount2(fd_path(fd).encode(), MNT_DETACH) != 0:
            e = ctypes.get_errno()
            raise MountError(e, os.strerror(e))

    def close(self, fd):
        try:
            os.close(fd)
        except OSError:
            pass
