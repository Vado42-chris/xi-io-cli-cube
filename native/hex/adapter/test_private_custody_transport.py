import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit
try:
    from xiio_installer.private_acquisition import REQUIRED_ADMISSION_HEADERS
except ImportError:
    REQUIRED_ADMISSION_HEADERS = None

import native_product_receiver as receiver

SHA = lambda data: hashlib.sha256(data).hexdigest()
ARCHIVE = b"synthetic archive"
PAYLOAD = b"exact immutable payload"
REVIEW = {"product_ref":"sam-law","consumer_ref":receiver.CONSUMER_REF,
          "release_ref":"fixture:release","release_generation":"a"*40,
          "approved_lock_sha256":"b"*64,"distribution_sha256":"c"*64,
          "transport_mode":"PRIVATE_BINS_CUSTODY","provider_hosts":[],
          "private_transport":{"schema":"xiio.framework.private-bins-transport/v1",
             "custody_authority":"BINS_LOCAL_FILE_CUSTODY","ward_admission_required":True,
             "endpoint_origin":"http://127.0.0.1:9876"}}
MANIFEST = json.dumps({"accepted_generation": REVIEW["release_generation"],
                       "archive_sha256": SHA(ARCHIVE)}).encode()
URL = "bins:resource:payload:sha256:" + SHA(PAYLOAD)
PROFILE = {"lock_sha256":REVIEW["approved_lock_sha256"],"product_root_role":"sam",
           "release_generations":{"sam":REVIEW["release_generation"]},
           "products":{"sam":(SimpleNamespace(entries=[SimpleNamespace(
               source="payload",size=len(PAYLOAD),sha256=SHA(PAYLOAD))]),{"payload":URL},())}}

class FixturePort:
    base_url = "http://127.0.0.1:9876"
    def __init__(self):
        self.content = {"archive":ARCHIVE,"manifest":MANIFEST}
        self.authorized = {"archive","manifest"}
        self.pins = {"release":receiver._private_release_identity(REVIEW)}
        for k,b in self.content.items():
            resource = "bins:resource:"+k
            self.pins[k] = {"resource_ref":resource,"version_ref":resource+":sha256:"+SHA(b),
                            "sha256":SHA(b),"size":len(b)}
        self.stage = None
        self.prepared = PAYLOAD
        self.calls = []
        self.incomplete = False
        self.forbidden = set()

    def resolve_approved_prebuilt(self, **release):
        return self.pins

    def admit_read(self, *, release, **pin):
        k = pin["resource_ref"].rsplit(":", 1)[-1]
        if k not in self.authorized or release != receiver._private_release_identity(REVIEW) or pin != self.pins[k]:
            raise PermissionError("denied by fixture")
        return {} if self.incomplete else {h: "fixture:" + k for h in REQUIRED_ADMISSION_HEADERS}

    def opener(self, url, headers):
        parsed = urlsplit(url)
        k = unquote(parsed.path.rsplit("/", 1)[-1]).rsplit(":", 1)[-1]
        assert parse_qs(parsed.query) == {"version_ref": [self.pins[k]["version_ref"]]}
        assert headers == {h: "fixture:" + k for h in REQUIRED_ADMISSION_HEADERS}
        self.calls.append(k)
        return (403, b"") if k in self.forbidden else (200, self.content[k])

    def prepare_prebuilt(self, archive, outer, stage):
        assert archive.read_bytes() == ARCHIVE and outer.read_bytes() == MANIFEST
        self.stage = stage
        stage.mkdir()
        (stage/"payload").write_bytes(self.prepared)

@unittest.skipUnless(REQUIRED_ADMISSION_HEADERS, "Installer #59 private acquisition pin not staged")
class PrivateTransportTests(unittest.TestCase):
    def scope(self, port, profile=PROFILE):
        return receiver._private_prebuilt_payload_reader(
            review=REVIEW, profile=profile, private_custody=port)

    def reject(self, port, code, profile=PROFILE):
        with self.assertRaisesRegex(receiver.ProductReceiverError, code):
            with self.scope(port, profile):
                self.fail("refusal escaped into Installer")

    def test_exact_sources_then_existing_media_reader_and_cleanup(self):
        f=FixturePort()
        with tempfile.TemporaryDirectory() as root, self.scope(f) as read:
            output=Path(root)/"readback"
            read(URL, output, len(PAYLOAD))
            self.assertEqual(output.read_bytes(),PAYLOAD)
            self.assertEqual(f.calls,["archive","manifest"])
            self.assertEqual((f.stage.parent/"archive.tar.gz").stat().st_mode & 0o777,0o600)
        self.assertFalse(f.stage.parent.exists())

    def test_duplicate_source_reuses_only_unchanged_acquired_output(self):
        f=FixturePort()
        with tempfile.TemporaryDirectory() as root, self.scope(f) as read:
            output=Path(root)/"readback"
            read(URL, output, len(PAYLOAD))
            read(URL, output, len(PAYLOAD))
            output.write_bytes(b"X"+PAYLOAD[1:])
            with self.assertRaisesRegex(receiver.ProductReceiverError,"PRIVATE_CUSTODY_FETCH_REUSE_MISMATCH"):
                read(URL, output, len(PAYLOAD))

    def test_denied_manifest_cannot_stage_or_fall_back(self):
        f=FixturePort();f.authorized.remove("manifest")
        self.reject(f,"PRIVATE_CUSTODY_READ_REFUSED")
        self.assertIsNone(f.stage)

    def test_wrong_version_refuses_before_staging(self):
        f=FixturePort();f.pins["archive"]["version_ref"] += "-wrong"
        self.reject(f,"PRIVATE_CUSTODY_PIN_INVALID")
        self.assertEqual(f.calls,[])
        self.assertIsNone(f.stage)

    def test_missing_ward_fields_refuses_before_network(self):
        f=FixturePort();f.incomplete = True
        self.reject(f,"PRIVATE_CUSTODY_READ_REFUSED")
        self.assertEqual(f.calls,[])

    def test_bins_403_never_reaches_preparer(self):
        f=FixturePort();f.forbidden.add("manifest")
        self.reject(f,"PRIVATE_CUSTODY_READ_REFUSED")
        self.assertEqual(f.calls,["archive","manifest"])
        self.assertIsNone(f.stage)

    def test_same_length_corruption_refuses(self):
        f=FixturePort();f.content["archive"]=b"X"+ARCHIVE[1:]
        self.reject(f,"PRIVATE_CUSTODY_READ_REFUSED")

    def test_corrupt_outer_manifest_refuses(self):
        f=FixturePort();f.content["manifest"]=b"X"+MANIFEST[1:]
        self.reject(f,"PRIVATE_CUSTODY_READ_REFUSED")

    def test_wrong_release_refuses_before_staging(self):
        f=FixturePort();f.pins["release"]["release_ref"]="fixture:other-release"
        self.reject(f,"PRIVATE_CUSTODY_RELEASE_MISMATCH")

    def test_changed_sealed_profile_refuses_before_staging(self):
        f=FixturePort()
        self.reject(f,"PRIVATE_CUSTODY_PROFILE_CHANGED",{**PROFILE,"lock_sha256":"d"*64})

    def test_prepared_payload_still_requires_approved_profile_hash(self):
        f=FixturePort();f.prepared=b"X"+PAYLOAD[1:]
        self.reject(f,"PRIVATE_CUSTODY_PREPARED_PAYLOAD_MISMATCH")
        self.assertFalse(f.stage.parent.exists())

    def test_approved_apply_uses_installer_acquisition_before_existing_receiver(self):
        f=FixturePort()
        review={**REVIEW,"review_digest":"e"*64,
                "profile_id":"example","node":{"path":"/example/node"}}
        receipt={"state":"INSTALLED_BYTES_VERIFIED","profile_id":"example",
                 "lock_sha256":REVIEW["approved_lock_sha256"]}
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            def existing_installer(lock, **options):
                self.assertEqual(options["expected_distribution_sha256"],REVIEW["distribution_sha256"])
                self.assertEqual(f.calls,["archive","manifest"])
                output=root/"installed-fixture"
                options["fetch"](URL,output,len(PAYLOAD))
                self.assertEqual(output.read_bytes(),PAYLOAD)
                return receipt
            with (patch.object(receiver,"inspect_product_release",return_value=review),
                  patch.object(receiver,"load_bundle_profile",return_value=PROFILE),
                  patch.object(receiver.release_binding,"install_from_installed_framework_release",
                               side_effect=existing_installer)):
                result=receiver.apply_product_release(release_lock=str(root/"lock"),
                    framework_binding_receipt=str(root/"receipt"),framework_generation="a"*40,
                    node=None,review_digest="e"*64,approved=True,_installed_private_custody=f)
        self.assertEqual(result["installation"],receipt)
        self.assertFalse(result["effect_authority"])
        self.assertFalse(f.stage.parent.exists())

    def test_apply_retains_existing_approval_before_private_read(self):
        f=FixturePort()
        with patch.object(f,"resolve_approved_prebuilt") as resolve:
            with self.assertRaisesRegex(receiver.ProductReceiverError,"PRODUCT_EXACT_APPROVAL_REQUIRED"):
                receiver.apply_product_release(release_lock=None,framework_binding_receipt=None,
                    framework_generation=None,node=None,review_digest=None,approved=False,
                    _installed_private_custody=f)
            resolve.assert_not_called()

class ApplicationScopeTests(unittest.TestCase):
    def test_request_does_not_mint_host_application_root(self):
        with self.assertRaisesRegex(receiver.ProductReceiverError,
                                    "PRODUCT_APPLICATION_ROOT_AUTHORITY_UNBOUND"):
            receiver._registered_application_scope(object(), REVIEW)

    def test_root_receipt_requires_exact_release(self):
        port = SimpleNamespace(resolve_registered_application_root=lambda **release: {
            "release": {**release, "release_ref": "other"}, "application_root": "/ignored"
        })
        with self.assertRaisesRegex(receiver.ProductReceiverError,
                                    "PRODUCT_APPLICATION_ROOT_AUTHORITY_MISMATCH"):
            receiver._registered_application_scope(port, REVIEW)

    def test_root_switch_is_detected_even_when_path_remains_identical(self):
        with tempfile.TemporaryDirectory() as target:
            base = Path(target).resolve()
            app = base / "app"
            app.mkdir(mode=0o700)
            port = SimpleNamespace(resolve_registered_application_root=lambda **release: {
                "release": release, "application_root": str(app)
            })
            first = receiver._registered_application_scope(port, REVIEW)
            app.rename(base / "old-root")
            app.mkdir(mode=0o700)
            second = receiver._registered_application_scope(port, REVIEW)
            self.assertEqual(first[0], second[0])
            self.assertNotEqual(first, second)
            app.rmdir()
            app.symlink_to(base / "old-root", target_is_directory=True)
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "PRODUCT_APPLICATION_ROOT_INVALID"):
                receiver._registered_application_scope(port, REVIEW)

    def test_old_kernel_refuses_application_scope_before_fetch(self):
        import child_bundle
        def old_apply(manifest, payload, receipt, env=None, inject_failure_after=None):
            self.fail("legacy kernel should not be invoked")
        with patch.object(child_bundle, "apply_install", old_apply):
            with self.assertRaisesRegex(child_bundle.BundleError,
                                        "BUNDLE_APPLICATION_SCOPE_KERNEL_UNBOUND"):
                child_bundle.require_application_scope_kernel()


class UnboundAcquisitionTests(unittest.TestCase):
    def test_absent_installer_port_fails_closed(self):
        import sys
        port = FixturePort()
        with patch.dict(sys.modules, {"xiio_installer.private_acquisition": None}):
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "PRIVATE_CUSTODY_INSTALLER_ACQUISITION_UNBOUND"):
                with receiver._private_prebuilt_payload_reader(
                    review=REVIEW, profile=PROFILE, private_custody=port,
                ):
                    self.fail("unbound Installer was accepted")
        self.assertEqual(port.calls, [])


if __name__ == "__main__":
    unittest.main()
