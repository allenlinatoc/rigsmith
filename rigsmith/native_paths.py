"""Directory guards used by native registration filesystem operations."""

from __future__ import annotations

import os
import re
import stat
import hashlib
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .core import RigsmithError, check_path


def _safe_component(name: str) -> None:
    if (not isinstance(name, str) or not name or name in {".", ".."} or name.endswith((".", " "))
            or any(ord(char) < 32 or char in '\\/:<>"|?*' for char in name)
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", name, re.I)):
        raise RigsmithError(f"Unsafe native path component: {name!r}")


def _verify_posix_directory_chain(entries: list[tuple[Path, os.stat_result, int]]) -> None:
    """Compare each held directory with its entry beneath its held parent."""
    for index, (path, opened, descriptor) in enumerate(entries):
        if index:
            observed = os.stat(path.name, dir_fd=entries[index - 1][2], follow_symlinks=False)
        else:
            observed = os.stat(path, follow_symlinks=False)
        held = os.fstat(descriptor)
        identity = (opened.st_dev, opened.st_ino)
        if (not stat.S_ISDIR(observed.st_mode) or not stat.S_ISDIR(held.st_mode)
                or (observed.st_dev, observed.st_ino) != identity
                or (held.st_dev, held.st_ino) != identity):
            raise RigsmithError(f"Native directory changed during operation: {path}")


def _windows_handle_info(handle) -> tuple[int, int, int, tuple[int, int, int]]:
    import ctypes
    from ctypes import wintypes

    class AttributeTagInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    class FileInformation(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("creation", wintypes.FILETIME),
                    ("access", wintypes.FILETIME), ("write", wintypes.FILETIME),
                    ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
                    ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
                    ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileInformation)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    attributes = AttributeTagInfo()
    info = FileInformation()
    if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(attributes), ctypes.sizeof(attributes)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not info.volume or not (info.index_high or info.index_low):
        raise RigsmithError("Native object identity is unavailable")
    return attributes.attributes, attributes.tag, info.links, (info.volume, info.index_high, info.index_low)


def _windows_directory_identity(handle) -> tuple[int, int, int]:
    attributes, _, _, identity = _windows_handle_info(handle)
    if not attributes & 0x10 or attributes & 0x400:
        raise RigsmithError("Native directory is a link or not a directory")
    return identity


def require_case_insensitive_directory(directory: dict) -> None:
    """Fail closed if Windows directory case behavior cannot be verified."""
    if os.name != "nt":
        raise RigsmithError("Windows directory case verification is unavailable")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    flags = wintypes.DWORD()
    directory["verify"]()
    if not kernel.GetFileInformationByHandleEx(directory["handle"], 23, ctypes.byref(flags), ctypes.sizeof(flags)):
        raise ctypes.WinError(ctypes.get_last_error())
    if flags.value != 0:
        raise RigsmithError(f"Case-sensitive native directory requires review: {directory['path']}")
    directory["verify"]()


def volume_is_read_only(directory: dict) -> bool:
    """Observe the filesystem flag for a guarded directory's volume.

    This does not inspect child mounts or establish archive protection.
    """
    directory["verify"]()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        query = kernel.GetVolumeInformationByHandleW
        query.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                          ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
        query.restype = wintypes.BOOL
        flags = wintypes.DWORD()
        if not query(directory["handle"], None, 0, None, None, ctypes.byref(flags), None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        result = bool(flags.value & 0x00080000)
    else:
        if not hasattr(os, "fstatvfs") or not hasattr(os, "ST_RDONLY"):
            raise RigsmithError("Filesystem read-only status is unavailable")
        result = bool(os.fstatvfs(directory["fd"]).f_flag & os.ST_RDONLY)
    directory["verify"]()
    return result


def _nt_open_relative(parent: dict, name: str, *, access: int, file_attributes: int,
                      share: int, disposition: int, options: int):
    import ctypes
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", wintypes.LPWSTR)]

    class ObjectAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE),
                    ("name", ctypes.POINTER(UnicodeString)), ("attributes", wintypes.ULONG),
                    ("security", wintypes.LPVOID), ("quality", wintypes.LPVOID)]

    class IoStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

    encoded_length = len(name.encode("utf-16-le"))
    if encoded_length > 65532:
        raise RigsmithError("Native path component is too long")
    buffer = ctypes.create_unicode_buffer(name)
    string = UnicodeString(encoded_length, encoded_length + 2, ctypes.cast(buffer, wintypes.LPWSTR))
    attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), parent["handle"], ctypes.pointer(string), 0x40, None, None)
    status_block = IoStatus()
    handle = wintypes.HANDLE()
    native = ctypes.WinDLL("ntdll")
    native.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
                                    ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatus),
                                    wintypes.LPVOID, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
                                    wintypes.ULONG, wintypes.LPVOID, wintypes.ULONG]
    native.NtCreateFile.restype = ctypes.c_long
    native.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
    native.RtlNtStatusToDosError.restype = wintypes.ULONG
    status = native.NtCreateFile(ctypes.byref(handle), access, ctypes.byref(attributes),
                                 ctypes.byref(status_block), None, file_attributes, share, disposition, options, None, 0)
    if status != 0:
        raise ctypes.WinError(native.RtlNtStatusToDosError(status))
    return handle


def _nt_create_exclusive(parent: dict, name: str, *, directory: bool):
    access = 0x100000 | 0x80 | (0x10000 | 0x27 if directory else 0x2)
    return _nt_open_relative(parent, name, access=access, file_attributes=0x10 if directory else 0x80,
                             share=0x3 if directory else 0x7, disposition=2,
                             options=(0x1 | 0x20) if directory else (0x40 | 0x20 | 0x00200000))


def _windows_mark_delete(handle) -> None:
    import ctypes
    from ctypes import wintypes

    class IoStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

    native = ctypes.WinDLL("ntdll")
    native.NtSetInformationFile.argtypes = [wintypes.HANDLE, ctypes.POINTER(IoStatus), wintypes.LPVOID,
                                             wintypes.ULONG, ctypes.c_int]
    native.NtSetInformationFile.restype = ctypes.c_long
    native.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
    native.RtlNtStatusToDosError.restype = wintypes.ULONG
    status_block = IoStatus()
    delete_flag = wintypes.BOOLEAN(True)
    status = native.NtSetInformationFile(handle, ctypes.byref(status_block), ctypes.byref(delete_flag),
                                         ctypes.sizeof(delete_flag), 13)
    if status != 0:
        raise ctypes.WinError(native.RtlNtStatusToDosError(status))


def delete_empty_directory(directory: dict) -> None:
    """Mark a held empty directory for deletion without resolving its path."""
    if os.name != "nt" or not directory.get("allow_rename"):
        raise RigsmithError("Handle-bound native directory deletion is unavailable")
    directory["verify"]()
    with os.scandir(directory["path"]) as entries:
        if next(entries, None) is not None:
            raise RigsmithError(f"Native directory is not empty: {directory['path']}")
    directory["verify"]()
    _windows_mark_delete(directory["handle"])


def create_file_exclusive(parent: dict, name: str, data: bytes) -> None:
    """Create a file relative to a held directory, never replacing an object."""
    _safe_component(name)
    if not parent.get("allow_create") or not isinstance(data, bytes):
        raise RigsmithError("Invalid native file creation")
    parent["verify"]()
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = _nt_create_exclusive(parent, name, directory=False)
        try:
            descriptor = msvcrt.open_osfhandle(handle.value, os.O_WRONLY | os.O_BINARY)
        except Exception:
            kernel = ctypes.WinDLL("kernel32")
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
            raise
    else:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(name, flags, 0o600, dir_fd=parent["fd"])
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    parent["verify"]()


@contextmanager
def _verified_file_handle(parent: dict, name: str, expected_hash: str, handle, *, allow_delete: bool):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel.ReadFile.restype = wintypes.BOOL
    kernel.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetFilePointerEx.restype = wintypes.BOOL
    attributes, _, links, identity = _windows_handle_info(handle)
    if attributes & (0x10 | 0x400) or links != 1:
        raise RigsmithError(f"Native file is a link or not a regular file: {name}")

    def verify() -> None:
        parent["verify"]()
        attrs, _, current_links, current_identity = _windows_handle_info(handle)
        if attrs & (0x10 | 0x400) or current_links != 1 or current_identity != identity:
            raise RigsmithError(f"Native file identity changed: {name}")
        if not kernel.SetFilePointerEx(handle, 0, None, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        hasher = hashlib.sha256()
        buffer = ctypes.create_string_buffer(65536)
        count = wintypes.DWORD()
        while True:
            if not kernel.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if not count.value:
                break
            hasher.update(buffer.raw[:count.value])
        if hasher.hexdigest() != expected_hash:
            raise RigsmithError(f"Native file changed since receipt: {name}")
        parent["verify"]()

    def delete() -> None:
        if not allow_delete:
            raise RigsmithError("Native file guard does not allow deletion")
        verify()
        _windows_mark_delete(handle)

    verify()
    yield {"identity": identity, "verify": verify, "delete": delete, "handle": handle}


def rename_guarded_file_no_replace(parent: dict, held: dict, destination: str) -> None:
    """Publish a fully written held file under a new name without replacement."""
    _safe_component(destination)
    if os.name != "nt" or not parent.get("allow_create"):
        raise RigsmithError("Handle-bound native file rename is unavailable")
    import ctypes
    from ctypes import wintypes

    class RenameInfo(ctypes.Structure):
        _fields_ = [("replace", wintypes.BOOLEAN), ("root", wintypes.HANDLE),
                    ("length", wintypes.DWORD), ("name", wintypes.WCHAR * (len(destination) + 1))]

    class IoStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

    held["verify"]()
    native = ctypes.WinDLL("ntdll")
    native.NtSetInformationFile.argtypes = [wintypes.HANDLE, ctypes.POINTER(IoStatus), wintypes.LPVOID,
                                            wintypes.ULONG, ctypes.c_int]
    native.NtSetInformationFile.restype = ctypes.c_long
    native.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
    native.RtlNtStatusToDosError.restype = wintypes.ULONG
    info = RenameInfo(False, parent["handle"], len(destination.encode("utf-16-le")), destination)
    status_block = IoStatus()
    status = native.NtSetInformationFile(held["handle"], ctypes.byref(status_block),
                                         ctypes.byref(info), ctypes.sizeof(info), 10)
    if status != 0:
        raise ctypes.WinError(native.RtlNtStatusToDosError(status))
    held["verify"]()


def set_directory_junction(directory: dict, target: Path) -> None:
    """Convert a held empty Windows directory into an absolute junction.

    The caller must authorize the target and verify archive protection before
    publication. Failures leave the object for journaled inspection.
    """
    if os.name != "nt" or not directory.get("allow_rename"):
        raise RigsmithError("Handle-bound native junction creation is unavailable")
    if not isinstance(target, Path) or not target.is_absolute() or ".." in target.parts:
        raise RigsmithError("Invalid native junction target")
    import ctypes
    import struct
    from ctypes import wintypes

    name = str(target)
    if name.startswith("\\\\?\\"):
        name = name[4:]
    if len(name) < 3 or name[1:3] != ":\\" or name.startswith("\\\\") or "\x00" in name:
        raise RigsmithError("Unsupported native junction target")
    substitute = ("\\??\\" + name).encode("utf-16-le")
    display = name.encode("utf-16-le")
    paths = substitute + b"\x00\x00" + display + b"\x00\x00"
    length = 8 + len(paths)
    if length + 8 > 16384:
        raise RigsmithError("Native junction target is too long")
    payload = struct.pack("<IHHHHHH", 0xA0000003, length, 0, 0, len(substitute),
                          len(substitute) + 2, len(display)) + paths
    directory["verify"]()
    with os.scandir(directory["path"]) as entries:
        if next(entries, None) is not None:
            raise RigsmithError("Native junction directory is not empty")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    control = kernel.DeviceIoControl
    control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    control.restype = wintypes.BOOL
    returned = wintypes.DWORD()
    buffer = ctypes.create_string_buffer(payload)
    if not control(directory["handle"], 0x000900A4, buffer, len(payload), None, 0, ctypes.byref(returned), None):
        raise ctypes.WinError(ctypes.get_last_error())
    attributes, tag, _, identity = _windows_handle_info(directory["handle"])
    if not attributes & 0x400 or tag != 0xA0000003 or identity != directory["identity"]:
        raise RigsmithError("Native junction identity changed during creation")


@contextmanager
def guard_owned_file(parent: dict, name: str, expected_hash: str, *, allow_delete: bool = True,
                     prevent_replacement: bool = False):
    """Hold a verified regular file against concurrent writes and replacement."""
    _safe_component(name)
    if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        raise RigsmithError("Invalid native file receipt hash")
    if os.name != "nt":
        raise RigsmithError("Handle-bound native file deletion is unavailable on this platform")
    import ctypes
    from ctypes import wintypes

    parent["verify"]()
    access = 0x100000 | 0x80 | 0x1 | (0x10000 if allow_delete else 0)
    handle = _nt_open_relative(parent, name, access=access,
                               file_attributes=0x80, share=0x1 if allow_delete or prevent_replacement else 0x5, disposition=1,
                               options=0x40 | 0x20 | 0x00200000)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        with _verified_file_handle(parent, name, expected_hash, handle, allow_delete=allow_delete) as held:
            yield held
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def guard_owned_link(parent: dict, name: str, expected: dict, *, allow_retarget: bool = False):
    """Hold a verified Windows directory link without opening its target.

    Retargeting is available only for junctions and requires the caller to
    journal the intended change and authorize and protect its target. A failed
    post-write verification can leave a changed link for journaled recovery.
    """
    _safe_component(name)
    if os.name != "nt":
        raise RigsmithError("Handle-bound native link deletion is unavailable on this platform")
    if (not isinstance(expected, dict) or set(expected) != {"kind", "target", "identity"}
            or expected["kind"] not in {"symlink", "junction"}
            or not isinstance(expected["target"], str) or not isinstance(expected["identity"], list)
            or len(expected["identity"]) != 3 or not all(isinstance(value, int) for value in expected["identity"])):
        raise RigsmithError("Invalid native link ownership identity")
    import ctypes
    import msvcrt
    import struct
    from ctypes import wintypes

    expected = dict(expected)
    if allow_retarget and expected["kind"] != "junction":
        raise RigsmithError("Only owned junctions can be retargeted")
    parent["verify"]()
    handle = _nt_open_relative(parent, name, access=0x100000 | 0x10000 | 0x80 | (0x100 | 0x2 if allow_retarget else 0),
                               file_attributes=0x80, share=0x1, disposition=1,
                               options=0x20 | 0x00200000)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        descriptor = msvcrt.open_osfhandle(handle.value, os.O_RDONLY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    path = parent["path"] / name

    def verify() -> None:
        parent["verify"]()
        attributes, tag, links, _ = _windows_handle_info(handle)
        info = os.fstat(descriptor)
        expected_tag = 0xA000000C if expected["kind"] == "symlink" else 0xA0000003
        if (not attributes & 0x400 or not attributes & 0x10 or tag != expected_tag or links != 1
                or [info.st_dev, info.st_ino, tag] != expected["identity"]):
            raise RigsmithError(f"Native link identity changed: {name}")
        observed = path.lstat()
        if ([observed.st_dev, observed.st_ino, getattr(observed, "st_reparse_tag", 0) or 0] != expected["identity"]
                or os.readlink(path) != expected["target"]):
            raise RigsmithError(f"Native link changed since receipt: {name}")
        parent["verify"]()

    def delete() -> None:
        verify()
        _windows_mark_delete(handle)

    def retarget(target: Path) -> dict:
        if not allow_retarget or not isinstance(target, Path) or not target.is_absolute() or ".." in target.parts:
            raise RigsmithError("Invalid native junction retarget")
        target_name = str(target).removeprefix("\\\\?\\")
        if len(target_name) < 3 or target_name[1:3] != ":\\" or "\x00" in target_name:
            raise RigsmithError("Unsupported native junction target")
        substitute = ("\\??\\" + target_name).encode("utf-16-le")
        display = target_name.encode("utf-16-le")
        paths = substitute + b"\x00\x00" + display + b"\x00\x00"
        if len(paths) + 16 > 16384:
            raise RigsmithError("Native junction target is too long")
        payload = struct.pack("<IHHHHHH", 0xA0000003, 8 + len(paths), 0, 0, len(substitute),
                              len(substitute) + 2, len(display)) + paths
        verify()
        original_object = _windows_handle_info(handle)[3]
        control = kernel.DeviceIoControl
        control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        control.restype = wintypes.BOOL
        returned = wintypes.DWORD()
        buffer = ctypes.create_string_buffer(payload)
        if not control(handle, 0x000900A4, buffer, len(payload), None, 0, ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        attributes, tag, links, object_identity = _windows_handle_info(handle)
        actual_target = os.readlink(path)
        if (not attributes & 0x400 or not attributes & 0x10 or tag != 0xA0000003 or links != 1
                or object_identity != original_object
                or os.path.normcase(os.path.normpath(actual_target.removeprefix("\\\\?\\")))
                != os.path.normcase(os.path.normpath(target_name))):
            raise RigsmithError("Native junction changed during retarget")
        expected["target"] = actual_target
        verify()
        return dict(expected)

    try:
        verify()
        yield {"verify": verify, "delete": delete, "retarget": retarget, "identity": expected["identity"],
               "object_identity": _windows_handle_info(handle)[3]}
    finally:
        os.close(descriptor)


@contextmanager
def create_file_guarded(parent: dict, name: str, data: bytes):
    """Create an exclusive file and retain its handle through verification."""
    _safe_component(name)
    if not parent.get("allow_create") or not isinstance(data, bytes):
        raise RigsmithError("Invalid native file creation")
    if os.name != "nt":
        raise RigsmithError("Handle-bound native file creation is unavailable on this platform")
    import ctypes
    from ctypes import wintypes

    parent["verify"]()
    handle = _nt_open_relative(parent, name, access=0x100000 | 0x10000 | 0x80 | 0x1 | 0x2,
                               file_attributes=0x80, share=0x1, disposition=2,
                               options=0x40 | 0x20 | 0x00200000)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel.WriteFile.restype = wintypes.BOOL
    kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel.FlushFileBuffers.restype = wintypes.BOOL
    try:
        for offset in range(0, len(data), 65536):
            chunk = data[offset:offset + 65536]
            written = wintypes.DWORD()
            if not kernel.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if written.value != len(chunk):
                raise RigsmithError(f"Incomplete native file write: {name}")
        if not kernel.FlushFileBuffers(handle):
            raise ctypes.WinError(ctypes.get_last_error())
        with _verified_file_handle(parent, name, hashlib.sha256(data).hexdigest(), handle, allow_delete=True) as held:
            yield held
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def create_directory_exclusive(parent: dict, name: str):
    """Create and retain a handle to one new child directory on Windows.

    The directory is left in place on exit.  The caller owns journaled cleanup.
    Other platforms fail closed until source-identity-safe creation is supported.
    """
    _safe_component(name)
    if not parent.get("allow_create"):
        raise RigsmithError("Invalid native directory creation")
    if os.name != "nt":
        raise RigsmithError("Handle-bound native directory creation is unavailable on this platform")
    import ctypes
    from ctypes import wintypes

    parent["verify"]()
    handle = _nt_create_exclusive(parent, name, directory=True)
    kernel = ctypes.WinDLL("kernel32")
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    path = parent["path"] / name
    try:
        identity = _windows_directory_identity(handle)

        def verify() -> None:
            parent["verify"]()
            with guard_existing_directory(path) as observed:
                if observed["identity"] != identity:
                    raise RigsmithError(f"Native directory changed during operation: {path}")

        verify()
        yield {"path": path, "handle": handle.value, "identity": identity, "verify": verify,
               "allow_rename": True, "allow_create": True}
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def guard_or_create_directory(path: Path):
    """Guard an existing directory or exclusively create missing components.

    Created components are returned with their identities for journaling.  No
    component is removed on failure; the caller must review any partial work.
    """
    if not path.is_absolute() or ".." in path.parts:
        raise RigsmithError(f"Invalid native directory: {path}")
    check_path(Path(path.anchor), path)
    missing = []
    existing = path
    while True:
        try:
            existing.lstat()
            break
        except FileNotFoundError:
            if existing == existing.parent:
                raise RigsmithError(f"Native directory anchor is unavailable: {path}")
            missing.append(existing.name)
            existing = existing.parent
    with ExitStack() as stack:
        current = stack.enter_context(guard_existing_directory(existing, allow_create=True))
        created = []
        for name in reversed(missing):
            current = stack.enter_context(create_directory_exclusive(current, name))
            created.append({"path": str(current["path"]), "identity": current["identity"]})
        yield {**current, "created": created}


def rename_directory_no_replace(parent: dict, source: dict, destination: str, *, source_parent: dict | None = None) -> None:
    """Rename a held child directory without replacing an existing destination.

    All guards must remain open throughout. The source must be a direct child
    of its guarded parent, and both source and destination must share a volume.
    """
    source_parent = source_parent or parent
    if (not isinstance(destination, str) or len(destination) > 64
            or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", destination)
            or os.path.normcase(str(source["path"].parent)) != os.path.normcase(str(source_parent["path"]))
            or not source.get("allow_rename") or not parent.get("allow_create")):
        raise RigsmithError("Invalid native directory rename")
    parent["verify"]()
    source_parent["verify"]()
    source["verify"]()
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class RenameInfo(ctypes.Structure):
            _fields_ = [("replace", wintypes.BOOLEAN), ("root", wintypes.HANDLE),
                        ("length", wintypes.DWORD), ("name", wintypes.WCHAR * (len(destination) + 1))]

        class IoStatus(ctypes.Structure):
            _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

        native = ctypes.WinDLL("ntdll")
        native.NtSetInformationFile.argtypes = [wintypes.HANDLE, ctypes.POINTER(IoStatus), wintypes.LPVOID,
                                                 wintypes.ULONG, ctypes.c_int]
        native.NtSetInformationFile.restype = ctypes.c_long
        native.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
        native.RtlNtStatusToDosError.restype = wintypes.ULONG
        if parent["identity"][0] != source["identity"][0]:
            raise RigsmithError("Native staging and destination are on different volumes")
        # Resolve the new name relative to the held parent, not a mutable path.
        info = RenameInfo(False, parent["handle"], len(destination.encode("utf-16-le")), destination)
        status_block = IoStatus()
        status = native.NtSetInformationFile(source["handle"], ctypes.byref(status_block),
                                             ctypes.byref(info), ctypes.sizeof(info), 10)
        if status != 0:
            raise ctypes.WinError(native.RtlNtStatusToDosError(status))
    else:
        # renameat2's no-replace flag protects the destination, but its source
        # is still a name: a substituted source could be moved before a later
        # inode check notices.  Do not claim handle-bound safety on POSIX yet.
        raise RigsmithError("Handle-bound native directory rename is unavailable on this platform")
    parent["verify"]()
    source_parent["verify"]()
    with guard_existing_directory(parent["path"] / destination) as published:
        if published["identity"] != source["identity"]:
            raise RigsmithError("Native destination identity changed during rename; inspect it")


@contextmanager
def guard_existing_directory(path: Path, *, allow_rename: bool = False, allow_create: bool = False,
                             deny_write: bool = False, prevent_replacement: bool = False):
    """Pin and verify every existing directory component, without following links.

    ``verify`` detects changed path identities. On POSIX the descriptors avoid
    following components; callers must use descriptor-relative I/O. A held handle
    alone does not guarantee that another process cannot rename a directory.
    """
    if not path.is_absolute() or ".." in path.parts:
        raise RigsmithError(f"Invalid native directory: {path}")
    if prevent_replacement and (os.name != "nt" or allow_rename):
        raise RigsmithError("Replacement-safe directory inspection requires Windows and a non-renaming guard")
    check_path(Path(path.anchor), path)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handles = []
        entries = []

        def open_directory(name: Path, access: int = 0x80, share: int = 0x1 | 0x2 | 0x4):
            handle = kernel.CreateFileW(str(name), access, share, None, 3,
                                        0x02000000 | 0x00200000, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            return handle

        try:
            current = Path(path.anchor)
            parts = (None, *path.parts[1:])
            for index, part in enumerate(parts):
                if part is not None:
                    current /= part
                access = 0x80
                if prevent_replacement:
                    # Attribute-only opens do not participate in Windows share
                    # checks. Request directory listing access so denying
                    # FILE_SHARE_DELETE actually prevents a rename or removal.
                    access |= 0x1
                if index == len(parts) - 1:
                    access |= (0x10000 if allow_rename else 0) | (0x6 if allow_create else 0)
                if index == len(parts) - 1 and deny_write:
                    share = 0x1
                elif prevent_replacement:
                    share = 0x1 | 0x2
                else:
                    share = 0x1 | 0x2 if index == len(parts) - 1 and allow_rename else 0x1 | 0x2 | 0x4
                handle = open_directory(current, access, share)
                handles.append(handle)
                entries.append((current, _windows_directory_identity(handle)))

            def verify() -> None:
                for name, expected in entries:
                    handle = open_directory(name)
                    try:
                        if _windows_directory_identity(handle) != expected:
                            raise RigsmithError(f"Native directory changed during operation: {name}")
                    finally:
                        kernel.CloseHandle(handle)

            verify()
            yield {"path": path, "handle": handles[-1], "verify": verify,
                   "identity": entries[-1][1], "allow_rename": allow_rename, "allow_create": allow_create}
        finally:
            for handle in reversed(handles):
                kernel.CloseHandle(handle)
    else:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise RigsmithError("Native directory guarding is unavailable on this platform")
        descriptors = []
        entries = []
        try:
            current = Path(path.anchor)
            descriptor = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            descriptors.append(descriptor)
            entries.append((current, os.fstat(descriptor), descriptor))
            for part in path.parts[1:]:
                current /= part
                descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptors[-1])
                descriptors.append(descriptor)
                entries.append((current, os.fstat(descriptor), descriptor))

            def verify() -> None:
                _verify_posix_directory_chain(entries)

            verify()
            yield {"path": path, "fd": descriptors[-1], "verify": verify,
                   "identity": (entries[-1][1].st_dev, entries[-1][1].st_ino),
                   "allow_rename": allow_rename, "allow_create": allow_create}
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)


@contextmanager
def guard_inspection_root(path: Path):
    """Hold existing ancestors while inspecting a possibly absent Windows root.

    An absent root is never traversed. If it appears during inspection, the
    observation is rejected instead of treating the new tree as reviewed.
    """
    if os.name != "nt" or not path.is_absolute() or ".." in path.parts:
        raise RigsmithError("Replacement-safe discovery requires an absolute Windows path")
    current = path
    while True:
        try:
            current.lstat()
            break
        except FileNotFoundError:
            parent = current.parent
            if parent == current:
                raise RigsmithError(f"No existing ancestor for native root: {path}")
            current = parent
    with guard_existing_directory(current, prevent_replacement=True) as guard:
        missing = []
        descendant = path
        while descendant != current:
            missing.append(descendant)
            descendant = descendant.parent

        def verify_missing() -> None:
            for candidate in reversed(missing):
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    continue
                raise RigsmithError(f"Native root appeared during inspection: {candidate}")

        verify_missing()
        yield current
        guard["verify"]()
        verify_missing()


@contextmanager
def reserve_absent_file(path: Path, *, allow_sibling_writes: bool = False):
    """Reserve an absent local Windows path in a transaction that is rolled back.

    The zero-length transacted file and any missing transacted parent
    directories are not visible outside the transaction. Unsupported or
    interrupted transactions fail closed. Existing objects are never adopted.
    """
    if os.name != "nt" or not path.is_absolute() or ".." in path.parts or type(allow_sibling_writes) is not bool:
        raise RigsmithError("Transactional path reservation requires an absolute Windows path")
    raw = str(path)
    if raw.startswith("\\\\?\\"):
        raw = raw[4:]
    if not re.match(r"^[A-Za-z]:\\", raw):
        raise RigsmithError("Transactional path reservation requires a local drive")
    for component in path.parts[1:]:
        _safe_component(component)
    missing = []
    current = path.parent
    while True:
        try:
            current.lstat()
            break
        except FileNotFoundError:
            if current.parent == current:
                raise RigsmithError(f"No existing ancestor for reserved path: {path}")
            missing.append(current)
            current = current.parent
    if allow_sibling_writes and missing:
        raise RigsmithError("Sibling writes require an existing reservation parent")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ktm = ctypes.WinDLL("ktmw32", use_last_error=True)
    ktm.CreateTransaction.argtypes = [wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.LPWSTR]
    ktm.CreateTransaction.restype = wintypes.HANDLE
    ktm.RollbackTransaction.argtypes = [wintypes.HANDLE]
    ktm.RollbackTransaction.restype = wintypes.BOOL
    ktm.GetTransactionInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
                                               wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, wintypes.LPWSTR]
    ktm.GetTransactionInformation.restype = wintypes.BOOL
    kernel.CreateDirectoryTransactedW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID, wintypes.HANDLE]
    kernel.CreateDirectoryTransactedW.restype = wintypes.BOOL
    kernel.CreateFileTransactedW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE,
                                             wintypes.LPVOID, wintypes.LPVOID]
    kernel.CreateFileTransactedW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    invalid = ctypes.c_void_p(-1).value
    with guard_existing_directory(current, deny_write=not allow_sibling_writes,
                                  prevent_replacement=True) as ancestor:
        require_case_insensitive_directory(ancestor)
        transaction = ktm.CreateTransaction(None, None, 0, 0, 0, 0, None)
        if transaction == invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        handle = None
        try:
            for directory in reversed(missing):
                if not kernel.CreateDirectoryTransactedW(None, str(directory), None, transaction):
                    raise ctypes.WinError(ctypes.get_last_error())
            handle = kernel.CreateFileTransactedW(str(path), 0x40000000 | 0x80, 0x7, None, 1, 0x80,
                                                   None, transaction, None, None)
            if handle == invalid:
                handle = None
                raise ctypes.WinError(ctypes.get_last_error())
            attributes, _, links, identity = _windows_handle_info(handle)
            if attributes & (0x10 | 0x400) or links != 1:
                raise RigsmithError(f"Unsafe transactional reservation: {path}")

            def verify() -> None:
                ancestor["verify"]()
                require_case_insensitive_directory(ancestor)
                outcome = wintypes.DWORD()
                if not ktm.GetTransactionInformation(transaction, ctypes.byref(outcome), None, None, None, 0, None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if outcome.value != 1:
                    raise RigsmithError(f"Transactional reservation ended unexpectedly: {path}")
                attrs, _, current_links, current_identity = _windows_handle_info(handle)
                if attrs & (0x10 | 0x400) or current_links != 1 or current_identity != identity:
                    raise RigsmithError(f"Transactional reservation changed: {path}")
                try:
                    path.lstat()
                except FileNotFoundError:
                    return
                raise RigsmithError(f"Reserved path appeared outside its transaction: {path}")

            verify()
            yield verify
            verify()
        finally:
            if handle is not None:
                kernel.CloseHandle(handle)
            rolled_back = ktm.RollbackTransaction(transaction)
            rollback_error = ctypes.get_last_error() if not rolled_back else 0
            kernel.CloseHandle(transaction)
            if not rolled_back:
                raise RigsmithError(f"Could not verify rollback of path reservation {path}: Windows error {rollback_error}")


@contextmanager
def watch_directory_changes(path: Path, *, names_only: bool = False, subtree: bool = False):
    """Detect directory changes with an oplock or a name-only notification.

    Directory-content oplock breaks are advisory: they detect changes but do
    not prevent them. A caller must retain recovery evidence for mutations.
    """
    if subtree and not names_only:
        raise RigsmithError("Recursive directory observation requires name notifications")
    if os.name != "nt" or not path.is_absolute() or ".." in path.parts:
        raise RigsmithError("Directory change observation requires an absolute Windows path")
    raw = str(path)
    if raw.startswith("\\\\?\\"):
        raw = raw[4:]
    if not re.match(r"^[A-Za-z]:\\", raw):
        raise RigsmithError("Directory change observation requires a local drive")
    import ctypes
    from ctypes import wintypes

    class Input(ctypes.Structure):
        _fields_ = [("version", wintypes.WORD), ("length", wintypes.WORD),
                    ("level", wintypes.DWORD), ("flags", wintypes.DWORD)]

    class Output(ctypes.Structure):
        _fields_ = [("version", wintypes.WORD), ("length", wintypes.WORD),
                    ("original", wintypes.DWORD), ("new", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("access", wintypes.DWORD), ("share", wintypes.WORD)]

    class Overlapped(ctypes.Structure):
        _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                    ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD), ("event", wintypes.HANDLE)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                       wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                       ctypes.POINTER(Overlapped)]
    kernel.DeviceIoControl.restype = wintypes.BOOL
    kernel.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.BOOL,
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                             ctypes.POINTER(Overlapped), wintypes.LPVOID]
    kernel.ReadDirectoryChangesW.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(Overlapped)]
    kernel.CancelIoEx.restype = wintypes.BOOL
    kernel.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(Overlapped),
                                           ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
    kernel.GetOverlappedResult.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    with guard_existing_directory(path, prevent_replacement=True) as directory:
        handle = kernel.CreateFileW(str(path), 0x81, 0x7, None, 3, 0x02000000 | 0x00200000 | 0x40000000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        event = None
        pending = False
        try:
            if _windows_directory_identity(handle) != directory["identity"]:
                raise RigsmithError(f"Directory changed before observation: {path}")
            event = kernel.CreateEventW(None, True, False, None)
            if not event:
                raise ctypes.WinError(ctypes.get_last_error())
            overlapped = Overlapped(0, 0, 0, 0, event)
            if names_only:
                buffer = (wintypes.DWORD * 4096)()
                ok = kernel.ReadDirectoryChangesW(handle, ctypes.byref(buffer), ctypes.sizeof(buffer), subtree,
                                                  0x1 | 0x2, None, ctypes.byref(overlapped), None)
                if not ok:
                    raise RigsmithError(f"Directory name observation is unavailable: {path} "
                                        f"(Windows error {ctypes.get_last_error()})")
            else:
                request = Input(1, ctypes.sizeof(Input), 1, 1)
                response = Output()
                ok = kernel.DeviceIoControl(handle, 0x90240, ctypes.byref(request), ctypes.sizeof(request),
                                            ctypes.byref(response), ctypes.sizeof(response), None, ctypes.byref(overlapped))
                error = ctypes.get_last_error()
                if ok or error != 997:
                    raise RigsmithError(f"Directory change observation is unavailable: {path} (Windows error {error})")
            pending = True

            def verify() -> None:
                directory["verify"]()
                result = kernel.WaitForSingleObject(event, 0)
                if result == 0:
                    raise RigsmithError(f"Directory changed during observation: {path}")
                if result != 258:
                    raise ctypes.WinError(ctypes.get_last_error())

            verify()
            yield verify
            verify()
        finally:
            cleanup_error = None
            if pending:
                if not kernel.CancelIoEx(handle, ctypes.byref(overlapped)):
                    error = ctypes.get_last_error()
                    if error != 1168:
                        cleanup_error = error
                transferred = wintypes.DWORD()
                if not kernel.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), True):
                    error = ctypes.get_last_error()
                    if error != 995:
                        cleanup_error = error
            kernel.CloseHandle(handle)
            if event:
                kernel.CloseHandle(event)
            if cleanup_error is not None:
                raise RigsmithError(f"Could not finish directory observation for {path}: Windows error {cleanup_error}")
