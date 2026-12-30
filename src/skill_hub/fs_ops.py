"""Filesystem primitives. Never recurse into a junction, even on Python 3.11."""

import hashlib
import os
import stat
import tempfile
from pathlib import Path

from .models import HubError, require


def untracked():
    """Default callback for operations outside a forward host transaction."""


def info(path):
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def exists_raw(path):
    return info(path) is not None


def indirect(st):
    return st is not None and (stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def check_path(path, *, code=3):
    """Check from the anchor down, before resolve() can hide a redirect."""
    path = path.absolute()
    for component in (*reversed(path.parents), path):
        if component != component.parent:
            require(not indirect(info(component)), code, "Path component was redirected")


def link(path):
    st = info(path)
    if os.name == "nt":
        return indirect(st) and st.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    return st is not None and stat.S_ISLNK(st.st_mode)


def plain(root, path, *, code=5):
    """Reject redirections anywhere in a managed path, including dangling ones."""
    require(path.is_relative_to(root), 5, "Outside managed root")
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        require(part not in ("..", ".") and not indirect(info(current)),
                code, "Redirected managed path")


def link_target(path):
    raw = os.readlink(path)
    if os.name == "nt":
        raw = raw.removeprefix("\\\\?\\")
    return Path(os.path.abspath(path.parent / raw))


def matches(path, target):
    return link(path) and link_target(path) == Path(target)


def make_link(path, target, *, on_mutation=untracked):
    path.parent.mkdir(parents=True, exist_ok=True)
    require(info(path) is None, 3, "Occupied skill path")
    if os.name == "nt":
        import _winapi
        on_mutation()
        _winapi.CreateJunction(str(target), str(path))
    else:
        on_mutation()
        os.symlink(target, path, target_is_directory=True)
    require(matches(path, target), 6, "Link verification failed")


def _remove_directory_link(path, on_mutation=untracked):
    # chmod can follow a junction and alter the target outside the hub.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel.GetFileAttributesW.restype = wintypes.DWORD
    kernel.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel.SetFileAttributesW.restype = wintypes.BOOL
    attrs = kernel.GetFileAttributesW(str(path))
    if attrs == 0xFFFFFFFF:
        raise ctypes.WinError(ctypes.get_last_error())
    require(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT, 4, "Directory link changed")
    on_mutation()
    if attrs & stat.FILE_ATTRIBUTE_READONLY:
        if not kernel.SetFileAttributesW(str(path), attrs & ~stat.FILE_ATTRIBUTE_READONLY):
            raise ctypes.WinError(ctypes.get_last_error())
    os.rmdir(path)


def drop_link(path, target, *, on_mutation=untracked):
    require(matches(path, target), 4, "Skill link changed")
    if os.name == "nt":
        _remove_directory_link(path, on_mutation)
    else:
        on_mutation()
        os.unlink(path)


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


_UNCHECKED = object()


def atomic(path, contents, *, expected_before=_UNCHECKED, on_mutation=untracked):
    """Replace in the same directory. None denotes an absent file."""
    def verify():
        if expected_before is not _UNCHECKED:
            try:
                current = digest(read_bytes(path))
            except (FileNotFoundError, NotADirectoryError, IsADirectoryError, HubError):
                raise HubError(4, "Host changed during transaction") from None
            require(current == expected_before, 4, "Host changed during transaction")

    require(not indirect(info(path)), 4, "Managed file redirected")
    if contents is None:
        verify()
        on_mutation()
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".shub-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        verify()
        on_mutation()
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_bytes(path):
    if info(path) is None:
        return None
    require(not indirect(info(path)) and path.is_file(), 7, "Invalid configuration file")
    return path.read_bytes()


def remove_tree(installed_root, path):
    """Remove a strict descendant only, unlinking nested reparse points as leaves."""
    require(path != installed_root and path.is_relative_to(installed_root)
            and not indirect(info(installed_root)), 5, "Unsafe cleanup root")
    plain(installed_root, path.parent)
    require(path.parent.resolve().is_relative_to(installed_root.resolve()),
            5, "Unsafe cleanup path")
    st = info(path)
    if st is None:
        return
    if indirect(st):
        if os.name == "nt" and st.st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
            _remove_directory_link(path)
        else:
            os.unlink(path)
        return
    require(path.resolve().is_relative_to(installed_root.resolve()), 5, "Unsafe cleanup path")
    if stat.S_ISDIR(st.st_mode):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD if os.name == "nt" else 0o700)
        for child in path.iterdir():
            remove_tree(installed_root, child)
        path.rmdir()
    else:
        # A hard link might share its permissions with a file outside the hub.
        if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and not st.st_mode & stat.S_IWRITE:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink()


def prune(path, through, *, skip_missing=False):
    while path.is_relative_to(through):
        try:
            path.rmdir()
        except FileNotFoundError:
            if not skip_missing:
                break
        except OSError:
            break
        path = path.parent
