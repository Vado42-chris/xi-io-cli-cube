import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'kernel'))
from native.hex.adapter import release_binding as rb
from native.hex.adapter.child_bundle import BundleError
from native.hex.adapter import test_release_binding as trb

SHA = "a" * 64
PRIVATE = {
    "schema": "xiio.framework.private-bins-transport/v1",
    "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
    "ward_admission_required": True,
    "endpoint_origin": "http://127.0.0.1:8796",
}
REFS = {
    "artifact_refs": ["bins:resource:ec9ee9eb-78a6-4b97-89f9-6d5cf4f875d9:sha256:" + "f" * 64],
    "manifest_refs": ["bins:resource:2def20b0-2c7c-4521-948d-f9a888b2d9bc:sha256:" + "a" * 64],
}


def private_release(r):
    return {**r, "transport_mode": "PRIVATE_BINS_CUSTODY", "provider_hosts": [],
            "private_transport": copy.deepcopy(PRIVATE), **copy.deepcopy(REFS)}


def as_binding(r):
    return {**r, "consumer_ref": "consumer:hex", "adopter_current": True,
            "installed": False, "effect_authority": False,
            "lifecycle": "DISTRIBUTABLE", "schema": rb.DISTRIBUTION_SCHEMA}


class PrivateBinsLockRefusalTests(unittest.TestCase):
    def setUp(self):
        self.td, self.lock, self.r, self.a = trb.ReleaseBindingTests().fixture()
        self.addCleanup(self.td.cleanup)

    def install_release(self, release, adopter):
        return rb.install_from_release_binding(self.lock, release=release, adopter=adopter,
                                               expected_product_ref="product-demo")

    def install_reader(self, binding):
        return rb.install_from_distribution_reader(self.lock, product_ref="product-demo",
                                                   consumer_ref="consumer:hex",
                                                   read_release_distribution=lambda **_: binding)

    def assert_refused(self, fn, code):
        with patch.object(rb, "install_bundle") as install:
            with self.assertRaises(BundleError) as ctx:
                fn()
            self.assertEqual(str(ctx.exception), code)
            install.assert_not_called()

    def test_valid_private_lock_is_validated_then_refused_before_any_install(self):
        priv = private_release(self.r)
        self.assert_refused(lambda: self.install_release(priv, self.a),
                            "BUNDLE_RELEASE_PRIVATE_TRANSPORT_NOT_WIRED")
        self.assert_refused(lambda: self.install_reader(as_binding(priv)),
                            "BUNDLE_RELEASE_PRIVATE_TRANSPORT_NOT_WIRED")

    def test_public_empty_hosts_still_refused(self):
        public_empty = {**self.r, "provider_hosts": []}
        self.assert_refused(lambda: self.install_release(public_empty, self.a),
                            "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")
        self.assert_refused(lambda: self.install_reader(as_binding(public_empty)),
                            "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")

    def test_explicit_public_mode_with_empty_hosts_refused(self):
        public_mode = {**self.r, "transport_mode": "PUBLIC_HTTPS", "provider_hosts": []}
        self.assert_refused(lambda: self.install_release(public_mode, self.a),
                            "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")

    def test_private_lock_with_dns_hosts_refused(self):
        bad = {**private_release(self.r), "provider_hosts": ["releases.example.test"]}
        self.assert_refused(lambda: self.install_release(bad, self.a),
                            "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")

    def test_private_transport_fields_are_required(self):
        bad_origins = ["https://user:pw@bins.example.test", "https://bins.example.test/?q=1",
                       "http://bins.example.test", "ftp://127.0.0.1"]
        for origin in bad_origins:
            priv = private_release(self.r)
            priv["private_transport"]["endpoint_origin"] = origin
            self.assert_refused(lambda p=priv: self.install_release(p, self.a),
                                "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")
        no_admission = private_release(self.r)
        no_admission["private_transport"]["ward_admission_required"] = False
        self.assert_refused(lambda: self.install_release(no_admission, self.a),
                            "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")

    def test_private_refs_must_be_exact_bins_version_refs(self):
        priv = private_release(self.r)
        priv["artifact_refs"] = ["https://releases.example.test/a.tar.gz"]
        self.assert_refused(lambda: self.install_release(priv, self.a),
                            "BUNDLE_RELEASE_HOST_BINDING_MISMATCH")


if __name__ == "__main__":
    unittest.main()
