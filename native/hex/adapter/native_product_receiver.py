"""Native HEX consumer for one Framework-authorized product release.

This module creates no release catalogue, product roster, entitlement, billing,
Ward or service authority. It derives the product identity from a sealed
product-profile lock, obtains release/adopter currentness only through the
installed Framework export, and delegates effects to the existing child-bundle
Installer transaction.
"""
from __future__ import annotations

import os
import hashlib
import json
import re
import stat
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import urlsplit

import framework_release_export
import framework_release_reader
import release_binding
from child_bundle import (BundleError, MAX_ARTIFACT_BYTES, MAX_LOCK_BYTES, SCHEMA,
    SAFE_ID, _bound_private_transport, load_bundle_profile,
    require_application_scope_kernel)

REVIEW_SCHEMA = "xiio.hex.native-product-release-review/v1"
CONSUMER_REF = "consumer:hex-native-product-receiver"
DISTRIBUTION_SCHEMA = "xiio.release-distribution-lock/v1"
GENERATION = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ProductReceiverError(BundleError):
    """Typed refusal without paths, credentials or provider response bodies."""


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise ProductReceiverError(code)


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _safe_file(raw: object, code: str, limit: int = MAX_LOCK_BYTES) -> tuple[Path, bytes]:
    _require(isinstance(raw, str) and raw.startswith("/") and "\x00" not in raw, code)
    path = Path(raw)
    _require(".." not in path.parts and "." not in path.parts, code)
    try:
        st = path.lstat()
    except OSError as exc:
        raise ProductReceiverError(code) from exc
    _require(stat.S_ISREG(st.st_mode) and not path.is_symlink() and st.st_nlink == 1
             and 0 < st.st_size <= limit, code)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ProductReceiverError(code) from exc
    _require(len(data) == st.st_size, code)
    return path, data


def _declared_root_product(release_lock: object) -> tuple[Path, str]:
    lock, raw = _safe_file(release_lock, "PRODUCT_RELEASE_LOCK_UNTRUSTED")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ProductReceiverError("PRODUCT_RELEASE_LOCK_INVALID") from exc
    expected = {"schema_version", "profile_id", "fixture", "products",
                "profile_mode", "product_root_role"}
    _require(isinstance(value, dict) and set(value) == expected
             and value.get("schema_version") == SCHEMA
             and value.get("profile_mode") == "product",
             "PRODUCT_PROFILE_REQUIRED")
    root = value.get("product_root_role")
    _require(isinstance(root, str) and SAFE_ID.fullmatch(root),
             "PRODUCT_ROOT_ROLE_INVALID")
    rows = value.get("products")
    _require(isinstance(rows, list) and 0 < len(rows) <= 32,
             "PRODUCT_PROFILE_ROWS_INVALID")
    matches = [row for row in rows if isinstance(row, dict) and row.get("role") == root]
    _require(len(matches) == 1, "PRODUCT_ROOT_ROLE_AMBIGUOUS")
    product_ref = matches[0].get("product_id")
    _require(isinstance(product_ref, str) and 0 < len(product_ref) <= 128,
             "PRODUCT_REF_INVALID")
    return lock, product_ref


def _node_identity(node: object) -> dict:
    _require(isinstance(node, dict) and set(node) == {"path", "sha256", "version"},
             "PRODUCT_NODE_IDENTITY_REQUIRED")
    _require(isinstance(node["path"], str) and node["path"].startswith("/")
             and isinstance(node["version"], str) and bool(node["version"])
             and isinstance(node["sha256"], str) and SHA256.fullmatch(node["sha256"]),
             "PRODUCT_NODE_IDENTITY_INVALID")
    return dict(node)


def _current_binding(lock: Path, product_ref: str, *, framework_binding_receipt: object,
                     framework_generation: object, node: dict) -> tuple[dict, dict]:
    _require(isinstance(framework_generation, str)
             and GENERATION.fullmatch(framework_generation),
             "FRAMEWORK_RELEASE_GENERATION_INVALID")
    receipt, _ = _safe_file(
        framework_binding_receipt,
        "FRAMEWORK_RELEASE_BINDING_RECEIPT_UNTRUSTED",
        2 * 1024 * 1024,
    )
    try:
        export = framework_release_export.resolve_framework_release_distribution_module(
            receipt,
            expected_framework_generation=framework_generation,
        )
        reader = framework_release_reader.build_framework_release_distribution_reader(
            framework_release_distribution_module=Path(
                export["release_distribution_module"]
            ),
            node_binary=node["path"],
        )
        binding = reader(product_ref=product_ref, consumer_ref=CONSUMER_REF)
    except (framework_release_export.FrameworkReleaseExportError,
            BundleError, OSError, KeyError, TypeError, ValueError) as exc:
        raise ProductReceiverError("FRAMEWORK_RELEASE_BINDING_UNVERIFIED") from exc

    _require(isinstance(binding, dict)
             and binding.get("schema") == DISTRIBUTION_SCHEMA,
             "PRODUCT_RELEASE_DISTRIBUTION_INVALID")
    _require(binding.get("product_ref") == product_ref
             and binding.get("consumer_ref") == CONSUMER_REF,
             "PRODUCT_RELEASE_IDENTITY_MISMATCH")
    _require(binding.get("lifecycle") == "DISTRIBUTABLE"
             and binding.get("adopter_current") is True
             and binding.get("effect_authority") is False
             and binding.get("installed") is False,
             "PRODUCT_RELEASE_NOT_CURRENT")
    approved = binding.get("approved_lock_sha256")
    _require(isinstance(approved, str) and SHA256.fullmatch(approved),
             "PRODUCT_RELEASE_LOCK_DIGEST_INVALID")
    _require(hashlib.sha256(lock.read_bytes()).hexdigest() == approved,
             "PRODUCT_RELEASE_LOCK_DIGEST_MISMATCH")
    transport_mode = binding.get("transport_mode", "PUBLIC_HTTPS")
    _require(transport_mode in ("PUBLIC_HTTPS", "PRIVATE_BINS_CUSTODY"),
             "PRODUCT_RELEASE_TRANSPORT_MODE_INVALID")
    hosts = binding.get("provider_hosts")
    private_transport = None
    if transport_mode == "PRIVATE_BINS_CUSTODY":
        _require(hosts == [], "PRODUCT_PRIVATE_PUBLIC_HOSTS_MIXED")
        try:
            private_transport = _bound_private_transport(binding.get("private_transport"))
        except BundleError as exc:
            raise ProductReceiverError("PRODUCT_PRIVATE_TRANSPORT_UNVERIFIED") from exc
        allowed_hosts = frozenset()
    else:
        _require("private_transport" not in binding
                 and isinstance(hosts, list) and bool(hosts)
                 and all(isinstance(host, str) and bool(host) for host in hosts)
                 and len(hosts) == len(set(hosts)),
                 "PRODUCT_RELEASE_PROVIDER_BINDING_INVALID")
        allowed_hosts = frozenset(hosts)
    _require(isinstance(binding.get("release_ref"), str)
             and bool(binding["release_ref"])
             and isinstance(binding.get("release_generation"), str)
             and bool(binding["release_generation"])
             and isinstance(binding.get("entrypoint_qualification_ref"), str)
             and bool(binding["entrypoint_qualification_ref"]),
             "PRODUCT_RELEASE_CURRENTNESS_INCOMPLETE")
    try:
        profile = load_bundle_profile(lock, allowed_hosts=allowed_hosts,
                                      private_transport=private_transport)
    except (BundleError, OSError, TypeError, ValueError) as exc:
        raise ProductReceiverError("PRODUCT_PROFILE_UNVERIFIED") from exc
    _require(profile.get("profile_mode") == "product",
             "PRODUCT_PROFILE_REQUIRED")
    root = profile.get("product_root_role")
    _require(root in profile.get("products", {}),
             "PRODUCT_ROOT_ROLE_UNVERIFIED")
    root_manifest = profile["products"][root][0]
    _require(root_manifest.product_id == product_ref,
             "PRODUCT_ROOT_IDENTITY_MISMATCH")
    _require(profile["release_generations"].get(root) == binding["release_generation"],
             "PRODUCT_ROOT_GENERATION_MISMATCH")
    # The review binds both the selected transport mode and its Framework
    # configuration. A request cannot opt into private mode.
    if transport_mode == "PRIVATE_BINS_CUSTODY":
        binding = dict(binding)
        binding["transport_mode"] = transport_mode
        binding["private_transport"] = private_transport
    return binding, profile


def installed_framework_hint(state_home: Path) -> dict:
    """Resolve one installed host from the Installer's existing child receipts."""
    bundles = state_home / "xi-io" / "installer" / "bundles"
    if not bundles.is_dir() or bundles.resolve() != bundles:
        return {}
    candidates = []
    for receipt in bundles.glob("*/*.binding.json"):
        if receipt.resolve() != receipt:
            continue
        try:
            _, raw = _safe_file(str(receipt), "PRODUCT_HOST_RECEIPT_INVALID")
            binding = json.loads(raw)
            if (not isinstance(binding, dict) or binding.get("dependency_id") != framework_release_export.FRAMEWORK_DEPENDENCY_ID
                    or binding.get("owner_repo") != framework_release_export.FRAMEWORK_OWNER_REPO):
                continue
            release = receipt.with_name(receipt.name.removesuffix(".binding.json") + ".release.json")
            if binding.get("release_receipt_path") != str(release):
                continue
            _, raw = _safe_file(str(release), "PRODUCT_HOST_RELEASE_INVALID")
            installed = json.loads(raw)
            generation = installed.get("release_generation")
            if (installed.get("schema") != "xiio.installer.child-generation-receipt/v1"
                    or installed.get("product_ref") != binding.get("product_id")
                    or installed.get("bundle_state") != "INSTALLED_BYTES_VERIFIED"
                    or installed.get("readback_verified") is not True
                    or not isinstance(generation, str) or not GENERATION.fullmatch(generation)):
                continue
            framework_release_export.resolve_framework_release_distribution_module(
                receipt, expected_framework_generation=generation)
            candidates.append({"framework_binding_receipt": str(receipt), "framework_generation": generation})
        except (OSError, ValueError, TypeError, AttributeError, BundleError, framework_release_export.FrameworkReleaseExportError):
            continue
    return candidates[0] if len(candidates) == 1 else {}


def _offline_payload_reader(lock: Path, profile: dict):
    return _verified_media_reader(lock.parent / "payloads", profile)


def _verified_media_reader(media: Path, profile: dict):
    if not media.exists() and not media.is_symlink():
        return None
    _require(media.is_dir() and media.resolve() == media, "PRODUCT_MEDIA_DIRECTORY_INVALID")
    entries = {}
    for manifest, urls, _deps in profile["products"].values():
        for entry in manifest.entries:
            pair = (entry.sha256, entry.size)
            _require(entries.setdefault(urls[entry.source], pair) == pair, "PRODUCT_MEDIA_URL_AMBIGUOUS")

    def copy_payload(url: str, destination: Path, size: int) -> None:
        sha, expected_size = entries[url]
        _require(type(size) is int and size > 0 and size == expected_size
                 and SHA256.fullmatch(sha), "PRODUCT_MEDIA_ENTRY_INVALID")
        directory = os.open(media, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.fdopen(os.open(sha, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as src:
                info = os.fstat(src.fileno())
                _require(stat.S_ISREG(info.st_mode) and info.st_size == size, "PRODUCT_MEDIA_FILE_INVALID")
                created = False
                try:
                    digest = hashlib.sha256()
                    with destination.open("xb") as out:
                        created = True
                        remaining = size
                        while remaining:
                            chunk = src.read(min(remaining, 1024 * 1024))
                            _require(bool(chunk), "PRODUCT_MEDIA_FILE_TRUNCATED")
                            out.write(chunk)
                            digest.update(chunk)
                            remaining -= len(chunk)
                        _require(not src.read(1), "PRODUCT_MEDIA_FILE_CHANGED")
                        _require(digest.hexdigest() == sha, "PRODUCT_MEDIA_DIGEST_MISMATCH")
                except BaseException:
                    if created:
                        destination.unlink(missing_ok=True)
                    raise
        finally:
            os.close(directory)

    return copy_payload


def _private_release_identity(review):
    return {key: review[key] for key in (
        "product_ref", "consumer_ref", "release_ref", "release_generation",
        "approved_lock_sha256", "distribution_sha256",
    )}


def _registered_application_scope(private_custody, review):
    resolve = getattr(private_custody, "resolve_registered_application_root", None)
    _require(callable(resolve), "PRODUCT_APPLICATION_ROOT_AUTHORITY_UNBOUND")
    identity = _private_release_identity(review)
    scope = resolve(**identity)
    _require(type(scope) is dict and set(scope) == {"release", "application_root"}
             and scope["release"] == identity, "PRODUCT_APPLICATION_ROOT_AUTHORITY_MISMATCH")
    raw = scope["application_root"]
    _require(isinstance(raw, str), "PRODUCT_APPLICATION_ROOT_INVALID")
    root = Path(raw)
    _require(root.is_absolute() and root != Path("/")
             and root.resolve(strict=True) == root, "PRODUCT_APPLICATION_ROOT_INVALID")
    info = root.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
             and info.st_mode & 0o022 == 0, "PRODUCT_APPLICATION_ROOT_INVALID")
    return root, info.st_dev, info.st_ino


def _requires_application_scope(profile):
    return any(getattr(entry, "destination_scope", None) == "application"
               for manifest, _, _ in profile["products"].values()
               for entry in manifest.entries)


def _application_scope_binding_sha256(scope):
    root, device, inode = scope
    return hashlib.sha256(_canonical({
        "application_root": str(root), "device": device, "inode": inode,
    })).hexdigest()


@contextmanager
def _private_prebuilt_payload_reader(*, review, profile, private_custody):
    """Host-only transport; never selected by a request or by a bundle URL.

    The installed caller must supply a trusted capability whose resolver reads
    release-authority-owned artifact pins and whose BINS reader enforces the
    current principal and exact resource/version access. The transport does not
    treat receipt fields, local paths, or a caller-supplied URL as authorization.
    """
    identity = _private_release_identity(review)
    _require(profile["lock_sha256"] == identity["approved_lock_sha256"],
             "PRIVATE_CUSTODY_PROFILE_CHANGED")
    _require(profile["release_generations"][profile["product_root_role"]] ==
             identity["release_generation"], "PRIVATE_CUSTODY_GENERATION_MISMATCH")
    try:
        pins = private_custody.resolve_approved_prebuilt(**identity)
    except Exception as exc:
        raise ProductReceiverError("PRIVATE_CUSTODY_RELEASE_UNBOUND") from exc
    _require(type(pins) is dict and set(pins) == {"release", "archive", "manifest"}
             and pins["release"] == identity, "PRIVATE_CUSTODY_RELEASE_MISMATCH")

    # Installer owns the transport, status mapping and atomic digest-checked writes.
    # This optional dependency is needed only when the host binds private receiving.
    try:
        from xiio_installer.private_acquisition import (
            PrivateAcquisitionError, PrivateCustodyEndpoint, acquire_private_artifact,
        )
    except ImportError as exc:
        raise ProductReceiverError("PRIVATE_CUSTODY_INSTALLER_ACQUISITION_UNBOUND") from exc

    def acquire(kind, limit, target):
        pin = pins[kind]
        _require(type(pin) is dict and set(pin) == {
            "resource_ref", "version_ref", "sha256", "size"
        }, "PRIVATE_CUSTODY_PIN_INVALID")
        sha, size = pin["sha256"], pin["size"]
        resource, version = pin["resource_ref"], pin["version_ref"]
        _require(isinstance(sha, str) and SHA256.fullmatch(sha)
                 and type(size) is int and 0 < size <= limit
                 and isinstance(resource, str)
                 and re.fullmatch(r"bins:resource:[A-Za-z0-9-]{1,128}", resource)
                 and version == resource + ":sha256:" + sha,
                 "PRIVATE_CUSTODY_PIN_INVALID")
        try:
            headers = private_custody.admit_read(release=dict(identity), **pin)
        except Exception as exc:
            raise ProductReceiverError("PRIVATE_CUSTODY_READ_REFUSED") from exc
        _require(type(headers) is dict, "PRIVATE_CUSTODY_READ_REFUSED")
        try:
            receipt = acquire_private_artifact(
                opener=private_custody.opener,
                endpoint=PrivateCustodyEndpoint(private_custody.base_url),
                resource_ref=resource, version_ref=version,
                expected_sha256=sha, expected_size=size,
                staging_root=target.parent, destination=target.name,
                admission_headers=headers,
            )
        except PrivateAcquisitionError as exc:
            raise ProductReceiverError("PRIVATE_CUSTODY_READ_REFUSED") from exc
        _require(receipt["resource_ref"] == resource and receipt["version_ref"] == version
                 and receipt["sha256"] == sha and receipt["size"] == size,
                 "PRIVATE_CUSTODY_READBACK_MISMATCH")

    with tempfile.TemporaryDirectory(prefix="xiio-private-prebuilt-") as scratch:
        root = Path(scratch).resolve()
        archive_path, manifest_path = root / "archive.tar.gz", root / "custody.json"
        acquire("archive", MAX_ARTIFACT_BYTES, archive_path)
        acquire("manifest", MAX_LOCK_BYTES, manifest_path)
        try:
            outer = json.loads(manifest_path.read_bytes())
        except (ValueError, UnicodeError) as exc:
            raise ProductReceiverError("PRIVATE_CUSTODY_MANIFEST_INVALID") from exc
        _require(type(outer) is dict
                 and outer.get("accepted_generation") == identity["release_generation"]
                 and outer.get("archive_sha256") == pins["archive"]["sha256"],
                 "PRIVATE_CUSTODY_MANIFEST_BINDING_MISMATCH")
        payload_root = root / "prepared"
        try:
            private_custody.prepare_prebuilt(archive_path, manifest_path, payload_root)
        except Exception as exc:
            raise ProductReceiverError("PRIVATE_CUSTODY_PREBUILT_REFUSED") from exc
        media = root / "payloads"
        media.mkdir(mode=0o700)
        for product_manifest, _urls, _deps in profile["products"].values():
            for entry in product_manifest.entries:
                source = payload_root / entry.source
                _require(source.resolve() == source and source.is_relative_to(payload_root),
                         "PRIVATE_CUSTODY_PREPARED_PATH_INVALID")
                _, data = _safe_file(str(source), "PRIVATE_CUSTODY_PREPARED_PAYLOAD_INVALID",
                                     MAX_ARTIFACT_BYTES)
                _require(len(data) == entry.size and hashlib.sha256(data).hexdigest() == entry.sha256,
                         "PRIVATE_CUSTODY_PREPARED_PAYLOAD_MISMATCH")
                destination = media / entry.sha256
                if not destination.exists():
                    with os.fdopen(os.open(destination, os.O_WRONLY | os.O_CREAT |
                                          os.O_EXCL, 0o600), "wb") as out:
                        out.write(data)
        verified_read = _verified_media_reader(media, profile)
        fetched = {}
        entries = {urls[e.source]: (e.sha256, e.size)
                   for manifest, urls, _deps in profile["products"].values()
                   for e in manifest.entries}

        def fetch(url, destination, size):
            # SAM C7 declares one source for separate installed destinations.
            # Reuse only a file this invocation wrote and independently rehash it.
            # The incumbent staging loop checks the bytes again for every entry.
            _require(url in entries, "PRIVATE_CUSTODY_FETCH_NOT_IN_PROFILE")
            key = Path(destination)
            if key not in fetched:
                verified_read(url, key, size)
                fetched[key] = (url, size)
                return
            _require(fetched[key] == (url, size),
                     "PRIVATE_CUSTODY_FETCH_DESTINATION_MISMATCH")
            expected_sha, expected_size = entries[url]
            _, data = _safe_file(str(key), "PRIVATE_CUSTODY_FETCH_REUSE_INVALID",
                                 MAX_ARTIFACT_BYTES)
            _require(len(data) == expected_size and hashlib.sha256(data).hexdigest() == expected_sha,
                     "PRIVATE_CUSTODY_FETCH_REUSE_MISMATCH")

        yield fetch


def inspect_product_release(*, release_lock: object, framework_binding_receipt: object,
                            framework_generation: object, node: object,
                            _installed_private_custody=None) -> dict:
    lock, product_ref = _declared_root_product(release_lock)
    node_identity = _node_identity(node)
    binding, profile = _current_binding(
        lock,
        product_ref,
        framework_binding_receipt=framework_binding_receipt,
        framework_generation=framework_generation,
        node=node_identity,
    )
    rows = []
    for role in profile["ordered_roles"]:
        manifest, _urls, dependencies = profile["products"][role]
        rows.append({
            "role": role,
            "product_ref": manifest.product_id,
            "display_name": manifest.display_name,
            "version": manifest.version,
            "channel": manifest.channel,
            "depends_on": list(dependencies),
        })
    root_manifest = profile["products"][profile["product_root_role"]][0]
    review = {
        "schema": REVIEW_SCHEMA,
        "phase": "PRODUCT_REVIEW_REQUIRED",
        "state": "PRODUCT_REVIEW_REQUIRED",
        "profile_id": profile["profile_id"],
        "profile_mode": "product",
        "product_root_role": profile["product_root_role"],
        "product_ref": product_ref,
        "display_name": root_manifest.display_name,
        "version": root_manifest.version,
        "channel": root_manifest.channel,
        "consumer_ref": CONSUMER_REF,
        "release_ref": binding["release_ref"],
        "provider_hosts": binding["provider_hosts"],
        "transport_mode": binding.get("transport_mode", "PUBLIC_HTTPS"),
        **({"private_transport": binding["private_transport"]}
           if binding.get("transport_mode") == "PRIVATE_BINS_CUSTODY" else {}),
        "release_generation": binding["release_generation"],
        "framework_generation": framework_generation,
        "approved_lock_sha256": binding["approved_lock_sha256"],
        "distribution_sha256": hashlib.sha256(_canonical(binding)).hexdigest(),
        "entrypoint_qualification_ref": binding["entrypoint_qualification_ref"],
        "ordered_roles": list(profile["ordered_roles"]),
        "products": rows,
        "node": node_identity,
        "installed_bytes_verified": False,
        "runtime_generation_verified": False,
        "services_started": False,
        "product_api_admitted": False,
        "entitlement_admitted": False,
        "billing_admitted": False,
        "ward_effect_authorized": False,
        "effect_authority": False,
        "provider_effect": False,
        "return_applied": False,
        "do_not_retry": False,
    }
    if (review["transport_mode"] == "PRIVATE_BINS_CUSTODY"
            and _requires_application_scope(profile)):
        # An approval must pin the host-resolved destination identity, not
        # merely the release. Do not expose the host path as a request field.
        require_application_scope_kernel()
        scope = _registered_application_scope(_installed_private_custody, review)
        review["application_scope_binding_sha256"] = _application_scope_binding_sha256(scope)
    review["review_digest"] = hashlib.sha256(_canonical(review)).hexdigest()
    return review


def apply_product_release(*, release_lock: object, framework_binding_receipt: object,
                          framework_generation: object, node: object,
                          review_digest: object, approved: object,
                          _installed_private_custody=None) -> dict:
    _require(approved is True, "PRODUCT_EXACT_APPROVAL_REQUIRED")
    _require(isinstance(review_digest, str) and SHA256.fullmatch(review_digest),
             "PRODUCT_REVIEW_DIGEST_INVALID")
    review = inspect_product_release(
        release_lock=release_lock,
        framework_binding_receipt=framework_binding_receipt,
        framework_generation=framework_generation,
        node=node,
        _installed_private_custody=_installed_private_custody,
    )
    _require(review["review_digest"] == review_digest,
             "PRODUCT_RELEASE_CHANGED_SINCE_REVIEW")
    try:
        install_options = {}
        lock = Path(release_lock)
        transport = nullcontext(None)
        scope = None
        if review["transport_mode"] == "PRIVATE_BINS_CUSTODY":
            _require(_installed_private_custody is not None,
                     "PRIVATE_CUSTODY_INSTALLED_CAPABILITY_UNBOUND")
            profile = load_bundle_profile(
                lock, allowed_hosts=frozenset(),
                private_transport=review["private_transport"],
            )
            base_url = getattr(_installed_private_custody, "base_url", None)
            try:
                endpoint = urlsplit(base_url)
                endpoint_port = endpoint.port
                endpoint_origin = f"{endpoint.scheme}://{endpoint.netloc}"
            except (TypeError, ValueError) as exc:
                raise ProductReceiverError("PRIVATE_CUSTODY_ENDPOINT_MISMATCH") from exc
            _require(endpoint_origin == review["private_transport"]["endpoint_origin"]
                     and endpoint.path in ("", "/")
                     and not endpoint.username and not endpoint.password
                     and not endpoint.query and not endpoint.fragment
                     and (endpoint_port is None or 1 <= endpoint_port <= 65535),
                     "PRIVATE_CUSTODY_ENDPOINT_MISMATCH")
            if _requires_application_scope(profile):
                require_application_scope_kernel()
                scope = _registered_application_scope(_installed_private_custody, review)
                _require(_application_scope_binding_sha256(scope)
                         == review.get("application_scope_binding_sha256"),
                         "PRODUCT_APPLICATION_ROOT_CHANGED_SINCE_REVIEW")
            transport = _private_prebuilt_payload_reader(
                review=review, profile=profile, private_custody=_installed_private_custody,
            )
        elif _installed_private_custody is not None:
            raise ProductReceiverError("PRIVATE_CUSTODY_CAPABILITY_MODE_MISMATCH")
        elif (lock.parent / "payloads").exists() or (lock.parent / "payloads").is_symlink():
            profile = load_bundle_profile(lock, allowed_hosts=frozenset(review["provider_hosts"]))
            install_options["fetch"] = _offline_payload_reader(lock, profile)
        with transport as private_fetch:
            if private_fetch is not None:
                install_options["fetch"] = private_fetch
            if scope is not None:
                _require(_registered_application_scope(_installed_private_custody, review) == scope,
                         "PRODUCT_APPLICATION_ROOT_CHANGED_AFTER_ACQUISITION")
                install_options["application_root"] = scope[0]
            installed = release_binding.install_from_installed_framework_release(
                Path(release_lock),
                product_ref=review["product_ref"],
                consumer_ref=CONSUMER_REF,
                framework_binding_receipt=Path(framework_binding_receipt),
                expected_framework_generation=framework_generation,
                node_binary=review["node"]["path"],
                expected_distribution_sha256=review["distribution_sha256"],
                **install_options,
            )
    except (BundleError, OSError, TypeError, ValueError) as exc:
        raise ProductReceiverError(
            "PRODUCT_INSTALL_OUTCOME_UNVERIFIED_CHECK_SAVED_STATE_DO_NOT_RETRY"
        ) from exc
    _require(isinstance(installed, dict)
             and installed.get("state") == "INSTALLED_BYTES_VERIFIED"
             and installed.get("profile_id") == review["profile_id"]
             and installed.get("lock_sha256") == review["approved_lock_sha256"],
             "PRODUCT_INSTALL_READBACK_MISMATCH")
    return {
        **review,
        "phase": "PRODUCT_BYTES_INSTALLED_READBACK_VERIFIED",
        "state": "PRODUCT_BYTES_INSTALLED_READBACK_VERIFIED",
        "installed_bytes_verified": True,
        "installation": installed,
        "runtime_generation_verified": False,
        "services_started": False,
        "product_api_admitted": False,
        "entitlement_admitted": False,
        "billing_admitted": False,
        "ward_effect_authorized": False,
        "effect_authority": False,
        "provider_effect": False,
        "return_applied": False,
        "do_not_retry": False,
    }
