from __future__ import annotations
import json,re
from pathlib import Path
from typing import Any
from .discovery import xdg_roots
from .manifest import ProductManifest,sha256_file
from .transaction import apply_install,TransactionError,_roots_for,_application_root_identity,_dest_path
SHA1=re.compile(r"^[0-9a-f]{40}$");SHA256=re.compile(r"^[0-9a-f]{64}$")
class DependencyBindingError(RuntimeError): pass
def _dep(manifest:ProductManifest,descriptor:dict[str,Any]|None=None)->tuple[str,str,str,dict[str,Any]]:
 raw=descriptor if descriptor is not None else manifest.raw
 if descriptor is not None:
  if raw.get("schema")!="xiio.installer-dependency-descriptor/v1": raise DependencyBindingError("DEPENDENCY_DESCRIPTOR_SCHEMA_INVALID")
  if str(raw.get("product_id","")).strip()!=manifest.product_id: raise DependencyBindingError("DEPENDENCY_DESCRIPTOR_PRODUCT_MISMATCH")
 dependency_id=str(raw.get("dependency_id","")).strip();owner_repo=str(raw.get("owner_repo","")).strip();generation=str(raw.get("accepted_generation","")).strip();exports=raw.get("runtime_exports")
 if not dependency_id or not re.fullmatch(r"[A-Za-z0-9_.-]+",dependency_id): raise DependencyBindingError("DEPENDENCY_ID_INVALID")
 if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",owner_repo): raise DependencyBindingError("DEPENDENCY_OWNER_REPO_INVALID")
 if not (SHA1.fullmatch(generation) or SHA256.fullmatch(generation)): raise DependencyBindingError("DEPENDENCY_ACCEPTED_GENERATION_INVALID")
 if not isinstance(exports,dict) or not exports: raise DependencyBindingError("DEPENDENCY_RUNTIME_EXPORTS_REQUIRED")
 payload={(e.destination_scope,e.destination):e for e in manifest.entries}
 for name,value in exports.items():
  if not re.fullmatch(r"[A-Za-z0-9_.-]+",str(name)) or not isinstance(value,dict): raise DependencyBindingError("DEPENDENCY_RUNTIME_EXPORT_INVALID")
  key=(str(value.get("destination_scope","")),str(value.get("destination","")))
  if key not in payload: raise DependencyBindingError("DEPENDENCY_RUNTIME_EXPORT_NOT_IN_PAYLOAD")
 return dependency_id,owner_repo,generation,exports
def _export_root(roots:dict[str,Path],scope:str)->Path:
 if scope not in roots: raise DependencyBindingError("DEPENDENCY_APPLICATION_ROOT_REQUIRED" if scope=="application" else "DEPENDENCY_EXPORT_SCOPE_UNKNOWN")
 return roots[scope]

def bind_dependency_manifest(manifest:ProductManifest,payload_root:Path,install_receipt:Path,binding_receipt:Path,*,expected_dependency_id:str,expected_owner_repo:str,expected_generation:str,env:dict[str,str]|None=None,descriptor:dict[str,Any]|None=None,application_root:Path|None=None)->dict[str,Any]:
 dep,owner,generation,exports=_dep(manifest,descriptor)
 if dep!=expected_dependency_id or owner!=expected_owner_repo or generation!=expected_generation: raise DependencyBindingError("DEPENDENCY_BINDING_EXPECTATION_MISMATCH")
 if binding_receipt.exists() or binding_receipt.is_symlink(): raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_OCCUPIED")
 install=apply_install(manifest,payload_root,install_receipt,env,application_root=application_root)
 roots=_roots_for(env,application_root);projected={};fields={}
 for name,value in exports.items():
  scope=value["destination_scope"];rel=value["destination"];target=_export_root(roots,scope)/rel
  entry=next(e for e in manifest.entries if e.destination_scope==scope and e.destination==rel)
  if target.is_symlink() or not target.is_file() or sha256_file(target)!=entry.sha256: raise DependencyBindingError("DEPENDENCY_RUNTIME_EXPORT_READBACK_MISMATCH")
  projected[name]={"destination_scope":scope,"destination":rel,"sha256":entry.sha256,"mode":f"{entry.mode:04o}"}
  fields[name]=str(target.resolve())
 receipt={"schema":"xiio.installer-dependency-binding-receipt/v1","state":"BOUND","dependency_id":dep,"owner_repo":owner,"accepted_generation":generation,"product_id":manifest.product_id,"install_receipt":str(install_receipt),"binding_receipt_path":str(binding_receipt.resolve()),"runtime_exports":projected,"fields":fields,"effect_authority":False,"provider_effect":False}
 from .dependency_receipt_verification import install_receipt_owner_fields,DependencyReceiptVerificationError
 try:receipt.update(install_receipt_owner_fields(install_receipt,manifest=manifest,exports=projected,expected_receipt=install))
 except DependencyReceiptVerificationError as exc:raise DependencyBindingError(str(exc)) from exc
 receipt["install_receipt"]=receipt["install_receipt_path"]
 binding_receipt.parent.mkdir(parents=True,exist_ok=True);tmp=binding_receipt.with_name(binding_receipt.name+".tmp");tmp.write_text(json.dumps(receipt,sort_keys=True,indent=2)+"\n",encoding="utf-8");tmp.chmod(0o600);tmp.replace(binding_receipt)
 reopened=json.loads(binding_receipt.read_text(encoding="utf-8"))
 if reopened!=receipt: raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_READBACK_MISMATCH")
 return receipt


def compile_dependency_binding_receipt(manifest:ProductManifest,install_receipt:dict[str,Any],env:dict[str,str]|None=None,release_receipt_path:Path|None=None,*,binding_receipt_path:Path|None=None,descriptor:dict[str,Any]|None=None,application_root:Path|None=None)->dict[str,Any]:
    if install_receipt.get("full_manifest_applied") is False or install_receipt.get("transaction_kind") == "guarded-executable-migration":
        raise DependencyBindingError("DEPENDENCY_BINDING_PARTIAL_INSTALL_RECEIPT_REFUSED")
    dependency_id,owner,generation,exports=_dep(manifest,descriptor)
    if binding_receipt_path is None: raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_PATH_REQUIRED")
    binding_path=Path(binding_receipt_path).resolve()
    if install_receipt.get("schema_version")!="xiio-installer-receipt-v1" or install_receipt.get("product_id")!=manifest.product_id or install_receipt.get("version")!=manifest.version:
        raise DependencyBindingError("DEPENDENCY_BINDING_INSTALL_RECEIPT_MISMATCH")
    entries={(e.destination_scope,e.destination):e for e in manifest.entries}
    installed={(e.get("destination_scope"),e.get("destination")):e for e in install_receipt.get("entries",[]) if isinstance(e,dict)}
    platform_family = install_receipt.get("platform_family") or "linux"
    if platform_family == "windows":
        from .windows_transaction import resolve_windows_destination, verify_windows_content_readback
        if application_root is not None:
            raise DependencyBindingError("DEPENDENCY_BINDING_WINDOWS_APPLICATION_ROOT_UNQUALIFIED")
    elif platform_family != "linux":
        raise DependencyBindingError("DEPENDENCY_BINDING_PLATFORM_UNSUPPORTED")
    roots=_roots_for(env,application_root) if platform_family == "linux" else {}
    fields={};projected={}
    release_path=None
    if release_receipt_path is not None:
        release_path=Path(release_receipt_path)
        if not release_path.is_absolute() or release_path.is_symlink() or not release_path.is_file(): raise DependencyBindingError("DEPENDENCY_BINDING_RELEASE_RECEIPT_UNTRUSTED")
        release_path=release_path.resolve()
    for name,spec in exports.items():
        scope=str(spec.get("destination_scope") or "");destination=str(spec.get("destination") or "")
        key=(scope,destination)
        if key not in entries or key not in installed: raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_NOT_INSTALLED:"+name)
        row=installed[key];expected=entries[key]
        if platform_family == "windows":
            if row.get("installed_sha256") != expected.sha256:
                raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_READBACK_MISMATCH:" + name)
            if expected.mode != 0o644 or row.get("installed_mode") is not None or row.get("mode_semantics") != "WINDOWS_CONTENT_ONLY":
                raise DependencyBindingError("DEPENDENCY_BINDING_WINDOWS_MODE_UNQUALIFIED:" + name)
            try:
                target = resolve_windows_destination(scope, destination, env)
                verify_windows_content_readback(target, expected.sha256)
            except TransactionError as exc:
                raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_READBACK_MISMATCH:" + name) from exc
            fields[name] = str(target.resolve())
            projected[name] = {"destination_scope": scope, "destination": destination, "sha256": expected.sha256,
                               "mode": "content", "mode_semantics": "WINDOWS_CONTENT_ONLY"}
            continue
        if row.get("installed_sha256")!=expected.sha256 or row.get("installed_mode")!=expected.mode:
            raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_READBACK_MISMATCH:"+name)
        target=_export_root(roots,scope)/destination
        if target.is_symlink() or not target.is_file(): raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_FILE_MISSING:"+name)
        # The install receipt records a past observation, not current file custody.
        if (target.stat().st_mode & 0o7777) != expected.mode or sha256_file(target) != expected.sha256:
            raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_READBACK_MISMATCH:"+name)
        fields[name]=str(target.resolve())
        projected[name]={"destination_scope":scope,"destination":destination,"sha256":expected.sha256,"mode":f"{expected.mode:04o}"}
    receipt={"schema":"xiio.installer-dependency-binding-receipt/v1","state":"BOUND","dependency_id":dependency_id,"owner_repo":owner,"accepted_generation":generation,"product_id":manifest.product_id,"binding_receipt_path":str(binding_path),"runtime_exports":projected,"fields":fields,"provider_effect":False,"effect_authority":False}
    if platform_family == "windows": receipt["platform_family"] = "windows"
    if release_path is not None: receipt["release_receipt_path"]=str(release_path)
    return receipt


def adopt_existing_dependency_binding(manifest:ProductManifest,install_receipt_path:Path,binding_receipt_path:Path,*,expected_dependency_id:str,expected_owner_repo:str,expected_generation:str,env:dict[str,str]|None=None,descriptor:dict[str,Any]|None=None,application_root:Path|None=None,expected_install_receipt_sha256:str|None=None)->dict[str,Any]:
    """Bind independently reopened installed bytes. Never calls apply_install."""
    import os,stat
    if os.name=="nt":
        return _publish_existing_windows_dependency_binding(
            manifest,install_receipt_path,binding_receipt_path,
            expected_dependency_id=expected_dependency_id,expected_owner_repo=expected_owner_repo,
            expected_generation=expected_generation,expected_install_receipt_sha256=expected_install_receipt_sha256,
            env=env,descriptor=descriptor,application_root=application_root,
        )
    dep,owner,generation,_=_dep(manifest,descriptor)
    if (dep,owner,generation)!=(expected_dependency_id,expected_owner_repo,expected_generation):
        raise DependencyBindingError("DEPENDENCY_ADOPT_EXPECTATION_MISMATCH")
    install_path=Path(install_receipt_path)
    target=Path(binding_receipt_path)
    if not install_path.is_absolute() or not target.is_absolute():
        raise DependencyBindingError("DEPENDENCY_ADOPT_ABSOLUTE_RECEIPT_PATH_REQUIRED")
    if target.exists() or target.is_symlink():
        raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_OCCUPIED")
    if not target.parent.is_dir() or target.parent.resolve()!=target.parent:
        raise DependencyBindingError("DEPENDENCY_ADOPT_RECEIPT_PARENT_INVALID")
    if not install_path.is_file() or install_path.is_symlink() or install_path.resolve()!=install_path:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_INVALID")
    stat_result=os.lstat(install_path)
    if stat_result.st_uid!=os.getuid() or stat.S_IMODE(stat_result.st_mode)!=0o600:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_CUSTODY_INVALID")
    from .dependency_receipt_verification import read_native_private_receipt,install_receipt_owner_fields,DependencyReceiptVerificationError
    import hashlib
    try:
        body=read_native_private_receipt(install_path)
        actual_digest=hashlib.sha256(body).hexdigest()
        if expected_install_receipt_sha256 is not None and (not isinstance(expected_install_receipt_sha256,str) or not SHA256.fullmatch(expected_install_receipt_sha256) or actual_digest!=expected_install_receipt_sha256):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_DIGEST_MISMATCH")
        installed=json.loads(body.decode("utf-8"))
    except (OSError,ValueError,DependencyReceiptVerificationError) as exc:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_JSON_INVALID") from exc
    if not isinstance(installed,dict):
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_INVALID")
    if installed.get("schema_version")!="xiio-installer-receipt-v1" or installed.get("product_id")!=manifest.product_id or installed.get("profile_id")!=manifest.profile_id or installed.get("version")!=manifest.version or installed.get("channel")!=manifest.channel or installed.get("fixture")!=manifest.fixture:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_IDENTITY_MISMATCH")
    raw=installed.get("entries")
    if not isinstance(raw,list) or len(raw)!=len(manifest.entries):
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_DENOMINATOR_MISMATCH")
    expected={(r.destination_scope,r.destination):r for r in manifest.entries}
    observed={}
    for entry in raw:
        if not isinstance(entry,dict):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_INVALID")
        key=(entry.get("destination_scope"),entry.get("destination"))
        if key not in expected or key in observed:
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_IDENTITY_MISMATCH")
        row=expected[key]
        # A successful same-hash plan deliberately writes no bytes. Require
        # the exact no-op evidence from the transaction, rather than turning
        # the absence of a write into a failed adoption or fabricating one.
        committed_write=(entry.get("action") in ("create","backup_replace")
                         and entry.get("write_committed") is True)
        verified_noop=(entry.get("action")=="noop_same_hash"
                       and entry.get("write_committed") is False
                       and entry.get("existing_sha256")==row.sha256
                       and entry.get("existing_mode")==row.mode
                       and "backup" in entry and entry["backup"] is None
                       and entry.get("created_dirs")==[])
        if (entry.get("source")!=row.source or entry.get("expected_sha256")!=row.sha256
            or entry.get("installed_sha256")!=row.sha256 or entry.get("expected_mode")!=row.mode
            or entry.get("installed_mode")!=row.mode or entry.get("overwrite")!=row.overwrite
            or not (committed_write or verified_noop)):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_CUSTODY_MISMATCH")
        observed[key]=entry
    if set(observed)!=set(expected):
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_DENOMINATOR_MISMATCH")
    roots=_roots_for(env,application_root)
    if any(scope=="application" for scope,_ in expected):
        if application_root is None or installed.get("application_root_sha256") != _application_root_identity(application_root):
            raise DependencyBindingError("DEPENDENCY_ADOPT_APPLICATION_ROOT_MISMATCH")
    for (scope,destination), row in expected.items():
        current=_dest_path(scope,destination,roots)
        if current.is_symlink() or not current.is_file() or current.resolve()!=current or stat.S_IMODE(current.stat().st_mode)!=row.mode or sha256_file(current)!=row.sha256:
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_READBACK_MISMATCH:"+scope+":"+destination)
    # The incumbent compiler independently reopens every exported installed byte.
    receipt=compile_dependency_binding_receipt(manifest,installed,env,binding_receipt_path=target,descriptor=descriptor,application_root=application_root)
    try:receipt.update(install_receipt_owner_fields(install_path,manifest=manifest,exports=receipt["runtime_exports"],expected_receipt=installed,exact_digest=actual_digest))
    except DependencyReceiptVerificationError as exc:raise DependencyBindingError(str(exc)) from exc
    receipt["install_receipt"]=receipt["install_receipt_path"]
    raw_bytes=(json.dumps(receipt,sort_keys=True,indent=2)+"\n").encode("utf-8")
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,"wb") as out:
            out.write(raw_bytes)
            out.flush()
            os.fsync(out.fileno())
        if (os.stat(target).st_mode & 0o7777)!=0o600:
            raise DependencyBindingError("DEPENDENCY_ADOPT_BINDING_MODE_INVALID")
        from .dependency_receipt_verification import verify_dependency_binding_receipt
        verified=verify_dependency_binding_receipt(target,expected_dependency_id=dep,expected_owner_repo=owner,expected_generation=generation,env=env,require_install_receipt_custody=True)
        if verified.get("custody_verified") is not True or verified.get("install_receipt_custody_verified") is not True:
            raise DependencyBindingError("DEPENDENCY_ADOPT_VERIFY_FAILED")
        return verified
    except BaseException:
        # Remove only a receipt created by this exclusive operation.
        target.unlink(missing_ok=True)
        raise


def _compile_native_windows_successor_binding(manifest, install_path, target, expected_receipt_sha256, env, descriptor, publish, *, fresh_origin=False):
    from .windows_transaction import _manifest_identity, hold_committed_windows_upgrade_successor, hold_native_windows_origin_adoption, native_windows_mode_semantics, resolve_windows_destination
    dependency_id,owner,generation,exports=_dep(manifest,descriptor)
    held=(hold_native_windows_origin_adoption(manifest,install_path,expected_receipt_sha256,env) if fresh_origin else
          hold_committed_windows_upgrade_successor(install_path,expected_receipt_sha256,env,expected_manifest_sha256=_manifest_identity(manifest)))
    with held as proof:
        rows=proof["denominator"]
        if len(rows)!=len(manifest.entries):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_DENOMINATOR_MISMATCH")
        for item,row in zip(manifest.entries,rows,strict=True):
            if ((item.destination_scope,item.destination,item.source,item.sha256,item.size)!=(
                    row["destination_scope"],row["destination"],row["source"],row["sha256"],row["size"])
                or row.get("mode_semantics","WINDOWS_CONTENT_ONLY")!=native_windows_mode_semantics(item.destination_scope,item.mode)):
                raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_CUSTODY_MISMATCH")
        candidates={(row["destination_scope"],row["destination"]):row for row in rows}
        projected={};fields={}
        for name,spec in exports.items():
            scope=spec["destination_scope"];destination=spec["destination"]
            row=candidates[scope,destination]
            fields[name]=str(resolve_windows_destination(scope,destination,env))
            semantics=row.get("mode_semantics","WINDOWS_CONTENT_ONLY")
            modes={"WINDOWS_OWNER_PRIVATE":"private","WINDOWS_OWNER_PRIVATE_READ_ONLY":"private-read-only",
                   "WINDOWS_OWNER_PRIVATE_READ_EXECUTE":"private-read-execute","WINDOWS_CONTENT_ONLY":"content"}
            if semantics not in modes:
                raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_CUSTODY_MISMATCH")
            projected[name]={"destination_scope":scope,"destination":destination,"sha256":row["sha256"],
                             "mode":modes[semantics],"mode_semantics":semantics}
            if semantics!="WINDOWS_CONTENT_ONLY":
                projected[name]["installed_mode"]=None
        receipt={"schema":"xiio.installer-dependency-binding-receipt/v1","state":"BOUND","dependency_id":dependency_id,
                "owner_repo":owner,"accepted_generation":generation,"product_id":manifest.product_id,
                "binding_receipt_path":str(target),"runtime_exports":projected,"fields":fields,
                "provider_effect":False,"effect_authority":False,"platform_family":"windows","install_content_readback":proof}
        from .dependency_receipt_verification import install_receipt_owner_fields,DependencyReceiptVerificationError
        try:receipt.update(install_receipt_owner_fields(install_path,manifest=manifest,exports=projected,exact_digest=expected_receipt_sha256,successor=proof))
        except DependencyReceiptVerificationError as exc:raise DependencyBindingError(str(exc)) from exc
        receipt["install_receipt"]=receipt["install_receipt_path"]
        # Native successor receipt hashes the reviewed manifest in its held
        # plan. Preserve exact raw manifest to revalidate classification from
        # that digest at consume time, not a caller or cached label.
        receipt["install_receipt_manifest"]=manifest.raw
        if publish is not None:
            publish(receipt)
        return receipt


def inspect_existing_windows_dependency_binding(
    manifest: ProductManifest, install_receipt_path: Path, binding_receipt_path: Path, *,
    expected_dependency_id: str, expected_owner_repo: str, expected_generation: str,
    expected_install_receipt_sha256: str, env: dict[str, str] | None = None,
    descriptor: dict[str, Any] | None = None, _publish_successor=None,
) -> dict[str, Any]:
    """Reopen exact Windows content-only install evidence.

    The private publication callback is used only for the upgrade custody lease.

    The caller supplies a previously verified digest. This proves current bytes and
    transaction-row shape, not release authority or a verified-upgrade predecessor.
    """
    import hashlib
    import os
    from .windows_file_custody import read_windows_private_receipt, observe_windows_bound_file, WindowsFileCustodyError
    from .windows_transaction import (
        windows_roots, _receipt_path, resolve_windows_destination,
    )

    if os.name != "nt":
        raise DependencyBindingError("DEPENDENCY_ADOPT_WINDOWS_NATIVE_HOST_REQUIRED")
    dep, owner, generation, _ = _dep(manifest, descriptor)
    if (dep, owner, generation) != (expected_dependency_id, expected_owner_repo, expected_generation):
        raise DependencyBindingError("DEPENDENCY_ADOPT_EXPECTATION_MISMATCH")
    install_path = Path(install_receipt_path)
    target = Path(binding_receipt_path)
    try:
        roots = windows_roots(env)
        _receipt_path(install_path, roots)
        _receipt_path(target, roots)
        if not target.parent.is_dir() or target.parent.resolve() != target.parent:
            raise DependencyBindingError("DEPENDENCY_ADOPT_RECEIPT_PARENT_INVALID")
        if target.exists() or target.is_symlink():
            raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_OCCUPIED")
        body = read_windows_private_receipt(install_path)
    except (TransactionError, WindowsFileCustodyError, OSError) as exc:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_CUSTODY_INVALID") from exc
    if (not isinstance(expected_install_receipt_sha256, str)
        or not SHA256.fullmatch(expected_install_receipt_sha256)
        or hashlib.sha256(body).hexdigest() != expected_install_receipt_sha256):
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_DIGEST_MISMATCH")
    try:
        installed = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_JSON_INVALID") from exc
    if isinstance(installed,dict) and installed.get("schema")=="xiio-installer-native-windows-upgrade-receipt/v1":
        return _compile_native_windows_successor_binding(
            manifest,install_path,target,expected_install_receipt_sha256,env,descriptor,_publish_successor)
    if isinstance(installed,dict) and installed.get("schema_version")=="xiio-installer-windows-native-origin/v2":
        return _compile_native_windows_successor_binding(
            manifest,install_path,target,expected_install_receipt_sha256,env,descriptor,_publish_successor,fresh_origin=True)
    if (not isinstance(installed, dict)
            or installed.get("schema_version") != "xiio-installer-receipt-v1"
            or installed.get("platform_family") != "windows"
            or installed.get("mode_semantics") != "WINDOWS_CONTENT_ONLY"
            or installed.get("product_id") != manifest.product_id
            or installed.get("profile_id") != manifest.profile_id
            or installed.get("version") != manifest.version
            or installed.get("channel") != manifest.channel
            or installed.get("fixture") is not manifest.fixture):
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_IDENTITY_MISMATCH")
    rows = installed.get("entries")
    if not isinstance(rows, list) or len(rows) != len(manifest.entries):
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_DENOMINATOR_MISMATCH")
    coordinates: set[str] = set()
    native_files: list[dict[str, Any]] = []
    identities: set[str] = set()
    for index, (item, row) in enumerate(zip(manifest.entries, rows, strict=True)):
        if not isinstance(row, dict):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_INVALID")
        if (row.get("destination_scope"), row.get("destination")) != (item.destination_scope, item.destination):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_IDENTITY_MISMATCH")
        common = (
            row.get("source") == item.source
            and row.get("expected_sha256") == item.sha256
            and row.get("installed_sha256") == item.sha256
            and row.get("overwrite") == item.overwrite
            and item.mode == 0o644 == row.get("expected_mode")
            and "installed_mode" in row and row["installed_mode"] is None
            and "existing_mode" in row and row["existing_mode"] is None
            and row.get("mode_semantics") == "WINDOWS_CONTENT_ONLY"
            and "backup" in row and "existing_sha256" in row
            and isinstance(row.get("created_dirs"),list)
        )
        action = row.get("action")
        old_digest = row.get("existing_sha256")
        backup = row.get("backup")
        noop = (action == "noop_same_hash" and row.get("write_committed") is False
                and old_digest == item.sha256 and backup is None and row["created_dirs"] == [])
        created = (action == "create" and row.get("write_committed") is True
                   and old_digest is None and backup is None)
        replaced = (
            action == "backup_replace" and row.get("write_committed") is True
            and isinstance(old_digest, str) and SHA256.fullmatch(old_digest)
            and old_digest != item.sha256 and backup == f"{index:04d}.bak"
        )
        if not common or not (noop or created or replaced):
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_ROW_CUSTODY_MISMATCH")
        try:
            current = resolve_windows_destination(item.destination_scope, item.destination, env)
            physical = os.path.normcase(str(current))
            if physical in coordinates:
                raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_DUPLICATE_NATIVE_COORDINATE")
            coordinates.add(physical)
            native=observe_windows_bound_file(current)
            if native["sha256"]!=item.sha256 or native["size"]!=item.size or native["file_id"] in identities:
                raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_READBACK_MISMATCH")
            identities.add(native["file_id"])
            native_files.append(native)
        except (TransactionError, WindowsFileCustodyError, OSError) as exc:
            raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_READBACK_MISMATCH") from exc
    compiled = compile_dependency_binding_receipt(
        manifest, installed, env, binding_receipt_path=target, descriptor=descriptor,
    )
    compiled["install_content_readback"] = {
        "schema": "xiio.installer-windows-content-adoption/v1",
        "receipt": str(install_path),
        "receipt_sha256": expected_install_receipt_sha256,
        "denominator": [
            {"destination_scope": item.destination_scope, "destination": item.destination,
             "source": item.source, "action": row["action"], **native}
            for item,row,native in zip(manifest.entries, rows, native_files, strict=True)
        ],
    }
    from .dependency_receipt_verification import install_receipt_owner_fields,DependencyReceiptVerificationError
    try:compiled.update(install_receipt_owner_fields(install_path,manifest=manifest,exports=compiled["runtime_exports"],expected_receipt=installed,exact_digest=expected_install_receipt_sha256))
    except DependencyReceiptVerificationError as exc:raise DependencyBindingError(str(exc)) from exc
    compiled["install_receipt"]=compiled["install_receipt_path"]
    return compiled


def _publish_existing_windows_dependency_binding(
    manifest: ProductManifest, install_receipt_path: Path, binding_receipt_path: Path, *,
    expected_dependency_id: str, expected_owner_repo: str, expected_generation: str,
    expected_install_receipt_sha256: str | None, env: dict[str, str] | None,
    descriptor: dict[str, Any] | None, application_root: Path | None,
) -> dict[str, Any]:
    from contextlib import ExitStack
    from .dependency_receipt_verification import verify_dependency_binding_receipt, DependencyReceiptVerificationError
    from .windows_file_custody import _open_file, publish_windows_private_receipt, WindowsFileCustodyError
    from .windows_transaction import _receipt_path, resolve_windows_destination, windows_roots
    if application_root is not None:
        raise DependencyBindingError("DEPENDENCY_BINDING_WINDOWS_APPLICATION_ROOT_UNQUALIFIED")
    if expected_install_receipt_sha256 is None:
        raise DependencyBindingError("DEPENDENCY_ADOPT_INSTALL_RECEIPT_DIGEST_REQUIRED")
    source, target = Path(install_receipt_path), Path(binding_receipt_path)
    try:
        roots=windows_roots(env)
        _receipt_path(source,roots)
        _receipt_path(target,roots)
        with ExitStack() as held:
            # Prevent last-handle TOCTOU across exact receipt checks, complete
            # installed denominator readback, and one exclusive metadata write.
            held.enter_context(_open_file(source, private=True))
            for item in manifest.entries:
                path = resolve_windows_destination(item.destination_scope, item.destination, env)
                held.enter_context(_open_file(path, private=False))
            published=False
            def publish(compiled):
                nonlocal published
                body = (json.dumps(compiled, sort_keys=True, indent=2) + "\n").encode("utf-8")
                publish_windows_private_receipt(target, body, approved_root=roots["xdg_state"])
                published=True
            compiled = inspect_existing_windows_dependency_binding(
                manifest, source, target, expected_dependency_id=expected_dependency_id,
                expected_owner_repo=expected_owner_repo, expected_generation=expected_generation,
                expected_install_receipt_sha256=expected_install_receipt_sha256,
                env=env, descriptor=descriptor, _publish_successor=publish,
            )
            if not published:
                publish(compiled)
            verified = verify_dependency_binding_receipt(
                target, expected_dependency_id=expected_dependency_id,
                expected_owner_repo=expected_owner_repo, expected_generation=expected_generation, env=env,require_install_receipt_custody=True,
            )
            if (verified.get("custody_verified") is not True or verified.get("install_receipt_custody_verified") is not True
                or verified.get("installed_content_files_verified") != len(manifest.entries)):
                raise DependencyBindingError("DEPENDENCY_ADOPT_VERIFY_FAILED")
            return verified
    except (WindowsFileCustodyError, TransactionError, DependencyReceiptVerificationError, OSError) as exc:
        # A partial/unknown metadata publish is not successful adoption. Do
        # not delete or replace a path whose file identity was not held.
        raise DependencyBindingError("DEPENDENCY_ADOPT_WINDOWS_RECEIPT_UNCONFIRMED") from exc
