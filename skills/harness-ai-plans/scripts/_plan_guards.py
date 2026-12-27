"""Standalone plan-operation guards adapted from rigsmith/native_paths.py.

Windows handle-relative mutations only; unsupported platforms fail closed.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

class RigsmithError(ValueError):
    pass

def check_path(root: Path, path: Path) -> None:
    try:
        parts = path.relative_to(root).parts
    except ValueError as exc:
        raise RigsmithError("Path escapes guarded root") from exc
    if ".." in parts:
        raise RigsmithError("Path escapes guarded root")
    current = root
    for part in ("", *parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise RigsmithError(f"Link or reparse point: {current}")

def _safe_component(name: str) -> None:
    if (not isinstance(name, str) or not name or name in {".", ".."} or name.endswith((".", " "))
            or any(ord(char) < 32 or char in '\\/:<>"|?*' for char in name)
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", name, re.I)):
        raise RigsmithError(f"Unsafe native path component: {name!r}")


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
    """Delete only the held directory after verifying that it is empty."""
    if os.name != "nt" or not directory.get("allow_rename"):
        raise RigsmithError("Handle-bound directory deletion is unavailable")
    directory["verify"]()
    with os.scandir(directory["path"]) as entries:
        if next(entries, None) is not None:
            raise RigsmithError("Directory is not empty")
    directory["verify"]()
    _windows_mark_delete(directory["handle"])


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


@contextmanager
def guard_owned_file(parent: dict, name: str, expected_hash: str, *, allow_delete: bool = True):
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
                               file_attributes=0x80, share=0x1 if allow_delete else 0x5, disposition=1,
                               options=0x40 | 0x20 | 0x00200000)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        with _verified_file_handle(parent, name, expected_hash, handle, allow_delete=allow_delete) as held:
            yield held
    finally:
        kernel.CloseHandle(handle)


def read_scanned_windows_file(path: Path, expected: os.stat_result) -> bytes:
    """Read the scanned Windows file only after opening and checking its identity."""
    if os.name != "nt":
        raise RigsmithError("Windows scanned-file guarding is unavailable")
    _safe_component(path.name)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    expected_identity = (expected.st_dev & 0xffffffff, expected.st_ino >> 32, expected.st_ino & 0xffffffff)
    with guard_existing_directory(path.parent) as parent:
        parent["verify"]()
        handle = _nt_open_relative(parent, path.name, access=0x100000 | 0x80 | 0x1,
                                   file_attributes=0x80, share=0x1, disposition=1,
                                   options=0x40 | 0x20 | 0x00200000)
        try:
            attributes, _, links, current_identity = _windows_handle_info(handle)
            if attributes & (0x10 | 0x400) or links != 1 or current_identity != expected_identity:
                raise RigsmithError(f"Scanned file identity changed: {path.name}")
            descriptor = msvcrt.open_osfhandle(handle.value, os.O_RDONLY | os.O_BINARY)
            handle = None  # open_osfhandle transfers ownership to the descriptor.
            with os.fdopen(descriptor, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_size, opened.st_mtime_ns) != (expected.st_size, expected.st_mtime_ns):
                    raise RigsmithError(f"Scanned file metadata changed: {path.name}")
                data = stream.read()
                parent["verify"]()
                return data
        finally:
            if handle is not None:
                kernel.CloseHandle(handle)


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
def guard_existing_directory(path: Path, *, allow_rename: bool = False, allow_create: bool = False,
                             deny_write: bool = False):
    """Pin and verify every existing directory component, without following links.

    ``verify`` detects changed path identities. On POSIX the descriptors avoid
    following components; callers must use descriptor-relative I/O. A held handle
    alone does not guarantee that another process cannot rename a directory.
    """
    if not path.is_absolute() or ".." in path.parts:
        raise RigsmithError(f"Invalid native directory: {path}")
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
                if index == len(parts) - 1:
                    access |= (0x10000 if allow_rename else 0) | (0x6 if allow_create else 0)
                if index == len(parts) - 1 and deny_write:
                    share = 0x1
                else:
                    # Keep every ancestor from being renamed or removed while
                    # handle-relative plan operations are in progress.
                    share = 0x1 | 0x2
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
            entries.append((current, os.fstat(descriptor)))
            for part in path.parts[1:]:
                current /= part
                descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptors[-1])
                descriptors.append(descriptor)
                entries.append((current, os.fstat(descriptor)))

            def verify() -> None:
                for name, opened in entries:
                    info = name.lstat()
                    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                            or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)):
                        raise RigsmithError(f"Native directory changed during operation: {name}")

            verify()
            yield {"path": path, "fd": descriptors[-1], "verify": verify,
                   "identity": (entries[-1][1].st_dev, entries[-1][1].st_ino),
                   "allow_rename": allow_rename, "allow_create": allow_create}
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)


