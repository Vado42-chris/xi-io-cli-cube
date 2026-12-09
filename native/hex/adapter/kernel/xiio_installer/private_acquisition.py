"""Authenticated private artifact acquisition for the installer receiving path.

Scope: byte acquisition from an authenticated private custody reader (BINS
local-file custody route). This module never widens the public distribution
contract: it accepts only an explicitly configured private base URL, requires
an injected authenticated opener, and verifies exact size and SHA-256 before
any byte is written into the staging area.

The authenticated opener is supplied by the caller. No credential is read,
stored, logged, or defaulted here.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import quote, urlsplit

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RESOURCE_REF_RE = re.compile(r"^bins:resource:[0-9a-zA-Z._:-]{1,200}$")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class PrivateAcquisitionError(RuntimeError):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code


# opener(url, headers) -> (status:int, body:bytes). Must attach the caller's own auth.
AuthenticatedOpener = Callable[[str, dict[str, str]], tuple[int, bytes]]

# Exact-version reads require these headers to equal the Ward-admitted decision.
REQUIRED_ADMISSION_HEADERS = (
    "x-xiio-job-ref", "x-xiio-work-ref", "x-xiio-occurrence-id", "x-xiio-generation",
    "x-xiio-requester-principal-ref", "x-xiio-requester-device-ref", "x-xiio-storage-binding-ref",
)


@dataclass(frozen=True)
class PrivateCustodyEndpoint:
    base_url: str

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if parts.scheme not in ("https", "http"):
            raise PrivateAcquisitionError("PRIVATE_ENDPOINT_SCHEME_REFUSED")
        if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS:
            raise PrivateAcquisitionError("PRIVATE_ENDPOINT_PLAINTEXT_REFUSED")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise PrivateAcquisitionError("PRIVATE_ENDPOINT_CREDENTIAL_IN_URL_REFUSED")
        if not parts.hostname:
            raise PrivateAcquisitionError("PRIVATE_ENDPOINT_HOST_MISSING")


def build_custody_url(endpoint: PrivateCustodyEndpoint, resource_ref: str, version_ref: str) -> str:
    if not RESOURCE_REF_RE.match(resource_ref):
        raise PrivateAcquisitionError("RESOURCE_REF_INVALID")
    if not version_ref or any(c in version_ref for c in "\r\n\t "):
        raise PrivateAcquisitionError("VERSION_REF_INVALID")
    base = endpoint.base_url.rstrip("/")
    return (
        f"{base}/api/resources/local-files/{quote(resource_ref, safe='')}"
        f"?version_ref={quote(version_ref, safe='')}"
    )


def _safe_destination(staging_root: Path, rel: str) -> Path:
    # Inspect the raw string: PurePosixPath silently collapses "a//b" and "./x".
    raw_parts = rel.split("/")
    if rel.startswith("/") or "\\" in rel or any(part in ("", ".", "..") for part in raw_parts):
        raise PrivateAcquisitionError("DESTINATION_PATH_REFUSED")
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts:
        raise PrivateAcquisitionError("DESTINATION_PATH_REFUSED")
    root = staging_root.resolve()
    target = (root / Path(*p.parts)).resolve()
    if root not in target.parents:
        raise PrivateAcquisitionError("DESTINATION_ESCAPES_STAGING")
    return target


def acquire_private_artifact(
    *,
    opener: AuthenticatedOpener,
    endpoint: PrivateCustodyEndpoint,
    resource_ref: str,
    version_ref: str,
    expected_sha256: str,
    expected_size: int,
    staging_root: Path,
    destination: str,
    admission_headers: dict[str, str],
) -> dict:
    """Fetch one private artifact, verify exact size and digest, then stage it.

    Nothing is written to the destination unless every check passes. A failed
    attempt leaves no partial file behind.
    """
    if not SHA256_RE.match(expected_sha256):
        raise PrivateAcquisitionError("EXPECTED_SHA256_INVALID")
    if not isinstance(expected_size, int) or expected_size < 0:
        raise PrivateAcquisitionError("EXPECTED_SIZE_INVALID")

    missing = [h for h in REQUIRED_ADMISSION_HEADERS if not admission_headers.get(h)]
    if missing:
        raise PrivateAcquisitionError("ADMISSION_HEADERS_INCOMPLETE", ",".join(missing))

    target = _safe_destination(staging_root, destination)
    url = build_custody_url(endpoint, resource_ref, version_ref)
    status, body = opener(url, dict(admission_headers))
    if status in (401, 403):
        raise PrivateAcquisitionError("PRIVATE_CUSTODY_UNAUTHORIZED", f"status={status}")
    if status != 200:
        raise PrivateAcquisitionError("PRIVATE_CUSTODY_HTTP_ERROR", f"status={status}")
    if len(body) != expected_size:
        raise PrivateAcquisitionError("ARTIFACT_SIZE_MISMATCH")
    digest = hashlib.sha256(body).hexdigest()
    if digest != expected_sha256:
        raise PrivateAcquisitionError("ARTIFACT_DIGEST_MISMATCH")

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".acq-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return {
        "schema_version": "xiio.installer.private-acquisition-receipt/v1",
        "resource_ref": resource_ref,
        "version_ref": version_ref,
        "destination": destination,
        "size": len(body),
        "sha256": digest,
        "provider_effect": False,
        "effect_authority": False,
    }
