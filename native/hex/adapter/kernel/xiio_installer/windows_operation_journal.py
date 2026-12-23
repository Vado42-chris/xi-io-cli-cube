"""Handle-bound Windows custody for the Installer's append-only journal."""
from __future__ import annotations

import ctypes as c
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path, PureWindowsPath

from .windows_file_custody import WindowsFileCustodyError, _apis, _current_sid, _private_security

_MAX_BYTES = 4 * 1024 * 1024
_INVALID_HANDLE = c.c_void_p(-1).value
_READ_ATTRIBUTES = 0x80
_READ_CONTROL = 0x00020000
_SHARE_WITHOUT_DELETE = 0x3
_OPEN_EXISTING = 3
_CREATE_NEW = 1
_OPEN_NO_REPARSE = 0x00200000
_BACKUP_SEMANTICS = 0x02000000


def _refuse(reason: str):
    raise WindowsFileCustodyError(f"WINDOWS_JOURNAL_{reason}")


def _validate_coordinate(path: Path) -> None:
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":"
            or path.is_reserved() or len(path.parts) < 3):
        _refuse("COORDINATE_INVALID")
    if any(part in {".", ".."} or ":" in part or part.endswith((".", " "))
           or PureWindowsPath(part).is_reserved() for part in path.parts[1:]):
        _refuse("COORDINATE_INVALID")


@contextmanager
def _security_attributes(k, a, w):
    convert = a.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.POINTER(w.DWORD)]
    convert.restype = w.BOOL
    class SecurityAttributes(c.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]
    current = _current_sid(k, a, w)
    descriptor = c.c_void_p()
    sddl = f"O:{current}D:P(A;;FA;;;{current})(A;;FA;;;SY)(A;;FA;;;BA)"
    if not convert(sddl, 1, c.byref(descriptor), None):
        _refuse("SECURITY_CREATE_FAILED")
    try:
        yield SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
    finally:
        k.LocalFree(descriptor)


def _check_handle(path, handle, k, a, w, *, directory=False, private=False):
    attrs = (w.DWORD * 2)()
    if not k.GetFileInformationByHandleEx(handle, 9, attrs, c.sizeof(attrs)):
        _refuse("ATTRIBUTES_UNAVAILABLE")
    if attrs[0] & 0x400 or bool(attrs[0] & 0x10) != directory or k.GetFileType(handle) != 1:
        _refuse("REPARSE_OR_TYPE_REFUSED")
    final = c.create_unicode_buffer(32768)
    n = k.GetFinalPathNameByHandleW(handle, final, len(final), 0)
    if not 0 < n < len(final):
        _refuse("FINAL_PATH_UNAVAILABLE")
    if os.path.normcase(final.value.removeprefix("\\\\?\\")) != os.path.normcase(str(path)):
        _refuse("FINAL_PATH_MISMATCH")
    if private:
        _private_security(handle, k, a, w)
    if not directory:
        class FileStandardInfo(c.Structure):
            _fields_ = [("allocation_size", c.c_longlong), ("end_of_file", c.c_longlong),
                        ("links", w.DWORD), ("delete_pending", c.c_ubyte), ("directory", c.c_ubyte)]
        info = FileStandardInfo()
        if not k.GetFileInformationByHandleEx(handle, 1, c.byref(info), c.sizeof(info)):
            _refuse("LINK_COUNT_UNAVAILABLE")
        if info.links != 1 or info.delete_pending:
            _refuse("LINK_REFUSED")
        # FileStreamInfo (7) inventories streams on this same locked handle.
        # A single unnamed NTFS data stream is the only admitted representation.
        streams = (c.c_longlong * 512)()
        if not k.GetFileInformationByHandleEx(handle, 7, streams, c.sizeof(streams)):
            _refuse("STREAM_INVENTORY_UNAVAILABLE")
        raw = c.string_at(streams, c.sizeof(streams))
        offset = int.from_bytes(raw[:4], "little")
        count = int.from_bytes(raw[4:8], "little")
        unnamed = "::$DATA".encode("utf-16-le")
        if offset != 0 or count != len(unnamed) or raw[24:24 + count] != unnamed:
            _refuse("ALTERNATE_STREAM_REFUSED")


def _open_failed(handle) -> bool:
    return handle is None or handle == _INVALID_HANDLE


@contextmanager
def _journal_handle(path: Path, *, append=False, create=False):
    import msvcrt
    _validate_coordinate(path)
    k, a, w = _apis()
    directory_create = k.CreateDirectoryW
    directory_create.argtypes, directory_create.restype = [w.LPCWSTR, c.c_void_p], w.BOOL

    # Hold every ancestor without delete sharing until the journal handle closes.
    # This prevents a checked ancestor from being renamed or swapped at open.
    with ExitStack() as stack:
        for parent in reversed(path.parents):
            private = parent == path.parent
            desired = _READ_ATTRIBUTES | (_READ_CONTROL if private else 0)
            args = (str(parent), desired, _SHARE_WITHOUT_DELETE, None, _OPEN_EXISTING,
                    _OPEN_NO_REPARSE | _BACKUP_SEMANTICS, None)
            handle = k.CreateFileW(*args)
            if _open_failed(handle) and create and c.get_last_error() in {2, 3}:
                with _security_attributes(k, a, w) as security:
                    if not directory_create(str(parent), c.byref(security)) and c.get_last_error() != 183:
                        _refuse("DIRECTORY_CREATE_FAILED")
                handle = k.CreateFileW(*args)
            if _open_failed(handle):
                _refuse("DIRECTORY_OPEN_FAILED")
            stack.callback(k.CloseHandle, handle)
            _check_handle(parent, handle, k, a, w, directory=True, private=private)

        access = 0x80000000 | (0x40000000 if append else 0)
        share = 0 if append else 1
        if create:
            with _security_attributes(k, a, w) as security:
                handle = k.CreateFileW(str(path), access, share, c.byref(security),
                                       _CREATE_NEW, _OPEN_NO_REPARSE, None)
        else:
            handle = k.CreateFileW(str(path), access, share, None, _OPEN_EXISTING, _OPEN_NO_REPARSE, None)
        if _open_failed(handle):
            _refuse("EXCLUSIVE_CREATE_FAILED" if create else "FILE_OPEN_FAILED")
        try:
            _check_handle(path, handle, k, a, w, private=True)
            fd = msvcrt.open_osfhandle(handle, (os.O_RDWR if append else os.O_RDONLY) | os.O_BINARY)
            handle = None   # descriptor now owns the native file handle
            with os.fdopen(fd, "r+b" if append else "rb") as stream:
                yield stream
        finally:
            if handle is not None:
                k.CloseHandle(handle)


def read_private_journal(path: Path) -> bytes:
    with _journal_handle(path) as stream:
        body = stream.read(_MAX_BYTES + 1)
        if not body or len(body) > _MAX_BYTES:
            _refuse("FILE_SIZE_INVALID")
        return body


def append_private_journal(path: Path, body: bytes, *, create: bool, validate_previous) -> None:
    if not body or len(body) > _MAX_BYTES:
        _refuse("FILE_SIZE_INVALID")
    with _journal_handle(path, append=True, create=create) as stream:
        previous = stream.read(_MAX_BYTES + 1)
        if len(previous) + len(body) > _MAX_BYTES:
            _refuse("FILE_SIZE_INVALID")
        validate_previous(previous)
        # Read, validation and append all share one exclusive native handle.
        stream.seek(0, os.SEEK_END)
        if stream.write(body) != len(body):
            _refuse("SHORT_WRITE")
        stream.flush()
        os.fsync(stream.fileno())
