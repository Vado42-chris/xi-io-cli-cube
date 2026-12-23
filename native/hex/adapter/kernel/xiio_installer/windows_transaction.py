from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import platform
import shutil
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from .manifest import ProductManifest, SHA256_RE, sha256_file, verify_payload
from .transaction import PlanItem, TransactionError

WINDOWS_CONTENT_MODE = 0o644


def windows_roots(env: dict[str, str] | None = None) -> dict[str, Path]:
    """Map the existing manifest scopes onto user-scoped Windows roots.

    Scope names remain stable so product manifests do not fork by platform.
    This adapter intentionally supports user-scoped content only. Executable,
    service, ACL and machine-wide semantics remain separate qualifications.
    """
    e = os.environ if env is None else env
    appdata = str(e.get("APPDATA", "")).strip()
    local = str(e.get("LOCALAPPDATA", "")).strip()
    if not appdata or not local:
        raise TransactionError("windows transaction: APPDATA and LOCALAPPDATA required")
    roots = {
        "xdg_config": Path(appdata),
        "xdg_data": Path(local),
        "xdg_state": Path(local),
        "xdg_cache": Path(local),
    }
    if any(not root.is_absolute() for root in roots.values()):
        raise TransactionError("windows transaction: absolute semantic roots required")
    return roots


def _linklike(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _dest_path(scope: str, rel: str, roots: dict[str, Path]) -> Path:
    if scope not in roots:
        raise TransactionError(f"unknown destination scope: {scope}")
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or ".." in p.parts:
        raise TransactionError(f"windows transaction: invalid destination: {scope}:{rel}")
    root = roots[scope].resolve()
    candidate = root.joinpath(*p.parts)
    resolved = candidate.resolve(strict=False)
    if root != resolved and root not in resolved.parents:
        raise TransactionError(f"destination escapes scope: {scope}:{rel}")
    current = candidate
    while True:
        if _linklike(current):
            raise TransactionError(f"windows transaction: reparse/symlink path refused: {scope}:{rel}")
        if current == root:
            break
        if current.parent == current:
            raise TransactionError(f"windows transaction: root boundary lost: {scope}:{rel}")
        current = current.parent
    return candidate


def resolve_windows_destination(
    scope: str,
    destination: str,
    env: dict[str, str] | None = None,
) -> Path:
    return _dest_path(scope, destination, windows_roots(env))


def _receipt_path(path: Path, roots: dict[str, Path]) -> Path:
    if not path.is_absolute():
        raise TransactionError("windows transaction: absolute receipt path required")
    state_root = roots["xdg_state"].resolve()
    resolved = path.resolve(strict=False)
    if state_root != resolved and state_root not in resolved.parents:
        raise TransactionError("windows transaction: receipt must be under user state root")
    current = path
    while True:
        if _linklike(current):
            raise TransactionError("windows transaction: receipt path reparse/symlink refused")
        if current == state_root:
            break
        if current.parent == current:
            raise TransactionError("windows transaction: receipt root boundary lost")
        current = current.parent
    return path


def _require_content_mode(manifest: ProductManifest) -> None:
    for entry in manifest.entries:
        if entry.mode != WINDOWS_CONTENT_MODE:
            raise TransactionError(
                f"windows transaction: executable/private mode unqualified: "
                f"{entry.destination_scope}:{entry.destination}"
            )


def plan_install_windows(
    manifest: ProductManifest,
    payload_root: Path,
    env: dict[str, str] | None = None,
    *,
    system: str | None = None,
    verified_predecessor: tuple[ProductManifest, Path, str] | None = None,
) -> list[PlanItem]:
    observed = system or platform.system()
    if verified_predecessor is not None:
        if observed!="Windows" or os.name!="nt":
            raise TransactionError("WINDOWS_NATIVE_ORIGIN_HOST_REQUIRED")
        return _plan_native_windows_verified_upgrade(manifest,payload_root,env,verified_predecessor)
    if observed != "Windows":
        raise TransactionError("windows transaction: Windows host required")
    verify_payload(manifest, payload_root)
    _require_content_mode(manifest)
    roots = windows_roots(env)
    plan: list[PlanItem] = []
    # Multiple manifest scopes can map to the same Windows root. Windows path
    # identity is case-insensitive, so plan by the resolved physical target.
    destinations: set[str] = set()
    for entry in manifest.entries:
        dest = _dest_path(entry.destination_scope, entry.destination, roots)
        identity = os.path.normcase(str(dest)).casefold()
        if identity in destinations:
            raise TransactionError("windows transaction: duplicate resolved destination")
        destinations.add(identity)
        if dest.exists() and not dest.is_file():
            raise TransactionError(
                f"windows transaction: destination is not a regular file: "
                f"{entry.destination_scope}:{entry.destination}"
            )
        existing = sha256_file(dest) if dest.is_file() else None
        if existing == entry.sha256:
            action = "noop_same_hash"
        elif dest.exists():
            if entry.overwrite in {"fail", "same_hash_ok"}:
                raise TransactionError(
                    f"destination exists with different content: "
                    f"{entry.destination_scope}:{entry.destination}"
                )
            action = "backup_replace"
        else:
            action = "create"
        plan.append(
            PlanItem(
                entry.source,
                entry.destination_scope,
                entry.destination,
                action,
                entry.sha256,
                existing,
                entry.mode,
                None,
                entry.overwrite,
            )
        )
    return plan


def _missing_parent_dirs(parent: Path, root: Path) -> list[Path]:
    resolved_root = root.resolve()
    current = parent
    missing: list[Path] = []
    while current != resolved_root:
        resolved = current.resolve(strict=False)
        if resolved_root != resolved and resolved_root not in resolved.parents:
            raise TransactionError("windows transaction: created directory escaped root")
        if _linklike(current):
            raise TransactionError("windows transaction: reparse/symlink parent refused")
        if not current.exists():
            missing.append(current)
        if current.parent == current:
            raise TransactionError("windows transaction: parent root boundary lost")
        current = current.parent
    return list(reversed(missing))


def _atomic_copy(source: Path, destination: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".xiio-win-install-", dir=destination.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream, source.open("rb") as src:
            shutil.copyfileobj(src, stream, length=1024 * 1024)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, destination)
    finally:
        if tmp.exists():
            tmp.unlink()


def _atomic_restore(source: Path, destination: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".xiio-win-rollback-", dir=destination.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream, source.open("rb") as src:
            shutil.copyfileobj(src, stream, length=1024 * 1024)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, destination)
    finally:
        if tmp.exists():
            tmp.unlink()


def apply_install_windows(
    manifest: ProductManifest,
    payload_root: Path,
    receipt_path: Path,
    env: dict[str, str] | None = None,
    *,
    system: str | None = None,
    inject_failure_after: int | None = None,
    native_fresh_predecessor: bool = False,
    verified_predecessor: tuple[ProductManifest,Path,str] | None = None,
    approved_windows_plan_sha256: str | None = None,
) -> dict[str, Any]:
    if verified_predecessor is not None:
        if native_fresh_predecessor or system not in (None,"Windows") or inject_failure_after is not None:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_REQUEST_CONFLICT")
        return _apply_native_verified_upgrade(manifest,payload_root,receipt_path,env,verified_predecessor,approved_windows_plan_sha256)
    if approved_windows_plan_sha256 is not None:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_PREDECESSOR_REQUIRED")
    if native_fresh_predecessor:
        if system not in (None,"Windows") or inject_failure_after is not None:
            raise TransactionError("WINDOWS_NATIVE_ORIGIN_HOST_REQUIRED")
        return _apply_native_fresh_origin(manifest,payload_root,receipt_path,env)
    plan = plan_install_windows(manifest, payload_root, env, system=system)
    roots = windows_roots(env)
    _receipt_path(receipt_path, roots)
    if receipt_path.exists():
        raise TransactionError("receipt path already exists")
    backup_root = receipt_path.parent / (receipt_path.stem + ".rollback")
    if _linklike(backup_root):
        raise TransactionError("windows transaction: rollback custody path refused")
    if backup_root.exists() and (not backup_root.is_dir() or any(backup_root.iterdir())):
        raise TransactionError("windows transaction: rollback custody occupied")

    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    backup_root.mkdir(parents=True, exist_ok=True)
    completed: list[dict[str, Any]] = []
    receipt_tmp: Path | None = None
    receipt_published = False
    try:
        for index, item in enumerate(plan):
            root = roots[item.destination_scope].resolve()
            dest = _dest_path(item.destination_scope, item.destination, roots)
            created_paths = _missing_parent_dirs(dest.parent, root)
            created_dirs = [path.relative_to(root).as_posix() for path in created_paths]
            for directory in created_paths:
                directory.mkdir()
            row: dict[str, Any] = {
                **item.__dict__,
                "backup": None,
                "installed_sha256": None,
                "installed_mode": None,
                "mode_semantics": "WINDOWS_CONTENT_ONLY",
                "created_dirs": created_dirs,
                "write_committed": False,
            }
            completed.append(row)
            if item.action == "noop_same_hash":
                row["installed_sha256"] = item.expected_sha256
                continue

            src = payload_root.resolve() / item.source
            if item.action == "backup_replace":
                backup = backup_root / f"{index:04d}.bak"
                shutil.copyfile(dest, backup)
                if _linklike(backup) or not backup.is_file() or sha256_file(backup) != item.existing_sha256:
                    raise TransactionError(
                        f"windows transaction: backup custody mismatch: "
                        f"{item.destination_scope}:{item.destination}"
                    )
                row["backup"] = backup.name

            _atomic_copy(src, dest)
            row["write_committed"] = True
            installed = sha256_file(dest)
            row["installed_sha256"] = installed
            if installed != item.expected_sha256:
                raise TransactionError(
                    f"windows transaction: post-write digest mismatch: "
                    f"{item.destination_scope}:{item.destination}"
                )
            if inject_failure_after is not None and len(completed) >= inject_failure_after:
                raise TransactionError("injected failure")

        receipt = {
            "schema_version": "xiio-installer-receipt-v1",
            "product_id": manifest.product_id,
            "profile_id": manifest.profile_id,
            "version": manifest.version,
            "channel": manifest.channel,
            "fixture": manifest.fixture,
            "platform_family": "windows",
            "mode_semantics": "WINDOWS_CONTENT_ONLY",
            "entries": completed,
            "absolute_paths_redacted": True,
        }
        if os.name == "nt":
            from .windows_file_custody import write_windows_private_receipt
            receipt_tmp = receipt_path.parent / (f".{receipt_path.name}.{uuid.uuid4().hex}.tmp")
            write_windows_private_receipt(receipt_tmp,(json.dumps(receipt,indent=2,sort_keys=True)+"\n").encode("utf-8"))
            # Windows rename refuses an occupied destination, unlike replace.
            os.rename(receipt_tmp,receipt_path)
        else:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{receipt_path.name}.", suffix=".tmp", dir=receipt_path.parent
            )
            os.close(fd)
            receipt_tmp = Path(tmp_name)
            receipt_tmp.write_text(
                json.dumps(receipt, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(receipt_tmp, receipt_path)
        receipt_published = True
        receipt_tmp = None
        if not any(backup_root.iterdir()):
            backup_root.rmdir()
        return receipt
    except Exception:
        # Never destroy the only original-byte backups when rollback itself
        # failed. Retain custody and the failure for independent recovery.
        rollback_succeeded = False
        try:
            _rollback_rows(completed, backup_root, roots, strict_drift=False)
            rollback_succeeded = True
        finally:
            if receipt_tmp is not None and receipt_tmp.exists():
                receipt_tmp.unlink()
            if rollback_succeeded:
                if receipt_published and receipt_path.exists():
                    receipt_path.unlink()
                if backup_root.exists():
                    shutil.rmtree(backup_root)
        raise


def _rollback_rows(
    entries: list[dict[str, Any]],
    backup_root: Path,
    roots: dict[str, Path],
    *,
    strict_drift: bool,
) -> None:
    if strict_drift:
        # Validate the entire receipt and all current destinations/backups
        # before the first restore or unlink. A late drift must not leave
        # the earlier entries partially rolled back.
        for row in entries:
            scope = row.get("destination_scope")
            destination = row.get("destination")
            if not isinstance(scope, str) or not isinstance(destination, str):
                raise TransactionError("windows rollback: invalid destination identity")
            dest = _dest_path(scope, destination, roots)
            action = row.get("action")
            if action == "noop_same_hash":
                continue
            if action not in {"create", "backup_replace"} or row.get("write_committed") is not True:
                raise TransactionError("windows rollback: entry not committed")
            digest = row.get("installed_sha256")
            if (
                not isinstance(digest, str)
                or not SHA256_RE.fullmatch(digest)
                or not dest.is_file()
                or _linklike(dest)
                or sha256_file(dest) != digest
            ):
                raise TransactionError(f"windows rollback refused due to drift: {scope}:{destination}")
            if action == "backup_replace":
                backup_ref = row.get("backup")
                if (
                    not isinstance(backup_ref, str)
                    or not backup_ref.endswith(".bak")
                    or Path(backup_ref).name != backup_ref
                ):
                    raise TransactionError(f"windows rollback: backup reference invalid: {scope}:{destination}")
                backup = backup_root / backup_ref
                existing_sha = row.get("existing_sha256")
                if (
                    not isinstance(existing_sha, str)
                    or not SHA256_RE.fullmatch(existing_sha)
                    or not backup.is_file()
                    or _linklike(backup)
                    or sha256_file(backup) != existing_sha
                ):
                    raise TransactionError(f"windows rollback: backup custody mismatch: {scope}:{destination}")
            if not isinstance(row.get("created_dirs", []), list):
                raise TransactionError("windows rollback: created directory custody invalid")
            root = roots[scope].resolve()
            for rel in row.get("created_dirs", []):
                if not isinstance(rel, str):
                    raise TransactionError("windows rollback: created directory path invalid")
                p = PurePosixPath(rel)
                if p.is_absolute() or ".." in p.parts:
                    raise TransactionError("windows rollback: created directory path invalid")
                directory = root.joinpath(*p.parts)
                _dest_path(scope, str(p), roots)
                if _linklike(directory):
                    raise TransactionError("windows rollback: created directory path invalid")
    for row in reversed(entries):
        scope = row.get("destination_scope")
        destination = row.get("destination")
        if not isinstance(scope, str) or not isinstance(destination, str):
            raise TransactionError("windows rollback: invalid destination identity")
        dest = _dest_path(scope, destination, roots)
        action = row.get("action")
        if action == "noop_same_hash":
            continue
        if action not in {"create", "backup_replace"}:
            raise TransactionError("windows rollback: unsupported action")
        if row.get("write_committed") is not True:
            # Planning/backup preparation is not an applied effect. If the
            # destination was never replaced, the original bytes remain current.
            continue
        installed_sha = row.get("installed_sha256")
        if strict_drift:
            if (
                not isinstance(installed_sha, str)
                or not SHA256_RE.fullmatch(installed_sha)
                or not dest.is_file()
                or _linklike(dest)
                or sha256_file(dest) != installed_sha
            ):
                raise TransactionError(
                    f"windows rollback refused due to drift: {scope}:{destination}"
                )
        backup_ref = row.get("backup")
        if action == "backup_replace":
            if not isinstance(backup_ref, str) or not backup_ref.endswith(".bak"):
                raise TransactionError(
                    f"windows rollback: backup reference invalid: {scope}:{destination}"
                )
            backup = backup_root / backup_ref
            existing_sha = row.get("existing_sha256")
            if (
                not isinstance(existing_sha, str)
                or not SHA256_RE.fullmatch(existing_sha)
                or not backup.is_file()
                or _linklike(backup)
                or sha256_file(backup) != existing_sha
            ):
                raise TransactionError(
                    f"windows rollback: backup custody mismatch: {scope}:{destination}"
                )
            _atomic_restore(backup, dest)
        elif dest.exists():
            dest.unlink()

        root = roots[scope].resolve()
        created_dirs = row.get("created_dirs", [])
        if not isinstance(created_dirs, list):
            raise TransactionError("windows rollback: created directory custody invalid")
        for rel in sorted(
            (str(value) for value in created_dirs),
            key=lambda value: len(PurePosixPath(value).parts),
            reverse=True,
        ):
            p = PurePosixPath(rel)
            if p.is_absolute() or ".." in p.parts:
                raise TransactionError("windows rollback: created directory path invalid")
            directory = root.joinpath(*p.parts)
            try:
                directory.rmdir()
            except OSError:
                pass


def rollback_windows(
    receipt_path: Path,
    env: dict[str, str] | None = None,
    *,
    system: str | None = None,
) -> dict[str, Any]:
    observed = system or platform.system()
    if observed != "Windows":
        raise TransactionError("windows transaction: Windows host required")
    roots = windows_roots(env)
    _receipt_path(receipt_path, roots)
    if not receipt_path.is_file():
        raise TransactionError("windows rollback: receipt untrusted")
    if os.name == "nt":
        from .windows_file_custody import read_windows_private_receipt,WindowsFileCustodyError
        try:
            receipt_bytes=read_windows_private_receipt(receipt_path)
        except WindowsFileCustodyError as exc:
            raise TransactionError("windows rollback: receipt custody invalid") from exc
    else:
        receipt_bytes=receipt_path.read_bytes()
    receipt=json.loads(receipt_bytes.decode("utf-8"))
    if (
        receipt.get("schema_version") != "xiio-installer-receipt-v1"
        or receipt.get("platform_family") != "windows"
        or receipt.get("mode_semantics") != "WINDOWS_CONTENT_ONLY"
    ):
        raise TransactionError("windows rollback: receipt schema/platform mismatch")
    entries = receipt.get("entries")
    if not isinstance(entries, list):
        raise TransactionError("windows rollback: receipt entries invalid")
    backup_root = receipt_path.parent / (receipt_path.stem + ".rollback")
    if _linklike(backup_root):
        raise TransactionError("windows rollback: custody path refused")
    _rollback_rows(entries, backup_root, roots, strict_drift=True)

    for row in entries:
        action = row.get("action")
        if action == "noop_same_hash":
            continue
        dest = _dest_path(row["destination_scope"], row["destination"], roots)
        if action == "create":
            if dest.exists():
                raise TransactionError("windows rollback: created file remains")
        else:
            existing_sha = row.get("existing_sha256")
            if not dest.is_file() or sha256_file(dest) != existing_sha:
                raise TransactionError("windows rollback: restored bytes mismatch")
    return {
        "schema": "xiio-installer-windows-rollback-readback/v1",
        "state": "ROLLED_BACK_VERIFIED",
        "product_id": receipt.get("product_id"),
        "version": receipt.get("version"),
        "receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
        "effect_authority": False,
        "provider_effect": False,
    }


def verify_windows_content_readback(path: Path, expected_sha256: str) -> None:
    if os.name == "nt":
        from .windows_file_custody import hash_windows_content,WindowsFileCustodyError
        try:
            if not SHA256_RE.fullmatch(expected_sha256) or hash_windows_content(path)!=expected_sha256:
                raise TransactionError("windows transaction: content readback mismatch")
        except WindowsFileCustodyError as exc:
            raise TransactionError("windows transaction: content custody mismatch") from exc
        return
    if (
        _linklike(path)
        or not path.is_file()
        or not SHA256_RE.fullmatch(expected_sha256)
        or sha256_file(path) != expected_sha256
    ):
        raise TransactionError("windows transaction: content readback mismatch")



NATIVE_WINDOWS_ORIGIN_SCHEMA = "xiio-installer-windows-native-origin/v2"


def _manifest_identity(manifest: ProductManifest) -> str:
    return hashlib.sha256(json.dumps(manifest.raw, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def native_windows_mode_semantics(scope, mode):
    if mode==0o644:
        return "WINDOWS_CONTENT_ONLY"
    if mode==0o600 and scope=="xdg_config":
        return "WINDOWS_OWNER_PRIVATE"
    if scope=="xdg_data" and mode in (0o400,0o500):
        return "WINDOWS_OWNER_PRIVATE_READ_ONLY" if mode==0o400 else "WINDOWS_OWNER_PRIVATE_READ_EXECUTE"
    raise TransactionError("WINDOWS_NATIVE_PRIVATE_MODE_UNQUALIFIED")


def _native_mode_evidence(scope,mode):
    semantics=native_windows_mode_semantics(scope,mode)
    return {"mode_semantics":semantics,"installed_mode":None} if semantics!="WINDOWS_CONTENT_ONLY" else {}


def _native_immutable_mode(scope,mode):
    return mode if scope=="xdg_data" and mode in (0o400,0o500) else None


def _native_origin_mode_semantics(manifest):
    return "WINDOWS_MIXED_NATIVE_CUSTODY" if any(native_windows_mode_semantics(i.destination_scope,i.mode)!="WINDOWS_CONTENT_ONLY" for i in manifest.entries) else "WINDOWS_CONTENT_ONLY"


def _native_target_root(roots,scope,mode):
    return roots["xdg_config"] if native_windows_mode_semantics(scope,mode)=="WINDOWS_OWNER_PRIVATE" else roots["xdg_state"]


def _private_native_config_custody(roots, rows):
    from .windows_file_custody import hold_windows_private_receipt_parent, require_windows_ntfs_volume, windows_held_directory_identity
    if not any(native_windows_mode_semantics(scope,mode)=="WINDOWS_OWNER_PRIVATE" for scope,mode in rows):
        return None
    config,state=roots["xdg_config"],roots["xdg_state"]
    if config==state or config.is_relative_to(state) or state.is_relative_to(config) or config!=config.resolve(strict=True):
        raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_UNQUALIFIED")
    require_windows_ntfs_volume(config)
    with hold_windows_private_receipt_parent(config/".xiio-private-root-probe",config) as c, hold_windows_private_receipt_parent(state/".xiio-state-root-probe",state) as d:
        auth=windows_held_directory_identity(c)
        if auth.split(":")[0]!=windows_held_directory_identity(d).split(":")[0]:
            raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_VOLUME_MISMATCH")
        return {"root_id":auth,"coordinate_sha256":hashlib.sha256(str(config).casefold().encode()).hexdigest()}


def _native_origin_coordinates(manifest, roots, receipt_path):
    """Scope native issuance to existing private parents inside the exact state root."""
    state=roots["xdg_state"]
    if state!=state.resolve(strict=True):
        raise TransactionError("WINDOWS_NATIVE_ORIGIN_ROOT_UNQUALIFIED")
    _receipt_path(receipt_path,roots)
    candidates=[]
    physical={os.path.normcase(str(receipt_path))}
    for item in manifest.entries:
        if any(mark in item.destination for mark in ("\\",":")):
            raise TransactionError("WINDOWS_NATIVE_ORIGIN_COORDINATE_INVALID")
        candidate=_dest_path(item.destination_scope,item.destination,roots)
        key=os.path.normcase(str(candidate))
        target_root=_native_target_root(roots,item.destination_scope,item.mode)
        if key in physical or not candidate.parent.is_relative_to(target_root) or not candidate.parent.is_dir():
            raise TransactionError("WINDOWS_NATIVE_ORIGIN_COORDINATE_INVALID")
        physical.add(key)
        candidates.append((item,candidate))
    if not candidates:
        raise TransactionError("WINDOWS_NATIVE_ORIGIN_DENOMINATOR_EMPTY")
    return state,candidates


def _native_file_table(candidates):
    from .windows_file_custody import observe_windows_bound_file
    rows=[];seen=set()
    for item,target in candidates:
        current=observe_windows_bound_file(target,immutable_mode=_native_immutable_mode(item.destination_scope,item.mode))
        if (current["sha256"],current["size"])!=(item.sha256,item.size) or current["file_id"] in seen:
            raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_DRIFT")
        seen.add(current["file_id"])
        rows.append(dict(destination_scope=item.destination_scope,destination=item.destination,**current))
    return rows


def _json_receipt(body):
    return (json.dumps(body,sort_keys=True,separators=(",",":"))+"\n").encode("utf-8")


def _apply_native_fresh_origin(manifest, payload_root, receipt_path, env):
    from contextlib import ExitStack
    from .windows_file_custody import (
        hold_windows_private_receipt_parent, windows_held_directory_identity,
        publish_windows_private_receipt, publish_windows_immutable_payload, WindowsFileCustodyError, _open_file, require_windows_ntfs_volume,
        WINDOWS_PRIVATE_RECEIPT_MAX_BYTES, WINDOWS_IMMUTABLE_PAYLOAD_MAX_BYTES,
    )
    if os.name!="nt":
        raise TransactionError("WINDOWS_NATIVE_ORIGIN_HOST_REQUIRED")
    verify_payload(manifest,payload_root)
    roots=windows_roots(env)
    state,candidates=_native_origin_coordinates(manifest,roots,receipt_path)
    require_windows_ntfs_volume(state)
    config_custody=_private_native_config_custody(roots,((i.destination_scope,i.mode) for i,_ in candidates))
    intent=receipt_path.with_name(f".{receipt_path.name}.native-origin-intent.json")
    # Never apply again to incomplete/unknown state; this mode does not
    # remove partially created files, and does not claim rollback support.
    with ExitStack() as stack:
        stack.enter_context(hold_windows_private_receipt_parent(receipt_path,state))
        with hold_windows_private_receipt_parent(state/".xiio-origin-probe",state) as root_handle:
            root_id=windows_held_directory_identity(root_handle)
        if config_custody is not None:
            cfg=roots["xdg_config"]
            held_config=stack.enter_context(hold_windows_private_receipt_parent(cfg/".xiio-private-root-probe",cfg))
            if windows_held_directory_identity(held_config)!=config_custody["root_id"]:
                raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_DRIFT")
        if receipt_path.exists() or intent.exists():
            raise TransactionError("WINDOWS_NATIVE_FRESH_TARGET_OCCUPIED")
        sources=[]
        total=0
        for item,target in candidates:
            payload_root_scope=_native_target_root(roots,item.destination_scope,item.mode)
            parent_handle=stack.enter_context(hold_windows_private_receipt_parent(target,payload_root_scope))
            parent_id=windows_held_directory_identity(parent_handle)
            if target.exists() or parent_id.split(":")[0]!=root_id.split(":")[0]:
                raise TransactionError("WINDOWS_NATIVE_FRESH_TARGET_OCCUPIED")
            total+=item.size
            immutable=_native_immutable_mode(item.destination_scope,item.mode)
            limit=WINDOWS_IMMUTABLE_PAYLOAD_MAX_BYTES if immutable is not None else WINDOWS_PRIVATE_RECEIPT_MAX_BYTES
            if not 0<item.size<=limit or total>WINDOWS_IMMUTABLE_PAYLOAD_MAX_BYTES:
                raise TransactionError("WINDOWS_NATIVE_ORIGIN_PAYLOAD_BOUNDS")
            source=payload_root.resolve()/item.source
            content=source.read_bytes()
            if len(content)!=item.size or hashlib.sha256(content).hexdigest()!=item.sha256:
                raise TransactionError("WINDOWS_NATIVE_ORIGIN_PAYLOAD_CHANGED")
            sources.append((content,target,parent_id,payload_root_scope,immutable))
        manifest_sha=_manifest_identity(manifest)
        expected=dict(schema_version=NATIVE_WINDOWS_ORIGIN_SCHEMA, product_id=manifest.product_id,
                      profile_id=manifest.profile_id, version=manifest.version, channel=manifest.channel,
                      fixture=manifest.fixture, manifest_sha256=manifest_sha, platform_family="windows",
                      mode_semantics=_native_origin_mode_semantics(manifest), root_id=root_id,
                      root_coordinate_sha256=hashlib.sha256(str(state).casefold().encode()).hexdigest())
        if config_custody is not None:
            expected["private_config_custody"]=config_custody
            expected["mode_semantics"]="WINDOWS_MIXED_NATIVE_CUSTODY"
        try:
            publish_windows_private_receipt(intent,_json_receipt({
                **expected,"state":"FRESH_ORIGIN_INTENT_UNRESOLVED",
                "planned_entries":[[i.destination_scope,i.destination,i.sha256] for i,_p in candidates],
            }),approved_root=state)
            published_ids=[
                (publish_windows_immutable_payload(target,content,approved_root=selected_root,mode=immutable)
                 if immutable is not None else publish_windows_private_receipt(target,content,approved_root=selected_root,capture_native_file_identity=True))
                for content,target,_,selected_root,immutable in sources
            ]
            for _,target in candidates:
                stack.enter_context(_open_file(target,private=True))
            rows=_native_file_table(candidates)
            for row, (_,_,parent_id,_,_),published,(item,_) in zip(rows,sources,published_ids,candidates,strict=True):
                if row["file_id"]!=published or row["file_id"].split(":")[0]!=root_id.split(":")[0]:
                    raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_DRIFT")
                row["parent_id"]=parent_id
                row.update(_native_mode_evidence(item.destination_scope,item.mode))
            receipt={**expected,"state":"FRESH_CONTENT_VERIFIED","native_predecessor":True,
                     "effect_authority":False,"provider_effect":False,"entries":rows}
            publish_windows_private_receipt(receipt_path,_json_receipt(receipt),approved_root=state)
            return receipt
        except (WindowsFileCustodyError,OSError) as exc:
            raise TransactionError("WINDOWS_NATIVE_ORIGIN_UNCONFIRMED") from exc


@contextmanager
def hold_native_windows_predecessor(manifest, receipt_path, *, expected_receipt_sha256, env=None):
    from contextlib import ExitStack
    from .windows_file_custody import (
        hold_windows_private_receipt_parent, windows_held_directory_identity,
        read_windows_private_receipt, WindowsFileCustodyError, _open_file, require_windows_ntfs_volume,
    )
    if os.name!="nt":
        raise TransactionError("WINDOWS_NATIVE_ORIGIN_HOST_REQUIRED")
    roots=windows_roots(env)
    state,candidates=_native_origin_coordinates(manifest,roots,receipt_path)
    require_windows_ntfs_volume(state)
    config_custody=_private_native_config_custody(roots,((i.destination_scope,i.mode) for i,_ in candidates))
    try:
        with ExitStack() as stack:
            stack.enter_context(hold_windows_private_receipt_parent(receipt_path,state))
            stack.enter_context(_open_file(receipt_path,private=True))
            raw=read_windows_private_receipt(receipt_path)
            if not isinstance(expected_receipt_sha256,str) or not SHA256_RE.fullmatch(expected_receipt_sha256) or hashlib.sha256(raw).hexdigest()!=expected_receipt_sha256:
                raise TransactionError("WINDOWS_NATIVE_ORIGIN_RECEIPT_DIGEST")
            r=json.loads(raw.decode("utf-8"))
            if (not isinstance(r,dict) or r.get("schema_version")!=NATIVE_WINDOWS_ORIGIN_SCHEMA
                or r.get("state")!="FRESH_CONTENT_VERIFIED" or r.get("native_predecessor") is not True
                or r.get("platform_family")!="windows"
                or r.get("provider_effect") is not False or r.get("effect_authority") is not False
                or r.get("mode_semantics")!=_native_origin_mode_semantics(manifest)
                or r.get("private_config_custody")!=config_custody
                or r.get("manifest_sha256")!=_manifest_identity(manifest)
                or (r.get("product_id"),r.get("profile_id"),r.get("version"),r.get("channel"),r.get("fixture"))
                    !=(manifest.product_id,manifest.profile_id,manifest.version,manifest.channel,manifest.fixture)):
                raise TransactionError("WINDOWS_NATIVE_ORIGIN_REQUIRED")
            with hold_windows_private_receipt_parent(state/".xiio-origin-probe",state) as root_handle:
                root_id=windows_held_directory_identity(root_handle)
            if (r.get("root_id")!=root_id
                or r.get("root_coordinate_sha256")!=hashlib.sha256(str(state).casefold().encode()).hexdigest()):
                raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_ROOT_DRIFT")
            if config_custody is not None:
                cfg=roots["xdg_config"]
                held_config=stack.enter_context(hold_windows_private_receipt_parent(cfg/".xiio-private-root-probe",cfg))
                if windows_held_directory_identity(held_config)!=config_custody["root_id"]:
                    raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_DRIFT")
            parents=[]
            for item,target in candidates:
                payload_root_scope=_native_target_root(roots,item.destination_scope,item.mode)
                parent=stack.enter_context(hold_windows_private_receipt_parent(target,payload_root_scope))
                parents.append(windows_held_directory_identity(parent))
                stack.enter_context(_open_file(target,private=True))
            rows=_native_file_table(candidates)
            for row,parent,(item,_) in zip(rows,parents,candidates,strict=True):
                row["parent_id"]=parent
                row.update(_native_mode_evidence(item.destination_scope,item.mode))
            if rows!=r.get("entries") or any(row["file_id"].split(":")[0]!=root_id.split(":")[0] for row in rows):
                raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_DRIFT")
            yield {"state":"NATIVE_WINDOWS_PREDECESSOR_VERIFIED","receipt_sha256":expected_receipt_sha256,
                    "file_count":len(rows),"effect_authority":False,"provider_effect":False,"entries":rows}
    except (WindowsFileCustodyError,OSError,ValueError) as exc:
        raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_CUSTODY_FAILED") from exc


def _is_committed_upgrade_receipt(receipt_path,env):
    if os.name!="nt":
        return False
    from .windows_file_custody import read_windows_private_receipt,WindowsFileCustodyError
    try:
        _receipt_path(Path(receipt_path),windows_roots(env))
        raw=json.loads(read_windows_private_receipt(Path(receipt_path)))
    except (TransactionError,WindowsFileCustodyError,OSError,ValueError):
        return False
    return isinstance(raw,dict) and raw.get("schema")=="xiio-installer-native-windows-upgrade-receipt/v1"


def verify_native_windows_predecessor(manifest, receipt_path, *, expected_receipt_sha256, env=None):
    if _is_committed_upgrade_receipt(receipt_path,env):
        return _verify_committed_upgrade_predecessor(manifest,receipt_path,expected_receipt_sha256,env)
    with hold_native_windows_predecessor(manifest,receipt_path,expected_receipt_sha256=expected_receipt_sha256,env=env) as proof:
        return proof


@contextmanager
def hold_native_windows_origin_adoption(manifest,receipt_path,expected_receipt_sha256,env=None):
    """Hold a genuine native fresh-origin receipt and every private destination through binding publication."""
    if any(item.mode!=WINDOWS_CONTENT_MODE and _native_immutable_mode(item.destination_scope,item.mode) is None for item in manifest.entries):
        raise TransactionError("WINDOWS_NATIVE_ORIGIN_ADOPTION_CONTENT_ONLY")
    with hold_native_windows_predecessor(manifest,receipt_path,expected_receipt_sha256=expected_receipt_sha256,env=env) as proof:
        rows=[{**row,"source":item.source,"mode_semantics":native_windows_mode_semantics(item.destination_scope,item.mode)}
              for item,row in zip(manifest.entries,proof["entries"],strict=True)]
        yield {"schema":"xiio.installer-windows-native-origin-adoption/v1","receipt":str(receipt_path),
               "receipt_sha256":expected_receipt_sha256,"manifest_sha256":_manifest_identity(manifest),"denominator":rows}


def _plan_native_windows_verified_upgrade(manifest,payload_root,env,verified_predecessor,*,_owner=None):
    from .windows_file_custody import observe_windows_bound_file,WindowsFileCustodyError
    prior, receipt, expected_digest=verified_predecessor
    if any(_native_immutable_mode(i.destination_scope,i.mode) is not None for m in (prior,manifest) for i in m.entries):
        raise TransactionError("WINDOWS_NATIVE_IMMUTABLE_UPGRADE_UNQUALIFIED")
    if (prior.product_id,prior.profile_id,prior.channel,prior.fixture)!=(manifest.product_id,manifest.profile_id,manifest.channel,manifest.fixture) or prior.version==manifest.version:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_PROFILE_MISMATCH")
    proof=_owner if _owner is not None else verify_native_windows_predecessor(prior,receipt,expected_receipt_sha256=expected_digest,env=env)
    prior_rows={(row["destination_scope"],row["destination"]):row for row in proof["entries"]}
    successor_keys={(item.destination_scope,item.destination) for item in manifest.entries}
    if not prior_rows.keys()<=successor_keys:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_PREDECESSOR_ROW_REMOVED")
    verify_payload(manifest,payload_root)
    roots=windows_roots(env)
    state, candidates=_native_origin_coordinates(manifest,roots,receipt)
    _private_native_config_custody(roots,((i.destination_scope,i.mode) for i,_ in candidates))
    plan=[]
    try:
        for entry,target in candidates:
            row=prior_rows.get((entry.destination_scope,entry.destination))
            if entry.overwrite!="same_hash_ok":
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_POLICY_UNQUALIFIED")
            if row is None:
                if target.exists():
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_UNOWNED_TARGET")
                action="create";existing=None
            else:
                if row.get("mode_semantics","WINDOWS_CONTENT_ONLY")!=native_windows_mode_semantics(entry.destination_scope,entry.mode):
                    raise TransactionError("WINDOWS_NATIVE_PRIVATE_DOWNGRADE_REFUSED")
                actual=observe_windows_bound_file(target)
                if actual!={k:row[k] for k in ("file_id","size","sha256")}:
                    raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_DRIFT")
                existing=row["sha256"]
                action="noop_same_hash" if existing==entry.sha256 else "backup_replace"
            plan.append(PlanItem(entry.source,entry.destination_scope,entry.destination,action,
                                 entry.sha256,existing,entry.mode,None,entry.overwrite))
    except (WindowsFileCustodyError,OSError) as exc:
        raise TransactionError("WINDOWS_NATIVE_PREDECESSOR_CUSTODY_FAILED") from exc
    return plan


def plan_native_windows_upgrade_receipt(manifest,payload_root,receipt_path,env=None,*,verified_predecessor):
    prior,prior_receipt,prior_sha=verified_predecessor
    owner=verify_native_windows_predecessor(prior,prior_receipt,expected_receipt_sha256=prior_sha,env=env)
    return _compile_native_windows_upgrade_receipt(manifest,payload_root,receipt_path,env,verified_predecessor,owner)


def _compile_native_windows_upgrade_receipt(manifest,payload_root,receipt_path,env,verified_predecessor,owner):
    prior,prior_receipt,prior_sha=verified_predecessor
    plan=_plan_native_windows_verified_upgrade(manifest,payload_root,env,verified_predecessor,_owner=owner)
    roots=windows_roots(env)
    state,_=_native_origin_coordinates(manifest,roots,receipt_path)
    if receipt_path==prior_receipt:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_RECEIPT_ALIAS")
    envelope=dict(schema="xiio-installer-native-windows-upgrade-plan/v1",prerequisite=prior_sha,
        prior_manifest_sha256=_manifest_identity(prior),manifest_sha256=_manifest_identity(manifest),
        receipt_coordinate_sha256=hashlib.sha256(str(receipt_path).casefold().encode()).hexdigest(),
        root_coordinate_sha256=hashlib.sha256(str(state).casefold().encode()).hexdigest(),
        rows=[{**item.__dict__} for item in plan],old=owner["entries"])
    config_custody=_private_native_config_custody(roots,((item.destination_scope,item.mode) for item in manifest.entries))
    if config_custody is not None:
        envelope["private_config_custody"]=config_custody
    if owner.get("predecessor_chain") is not None:
        if Path(owner["predecessor_chain"]["receipt"]).parent!=Path(receipt_path).parent:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_RECEIPT_DIRECTORY_MISMATCH")
        envelope["predecessor_chain"]=owner["predecessor_chain"]
    return {**envelope,"plan_sha256":hashlib.sha256(_json_receipt(envelope)).hexdigest()}


def _native_upgrade_move(source,target,root,proof,*,source_root=None,target_root=None):
    from .windows_file_custody import (
        _apis,_private_security,_held_windows_file_identity,_rename_held_file_noclobber,hold_windows_private_receipt_parent,
    )
    import ctypes as ctypes_private
    def fail():
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_MOVE_PREIMAGE_CHANGED")
    with hold_windows_private_receipt_parent(source,source_root or root),hold_windows_private_receipt_parent(target,target_root or root) as parent_handle:
        k,a,w=_apis()
        h=k.CreateFileW(str(source),0x80010000,1,None,3,0x00200000,None)
        if h is None or h==ctypes_private.c_void_p(-1).value:fail()
        try:
            _private_security(h,k,a,w)
            ident=_held_windows_file_identity(h)
            if ident!=proof["file_id"]:fail()
            read=k.ReadFile
            read.argtypes=[w.HANDLE,ctypes_private.c_void_p,w.DWORD,ctypes_private.POINTER(w.DWORD),ctypes_private.c_void_p]
            read.restype=w.BOOL
            digest=hashlib.sha256();size=0
            buf=ctypes_private.create_string_buffer(65536)
            while True:
                n=w.DWORD()
                if not read(h,buf,len(buf),ctypes_private.byref(n),None):fail()
                if n.value==0:break
                size+=n.value
                if size>proof["size"]:fail()
                digest.update(buf.raw[:n.value])
            if size!=proof["size"] or digest.hexdigest()!=proof["sha256"]:fail()
            _rename_held_file_noclobber(h,target,k,w)
        finally:
            k.CloseHandle(h)


def _native_upgrade_files(receipt_path, root, expected_plan, env, expected_intent_sha256=None):
    from .windows_file_custody import read_windows_private_receipt, hold_windows_private_receipt_parent
    receipt_path=Path(receipt_path)
    _receipt_path(receipt_path,windows_roots(env))
    folder=receipt_path.parent/(receipt_path.stem+".rollback")
    with hold_windows_private_receipt_parent(folder/"intent.json",root):
        raw=read_windows_private_receipt(folder/"intent.json")
        data=json.loads(raw.decode("utf-8"))
    intent_sha256=hashlib.sha256(raw).hexdigest()
    if expected_intent_sha256 is not None and (not isinstance(expected_intent_sha256,str)
        or not SHA256_RE.fullmatch(expected_intent_sha256) or expected_intent_sha256!=intent_sha256):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_DIGEST_MISMATCH")
    if (data.get("schema")!="xiio-installer-native-windows-upgrade-intent/v1"
        or not isinstance(expected_plan,str) or not SHA256_RE.fullmatch(expected_plan)
        or data.get("plan_sha256")!=expected_plan
        or data.get("receipt_coordinate_sha256")!=hashlib.sha256(str(receipt_path).casefold().encode()).hexdigest()
        or data.get("root_coordinate_sha256")!=hashlib.sha256(str(root).casefold().encode()).hexdigest()):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
    approved=data.get("approved_plan")
    if (not isinstance(approved,dict) or approved.get("schema")!="xiio-installer-native-windows-upgrade-plan/v1"
        or approved.get("plan_sha256")!=expected_plan
        or hashlib.sha256(_json_receipt({k:v for k,v in approved.items() if k!="plan_sha256"})).hexdigest()!=expected_plan
        or any(data.get(k)!=approved.get(k) for k in ("prerequisite","prior_manifest_sha256","manifest_sha256","receipt_coordinate_sha256","root_coordinate_sha256","private_config_custody","predecessor_chain"))):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
    rows=data.get("rows");plan=approved.get("rows");old=approved.get("old")
    if not all(isinstance(e,list) for e in (rows,plan,old)) or len(rows)!=len(plan):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
    prior={(item["destination_scope"],item["destination"]):item for item in old}
    for row,p in zip(rows,plan,strict=True):
        if any(row.get(k)!=p.get(k) for k in ("destination_scope","destination","action")) or row.get("expected_mode",0o644)!=p.get("expected_mode"):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
        if row.get("prior")!=prior.get((p["destination_scope"],p["destination"])):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
        after=row.get("successor")
        if (after is None and p["action"]!="noop_same_hash") or (after is not None and (not isinstance(after,dict) or p["action"]=="noop_same_hash" or after.get("sha256")!=p["expected_sha256"])):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
    return folder,data,intent_sha256


def _native_upgrade_target_states(data,folder,root,env,hold):
    from .windows_file_custody import _open_file,hold_windows_private_receipt_parent,windows_held_directory_identity,observe_windows_bound_file
    predicted={}
    def classify(path,*allowed,owner_private=False):
        if not path.exists() and not path.is_symlink():return None
        if owner_private:
            with _open_file(path,private=True):
                observation=observe_windows_bound_file(path)
        else:
            observation=observe_windows_bound_file(path)
        for label,item in allowed:
            if item is not None and observation=={k:item[k] for k in ("file_id","sha256","size")}:
                return label
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_FOREIGN_DRIFT")
    old_targets,seen_files=set(),set()
    with hold_windows_private_receipt_parent(root/".xiio-upgrade-probe",root) as root_handle:
        if windows_held_directory_identity(root_handle)!=data.get("root_id"):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROOT_DRIFT")
    with hold_windows_private_receipt_parent(folder/"intent.json",root) as backup_handle:
        if windows_held_directory_identity(backup_handle)!=data.get("backup_id"):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROOT_DRIFT")
    if not isinstance(data.get("rows"),list) or not data["rows"]:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
    roots=windows_roots(env)
    if data.get("private_config_custody")!=_private_native_config_custody(
            roots,((r["destination_scope"],r.get("expected_mode",0o644)) for r in data["rows"])):
        raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_DRIFT")
    if data.get("private_config_custody") is not None:
        cfg=roots["xdg_config"]
        held_config=hold.enter_context(hold_windows_private_receipt_parent(cfg/".xiio-private-root-probe",cfg))
        if windows_held_directory_identity(held_config)!=data["private_config_custody"]["root_id"]:
            raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_DRIFT")
    for index,row in enumerate(data["rows"]):
        action=row["action"]
        target=resolve_windows_destination(row["destination_scope"],row["destination"],env)
        target_root=_native_target_root(roots,row["destination_scope"],row.get("expected_mode",0o644))
        if os.path.normcase(str(target)) in old_targets or not target.parent.is_relative_to(target_root) or target.is_relative_to(folder):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
        old_targets.add(os.path.normcase(str(target)))
        target_parent_handle=hold.enter_context(hold_windows_private_receipt_parent(target,target_root))
        if windows_held_directory_identity(target_parent_handle)!=row["parent_id"]:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROOT_DRIFT")
        prior,after=row["prior"],row["successor"]
        for item in (prior,after):
            if item is not None:
                identity=item["file_id"]
                if identity in seen_files or identity.split(":")[0]!=data["root_id"].split(":")[0]:
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
                seen_files.add(identity)
        backup=folder/f"{index:04d}.prior";stage=folder/f"{index:04d}.successor"
        private_row=native_windows_mode_semantics(row["destination_scope"],row.get("expected_mode",0o644))=="WINDOWS_OWNER_PRIVATE"
        live=classify(target,("prior",prior),("successor",after),owner_private=private_row)
        previous=classify(backup,("prior",prior),owner_private=private_row)
        pending=classify(stage,("successor",after),owner_private=private_row)
        state=(live,previous,pending)
        options={
            "noop_same_hash":{("prior",None,None)},
            "create":{(None,None,"successor"),("successor",None,None)},
            "backup_replace":{("prior",None,"successor"),(None,"prior","successor"),("successor","prior",None)},
        }.get(action)
        if state not in (options or ()):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_FOREIGN_DRIFT")
        if action=="noop_same_hash":
            hold.enter_context(_open_file(target,private=True))
        predicted[index]=(action,target,backup,stage,prior,after,state)
    return predicted


def _native_upgrade_mark(folder,name,root,body):
    from .windows_file_custody import read_windows_private_receipt,publish_windows_private_receipt
    path=folder/(name+".json")
    data=_json_receipt(body)
    if path.exists():
        if read_windows_private_receipt(path)!=data:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_PHASE_CONFLICT")
    else:
        publish_windows_private_receipt(path,data,approved_root=root)


def recover_native_windows_upgrade(receipt_path,expected_plan_sha256,env=None,*,expected_intent_sha256):
    from .windows_file_custody import WindowsFileCustodyError
    try:
        return _recover_native_windows_upgrade_chained(receipt_path,expected_plan_sha256,env,expected_intent_sha256=expected_intent_sha256)
    except (WindowsFileCustodyError,OSError,ValueError,KeyError,TypeError) as exc:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROLLBACK_UNCONFIRMED") from exc


def _recover_native_windows_upgrade_chained(receipt_path,expected_plan_sha256,env=None,*,expected_intent_sha256):
    root=windows_roots(env)["xdg_state"]
    if expected_intent_sha256 is None:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_DIGEST_MISMATCH")
    folder,data,intent_sha=_native_upgrade_files(receipt_path,root,expected_plan_sha256,env,expected_intent_sha256)
    chain=data.get("predecessor_chain")
    if chain is None:
        return _recover_native_windows_upgrade_owned(receipt_path,expected_plan_sha256,env,expected_intent_sha256=expected_intent_sha256)
    with _hold_chained_predecessor(chain["receipt"],chain["receipt_sha256"],chain["manifest_sha256"],env) as (parent,actual):
        if actual!=chain or Path(chain["receipt"]).parent!=Path(receipt_path).parent:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
        expected_link=_chain_link(chain,receipt_path,expected_plan_sha256,intent_sha)
        link=_read_chain_link(parent)
        if link is None:
            # Recovery of an intent published immediately before its child
            # link is safe only when every target/stage is still at start.
            from contextlib import ExitStack
            with __upgrade_single_writer(folder,root),ExitStack() as held:
                states=_native_upgrade_target_states(data,folder,root,env,held)
                start={"noop_same_hash":("prior",None,None),"create":(None,None,"successor"),"backup_replace":("prior",None,"successor")}
                if Path(receipt_path).exists() or any(status!=start[action] for action,*_,status in states.values()):
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
                _native_upgrade_mark(parent,"chained-successor",root,expected_link)
        elif link!=expected_link:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
        return _recover_native_windows_upgrade_owned(receipt_path,expected_plan_sha256,env,expected_intent_sha256=expected_intent_sha256)


def _recover_native_windows_upgrade_owned(receipt_path,expected_plan_sha256,env=None,*,expected_intent_sha256):
    """Retire/restore only exact owned coordinates; preserve both generations."""
    from contextlib import ExitStack
    from .windows_file_custody import WindowsFileCustodyError
    root=windows_roots(env)["xdg_state"]
    try:
        if expected_intent_sha256 is None:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_DIGEST_MISMATCH")
        folder,data,intent_sha=_native_upgrade_files(receipt_path,root,expected_plan_sha256,env,expected_intent_sha256)
        with ExitStack() as stack:
            stack.enter_context(__upgrade_single_writer(folder,root))
            _reject_active_chained_successor(folder,root,receipt_path,env)
            observed=_native_upgrade_target_states(data,folder,root,env,stack)
            _native_upgrade_mark(folder,"rollback-start",root,{"intent_sha256":intent_sha,"state":"ROLLBACK_STARTED"})
            moves=0
            for index,(action,target,backup,stage,prior,after,status) in reversed(list(observed.items())):
                if action=="noop_same_hash":continue
                row=data["rows"][index]
                target_root=_native_target_root(windows_roots(env),row["destination_scope"],row.get("expected_mode",0o644))
                if status[0]=="successor":
                    _native_upgrade_move(target,stage,root,after,source_root=target_root);moves+=1
                if status[1]=="prior":
                    _native_upgrade_move(backup,target,root,prior,target_root=target_root);moves+=1
            with ExitStack() as verify:
                final=_native_upgrade_target_states(data,folder,root,env,verify)
                if any(status!= ({"noop_same_hash":("prior",None,None),"create":(None,None,"successor"),"backup_replace":("prior",None,"successor")}[action])
                       for action,*_,status in final.values()):
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROLLBACK_UNCONFIRMED")
            _native_upgrade_mark(folder,"retired",root,{"intent_sha256":intent_sha,"state":"PREDECESSOR_RESTORED"})
            return {"state":"NATIVE_WINDOWS_PREDECESSOR_RESTORED","new_moves":moves,"effect_authority":False}
    except (WindowsFileCustodyError,OSError,ValueError) as exc:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROLLBACK_UNCONFIRMED") from exc


def __upgrade_single_writer(folder,root):
    from contextlib import contextmanager
    import ctypes as ct
    from .windows_file_custody import _apis,_private_security,_held_windows_file_identity,hold_windows_private_receipt_parent
    @contextmanager
    def lease():
        with hold_windows_private_receipt_parent(folder/"transaction.lock",root):
            k,a,w=_apis()
            lock=folder/"transaction.lock"
            h=k.CreateFileW(str(lock),0x80000000,0,None,3,0x00200000,None)
            if h is None or h==ct.c_void_p(-1).value:
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_LEASE_UNAVAILABLE")
            try:
                _private_security(h,k,a,w)
                _held_windows_file_identity(h)
                yield
            finally:k.CloseHandle(h)
    return lease()


def _chained_successor_link(folder):
    return folder/"chained-successor.json"


def _chain_link(parent_chain,child_receipt,child_plan,child_intent):
    return {"schema":"xiio-installer-native-windows-chained-successor/v1",
            "predecessor_chain":parent_chain,"child_receipt":str(child_receipt),
            "child_plan_sha256":child_plan,"child_intent_sha256":child_intent}


def _read_chain_link(folder):
    from .windows_file_custody import read_windows_private_receipt
    path=_chained_successor_link(folder)
    if not path.exists() and not path.is_symlink():
        return None
    row=json.loads(read_windows_private_receipt(path))
    if not isinstance(row,dict) or row.get("schema")!="xiio-installer-native-windows-chained-successor/v1":
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
    return row


def _reject_active_chained_successor(folder,root,parent_receipt,env):
    from .windows_file_custody import read_windows_private_receipt
    link=_read_chain_link(folder)
    if link is None:
        # A removed/missing marker must not make an actual child intent
        # invisible. All chain receipts are siblings in the existing native
        # receipt directory; inspect only bounded native intent coordinates.
        from .windows_file_custody import hold_windows_private_receipt_parent
        peers=list(Path(parent_receipt).parent.glob("*.rollback"))
        if len(peers)>256:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_DIRECTORY_BOUND")
        for peer in peers:
            if peer==folder or not (peer/"transaction.lock").exists() or not (peer/"intent.json").exists():continue
            with hold_windows_private_receipt_parent(peer/"intent.json",root):
                candidate=json.loads(read_windows_private_receipt(peer/"intent.json"))
            if (isinstance(candidate,dict) and candidate.get("schema")=="xiio-installer-native-windows-upgrade-intent/v1"
                and isinstance(candidate.get("predecessor_chain"),dict)
                and candidate["predecessor_chain"].get("receipt")==str(parent_receipt)):
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_MISSING")
        return
    child=Path(link.get("child_receipt",""))
    chain=link.get("predecessor_chain")
    if (not isinstance(chain,dict) or chain.get("receipt")!=str(parent_receipt) or child==parent_receipt
        or child.parent!=Path(parent_receipt).parent
        or hashlib.sha256(read_windows_private_receipt(parent_receipt)).hexdigest()!=chain.get("receipt_sha256")):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
    child_folder,child_intent,child_sha=_native_upgrade_files(child,root,link.get("child_plan_sha256"),env,link.get("child_intent_sha256"))
    if child_intent.get("predecessor_chain")!=chain:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
    retired=child_folder/"retired.json"
    if not retired.is_file() or json.loads(read_windows_private_receipt(retired))!={"intent_sha256":child_sha,"state":"PREDECESSOR_RESTORED"}:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_SUCCESSOR_ACTIVE")


@contextmanager
def _hold_chain_ancestors(path,expected_digest,env,seen=()):
    from .windows_file_custody import read_windows_private_receipt
    path=Path(path);root=windows_roots(env)["xdg_state"];_receipt_path(path,windows_roots(env))
    coordinate=os.path.normcase(str(path))
    if coordinate in seen or len(seen)>=32:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_CYCLE_OR_BOUND")
    raw=read_windows_private_receipt(path)
    if hashlib.sha256(raw).hexdigest()!=expected_digest:
        raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_RECEIPT_DIGEST_MISMATCH")
    receipt=json.loads(raw)
    if (receipt.get("schema")!="xiio-installer-native-windows-upgrade-receipt/v1"
        or receipt.get("state")!="NATIVE_WINDOWS_UPGRADE_VERIFIED"):
        raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_UNCOMMITTED")
    _,intent,intent_sha=_native_upgrade_files(path,root,receipt.get("plan_sha256"),env,receipt.get("intent_sha256"))
    chain=intent.get("predecessor_chain")
    if chain is None:
        yield None
        return
    if (not isinstance(chain,dict) or set(chain)!={"receipt","receipt_sha256","manifest_sha256","plan_sha256","intent_sha256"}
        or Path(chain["receipt"]).parent!=path.parent):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
    with _hold_chained_predecessor(chain["receipt"],chain["receipt_sha256"],chain["manifest_sha256"],env,
                                  _seen=seen+(coordinate,)) as (parent,actual):
        if actual!=chain or _read_chain_link(parent)!=_chain_link(chain,path,receipt["plan_sha256"],intent_sha):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
        yield chain


@contextmanager
def _hold_chained_predecessor(path,expected_digest,expected_manifest_sha,env,*,_seen=()):
    with _hold_chain_ancestors(path,expected_digest,env,_seen) as ancestor:
        with _hold_chained_predecessor_owned(path,expected_digest,expected_manifest_sha,env,ancestor) as result:
            yield result


@contextmanager
def _hold_chained_predecessor_owned(path,expected_digest,expected_manifest_sha,env,ancestor):
    from contextlib import ExitStack
    from .windows_file_custody import (_open_file,read_windows_private_receipt,observe_windows_bound_file,
        hold_windows_private_receipt_parent,windows_held_directory_identity)
    path=Path(path);root=windows_roots(env)["xdg_state"];_receipt_path(path,windows_roots(env))
    folder=path.parent/(path.stem+".rollback")
    with __upgrade_single_writer(folder,root),ExitStack() as held:
        held.enter_context(_open_file(path,private=True))
        held.enter_context(_open_file(folder/"intent.json",private=True))
        raw=read_windows_private_receipt(path)
        if hashlib.sha256(raw).hexdigest()!=expected_digest:
            raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_RECEIPT_DIGEST_MISMATCH")
        receipt=json.loads(raw)
        if (receipt.get("schema")!="xiio-installer-native-windows-upgrade-receipt/v1"
            or receipt.get("state")!="NATIVE_WINDOWS_UPGRADE_VERIFIED"
            or receipt.get("effect_authority") is not False or receipt.get("provider_effect") is not False
            or (folder/"retired.json").exists() or (folder/"rollback-start.json").exists()):
            raise TransactionError("WINDOWS_NATIVE_CHAIN_PREDECESSOR_UNCOMMITTED")
        _,intent,intent_sha=_native_upgrade_files(path,root,receipt.get("plan_sha256"),env,receipt.get("intent_sha256"))
        if intent["manifest_sha256"]!=expected_manifest_sha:
            raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_MANIFEST_MISMATCH")
        if intent.get("predecessor_chain")!=ancestor:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
        fh=held.enter_context(hold_windows_private_receipt_parent(folder/"intent.json",root))
        rh=held.enter_context(hold_windows_private_receipt_parent(root/".xiio-chain-probe",root))
        if windows_held_directory_identity(fh)!=intent["backup_id"] or windows_held_directory_identity(rh)!=intent["root_id"]:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_ROOT_DRIFT")
        for index,row in enumerate(intent["rows"]):
            if row["action"]=="backup_replace":
                prior=folder/f"{index:04d}.prior"
                held.enter_context(_open_file(prior,private=True))
                if observe_windows_bound_file(prior)!={k:row["prior"][k] for k in ("file_id","size","sha256")}:
                    raise TransactionError("WINDOWS_NATIVE_CHAIN_PREDECESSOR_BACKUP_DRIFT")
        chain={"receipt":str(path),"receipt_sha256":expected_digest,"manifest_sha256":expected_manifest_sha,
               "plan_sha256":receipt["plan_sha256"],"intent_sha256":intent_sha}
        yield folder,chain


def _apply_native_verified_upgrade(manifest,payload_root,receipt_path,env,verified_predecessor,approved_plan_sha256):
    from .windows_file_custody import WindowsFileCustodyError
    try:
        return _apply_native_verified_upgrade_chained(manifest,payload_root,receipt_path,env,verified_predecessor,approved_plan_sha256)
    except (WindowsFileCustodyError,OSError,ValueError,KeyError,TypeError) as exc:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_UNCONFIRMED") from exc


def _apply_native_verified_upgrade_chained(manifest,payload_root,receipt_path,env,verified_predecessor,approved_plan_sha256):
    prior,prior_path,prior_sha=verified_predecessor
    if not _is_committed_upgrade_receipt(prior_path,env):
        return _apply_native_verified_upgrade_owned(manifest,payload_root,receipt_path,env,verified_predecessor,approved_plan_sha256)
    with _hold_chained_predecessor(prior_path,prior_sha,_manifest_identity(prior),env) as (parent_folder,chain):
        link=_read_chain_link(parent_folder)
        if link is not None and (link.get("predecessor_chain")!=chain or link.get("child_receipt")!=str(receipt_path)
                                  or link.get("child_plan_sha256")!=approved_plan_sha256):
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_SUCCESSOR_ACTIVE")
        folder=receipt_path.parent/(receipt_path.stem+".rollback")
        owner=None
        if not folder.exists():
            if link is not None:raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
            owner=_verify_committed_upgrade_predecessor(prior,prior_path,prior_sha,env,_writer_held=True)
        return _apply_native_verified_upgrade_owned(manifest,payload_root,receipt_path,env,verified_predecessor,
                approved_plan_sha256,_owner=owner,_parent=(parent_folder,chain))


def _apply_native_verified_upgrade_owned(manifest,payload_root,receipt_path,env,verified_predecessor,approved_plan_sha256,*,_owner=None,_parent=None):
    from contextlib import ExitStack
    from .windows_file_custody import (
        hold_windows_private_receipt_parent,windows_held_directory_identity,create_windows_private_directory,
        publish_windows_private_receipt,observe_windows_bound_file,WindowsFileCustodyError,
        read_windows_private_receipt,
    )
    if os.name!="nt" or not isinstance(approved_plan_sha256,str) or not SHA256_RE.fullmatch(approved_plan_sha256):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_EXACT_PLAN_REQUIRED")
    root=windows_roots(env)["xdg_state"]
    folder=receipt_path.parent/(receipt_path.stem+".rollback")
    try:
        if not folder.exists():
            expected=(_compile_native_windows_upgrade_receipt(manifest,payload_root,receipt_path,env,verified_predecessor,_owner)
                      if _owner is not None else plan_native_windows_upgrade_receipt(manifest,payload_root,receipt_path,env,verified_predecessor=verified_predecessor))
            if expected["plan_sha256"]!=approved_plan_sha256:
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_EXACT_PLAN_REQUIRED")
            with hold_windows_private_receipt_parent(receipt_path,root):
                create_windows_private_directory(folder,approved_root=root)
                publish_windows_private_receipt(folder/"transaction.lock",b"XIIO native upgrade lock\n",approved_root=root)
                with __upgrade_single_writer(folder,root), ExitStack() as stage:
                    prior_rows={(row["destination_scope"],row["destination"]):row for row in expected["old"]}
                    with hold_windows_private_receipt_parent(root/".xiio-upgrade-probe",root) as handle:
                        root_id=windows_held_directory_identity(handle)
                    with hold_windows_private_receipt_parent(folder/"intent.json",root) as handle:
                        backup_id=windows_held_directory_identity(handle)
                    if expected.get("private_config_custody") is not None:
                        cfg=windows_roots(env)["xdg_config"]
                        held_config=stage.enter_context(hold_windows_private_receipt_parent(cfg/".xiio-private-root-probe",cfg))
                        if windows_held_directory_identity(held_config)!=expected["private_config_custody"]["root_id"]:
                            raise TransactionError("WINDOWS_NATIVE_PRIVATE_ROOT_DRIFT")
                    rows=[]
                    for index,(entry,row) in enumerate(zip(manifest.entries,expected["rows"],strict=True)):
                        t=resolve_windows_destination(entry.destination_scope,entry.destination,env)
                        payload_root_scope=_native_target_root(windows_roots(env),entry.destination_scope,entry.mode)
                        h=stage.enter_context(hold_windows_private_receipt_parent(t,payload_root_scope))
                        parent_id=windows_held_directory_identity(h)
                        prior=prior_rows.get((entry.destination_scope,entry.destination))
                        after=None
                        if row["action"]!="noop_same_hash":
                            body=(payload_root.resolve()/entry.source).read_bytes()
                            if len(body)!=entry.size or hashlib.sha256(body).hexdigest()!=entry.sha256:
                                raise TransactionError("WINDOWS_NATIVE_ORIGIN_PAYLOAD_CHANGED")
                            pending=folder/f"{index:04d}.successor"
                            published=publish_windows_private_receipt(pending,body,approved_root=root,capture_native_file_identity=True)
                            after=observe_windows_bound_file(pending)
                            if after["file_id"]!=published:raise TransactionError("WINDOWS_NATIVE_UPGRADE_STAGED_DRIFT")
                        rows.append({"action":row["action"],"destination_scope":entry.destination_scope,"destination":entry.destination,
                                     "parent_id":parent_id,"prior":prior,"successor":after,"expected_mode":entry.mode})
                    intent={**expected,"schema":"xiio-installer-native-windows-upgrade-intent/v1","root_id":root_id,"backup_id":backup_id,"approved_plan":expected,"rows":rows}
                    publish_windows_private_receipt(folder/"intent.json",_json_receipt(intent),approved_root=root)
        folder,intent,intent_sha=_native_upgrade_files(receipt_path,root,approved_plan_sha256,env)
        if intent.get("manifest_sha256")!=_manifest_identity(manifest) or intent.get("prerequisite")!=verified_predecessor[2]:
            raise TransactionError("WINDOWS_NATIVE_UPGRADE_INTENT_IDENTITY")
        with __upgrade_single_writer(folder,root),ExitStack() as held:
            if (folder/"rollback-start.json").exists() or (folder/"retired.json").exists():
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_REPLAY_RETIRED")
            _reject_active_chained_successor(folder,root,receipt_path,env)
            if _parent is not None:
                parent_folder,chain=_parent
                if intent.get("predecessor_chain")!=chain:
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
                link=_chain_link(chain,receipt_path,approved_plan_sha256,intent_sha)
                _native_upgrade_mark(parent_folder,"chained-successor",root,link)
            elif intent.get("predecessor_chain") is not None:
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_CHAIN_LINK_INVALID")
            states=_native_upgrade_target_states(intent,folder,root,env,held)
            final={"noop_same_hash":("prior",None,None),"create":("successor",None,None),"backup_replace":("successor","prior",None)}
            start={"noop_same_hash":("prior",None,None),"create":(None,None,"successor"),"backup_replace":("prior",None,"successor")}
            if all(status==final[action] for action,*_,status in states.values()) and receipt_path.exists():
                r=json.loads(read_windows_private_receipt(receipt_path))
                if r.get("intent_sha256")!=intent_sha:raise TransactionError("WINDOWS_NATIVE_UPGRADE_RECEIPT_MISMATCH")
                return {**r,"new_moves":0}
            if receipt_path.exists() or any(status!=start[action] for action,*_,status in states.values()):
                raise TransactionError("WINDOWS_NATIVE_UPGRADE_RECOVERY_REQUIRED")
            moves=0
            for index,(action,target,backup,staged,prior,after,status) in states.items():
                if action=="noop_same_hash":continue
                row=intent["rows"][index]
                target_root=_native_target_root(windows_roots(env),row["destination_scope"],row.get("expected_mode",0o644))
                if action=="backup_replace":
                    if target_root==root:
                        _native_upgrade_move(target,backup,root,prior)
                    else:
                        _native_upgrade_move(target,backup,root,prior,source_root=target_root)
                    moves+=1
                    _native_upgrade_mark(folder,f"{index:04d}.prior-moved",root,{"intent_sha256":intent_sha,"state":"PREDECESSOR_PRESERVED"})
                if target_root==root:
                    _native_upgrade_move(staged,target,root,after)
                else:
                    _native_upgrade_move(staged,target,root,after,target_root=target_root)
                moves+=1
                _native_upgrade_mark(folder,f"{index:04d}.successor-moved",root,{"intent_sha256":intent_sha,"state":"SUCCESSOR_PUBLISHED"})
            with ExitStack() as confirm:
                observation=_native_upgrade_target_states(intent,folder,root,env,confirm)
                if any(status!=final[action] for action,*_,status in observation.values()):
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_READBACK_UNCONFIRMED")
            result={"schema":"xiio-installer-native-windows-upgrade-receipt/v1","state":"NATIVE_WINDOWS_UPGRADE_VERIFIED",
                    "intent_sha256":intent_sha,"plan_sha256":approved_plan_sha256,"new_moves":moves,"effect_authority":False,"provider_effect":False}
            publish_windows_private_receipt(receipt_path,_json_receipt(result),approved_root=root)
            return result
    except (WindowsFileCustodyError,OSError,ValueError) as exc:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_UNCONFIRMED") from exc


def inspect_native_windows_upgrade(receipt_path, expected_plan_sha256, env=None):
    """Independently recover the exact intent digest without touching payload or intent."""
    from contextlib import ExitStack
    from .windows_file_custody import WindowsFileCustodyError,read_windows_private_receipt
    if os.name!="nt" or not isinstance(expected_plan_sha256,str) or not SHA256_RE.fullmatch(expected_plan_sha256):
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_EXACT_PLAN_REQUIRED")
    roots=windows_roots(env);root=roots["xdg_state"]
    _receipt_path(receipt_path,roots)
    folder=receipt_path.parent/(receipt_path.stem+".rollback")
    try:
        if not (folder/"intent.json").is_file():
            return {"state":"NATIVE_WINDOWS_UPGRADE_INTENT_UNAVAILABLE","plan_sha256":expected_plan_sha256,
                    "intent_sha256":None,"rollback_eligible":False,"effect_authority":False,"provider_effect":False}
        with __upgrade_single_writer(folder,root),ExitStack() as hold:
            folder,data,intent_sha=_native_upgrade_files(receipt_path,root,expected_plan_sha256,env)
            try:
                _reject_active_chained_successor(folder,root,receipt_path,env)
            except TransactionError as exc:
                if str(exc)!="WINDOWS_NATIVE_UPGRADE_CHAIN_SUCCESSOR_ACTIVE":raise
                return {"state":"NATIVE_WINDOWS_UPGRADE_CHAIN_SUCCESSOR_ACTIVE","plan_sha256":expected_plan_sha256,
                        "intent_sha256":intent_sha,"rollback_eligible":False,"effect_authority":False,"provider_effect":False}
            states=_native_upgrade_target_states(data,folder,root,env,hold)
            rollback_started=(folder/"rollback-start.json").exists()
            retired=(folder/"retired.json").exists()
            fresh={"noop_same_hash":("prior",None,None),"create":(None,None,"successor"),"backup_replace":("prior",None,"successor")}
            final={"noop_same_hash":("prior",None,None),"create":("successor",None,None),"backup_replace":("successor","prior",None)}
            if retired:
                marker=json.loads(read_windows_private_receipt(folder/"retired.json"))
                if marker!={"intent_sha256":intent_sha,"state":"PREDECESSOR_RESTORED"} or any(status!=fresh[action] for action,*_,status in states.values()):
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_PHASE_CONFLICT")
                state="NATIVE_WINDOWS_PREDECESSOR_RESTORED"
            elif rollback_started:
                marker=json.loads(read_windows_private_receipt(folder/"rollback-start.json"))
                if marker!={"intent_sha256":intent_sha,"state":"ROLLBACK_STARTED"}:
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_PHASE_CONFLICT")
                state="NATIVE_WINDOWS_UPGRADE_ROLLBACK_IN_PROGRESS"
            elif receipt_path.exists():
                completed=json.loads(read_windows_private_receipt(receipt_path))
                if (completed.get("schema")!="xiio-installer-native-windows-upgrade-receipt/v1"
                    or completed.get("state")!="NATIVE_WINDOWS_UPGRADE_VERIFIED"
                    or completed.get("intent_sha256")!=intent_sha
                    or completed.get("plan_sha256")!=expected_plan_sha256
                    or any(status!=final[action] for action,*_,status in states.values())):
                    raise TransactionError("WINDOWS_NATIVE_UPGRADE_RECEIPT_MISMATCH")
                state="NATIVE_WINDOWS_UPGRADE_VERIFIED"
            else:
                state="NATIVE_WINDOWS_UPGRADE_RECOVERY_REQUIRED"
            return {"state":state,"plan_sha256":expected_plan_sha256,"intent_sha256":intent_sha,
                    "files_observed":len(states),"rollback_eligible":not retired,
                    "effect_authority":False,"provider_effect":False}
    except (WindowsFileCustodyError,OSError,ValueError) as exc:
        raise TransactionError("WINDOWS_NATIVE_UPGRADE_INSPECT_UNCONFIRMED") from exc


@contextmanager
def _hold_committed_windows_upgrade_successor(receipt_path, expected_receipt_sha256, env=None, *, expected_manifest_sha256=None, _acquire_writer=True):
    """Hold the verified committed successor and its inactive rollback intent."""
    from contextlib import ExitStack
    from .windows_file_custody import WindowsFileCustodyError, _open_file, read_windows_private_receipt, observe_windows_bound_file

    if os.name != "nt" or not isinstance(expected_receipt_sha256, str) or not SHA256_RE.fullmatch(expected_receipt_sha256):
        raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_EXACT_RECEIPT_REQUIRED")
    path=Path(receipt_path)
    roots=windows_roots(env)
    root=roots["xdg_state"]
    _receipt_path(path,roots)
    folder=path.parent/(path.stem+".rollback")
    try:
        with ExitStack() as held:
            if _acquire_writer:
                held.enter_context(__upgrade_single_writer(folder,root))
            held.enter_context(_open_file(path,private=True))
            held.enter_context(_open_file(folder/"intent.json",private=True))
            raw=read_windows_private_receipt(path)
            if hashlib.sha256(raw).hexdigest()!=expected_receipt_sha256:
                raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_RECEIPT_DIGEST_MISMATCH")
            committed=json.loads(raw.decode("utf-8"))
            if (not isinstance(committed,dict)
                or committed.get("schema")!="xiio-installer-native-windows-upgrade-receipt/v1"
                or committed.get("state")!="NATIVE_WINDOWS_UPGRADE_VERIFIED"
                or committed.get("effect_authority") is not False or committed.get("provider_effect") is not False
                or not isinstance(committed.get("intent_sha256"),str)):
                raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_UNCOMMITTED")
            if (folder/"rollback-start.json").exists() or (folder/"retired.json").exists():
                raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_RETIRED")
            _reject_active_chained_successor(folder,root,path,env)
            _, data, intent_sha=_native_upgrade_files(path,root,committed.get("plan_sha256"),env,committed["intent_sha256"])
            manifest_sha=data.get("manifest_sha256")
            if not isinstance(manifest_sha,str) or not SHA256_RE.fullmatch(manifest_sha) or (
                expected_manifest_sha256 is not None and manifest_sha!=expected_manifest_sha256
            ):
                raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_MANIFEST_MISMATCH")
            current=_native_upgrade_target_states(data,folder,root,env,held)
            final={"noop_same_hash":("prior",None,None),"create":("successor",None,None),"backup_replace":("successor","prior",None)}
            rows=[]
            for i,(action,target,_,_,prior,new,status) in current.items():
                if status!=final[action]:
                    raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_OCCUPANCY_UNCONFIRMED")
                held.enter_context(_open_file(target,private=True))
                expected=prior if action=="noop_same_hash" else new
                native=observe_windows_bound_file(target)
                if native!={k:expected[k] for k in ("file_id","size","sha256")}:
                    raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_IDENTITY_MISMATCH")
                plan_row=data["approved_plan"]["rows"][i]
                if native["sha256"]!=plan_row["expected_sha256"]:
                    raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_CONTENT_MODE_MISMATCH")
                rows.append({"destination_scope":plan_row["destination_scope"],"destination":plan_row["destination"],
                             "source":plan_row["source"],"action":action,**native,
                             **_native_mode_evidence(plan_row["destination_scope"],plan_row["expected_mode"])})
            yield {"schema":"xiio.installer-windows-native-successor-adoption/v1","receipt":str(path),
                    "receipt_sha256":expected_receipt_sha256,"manifest_sha256":manifest_sha,
                    "plan_sha256":committed["plan_sha256"],"intent_sha256":intent_sha,"denominator":rows}
    except (WindowsFileCustodyError,OSError,ValueError,KeyError,TypeError) as exc:
        raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_CUSTODY_UNCONFIRMED") from exc


@contextmanager
def hold_committed_windows_upgrade_successor(receipt_path,expected_receipt_sha256,env=None,*,expected_manifest_sha256=None):
    from .windows_file_custody import WindowsFileCustodyError
    if os.name!="nt" or not isinstance(expected_receipt_sha256,str) or not SHA256_RE.fullmatch(expected_receipt_sha256):
        raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_EXACT_RECEIPT_REQUIRED")
    try:
        with _hold_chain_ancestors(receipt_path,expected_receipt_sha256,env):
            with _hold_committed_windows_upgrade_successor(receipt_path,expected_receipt_sha256,env,expected_manifest_sha256=expected_manifest_sha256) as proof:
                yield proof
    except (WindowsFileCustodyError,OSError,ValueError,KeyError,TypeError) as exc:
        raise TransactionError("WINDOWS_NATIVE_SUCCESSOR_CUSTODY_UNCONFIRMED") from exc


def _verify_committed_upgrade_predecessor(manifest,receipt_path,expected_receipt_sha256,env,*,_writer_held=False):
    from .windows_file_custody import hold_windows_private_receipt_parent,windows_held_directory_identity
    roots=windows_roots(env)
    held=(_hold_committed_windows_upgrade_successor(receipt_path,expected_receipt_sha256,env,
            expected_manifest_sha256=_manifest_identity(manifest),_acquire_writer=False) if _writer_held else
          hold_committed_windows_upgrade_successor(receipt_path,expected_receipt_sha256,env,
            expected_manifest_sha256=_manifest_identity(manifest)))
    with held as proof:
        if len(proof["denominator"])!=len(manifest.entries):
            raise TransactionError("WINDOWS_NATIVE_CHAIN_PREDECESSOR_DENOMINATOR")
        rows=[]
        for item,row in zip(manifest.entries,proof["denominator"],strict=True):
            if ((item.destination_scope,item.destination,item.source,item.sha256,item.size)!=
                tuple(row[k] for k in ("destination_scope","destination","source","sha256","size"))
                or row.get("mode_semantics","WINDOWS_CONTENT_ONLY")!=native_windows_mode_semantics(item.destination_scope,item.mode)):
                raise TransactionError("WINDOWS_NATIVE_CHAIN_PREDECESSOR_DENOMINATOR")
            target=resolve_windows_destination(item.destination_scope,item.destination,env)
            with hold_windows_private_receipt_parent(target,_native_target_root(roots,item.destination_scope,item.mode)) as h:
                parent_id=windows_held_directory_identity(h)
            rows.append({k:row[k] for k in ("destination_scope","destination","file_id","sha256","size")}|
                        {"parent_id":parent_id,**_native_mode_evidence(item.destination_scope,item.mode)})
        chain={k:proof[k] for k in ("receipt","receipt_sha256","manifest_sha256","plan_sha256","intent_sha256")}
        return {"state":"NATIVE_WINDOWS_PREDECESSOR_VERIFIED","receipt_sha256":expected_receipt_sha256,
                "file_count":len(rows),"effect_authority":False,"provider_effect":False,"entries":rows,"predecessor_chain":chain}


def read_committed_windows_upgrade_successor(receipt_path, expected_receipt_sha256, env=None, *, expected_manifest_sha256=None):
    """Observe current committed successor custody without touching installed bytes."""
    with hold_committed_windows_upgrade_successor(receipt_path,expected_receipt_sha256,env,
                                                  expected_manifest_sha256=expected_manifest_sha256) as proof:
        return proof
