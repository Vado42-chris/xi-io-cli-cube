import unittest
from pathlib import Path
from types import SimpleNamespace
import permission_profile as p
import service_profile as s
import server_profile as h

@unittest.skipUnless(__import__("os").name == "nt", "native Windows boundary")
class Native(unittest.TestCase):
    def test_compile_is_portable(self):
        profile = p.compile_profile()
        self.assertEqual(p.require_capability(profile, "install_files"), profile)
        with self.assertRaisesRegex(ValueError, "CAPABILITY_NOT_GRANTED"):
            p.require_capability(profile, "start_services")

    def test_absent_owner_refuses_grant_read_and_writes(self):
        base = Path(__file__).parent.resolve() / "never-created-owner-test"
        self.assertFalse(base.exists())
        with self.assertRaisesRegex(ValueError, "WINDOWS_PERMISSION_READ_OWNER_REQUIRED"):
            p.load_grant(base, "a"*32)
        with self.assertRaisesRegex(ValueError, "WINDOWS_PERMISSION_MUTATION_OWNER_REQUIRED"):
            p.save_grant(base, "a"*32, p.compile_profile(), approved=True)
        with self.assertRaisesRegex(ValueError, "WINDOWS_PERMISSION_MUTATION_OWNER_REQUIRED"):
            p.replace_grant(base, "a"*32, "a"*64, p.compile_profile(), approved=True)
        self.assertFalse(base.exists())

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
