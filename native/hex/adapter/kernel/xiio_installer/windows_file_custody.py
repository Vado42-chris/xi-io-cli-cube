"""Windows installed file custody. No POSIX permission emulation or effect grants.

Receipts are opened as regular local files without final-component reparse
following. The same handle supplies the security descriptor and bytes. Content
exports only prove the explicitly declared WINDOWS_CONTENT_ONLY semantics.
"""
from __future__ import annotations

import ctypes as c
import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path


WINDOWS_PRIVATE_RECEIPT_MAX_BYTES = 4 * 1024 * 1024
# The immutable payload maximum is the existing native origin aggregate.
WINDOWS_IMMUTABLE_PAYLOAD_MAX_BYTES = 32 * 1024 * 1024


class WindowsFileCustodyError(RuntimeError):
    pass


def _fail(code: str):
    raise WindowsFileCustodyError(code)


def _regular_coordinate(path: Path) -> Path:
    # A bare root-relative path, UNC/device namespace, or traversal must not
    # become an installed export through the process's implicit current drive.
    if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':' or '..' in path.parts:
        _fail('WINDOWS_CUSTODY_COORDINATE_INVALID')
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except OSError:
            _fail('WINDOWS_CUSTODY_FILE_UNAVAILABLE')
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            _fail('WINDOWS_CUSTODY_REPARSE_REFUSED')
    if not path.is_file():
        _fail('WINDOWS_CUSTODY_NOT_REGULAR')
    return path


def _apis():
    if os.name != 'nt':
        _fail('WINDOWS_CUSTODY_WRONG_PLATFORM')
    from ctypes import wintypes as w
    k = c.WinDLL('kernel32', use_last_error=True)
    a = c.WinDLL('advapi32', use_last_error=True)
    p = c.c_void_p
    def bind(lib, name, args, result):
        f = getattr(lib, name)
        f.argtypes, f.restype = args, result
        return f
    bind(k, 'CreateFileW', [w.LPCWSTR,w.DWORD,w.DWORD,p,w.DWORD,w.DWORD,w.HANDLE], w.HANDLE)
    bind(k, 'GetFileInformationByHandleEx', [w.HANDLE,c.c_int,p,w.DWORD], w.BOOL)
    bind(k, 'GetFileType', [w.HANDLE], w.DWORD)
    bind(k, 'GetFinalPathNameByHandleW', [w.HANDLE,w.LPWSTR,w.DWORD,w.DWORD], w.DWORD)
    bind(k, 'CloseHandle', [w.HANDLE], w.BOOL)
    bind(k, 'LocalFree', [p], p)
    bind(k, 'GetCurrentProcess', [], w.HANDLE)
    bind(a, 'OpenProcessToken', [w.HANDLE,w.DWORD,c.POINTER(w.HANDLE)], w.BOOL)
    bind(a, 'GetTokenInformation', [w.HANDLE,c.c_int,p,w.DWORD,c.POINTER(w.DWORD)], w.BOOL)
    bind(a, 'GetSecurityInfo', [w.HANDLE,c.c_int,w.DWORD,c.POINTER(p),c.POINTER(p),c.POINTER(p),c.POINTER(p),c.POINTER(p)], w.DWORD)
    bind(a, 'GetAclInformation', [p,p,w.DWORD,c.c_int], w.BOOL)
    bind(a, 'GetAce', [p,w.DWORD,c.POINTER(p)], w.BOOL)
    bind(a, 'IsValidSid', [p], w.BOOL)
    bind(a, 'ConvertSidToStringSidW', [p,c.POINTER(p)], w.BOOL)
    return k, a, w


def _sid_text(k, a, sid):
    result = c.c_void_p()
    if not sid or not a.IsValidSid(sid) or not a.ConvertSidToStringSidW(sid, c.byref(result)):
        _fail('WINDOWS_CUSTODY_SID_INVALID')
    try:
        return c.wstring_at(result)
    finally:
        k.LocalFree(result)


def _current_sid(k, a, w):
    token = w.HANDLE()
    if not a.OpenProcessToken(k.GetCurrentProcess(), 0x0008, c.byref(token)):
        _fail('WINDOWS_CUSTODY_CURRENT_USER_UNAVAILABLE')
    try:
        needed = w.DWORD()
        a.GetTokenInformation(token, 1, None, 0, c.byref(needed))
        if not 0 < needed.value <= 65536:
            _fail('WINDOWS_CUSTODY_CURRENT_USER_UNAVAILABLE')
        buffer = c.create_string_buffer(needed.value)
        if not a.GetTokenInformation(token, 1, buffer, needed, c.byref(needed)):
            _fail('WINDOWS_CUSTODY_CURRENT_USER_UNAVAILABLE')
        sid = c.cast(buffer, c.POINTER(c.c_void_p))[0]
        return _sid_text(k, a, sid)
    finally:
        k.CloseHandle(token)


def _private_security(handle, k, a, w):
    """Conservative owner-only read policy (SYSTEM/admin are OS-root equivalents)."""
    owner, dacl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
    status = a.GetSecurityInfo(handle, 1, 0x1 | 0x4, c.byref(owner), None, c.byref(dacl), None, c.byref(descriptor))
    if status != 0 or not descriptor.value:
        _fail('WINDOWS_CUSTODY_SECURITY_UNAVAILABLE')
    try:
        current = _current_sid(k, a, w)
        if _sid_text(k, a, owner) != current:
            _fail('WINDOWS_CUSTODY_OWNER_MISMATCH')
        if not dacl.value:
            _fail('WINDOWS_CUSTODY_NULL_ACL')
        allowed = {current, 'S-1-5-18', 'S-1-5-32-544'}
        acl = (w.DWORD * 3)()
        if not a.GetAclInformation(dacl, acl, c.sizeof(acl), 2):
            _fail('WINDOWS_CUSTODY_ACL_UNAVAILABLE')
        for i in range(acl[0]):
            ace = c.c_void_p()
            if not a.GetAce(dacl, i, c.byref(ace)) or not ace.value:
                _fail('WINDOWS_CUSTODY_ACE_INVALID')
            # ACCESS_ALLOWED_ACE and ACCESS_DENIED_ACE have HEADER/MASK/SID.
            # Object/callback or any unknown ACE type is not silently admitted.
            header = c.string_at(ace, 4)
            if header[0] not in (0, 1) or int.from_bytes(header[2:4], 'little') < 16:
                _fail('WINDOWS_CUSTODY_ACE_UNSUPPORTED')
            if header[0] == 0 and _sid_text(k, a, ace.value + 8) not in allowed:
                _fail('WINDOWS_CUSTODY_ACL_UNSAFE')
    finally:
        k.LocalFree(descriptor)


@contextmanager
def _open_file(path: Path, *, private: bool):
    import msvcrt
    path = _regular_coordinate(path)
    k, a, w = _apis()
    # Hold a share-read-only handle until checking and reading are both complete.
    # No write or delete sharing; OPEN_REPARSE_POINT prevents final link following.
    handle = k.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle is None or handle == c.c_void_p(-1).value:
        _fail('WINDOWS_CUSTODY_OPEN_FAILED')
    try:
        attribute_tag = (w.DWORD * 2)()
        if not k.GetFileInformationByHandleEx(handle, 9, attribute_tag, c.sizeof(attribute_tag)):
            _fail('WINDOWS_CUSTODY_ATTRIBUTE_UNAVAILABLE')
        if attribute_tag[0] & (0x10 | 0x400) or k.GetFileType(handle) != 1:
            _fail('WINDOWS_CUSTODY_NOT_REGULAR')
        final = c.create_unicode_buffer(32768)
        n = k.GetFinalPathNameByHandleW(handle, final, len(final), 0)
        if not 0 < n < len(final):
            _fail('WINDOWS_CUSTODY_FINAL_PATH_UNAVAILABLE')
        actual = final.value.removeprefix('\\\\?\\')
        if os.path.normcase(actual) != os.path.normcase(str(path)):
            _fail('WINDOWS_CUSTODY_FINAL_PATH_MISMATCH')
        if private:
            _private_security(handle, k, a, w)
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        handle = None  # ownership transferred to file descriptor
        with os.fdopen(fd, 'rb') as stream:
            yield stream
    finally:
        if handle is not None:
            k.CloseHandle(handle)


def read_windows_private_receipt(path: Path, max_bytes: int = WINDOWS_PRIVATE_RECEIPT_MAX_BYTES) -> bytes:
    with _open_file(path, private=True) as stream:
        body = stream.read(max_bytes + 1)
        if not body or len(body) > max_bytes:
            _fail('WINDOWS_CUSTODY_RECEIPT_SIZE_INVALID')
        return body


def hash_windows_content(path: Path) -> str:
    with _open_file(path, private=False) as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
        return digest.hexdigest()


def write_windows_private_receipt(path: Path, body: bytes) -> None:
    """Create a new private metadata receipt exclusively, within 4 MiB."""
    _write_windows_private_file(path,body)


def _write_windows_private_file(path: Path, body: bytes, *, immutable_mode=None) -> str | None:
    """Exclusive native writer shared by metadata and sealed payloads."""
    import msvcrt
    if immutable_mode is None:
        if not body or len(body)>WINDOWS_PRIVATE_RECEIPT_MAX_BYTES:
            _fail('WINDOWS_CUSTODY_RECEIPT_SIZE_INVALID')
    else:
        if immutable_mode not in (0o400,0o500):
            _fail("WINDOWS_CUSTODY_IMMUTABLE_MODE_INVALID")
        if not body or len(body)>WINDOWS_IMMUTABLE_PAYLOAD_MAX_BYTES:
            _fail("WINDOWS_CUSTODY_IMMUTABLE_PAYLOAD_SIZE_INVALID")
    if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':' or '..' in path.parts:
        _fail('WINDOWS_CUSTODY_COORDINATE_INVALID')
    for parent in path.parents:
        info = parent.lstat()
        if not parent.is_dir() or getattr(info,'st_file_attributes',0) & 0x400:
            _fail('WINDOWS_CUSTODY_REPARSE_REFUSED')
    k, a, w = _apis()
    convert = a.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [w.LPCWSTR,w.DWORD,c.POINTER(c.c_void_p),c.POINTER(w.DWORD)]
    convert.restype = w.BOOL
    class SecurityAttributes(c.Structure):
        _fields_ = [('length',w.DWORD),('descriptor',c.c_void_p),('inherit',w.BOOL)]
    sid = _current_sid(k,a,w)
    descriptor = c.c_void_p()
    sddl = f'O:{sid}D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)'
    if not convert(sddl,1,c.byref(descriptor),None):
        _fail('WINDOWS_CUSTODY_SECURITY_CREATE_FAILED')
    try:
        sa = SecurityAttributes(c.sizeof(SecurityAttributes),descriptor,False)
        handle = k.CreateFileW(str(path),0x40000000 | (0x40000 if immutable_mode is not None else 0),0,c.byref(sa),1,0x00200000,None)
    finally:
        k.LocalFree(descriptor)
    if handle is None or handle == c.c_void_p(-1).value:
        _fail('WINDOWS_CUSTODY_CREATE_FAILED')
    try:
        fd = msvcrt.open_osfhandle(handle,os.O_WRONLY | os.O_BINARY)
        handle = None
        with os.fdopen(fd,'wb') as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
            identity = None
            if immutable_mode is not None:
                seal_held_windows_immutable_runtime(out,immutable_mode)
                identity=windows_held_file_identity(out)
    finally:
        if handle is not None:
            k.CloseHandle(handle)
    if immutable_mode is None:
        if read_windows_private_receipt(path) != body:
            _fail('WINDOWS_CUSTODY_RECEIPT_READBACK_MISMATCH')
    else:
        # Large payload bytes are not metadata. Reopen the sealed file
        # through the held ACL verifier and stream its exact digest/identity.
        actual=observe_windows_bound_file(path,immutable_mode=immutable_mode)
        if not identity or actual!={"file_id":identity,"size":len(body),"sha256":hashlib.sha256(body).hexdigest()}:
            _fail("WINDOWS_CUSTODY_IMMUTABLE_PAYLOAD_READBACK_MISMATCH")
    return identity


@contextmanager
def hold_windows_private_receipt_parent(path: Path, approved_root: Path):
    """Hold every ancestor without delete sharing; check custody from approved root."""
    from contextlib import ExitStack

    path, approved_root = Path(path), Path(approved_root)
    if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ':'
            or '..' in path.parts or ':' in path.name
            or not approved_root.is_absolute() or not path.parent.is_relative_to(approved_root)):
        _fail("WINDOWS_CUSTODY_COORDINATE_INVALID")
    k, a, w = _apis()
    with ExitStack() as stack:
        for parent in reversed(path.parents):
            protected = parent.is_relative_to(approved_root)
            access = 0x80 | (0x20000 if protected else 0)
            h = k.CreateFileW(str(parent), access, 3, None, 3, 0x02200000, None)
            if h is None or h == c.c_void_p(-1).value:
                _fail("WINDOWS_CUSTODY_PARENT_OPEN_FAILED")
            stack.callback(k.CloseHandle, h)
            tag = (w.DWORD * 2)()
            if not k.GetFileInformationByHandleEx(h, 9, tag, c.sizeof(tag)) or tag[0] & 0x400 or not tag[0] & 0x10:
                _fail("WINDOWS_CUSTODY_PARENT_REPARSE_REFUSED")
            final = c.create_unicode_buffer(32768)
            n = k.GetFinalPathNameByHandleW(h, final, len(final), 0)
            if not 0 < n < len(final) or os.path.normcase(final.value.removeprefix('\\\\?\\')) != os.path.normcase(str(parent)):
                _fail("WINDOWS_CUSTODY_PARENT_IDENTITY_MISMATCH")
            if protected:
                _private_security(h, k, a, w)
        yield h


def publish_windows_private_receipt(path: Path, body: bytes, *, approved_root: Path,
                                    capture_native_file_identity: bool=False) -> str | None:
    """Stage, flush and publish a private receipt via Win32 no-clobber rename."""
    import uuid

    path = Path(path)
    with hold_windows_private_receipt_parent(path, approved_root):
        staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.pending")
        write_windows_private_receipt(staged, body)
        k, a, w = _apis()
        # SOURCE opened with delete access; exclude all concurrent write/delete.
        h = k.CreateFileW(str(staged), 0x80010000, 1, None, 3, 0x00200000, None)
        if h is None or h == c.c_void_p(-1).value:
            _fail("WINDOWS_CUSTODY_RECEIPT_STAGING_LOST")
        try:
            _private_security(h, k, a, w)
            attrs = (w.DWORD * 2)()
            if not k.GetFileInformationByHandleEx(h, 9, attrs, c.sizeof(attrs)) or attrs[0] & 0x410:
                _fail("WINDOWS_CUSTODY_RECEIPT_STAGING_MISMATCH")
            read = k.ReadFile
            read.argtypes = [w.HANDLE, c.c_void_p, w.DWORD, c.POINTER(w.DWORD), c.c_void_p]
            read.restype = w.BOOL
            buf = c.create_string_buffer(len(body) + 1)
            count = w.DWORD()
            if not read(h, buf, len(buf), c.byref(count), None) or buf.raw[:count.value] != body:
                _fail("WINDOWS_CUSTODY_RECEIPT_STAGING_MISMATCH")
            published_identity = _held_windows_file_identity(h) if capture_native_file_identity else None
            _rename_held_file_noclobber(h,path,k,w)
        finally:
            k.CloseHandle(h)
        if read_windows_private_receipt(path) != body:
            _fail("WINDOWS_CUSTODY_RECEIPT_PUBLISH_UNCONFIRMED")
        return published_identity


def windows_held_file_identity(stream) -> str:
    """Stable Win32 volume/file identity of this exact held regular stream."""
    import msvcrt
    return _held_windows_file_identity(msvcrt.get_osfhandle(stream.fileno()))


def _held_windows_file_identity(h) -> str:
    k, _, w = _apis()
    class Info(c.Structure):
        _fields_ = [("attributes",w.DWORD),("created",w.FILETIME),("accessed",w.FILETIME),("written",w.FILETIME),
                    ("serial",w.DWORD),("size_high",w.DWORD),("size_low",w.DWORD),("links",w.DWORD),
                    ("index_high",w.DWORD),("index_low",w.DWORD)]
    info = Info()
    get = k.GetFileInformationByHandle
    get.argtypes = [w.HANDLE,c.POINTER(Info)]
    get.restype = w.BOOL
    if not get(h,c.byref(info)) or info.attributes & 0x410 or info.links != 1:
        _fail("WINDOWS_CUSTODY_REGULAR_FILE_ID_REQUIRED")
    query = k.GetFileInformationByHandleEx
    for size in (8192, 65536, 1048576):
        buf = c.create_string_buffer(size)
        if query(h,7,buf,size):
            break
        if c.get_last_error() not in (122,234):
            _fail("WINDOWS_CUSTODY_STREAM_ENUMERATION_FAILED")
    else:
        _fail("WINDOWS_CUSTODY_STREAM_ENUMERATION_FAILED")
    payload = buf.raw
    next_offset=int.from_bytes(payload[0:4],"little")
    name_len=int.from_bytes(payload[4:8],"little")
    if next_offset or name_len!=len("::$DATA".encode("utf-16-le")) or payload[24:24+name_len]!="::$DATA".encode("utf-16-le"):
        _fail("WINDOWS_CUSTODY_UNEXPECTED_DATA_STREAM")
    return f"{info.serial:08x}:{info.index_high:08x}{info.index_low:08x}"


def _immutable_runtime_acl(mode, sid):
    if mode not in (0o400, 0o500):
        _fail("WINDOWS_CUSTODY_IMMUTABLE_MODE_INVALID")
    deny = 0x116 | (0x20 if mode == 0o400 else 0)
    allowed = 0x120089 | (0x20 if mode == 0o500 else 0)
    rows = [(1, deny, sid), (0, allowed, sid), (0, 0x1f01ff, "S-1-5-18"), (0, 0x1f01ff, "S-1-5-32-544")]
    return deny, allowed, rows


def _immutable_runtime_security(handle, k, a, w, mode):
    _private_security(handle, k, a, w)
    sid = _current_sid(k, a, w)
    _, _, expected = _immutable_runtime_acl(mode, sid)
    owner, dacl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
    if a.GetSecurityInfo(handle, 1, 0x1 | 0x4, c.byref(owner), None, c.byref(dacl), None, c.byref(descriptor)) or not descriptor.value:
        _fail("WINDOWS_CUSTODY_IMMUTABLE_SECURITY_UNAVAILABLE")
    try:
        control = w.WORD(); revision = w.DWORD()
        get = a.GetSecurityDescriptorControl
        get.argtypes = [c.c_void_p,c.POINTER(w.WORD),c.POINTER(w.DWORD)]
        get.restype = w.BOOL
        if not get(descriptor,c.byref(control),c.byref(revision)) or not control.value & 0x1000:
            _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_UNPROTECTED")
        info = (w.DWORD*3)()
        if not dacl.value or not a.GetAclInformation(dacl,info,c.sizeof(info),2) or info[0]!=len(expected):
            _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_MISMATCH")
        observed=[]
        for i in range(info[0]):
            ace=c.c_void_p()
            if not a.GetAce(dacl,i,c.byref(ace)) or not ace.value:
                _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_MISMATCH")
            header=c.string_at(ace,4)
            if header[0] not in (0,1) or header[1]!=0 or int.from_bytes(header[2:4],"little")<16:
                _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_MISMATCH")
            observed.append((header[0],int.from_bytes(c.string_at(ace.value+4,4),"little"),_sid_text(k,a,ace.value+8)))
        if observed!=expected or _sid_text(k,a,owner)!=sid:
            _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_MISMATCH")
    finally:
        k.LocalFree(descriptor)


def seal_held_windows_immutable_runtime(stream, mode):
    """Seal an exclusively created review file before its first writer closes."""
    import msvcrt
    k,a,w=_apis()
    h=msvcrt.get_osfhandle(stream.fileno())
    _private_security(h,k,a,w)
    _held_windows_file_identity(h)
    sid=_current_sid(k,a,w)
    deny,allowed,_=_immutable_runtime_acl(mode,sid)
    sddl=f"D:P(D;;0x{deny:x};;;{sid})(A;;0x{allowed:x};;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)"
    descriptor=c.c_void_p()
    convert=a.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes=[w.LPCWSTR,w.DWORD,c.POINTER(c.c_void_p),c.POINTER(w.DWORD)];convert.restype=w.BOOL
    if not convert(sddl,1,c.byref(descriptor),None):
        _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_CREATE_FAILED")
    try:
        present=w.BOOL();defaulted=w.BOOL();dacl=c.c_void_p()
        get=a.GetSecurityDescriptorDacl
        get.argtypes=[c.c_void_p,c.POINTER(w.BOOL),c.POINTER(c.c_void_p),c.POINTER(w.BOOL)];get.restype=w.BOOL
        if not get(descriptor,c.byref(present),c.byref(dacl),c.byref(defaulted)) or not present.value or not dacl.value:
            _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_CREATE_FAILED")
        set_security=a.SetSecurityInfo
        set_security.argtypes=[w.HANDLE,c.c_int,w.DWORD,c.c_void_p,c.c_void_p,c.c_void_p,c.c_void_p];set_security.restype=w.DWORD
        if set_security(h,1,0x80000004,None,None,dacl,None):
            _fail("WINDOWS_CUSTODY_IMMUTABLE_ACL_SET_FAILED")
    finally:
        k.LocalFree(descriptor)
    _immutable_runtime_security(h,k,a,w,mode)

def observe_windows_bound_file(path: Path, *, immutable_mode=None):
    """Observe file ID, size, bytes and optional exact private runtime ACL on one handle."""
    with _open_file(path, private=immutable_mode is not None) as stream:
        if immutable_mode is not None:
            import msvcrt
            k,a,w=_apis()
            _immutable_runtime_security(msvcrt.get_osfhandle(stream.fileno()),k,a,w,immutable_mode)
        identity = windows_held_file_identity(stream)
        digest = hashlib.sha256()
        size = 0
        for chunk in iter(lambda: stream.read(1024*1024),b''):
            digest.update(chunk)
            size += len(chunk)
        return {"file_id":identity,"size":size,"sha256":digest.hexdigest()}


def publish_windows_immutable_payload(path: Path, body: bytes, *, approved_root: Path, mode: int) -> str:
    """No-clobber create under a held parent, seal before first writer closes."""
    if mode not in (0o400,0o500):
        _fail("WINDOWS_CUSTODY_IMMUTABLE_MODE_INVALID")
    with hold_windows_private_receipt_parent(path,approved_root):
        identity=_write_windows_private_file(path,body,immutable_mode=mode)
        actual=observe_windows_bound_file(path,immutable_mode=mode)
        if not identity or actual!={"file_id":identity,"size":len(body),"sha256":hashlib.sha256(body).hexdigest()}:
            _fail("WINDOWS_CUSTODY_IMMUTABLE_PAYLOAD_READBACK_MISMATCH")
        return identity


def windows_held_directory_identity(h) -> str:
    k, _, w = _apis()
    class Info(c.Structure):
        _fields_ = [("attributes",w.DWORD),("created",w.FILETIME),("accessed",w.FILETIME),("written",w.FILETIME),
                    ("serial",w.DWORD),("size_high",w.DWORD),("size_low",w.DWORD),("links",w.DWORD),
                    ("index_high",w.DWORD),("index_low",w.DWORD)]
    info = Info()
    get = k.GetFileInformationByHandle
    get.argtypes = [w.HANDLE,c.POINTER(Info)]
    get.restype = w.BOOL
    if not get(h,c.byref(info)) or info.attributes & 0x400 or not info.attributes & 0x10:
        _fail("WINDOWS_CUSTODY_DIRECTORY_ID_REQUIRED")
    return f"{info.serial:08x}:{info.index_high:08x}{info.index_low:08x}"


def require_windows_ntfs_volume(root: Path) -> None:
    k, _, w = _apis()
    query=k.GetVolumeInformationW
    pdw=c.POINTER(w.DWORD)
    query.argtypes=[w.LPCWSTR,w.LPWSTR,w.DWORD,pdw,pdw,pdw,w.LPWSTR,w.DWORD]
    query.restype=w.BOOL
    buffer=c.create_unicode_buffer(32)
    if not query(root.anchor,None,0,None,None,None,buffer,len(buffer)) or buffer.value.upper()!="NTFS":
        _fail("WINDOWS_CUSTODY_NTFS_REQUIRED")


def _rename_held_file_noclobber(handle, target: Path, k, w) -> None:
    identity=_held_windows_file_identity(handle)
    class Rename(c.Structure):
        _fields_=[("replace",w.BOOL),("root",w.HANDLE),("length",w.DWORD),("name",w.WCHAR*1)]
    payload=str(target).encode("utf-16-le")
    off=Rename.name.offset
    buf=c.create_string_buffer(max(c.sizeof(Rename),off+len(payload)+2))
    row=Rename.from_buffer(buf); row.replace=0;row.root=None;row.length=len(payload)
    c.memmove(c.addressof(buf)+off,payload,len(payload))
    move=k.SetFileInformationByHandle
    move.argtypes=[w.HANDLE,c.c_int,c.c_void_p,w.DWORD]
    move.restype=w.BOOL
    if not move(handle,3,buf,len(buf)):
        _fail("WINDOWS_CUSTODY_ATOMIC_NO_CLOBBER_REFUSED")
    # Share DELETE for our own held handle; write/delete by someone else
    # remain excluded by the original open until the operation finishes.
    current=k.CreateFileW(str(target),0x80000000,5,None,3,0x00200000,None)
    if current is None or current==c.c_void_p(-1).value:
        _fail("WINDOWS_CUSTODY_ATOMIC_MOVE_UNCONFIRMED")
    try:
        if _held_windows_file_identity(current)!=identity:
            _fail("WINDOWS_CUSTODY_ATOMIC_MOVE_UNCONFIRMED")
    finally:k.CloseHandle(current)


def create_windows_private_directory(path: Path, *, approved_root: Path) -> None:
    path=Path(path)
    with hold_windows_private_receipt_parent(path,approved_root):
        k,a,w=_apis()
        converter=a.ConvertStringSecurityDescriptorToSecurityDescriptorW
        converter.argtypes=[w.LPCWSTR,w.DWORD,c.POINTER(c.c_void_p),c.POINTER(w.DWORD)]
        converter.restype=w.BOOL
        class Attributes(c.Structure):
            _fields_=[("length",w.DWORD),("descriptor",c.c_void_p),("inherit",w.BOOL)]
        create=k.CreateDirectoryW
        create.argtypes=[w.LPCWSTR,c.POINTER(Attributes)];create.restype=w.BOOL
        sid=_current_sid(k,a,w);descriptor=c.c_void_p()
        sddl=f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
        if not converter(sddl,1,c.byref(descriptor),None):
            _fail("WINDOWS_CUSTODY_SECURITY_CREATE_FAILED")
        try:
            attributes=Attributes(c.sizeof(Attributes),descriptor,False)
            if not create(str(path),c.byref(attributes)):
                _fail("WINDOWS_CUSTODY_DIRECTORY_CREATE_REFUSED")
        finally:k.LocalFree(descriptor)
