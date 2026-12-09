import os, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import service_profile


class UserManagerEnvTests(unittest.TestCase):
    """systemctl --user needs the caller's own runtime directory; nothing else ambient."""
    def test_runtime_dir_is_derived_from_uid_and_ambient_values_are_not_copied(self):
        os.environ["XIIO_AMBIENT_SECRET"] = "x"
        try:
            env = service_profile._user_manager_env()
        finally:
            del os.environ["XIIO_AMBIENT_SECRET"]
        self.assertNotIn("XIIO_AMBIENT_SECRET", env)
        runtime = "/run/user/%d" % os.getuid()
        if os.path.isdir(runtime):
            self.assertEqual(env["XDG_RUNTIME_DIR"], runtime)
        self.assertLessEqual(set(env), {"PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"})


if __name__ == "__main__":
    unittest.main()
