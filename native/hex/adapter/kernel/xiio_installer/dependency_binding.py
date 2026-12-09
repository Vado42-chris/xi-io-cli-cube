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
 binding_receipt.parent.mkdir(parents=True,exist_ok=True);tmp=binding_receipt.with_name(binding_receipt.name+".tmp");tmp.write_text(json.dumps(receipt,sort_keys=True,indent=2)+"\n",encoding="utf-8");tmp.chmod(0o600);tmp.replace(binding_receipt)
 reopened=json.loads(binding_receipt.read_text(encoding="utf-8"))
 if reopened!=receipt: raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_READBACK_MISMATCH")
 return receipt


def compile_dependency_binding_receipt(manifest:ProductManifest,install_receipt:dict[str,Any],env:dict[str,str]|None=None,release_receipt_path:Path|None=None,*,binding_receipt_path:Path|None=None,descriptor:dict[str,Any]|None=None,application_root:Path|None=None)->dict[str,Any]:
    dependency_id,owner,generation,exports=_dep(manifest,descriptor)
    if binding_receipt_path is None: raise DependencyBindingError("DEPENDENCY_BINDING_RECEIPT_PATH_REQUIRED")
    binding_path=Path(binding_receipt_path).resolve()
    if install_receipt.get("schema_version")!="xiio-installer-receipt-v1" or install_receipt.get("product_id")!=manifest.product_id or install_receipt.get("version")!=manifest.version:
        raise DependencyBindingError("DEPENDENCY_BINDING_INSTALL_RECEIPT_MISMATCH")
    entries={(e.destination_scope,e.destination):e for e in manifest.entries}
    installed={(e.get("destination_scope"),e.get("destination")):e for e in install_receipt.get("entries",[]) if isinstance(e,dict)}
    roots=_roots_for(env,application_root);fields={};projected={}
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
    if release_path is not None: receipt["release_receipt_path"]=str(release_path)
    return receipt


def adopt_existing_dependency_binding(manifest:ProductManifest,install_receipt_path:Path,binding_receipt_path:Path,*,expected_dependency_id:str,expected_owner_repo:str,expected_generation:str,env:dict[str,str]|None=None,descriptor:dict[str,Any]|None=None,application_root:Path|None=None)->dict[str,Any]:
    """Bind independently reopened installed bytes. Never calls apply_install."""
    import os,stat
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
    try:
        installed=json.loads(install_path.read_text(encoding="utf-8"))
    except (OSError,ValueError) as exc:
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
        if (entry.get("source")!=row.source or entry.get("expected_sha256")!=row.sha256
            or entry.get("installed_sha256")!=row.sha256 or entry.get("expected_mode")!=row.mode
            or entry.get("installed_mode")!=row.mode or entry.get("overwrite")!=row.overwrite
            or entry.get("write_committed") is not True):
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
        verified=verify_dependency_binding_receipt(target,expected_dependency_id=dep,expected_owner_repo=owner,expected_generation=generation)
        if verified.get("custody_verified") is not True:
            raise DependencyBindingError("DEPENDENCY_ADOPT_VERIFY_FAILED")
        return verified
    except BaseException:
        # Remove only a receipt created by this exclusive operation.
        target.unlink(missing_ok=True)
        raise
