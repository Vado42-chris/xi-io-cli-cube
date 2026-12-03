import hashlib
from contextlib import contextmanager, nullcontext
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "kernel"))

import native_product_receiver as receiver


class NativeProductReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="xiio-product-receiver-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.receipt = self.root / "framework.binding.json"
        self.receipt.write_text("{}\n", encoding="utf-8")
        self.module = self.root / "release-reader.mjs"
        self.module.write_text("export const fixture=true;\n", encoding="utf-8")
        self.lock = self.root / "bundle.lock.json"
        self.lock.write_text(json.dumps({
            "schema_version": "xiio-installer-bundle-profile-v1",
            "profile_id": "sam-product",
            "fixture": False,
            "profile_mode": "product",
            "product_root_role": "sam",
            "products": [
                {"role": "sdk", "product_id": "xi-io-sdk", "manifest": "sdk.json",
                 "manifest_sha256": "1" * 64, "depends_on": [], "payload_urls": {}},
                {"role": "sam", "product_id": "xi-io-sam-law", "manifest": "sam.json",
                 "manifest_sha256": "2" * 64, "depends_on": ["sdk"], "payload_urls": {}},
            ],
        }, sort_keys=True), encoding="utf-8")
        self.lock_sha = hashlib.sha256(self.lock.read_bytes()).hexdigest()
        self.node = {"path": "/usr/bin/node", "sha256": "a" * 64, "version": "v24.22.1"}
        sdk = SimpleNamespace(product_id="xi-io-sdk", display_name="XI-IO SDK",
                              version="1.0.0", channel="stable", entries=[])
        sam = SimpleNamespace(product_id="xi-io-sam-law", display_name="SAM_LAW",
                              version="1.0.0", channel="stable", entries=[])
        self.profile = {
            "profile_id": "sam-product", "fixture": False, "profile_mode": "product",
            "product_root_role": "sam", "lock_sha256": self.lock_sha,
            "ordered_roles": ("sdk", "sam"),
            "release_generations": {"sam": "b" * 40},
            "products": {"sdk": (sdk, {}, ()), "sam": (sam, {}, ("sdk",))},
        }
        self.binding = {
            "schema": "xiio.release-distribution-lock/v1",
            "product_ref": "xi-io-sam-law",
            "consumer_ref": receiver.CONSUMER_REF,
            "release_ref": "release:sam:1",
            "release_generation": "b" * 40,
            "approved_lock_sha256": self.lock_sha,
            "provider_hosts": ["packages.example.org"],
            "lifecycle": "DISTRIBUTABLE",
            "adopter_current": True,
            "entrypoint_qualification_ref": "entrypoint:sam:1",
            "effect_authority": False,
            "installed": False,
        }

    def patches(self):
        return (
            patch.object(
                receiver.framework_release_export,
                "resolve_framework_release_distribution_module",
                return_value={"release_distribution_module": str(self.module)},
            ),
            patch.object(
                receiver.framework_release_reader,
                "build_framework_release_distribution_reader",
                return_value=lambda **_kwargs: dict(self.binding),
            ),
            patch.object(receiver, "load_bundle_profile", return_value=self.profile),
        )

    def inspect(self):
        one, two, three = self.patches()
        with one, two, three:
            return receiver.inspect_product_release(
                release_lock=str(self.lock),
                framework_binding_receipt=str(self.receipt),
                framework_generation="c" * 40,
                node=self.node,
            )

    def test_inspect_derives_product_and_exact_dependency_closure(self):
        review = self.inspect()
        self.assertEqual(review["schema"], receiver.REVIEW_SCHEMA)
        self.assertEqual(review["phase"], "PRODUCT_REVIEW_REQUIRED")
        self.assertEqual(review["product_ref"], "xi-io-sam-law")
        self.assertEqual(review["ordered_roles"], ["sdk", "sam"])
        self.assertEqual([row["product_ref"] for row in review["products"]],
                         ["xi-io-sdk", "xi-io-sam-law"])
        self.assertRegex(review["review_digest"], r"^[0-9a-f]{64}$")
        for key in ("installed_bytes_verified", "runtime_generation_verified",
                    "services_started", "product_api_admitted",
                    "entitlement_admitted", "billing_admitted",
                    "ward_effect_authorized", "effect_authority",
                    "provider_effect", "return_applied"):
            self.assertIs(review[key], False, key)

    def test_framework_private_bins_distribution_accepts_empty_hosts(self):
        private_transport = {
            "schema": "xiio.framework.private-bins-transport/v1",
            "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
            "ward_admission_required": True,
            "endpoint_origin": "http://127.0.0.1:5187",
        }
        self.binding.update(
            transport_mode="PRIVATE_BINS_CUSTODY",
            provider_hosts=[],
            private_transport=private_transport,
        )
        one, two, three = self.patches()
        with one, two, three as profile_reader:
            review = receiver.inspect_product_release(
                release_lock=str(self.lock),
                framework_binding_receipt=str(self.receipt),
                framework_generation="c" * 40,
                node=self.node,
            )
        self.assertEqual(review["transport_mode"], "PRIVATE_BINS_CUSTODY")
        self.assertEqual(review["provider_hosts"], [])
        self.assertEqual(review["private_transport"], private_transport)
        profile_reader.assert_called_once_with(
            self.lock, allowed_hosts=frozenset(), private_transport=private_transport
        )

    def test_private_mode_rejects_mixed_public_hosts_before_profile_parse(self):
        self.binding.update(
            transport_mode="PRIVATE_BINS_CUSTODY",
            provider_hosts=["packages.example.org"],
            private_transport={
                "schema": "xiio.framework.private-bins-transport/v1",
                "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
                "ward_admission_required": True,
                "endpoint_origin": "https://bins.example.org",
            },
        )
        one, two, three = self.patches()
        with one, two, three as profile_reader:
            with self.assertRaisesRegex(
                receiver.ProductReceiverError,
                "^PRODUCT_PRIVATE_PUBLIC_HOSTS_MIXED$",
            ):
                receiver.inspect_product_release(
                    release_lock=str(self.lock),
                    framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40,
                    node=self.node,
                )
        profile_reader.assert_not_called()

    def test_public_mode_still_rejects_empty_provider_hosts(self):
        self.binding["provider_hosts"] = []
        one, two, three = self.patches()
        with one, two, three as profile_reader:
            with self.assertRaisesRegex(
                receiver.ProductReceiverError,
                "^PRODUCT_RELEASE_PROVIDER_BINDING_INVALID$",
            ):
                receiver.inspect_product_release(
                    release_lock=str(self.lock),
                    framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40,
                    node=self.node,
                )
        profile_reader.assert_not_called()

    def test_private_mode_rejects_missing_or_malformed_transport_before_profile_parse(self):
        self.binding.update(
            transport_mode="PRIVATE_BINS_CUSTODY",
            provider_hosts=[],
        )
        for private_transport in (
            None,
            {
                "schema": "xiio.framework.private-bins-transport/v1",
                "custody_authority": "CALLER_ASSERTED",
                "ward_admission_required": True,
                "endpoint_origin": "https://bins.example.org",
            },
            {
                "schema": "xiio.framework.private-bins-transport/v1",
                "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
                "ward_admission_required": False,
                "endpoint_origin": "https://bins.example.org",
            },
            {
                "schema": "xiio.framework.private-bins-transport/v1",
                "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
                "ward_admission_required": True,
                "endpoint_origin": "http://public.example.org",
            },
        ):
            with self.subTest(private_transport=private_transport):
                self.binding["private_transport"] = private_transport
                one, two, three = self.patches()
                with one, two, three as profile_reader:
                    with self.assertRaisesRegex(
                        receiver.ProductReceiverError,
                        "^PRODUCT_PRIVATE_TRANSPORT_UNVERIFIED$",
                    ):
                        receiver.inspect_product_release(
                            release_lock=str(self.lock),
                            framework_binding_receipt=str(self.receipt),
                            framework_generation="c" * 40,
                            node=self.node,
                        )
                profile_reader.assert_not_called()

    def test_suite_lock_refuses_before_framework_reader(self):
        value = json.loads(self.lock.read_text(encoding="utf-8"))
        value.pop("product_root_role")
        value["profile_mode"] = "suite"
        self.lock.write_text(json.dumps(value), encoding="utf-8")
        with patch.object(
            receiver.framework_release_export,
            "resolve_framework_release_distribution_module",
        ) as resolver:
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "^PRODUCT_PROFILE_REQUIRED$"):
                receiver.inspect_product_release(
                    release_lock=str(self.lock),
                    framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40,
                    node=self.node,
                )
        resolver.assert_not_called()

    def test_distribution_lock_digest_mismatch_refuses_before_profile_parse(self):
        self.binding["approved_lock_sha256"] = "0" * 64
        one, two, three = self.patches()
        with one, two, three as profile:
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "^PRODUCT_RELEASE_LOCK_DIGEST_MISMATCH$"):
                receiver.inspect_product_release(
                    release_lock=str(self.lock),
                    framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40,
                    node=self.node,
                )
        profile.assert_not_called()

    def test_wrong_root_generation_refuses_before_install(self):
        self.profile["release_generations"]["sam"] = "e" * 40
        with self.assertRaisesRegex(receiver.ProductReceiverError, "PRODUCT_ROOT_GENERATION_MISMATCH"):
            self.inspect()

    def test_apply_reopens_review_and_consumes_existing_installer(self):
        review = self.inspect()
        installed = {
            "state": "INSTALLED_BYTES_VERIFIED",
            "profile_id": "sam-product",
            "lock_sha256": self.lock_sha,
            "roles": ["sdk", "sam"],
            "runtime_qualified": False,
            "authority_granted": False,
        }
        one, two, three = self.patches()
        with one, two, three, patch.object(
            receiver.release_binding,
            "install_from_installed_framework_release",
            return_value=installed,
        ) as effect:
            result = receiver.apply_product_release(
                release_lock=str(self.lock),
                framework_binding_receipt=str(self.receipt),
                framework_generation="c" * 40,
                node=self.node,
                review_digest=review["review_digest"],
                approved=True,
            )
        effect.assert_called_once_with(
            self.lock,
            product_ref="xi-io-sam-law",
            consumer_ref=receiver.CONSUMER_REF,
            framework_binding_receipt=self.receipt,
            expected_framework_generation="c" * 40,
            node_binary="/usr/bin/node",
            expected_distribution_sha256=review["distribution_sha256"],
        )
        self.assertEqual(result["phase"],
                         "PRODUCT_BYTES_INSTALLED_READBACK_VERIFIED")
        self.assertTrue(result["installed_bytes_verified"])
        self.assertFalse(result["runtime_generation_verified"])
        self.assertFalse(result["ward_effect_authorized"])
        self.assertFalse(result["return_applied"])

    def test_stale_review_and_missing_approval_never_reach_installer(self):
        with patch.object(
            receiver.release_binding,
            "install_from_installed_framework_release",
        ) as effect:
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "^PRODUCT_EXACT_APPROVAL_REQUIRED$"):
                receiver.apply_product_release(
                    release_lock=str(self.lock),
                    framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40,
                    node=self.node,
                    review_digest="d" * 64,
                    approved=False,
                )
        effect.assert_not_called()
        one, two, three = self.patches()
        with one, two, three, patch.object(
            receiver.release_binding,
            "install_from_installed_framework_release",
        ) as effect:
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "^PRODUCT_RELEASE_CHANGED_SINCE_REVIEW$"):
                receiver.apply_product_release(
                    release_lock=str(self.lock),
                    framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40,
                    node=self.node,
                    review_digest="d" * 64,
                    approved=True,
                )
        effect.assert_not_called()


    def application_scope_fixture(self):
        self.binding.update(
            transport_mode="PRIVATE_BINS_CUSTODY", provider_hosts=[],
            private_transport={
                "schema": "xiio.framework.private-bins-transport/v1",
                "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
                "ward_admission_required": True,
                "endpoint_origin": "http://127.0.0.1:5187",
            },
        )
        self.profile["products"]["sam"][0].entries = [
            SimpleNamespace(destination_scope="application")]
        root = self.root / "registered-app"
        root.mkdir(mode=0o700)
        chosen = [root]
        port = SimpleNamespace(
            base_url="http://127.0.0.1:5187",
            resolve_registered_application_root=lambda **release: {
                "release": release, "application_root": str(chosen[0]),
            },
        )
        args = dict(release_lock=str(self.lock), framework_binding_receipt=str(self.receipt),
                    framework_generation="c" * 40, node=self.node)
        receipt = {"state": "INSTALLED_BYTES_VERIFIED", "profile_id": "sam-product",
                   "lock_sha256": self.lock_sha}
        return chosen, port, args, receipt

    def test_application_review_requires_installed_root_authority(self):
        _, _, args, _ = self.application_scope_fixture()
        one, two, three = self.patches()
        with one, two, three, patch.object(receiver, "_private_prebuilt_payload_reader") as acquire:
            with self.assertRaisesRegex(receiver.ProductReceiverError,
                                        "^PRODUCT_APPLICATION_ROOT_AUTHORITY_UNBOUND$"):
                receiver.inspect_product_release(**args)
        acquire.assert_not_called()

    def test_application_review_pins_root_and_rejects_changed_path(self):
        chosen, port, args, _ = self.application_scope_fixture()
        one, two, three = self.patches()
        with one, two, three:
            review = receiver.inspect_product_release(**args, _installed_private_custody=port)
            self.assertRegex(review["application_scope_binding_sha256"], r"^[0-9a-f]{64}$")
            self.assertNotIn("application_root", review)
            self.assertEqual(review, receiver.inspect_product_release(**args, _installed_private_custody=port))
            other = self.root / "other-app"
            other.mkdir(mode=0o700)
            chosen[0] = other
            with patch.object(receiver, "_private_prebuilt_payload_reader") as acquire, \
                 patch.object(receiver.release_binding, "install_from_installed_framework_release") as effect:
                with self.assertRaisesRegex(receiver.ProductReceiverError,
                                            "^PRODUCT_RELEASE_CHANGED_SINCE_REVIEW$"):
                    receiver.apply_product_release(**args, approved=True,
                        review_digest=review["review_digest"], _installed_private_custody=port)
            acquire.assert_not_called()
            effect.assert_not_called()

    def test_application_review_rejects_same_path_replaced_inode(self):
        chosen, port, args, _ = self.application_scope_fixture()
        one, two, three = self.patches()
        with one, two, three:
            review = receiver.inspect_product_release(**args, _installed_private_custody=port)
            chosen[0].rename(self.root / "retired-app")
            chosen[0].mkdir(mode=0o700)
            with patch.object(receiver, "_private_prebuilt_payload_reader") as acquire, \
                 patch.object(receiver.release_binding, "install_from_installed_framework_release") as effect:
                with self.assertRaisesRegex(receiver.ProductReceiverError,
                                            "^PRODUCT_RELEASE_CHANGED_SINCE_REVIEW$"):
                    receiver.apply_product_release(**args, approved=True,
                        review_digest=review["review_digest"], _installed_private_custody=port)
            acquire.assert_not_called()
            effect.assert_not_called()

    def test_application_review_rechecks_root_before_acquisition(self):
        chosen, port, args, _ = self.application_scope_fixture()
        one, two, three = self.patches()
        with one, two, three:
            review = receiver.inspect_product_release(**args, _installed_private_custody=port)
            first = chosen[0]
            other = self.root / "other-app"
            other.mkdir(mode=0o700)
            calls = iter((first, other))
            port.resolve_registered_application_root = lambda **release: {
                "release": release, "application_root": str(next(calls)),
            }
            with patch.object(receiver, "_private_prebuilt_payload_reader") as acquire, \
                 patch.object(receiver.release_binding, "install_from_installed_framework_release") as effect:
                with self.assertRaisesRegex(receiver.ProductReceiverError,
                                            "PRODUCT_INSTALL_OUTCOME_UNVERIFIED") as error:
                    receiver.apply_product_release(**args, approved=True,
                        review_digest=review["review_digest"], _installed_private_custody=port)
            self.assertEqual(str(error.exception.__cause__), "PRODUCT_APPLICATION_ROOT_CHANGED_SINCE_REVIEW")
            acquire.assert_not_called()
            effect.assert_not_called()

    def test_application_review_rechecks_root_after_acquisition(self):
        chosen, port, args, _ = self.application_scope_fixture()
        @contextmanager
        def acquire(**_kwargs):
            chosen[0].rename(self.root / "retired-app")
            chosen[0].mkdir(mode=0o700)
            yield None
        one, two, three = self.patches()
        with one, two, three:
            review = receiver.inspect_product_release(**args, _installed_private_custody=port)
            with patch.object(receiver, "_private_prebuilt_payload_reader", side_effect=acquire), \
                 patch.object(receiver.release_binding, "install_from_installed_framework_release") as effect:
                with self.assertRaisesRegex(receiver.ProductReceiverError,
                                            "PRODUCT_INSTALL_OUTCOME_UNVERIFIED") as error:
                    receiver.apply_product_release(**args, approved=True,
                        review_digest=review["review_digest"], _installed_private_custody=port)
            self.assertEqual(str(error.exception.__cause__), "PRODUCT_APPLICATION_ROOT_CHANGED_AFTER_ACQUISITION")
            effect.assert_not_called()

    def test_application_review_forwards_unchanged_root_without_granting_runtime_authority(self):
        chosen, port, args, receipt = self.application_scope_fixture()
        one, two, three = self.patches()
        with one, two, three:
            review = receiver.inspect_product_release(**args, _installed_private_custody=port)
            with patch.object(receiver, "_private_prebuilt_payload_reader", return_value=nullcontext(None)), \
                 patch.object(receiver.release_binding, "install_from_installed_framework_release",
                              return_value=receipt) as effect:
                result = receiver.apply_product_release(**args, approved=True,
                    review_digest=review["review_digest"], _installed_private_custody=port)
        self.assertEqual(effect.call_args.kwargs["application_root"], chosen[0])
        self.assertEqual(result["application_scope_binding_sha256"], review["application_scope_binding_sha256"])
        self.assertTrue(result["installed_bytes_verified"])
        self.assertFalse(result["runtime_generation_verified"])
        self.assertFalse(result["effect_authority"])
        self.assertFalse(result["return_applied"])


class InstallerAdapterProductDispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import installer_adapter
        cls.adapter = installer_adapter

    def request(self, action="product_inspect"):
        value = {
            "action": action,
            "release_lock": "/tmp/product/bundle.lock.json",
            "framework_binding_receipt": "/tmp/framework.binding.json",
            "framework_generation": "c" * 40,
            "node": "/usr/bin/node",
        }
        if action == "product_apply":
            value.update(review_digest="d" * 64, approved=True)
        return value

    def test_packaged_python_transport_reaches_product_inspection(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "native package qualification requires Node")
        with tempfile.TemporaryDirectory(prefix="xiio-product-carrier-") as directory:
            root = Path(directory).resolve()
            request = {
                "action": "product_inspect",
                "release_lock": str(root / "missing-release.lock"),
                "framework_binding_receipt": str(root / "missing-framework.json"),
                "framework_generation": "c" * 40,
                "node": str(Path(node).resolve()),
            }
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(HERE / "installer_adapter.py")],
                input=json.dumps(request), text=True, capture_output=True,
                cwd=HERE, env={"HOME": directory, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                timeout=15, check=True,
            )
            self.assertEqual(json.loads(result.stdout), {
                "ok": False, "error": "PRODUCT_RELEASE_LOCK_UNTRUSTED",
            })
            self.assertFalse(result.stderr)
            self.assertEqual(list(root.iterdir()), [])

    def test_isolated_executable_requires_registered_private_destination(self):
        # Reuse the existing disposable release/profile and verified export fixtures.
        # This exercises the executable, not handle(..., _installed_private_custody=...).
        from native.hex.adapter.test_framework_release_export import FrameworkReleaseExportTests
        from native.hex.adapter.test_release_binding import ReleaseBindingTests

        node = shutil.which("node")
        self.assertIsNotNone(node, "native package qualification requires Node")
        factory = ReleaseBindingTests()
        self.addCleanup(factory.doCleanups)
        lock, release, _, application_root, payload, env, _, _ = factory.application_fixture()
        temp, receipt, module, generation, receipt_data = FrameworkReleaseExportTests().fixture()
        self.addCleanup(temp.cleanup)

        def sha(path):
            return hashlib.sha256(path.read_bytes()).hexdigest()

        manifest_path = lock.parent / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest.update(fixture=False, channel="rc")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        profile = json.loads(lock.read_text())
        profile["fixture"] = False
        profile["products"][0]["manifest_sha256"] = sha(manifest_path)
        lock.write_text(json.dumps(profile), encoding="utf-8")
        distribution = dict(
            schema="xiio.release-distribution-lock/v1",
            product_ref="product-demo",
            consumer_ref=receiver.CONSUMER_REF,
            release_ref=release["release_ref"],
            release_generation=release["release_generation"],
            approved_lock_sha256=sha(lock),
            provider_hosts=["releases.example.test"],
            entrypoint_qualification_ref=release["entrypoint_qualification_ref"],
            lifecycle="DISTRIBUTABLE",
            adopter_current=True,
            effect_authority=False,
            installed=False,
        )
        request = dict(action="product_inspect", release_lock=str(lock),
                       framework_binding_receipt=str(receipt), framework_generation=generation,
                       node=str(Path(node).resolve()))

        def inspect(binding):
            module.write_text("export async function readReleaseDistribution() { return "
                              + json.dumps(binding) + "; }\n", encoding="utf-8")
            receipt_data["runtime_exports"]["release_distribution_module"]["sha256"] = sha(module)
            receipt.write_text(json.dumps(receipt_data), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(HERE / "installer_adapter.py")],
                input=json.dumps(request), text=True, capture_output=True, cwd=HERE,
                env={**env, "LANG": "C.UTF-8"}, timeout=15, check=True,
            )
            self.assertFalse(result.stderr)
            return json.loads(result.stdout)

        public = inspect(distribution)
        self.assertTrue(public["ok"])
        self.assertEqual(public["result"]["phase"], "PRODUCT_REVIEW_REQUIRED")

        digest = hashlib.sha256(payload).hexdigest()
        profile["products"][0]["payload_urls"]["demo.bin"] = "bins:resource:payload:sha256:" + digest
        lock.write_text(json.dumps(profile), encoding="utf-8")
        distribution.update(
            approved_lock_sha256=sha(lock), provider_hosts=[], transport_mode="PRIVATE_BINS_CUSTODY",
            private_transport={
                "schema": "xiio.framework.private-bins-transport/v1",
                "custody_authority": "BINS_LOCAL_FILE_CUSTODY",
                "ward_admission_required": True,
                "endpoint_origin": "http://127.0.0.1:5187",
            },
        )
        self.assertEqual(inspect(distribution), {
            "ok": False, "error": "PRODUCT_APPLICATION_ROOT_AUTHORITY_UNBOUND",
        })
        self.assertEqual(list(application_root.iterdir()), [])

    def test_wrapper_dispatches_only_exact_product_fields(self):
        expected = {"phase": "PRODUCT_REVIEW_REQUIRED"}
        with patch.object(self.adapter, "node_identity",
                          return_value={"path": "/usr/bin/node",
                                        "sha256": "a" * 64,
                                        "version": "v24.22.1"}), \
             patch.object(self.adapter.native_product_receiver,
                          "inspect_product_release",
                          return_value=expected) as inspect, \
             patch.object(self.adapter, "_CORE_HANDLE") as core:
            self.assertEqual(self.adapter.handle(self.request()), expected)
        inspect.assert_called_once()
        core.assert_not_called()
        invalid = self.request()
        invalid["product_ref"] = "caller-forged"
        with self.assertRaisesRegex(self.adapter.Refused,
                                    "^PRODUCT_RECEIVER_FIELDS_INVALID$"):
            self.adapter.handle(invalid)

    def test_wrapper_passes_only_host_private_capability_to_review_and_apply(self):
        port = object()
        identity = {"path": "/usr/bin/node", "sha256": "a" * 64, "version": "v24.22.1"}
        with patch.object(self.adapter, "node_identity", return_value=identity), \
             patch.object(self.adapter.native_product_receiver, "inspect_product_release") as inspect, \
             patch.object(self.adapter.native_product_receiver, "apply_product_release") as apply:
            self.adapter.handle(self.request(), _installed_private_custody=port)
            self.assertIs(inspect.call_args.kwargs["_installed_private_custody"], port)
            self.adapter.handle(self.request("product_apply"), _installed_private_custody=port)
            self.assertIs(apply.call_args.kwargs["_installed_private_custody"], port)
            for action in ("product_inspect", "product_apply"):
                for field in ("application_root", "_installed_private_custody"):
                    request = self.request(action)
                    request[field] = "/caller-selected"
                    with self.assertRaisesRegex(self.adapter.Refused, "^PRODUCT_RECEIVER_FIELDS_INVALID$"):
                        self.adapter.handle(request, _installed_private_custody=port)
            inspect.assert_called_once()
            apply.assert_called_once()

    def test_apply_requires_exact_review_and_explicit_approval(self):
        request = self.request("product_apply")
        with patch.object(self.adapter, "node_identity",
                          return_value={"path": "/usr/bin/node",
                                        "sha256": "a" * 64,
                                        "version": "v24.22.1"}), \
             patch.object(self.adapter.native_product_receiver,
                          "apply_product_release",
                          return_value={"phase":
                              "PRODUCT_BYTES_INSTALLED_READBACK_VERIFIED"}) as apply:
            result = self.adapter.handle(request)
        self.assertEqual(result["phase"],
                         "PRODUCT_BYTES_INSTALLED_READBACK_VERIFIED")
        apply.assert_called_once()
        request["approved"] = False
        with patch.object(self.adapter, "node_identity") as node:
            with self.assertRaisesRegex(self.adapter.Refused,
                                        "^PRODUCT_EXACT_APPROVAL_REQUIRED$"):
                self.adapter.handle(request)
            node.assert_not_called()
        request["approved"] = True
        request["review_digest"] = "invalid"
        with patch.object(self.adapter, "node_identity") as node:
            with self.assertRaisesRegex(self.adapter.Refused,
                                        "^PRODUCT_REVIEW_DIGEST_INVALID$"):
                self.adapter.handle(request)
            node.assert_not_called()


if __name__ == "__main__":
    unittest.main()
