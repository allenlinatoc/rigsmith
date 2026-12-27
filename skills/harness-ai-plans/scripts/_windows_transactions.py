"""Optional Windows NTFS transactions for guarded plan metadata updates.

Transactional NTFS is deprecated and may be absent; callers must fail closed
on unsupported filesystems or runtimes. No unguarded fallback is provided.
"""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
from ctypes import wintypes

from _plan_guards import RigsmithError, _windows_handle_info


class WindowsTransaction:
    def __init__(self) -> None:
        if os.name != "nt":
            raise RigsmithError("Windows filesystem transactions are unavailable")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.ktm = ctypes.WinDLL("ktmw32", use_last_error=True)
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.ktm.CreateTransaction.argtypes = [wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD,
                                               wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPWSTR]
        self.ktm.CreateTransaction.restype = wintypes.HANDLE
        for name in ("CommitTransaction", "RollbackTransaction"):
            function = getattr(self.ktm, name)
            function.argtypes = [wintypes.HANDLE]
            function.restype = wintypes.BOOL
        self.kernel.CreateFileTransactedW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE,
            wintypes.LPVOID, wintypes.LPVOID]
        self.kernel.CreateFileTransactedW.restype = wintypes.HANDLE
        self.kernel.MoveFileTransactedW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID,
                                                    wintypes.LPVOID, wintypes.DWORD, wintypes.HANDLE]
        self.kernel.MoveFileTransactedW.restype = wintypes.BOOL
        self.kernel.DeleteFileTransactedW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE]
        self.kernel.DeleteFileTransactedW.restype = wintypes.BOOL
        self.kernel.RemoveDirectoryTransactedW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE]
        self.kernel.RemoveDirectoryTransactedW.restype = wintypes.BOOL
        self.handle = self.ktm.CreateTransaction(None, None, 0, 0, 0, 0, None)
        if self.handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.committed = False
        self.rolled_back = False

    def __enter__(self) -> WindowsTransaction:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        try:
            if not self.committed and not self.rolled_back:
                self.rollback()
        finally:
            self.kernel.CloseHandle(self.handle)

    def _open(self, path: Path, disposition: int) -> tuple[int, tuple[int, int, int]]:
        handle = self.kernel.CreateFileTransactedW(str(path), 0xC0010080, 7, None, disposition,
                                                   0x00200080, None, self.handle, None, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            attributes, _, links, identity = _windows_handle_info(handle)
            if attributes & (0x10 | 0x400) or links != 1:
                raise RigsmithError("transactional file is not a safe regular file")
            return handle, identity
        except Exception:
            self.kernel.CloseHandle(handle)
            raise

    def read_for_update(self, path: Path) -> tuple[bytes, tuple[int, int, int]]:
        import msvcrt

        handle, identity = self._open(path, 3)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except Exception:
            self.kernel.CloseHandle(handle)
            raise
        with os.fdopen(descriptor, "r+b") as file:
            return file.read(), identity

    def write_new(self, path: Path, data: bytes) -> tuple[int, int, int]:
        import msvcrt

        handle, identity = self._open(path, 1)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except Exception:
            self.kernel.CloseHandle(handle)
            raise
        with os.fdopen(descriptor, "w+b") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        return identity

    def replace(self, staged: Path, destination: Path) -> None:
        if not self.kernel.MoveFileTransactedW(str(staged), str(destination), None, None, 1, self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def lock_directory(self, path: Path) -> tuple[int, int, int]:
        handle = self.kernel.CreateFileTransactedW(str(path), 0x00100082, 7, None, 3,
                                                   0x02200000, None, self.handle, None, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            attributes, _, _, identity = _windows_handle_info(handle)
            if not attributes & 0x10 or attributes & 0x400:
                raise RigsmithError("transactional directory is unsafe")
            return identity
        finally:
            self.kernel.CloseHandle(handle)

    def delete_file(self, path: Path) -> None:
        if not self.kernel.DeleteFileTransactedW(str(path), self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def remove_directory(self, path: Path) -> None:
        if not self.kernel.RemoveDirectoryTransactedW(str(path), self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def commit(self) -> None:
        if not self.ktm.CommitTransaction(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())
        self.committed = True

    def rollback(self) -> None:
        if not self.ktm.RollbackTransaction(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())
        self.rolled_back = True
