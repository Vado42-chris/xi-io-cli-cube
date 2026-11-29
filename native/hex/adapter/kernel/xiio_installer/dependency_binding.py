from __future__ import annotations
import json,re
from pathlib import Path
from typing import Any
from .discovery import xdg_roots
from .manifest import ProductManifest,sha256_file
from .transaction import apply_install,TransactionError,_roots_for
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
        if (target.stat().st_mode & 0o777) != expected.mode or sha256_file(target) != expected.sha256:
            raise DependencyBindingError("DEPENDENCY_BINDING_EXPORT_READBACK_MISMATCH:"+name)
        fields[name]=str(target.resolve())
        projected[name]={"destination_scope":scope,"destination":destination,"sha256":expected.sha256,"mode":f"{expected.mode:04o}"}
    receipt={"schema":"xiio.installer-dependency-binding-receipt/v1","state":"BOUND","dependency_id":dependency_id,"owner_repo":owner,"accepted_generation":generation,"product_id":manifest.product_id,"binding_receipt_path":str(binding_path),"runtime_exports":projected,"fields":fields,"provider_effect":False,"effect_authority":False}
    if release_path is not None: receipt["release_receipt_path"]=str(release_path)
    return receipt
