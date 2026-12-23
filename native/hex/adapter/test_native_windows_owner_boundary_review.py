import unittest
import os
import tempfile
import ctypes as c
from pathlib import Path
from types import SimpleNamespace
import permission_profile as p
import service_profile as s
import server_profile as h

# Exact test-only directory helper from accepted Installer #58 existing-dependency test.
from xiio_installer.windows_file_custody import _apis, _current_sid

def create_private_directory(path):
    k,a,w=_apis()
    convert=a.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes=[w.LPCWSTR,w.DWORD,c.POINTER(c.c_void_p),c.POINTER(w.DWORD)]
    convert.restype=w.BOOL
    class Attributes(c.Structure):
        _fields_=[("length",w.DWORD),("descriptor",c.c_void_p),("inherit",w.BOOL)]
    create=k.CreateDirectoryW
    create.argtypes=[w.LPCWSTR,c.POINTER(Attributes)]
    create.restype=w.BOOL
    sid=_current_sid(k,a,w);descriptor=c.c_void_p()
    sddl=f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    if not convert(sddl,1,c.byref(descriptor),None):
        raise c.WinError(c.get_last_error())
    try:
        attributes=Attributes(c.sizeof(Attributes),descriptor,False)
        if not create(str(path),c.byref(attributes)):
            raise c.WinError(c.get_last_error())
    finally:
        k.LocalFree(descriptor)

@unittest.skipUnless(os.name == "nt", "native Windows boundary")
class Native(unittest.TestCase):
    def test_compile_is_portable(self):
        profile = p.compile_profile()
        self.assertEqual(p.require_capability(profile, "install_files"), profile)
        with self.assertRaisesRegex(ValueError, "CAPABILITY_NOT_GRANTED"):
            p.require_capability(profile, "start_services")

    def test_native_held_revoked_profile_read_and_write_refusal(self):
        from xiio_installer.windows_file_custody import (
            WindowsFileCustodyError, create_windows_private_directory,
            publish_windows_private_receipt,
        )
        parent = Path(os.environ.get("XIIO_HEX_NATIVE_TEST_ROOT", str(Path(__file__).parent))).resolve()
        with tempfile.TemporaryDirectory(prefix="hex-read-", dir=str(parent)) as td:
            base = Path(td) / "private"
            create_private_directory(base)
            permissions = base / "permissions"
            create_windows_private_directory(permissions, approved_root=base)
            plan = "a"*32
            path = permissions / (plan+".json")
            # Revoked synthetic ceiling, no capabilities, not an actual owner grant.
            profile = p.compile_profile({"capabilities": [], "revoked": True})
            with self.assertRaises(WindowsFileCustodyError):
                p.load_grant(base, plan)
            payload = p._canon(p._grant_document(plan, profile)) + b"\n"
            publish_windows_private_receipt(path, payload, approved_root=base)
            self.assertEqual(p.load_grant(base, plan), profile)
            with self.assertRaisesRegex(ValueError, "PERMISSION_PROFILE_REVOKED"):
                p.require_capability(profile, "install_files")
            with self.assertRaisesRegex(ValueError, "WINDOWS_PERMISSION_MUTATION_OWNER_REQUIRED"):
                p.save_grant(base, "b"*32, profile, approved=True)
            with self.assertRaisesRegex(ValueError, "WINDOWS_PERMISSION_MUTATION_OWNER_REQUIRED"):
                p.replace_grant(base, plan, profile["permission_digest"], profile, approved=True)
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(list(permissions.iterdir()), [path])

    def test_service_and_server_owner_refusal(self):
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVICE_CATALOG_OWNER_REQUIRED"):
            s.load_catalog(Path.cwd())
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVICE_RUNTIME_OWNER_REQUIRED"):
            s.observe_user_unit("test.service")
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVICE_RUNTIME_OWNER_REQUIRED"):
            s.compile_service_plan({}, {}, [], "start")
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVICE_RUNTIME_OWNER_REQUIRED"):
            s.apply_service_action({}, {}, "start", True)
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVER_PACKAGE_OWNER_REQUIRED"):
            h.prepare_server_package(None, None, None, approved_runtime={})
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVER_PACKAGE_OWNER_REQUIRED"):
            h.apply_server_package(None, None, None, None, None, True, approved_runtime={})
        with self.assertRaisesRegex(ValueError, "WINDOWS_SERVER_PACKAGE_OWNER_REQUIRED"):
            h.rollback_server_package(None, None, None, None, True)

    def test_exact_declaration_metadata_is_still_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "SERVER_PRODUCT_API_FRAMEWORK_CONTEXT_REQUIRED"):
            h._source_product_api_binding({}, None)
        with self.assertRaisesRegex(ValueError, "SERVER_PRODUCT_API_BINDING_METADATA_REQUIRED"):
            h._product_api_metadata(SimpleNamespace(raw={}))
