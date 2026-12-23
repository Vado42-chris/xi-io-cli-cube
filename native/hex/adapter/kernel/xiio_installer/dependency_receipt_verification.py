from __future__ import annotations
import hashlib,json,os,re,stat
from pathlib import Path
from typing import Any
class DependencyReceiptVerificationError(RuntimeError): pass
def _text(v:Any,code:str)->str:
 s=str(v or "").strip()
 if not s: raise DependencyReceiptVerificationError(code)
 return s
def _sha256(path:Path)->str:
 h=hashlib.sha256()
 with path.open("rb") as f:
  for chunk in iter(lambda:f.read(1024*1024),b""): h.update(chunk)
 return h.hexdigest()
_INSTALL_CLASSIFICATION_FIELDS = {
    "install_receipt_path","install_receipt_sha256","install_receipt_product_id",
    "install_receipt_profile_id","install_receipt_version","install_receipt_channel",
    "install_receipt_fixture","install_receipt_custody_verified",
}
_MAX_RECEIPT_BYTES = 4 * 1024 * 1024

def read_native_private_receipt(path:Path)->bytes:
    """Reopen an actual owner receipt, not caller data or a symlink target."""
    path=Path(path).absolute()
    if os.name=="nt":
        from .windows_file_custody import read_windows_private_receipt,WindowsFileCustodyError
        try:return read_windows_private_receipt(path,max_bytes=_MAX_RECEIPT_BYTES)
        except (WindowsFileCustodyError,OSError) as exc:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_INVALID") from exc
    try:
        if path.resolve(strict=True)!=path:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_INVALID")
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            before=os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_uid!=os.getuid() or stat.S_IMODE(before.st_mode)!=0o600:
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_INVALID")
            if before.st_size>_MAX_RECEIPT_BYTES:
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_SIZE_INVALID")
            with os.fdopen(os.dup(fd),"rb") as stream:body=stream.read(_MAX_RECEIPT_BYTES+1)
            after=os.fstat(fd);visible=os.lstat(path)
            def identity(st):
                return (st.st_dev,st.st_ino,st.st_mode,st.st_uid,st.st_gid,st.st_nlink,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
            if (len(body)>_MAX_RECEIPT_BYTES or len(body)!=before.st_size or identity(before)!=identity(after)
                    or identity(visible)!=identity(after) or path.resolve(strict=True)!=path):
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_CHANGED")
            return body
        finally:os.close(fd)
    except OSError as exc:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_INVALID") from exc

def _receipt_object(body):
    try:r=json.loads(body.decode("utf-8"))
    except (UnicodeError,ValueError) as exc:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_JSON_INVALID") from exc
    if not isinstance(r,dict):
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_JSON_INVALID")
    return r

def _classification(value):
    if not isinstance(value,dict):
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_CLASSIFICATION_INVALID")
    keys=("product_id","profile_id","version","channel")
    if any(not isinstance(value.get(k),str) or not value[k] for k in keys) or type(value.get("fixture")) is not bool:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_CLASSIFICATION_INVALID")
    if value["channel"] not in {"stable","rc","beta","alpha","fixture"} or (value["channel"]=="fixture")!=value["fixture"]:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_CLASSIFICATION_INVALID")
    return {"install_receipt_"+k:value[k] for k in (*keys,"fixture")}

def _standard_receipt_rows(installed, exports, windows):
    if installed.get("schema_version")!="xiio-installer-receipt-v1" or installed.get("full_manifest_applied") is False or installed.get("transaction_kind")=="guarded-executable-migration":
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_INCOMPLETE")
    rows=installed.get("entries")
    if not isinstance(rows,list) or not rows:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_ENTRIES_INVALID")
    by={}
    for row in rows:
        if not isinstance(row,dict):raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_ENTRIES_INVALID")
        scope,dest=row.get("destination_scope"),row.get("destination")
        if not isinstance(scope,str) or not isinstance(dest,str) or not dest or (scope,dest) in by:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_ENTRIES_INVALID")
        digest=row.get("installed_sha256")
        if not isinstance(digest,str) or not re.fullmatch("[0-9a-f]{64}",digest) or row.get("expected_sha256")!=digest:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_ROW_DIGEST_INVALID")
        action=row.get("action");mode=row.get("installed_mode")
        if windows:
            if row.get("mode_semantics")!="WINDOWS_CONTENT_ONLY" or mode is not None or row.get("expected_mode")!=0o644:
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_ROW_MODE_INVALID")
        elif type(mode) is not int or not 0<=mode<=0o777 or row.get("expected_mode")!=mode:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_ROW_MODE_INVALID")
        committed=(action in ("create","backup_replace") and row.get("write_committed") is True)
        noop=(action=="noop_same_hash" and row.get("write_committed") is False and row.get("existing_sha256")==digest
              and row.get("existing_mode")==mode and "backup" in row and row["backup"] is None and row.get("created_dirs")==[])
        if not (committed or noop):raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_WRITE_NOT_PROVEN")
        by[(scope,dest)]=row
    for spec in exports.values():
        if not isinstance(spec,dict):raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_EXPORT_MISMATCH")
        row=by.get((spec.get("destination_scope"),spec.get("destination")))
        if not row or spec.get("sha256")!=row["installed_sha256"]:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_EXPORT_MISMATCH")
        if windows:
            if spec.get("mode")!="content" or spec.get("mode_semantics")!="WINDOWS_CONTENT_ONLY":
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_EXPORT_MISMATCH")
        elif spec.get("mode")!=f"{row['installed_mode']:04o}":
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_EXPORT_MISMATCH")

def install_receipt_owner_fields(path:Path, *,manifest=None, exports=None, expected_receipt=None, exact_digest=None, successor=None, successor_manifest=None):
    """Producer and fresh verifier share one classification/receipt contract."""
    path=Path(path).absolute()
    body=read_native_private_receipt(path);digest=hashlib.sha256(body).hexdigest()
    if exact_digest is not None and digest!=exact_digest:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_DIGEST_MISMATCH")
    actual=_receipt_object(body)
    if expected_receipt is not None and actual!=expected_receipt:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_READBACK_MISMATCH")
    if successor is not None:
        # A native upgrade receipt's classification is in its immutable
        # manifest pin, not directly in the terminal receipt. Its held plan
        # and complete current denominator have already been verified.
        from .manifest import parse_manifest
        origin=successor.get("schema")=="xiio.installer-windows-native-origin-adoption/v1"
        if origin:
            valid=(actual.get("schema_version")=="xiio-installer-windows-native-origin/v2" and actual.get("state")=="FRESH_CONTENT_VERIFIED"
                   and actual.get("native_predecessor") is True and actual.get("manifest_sha256")==successor.get("manifest_sha256"))
        else:
            valid=(actual.get("schema")=="xiio-installer-native-windows-upgrade-receipt/v1" and actual.get("state")=="NATIVE_WINDOWS_UPGRADE_VERIFIED")
        if not valid or successor.get("receipt_sha256")!=digest:
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_SUCCESSOR_RECEIPT_INVALID")
        raw=manifest.raw if manifest is not None else successor_manifest
        if not isinstance(raw,dict):
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_SUCCESSOR_MANIFEST_REQUIRED")
        selected=parse_manifest(raw)
        expected=hashlib.sha256(json.dumps(raw,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()).hexdigest()
        if expected!=successor.get("manifest_sha256"):
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_SUCCESSOR_MANIFEST_MISMATCH")
        rows=successor.get("denominator")
        if not isinstance(rows,list) or len(rows)!=len(selected.entries):
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_SUCCESSOR_DENOMINATOR_MISMATCH")
        for row,item in zip(rows,selected.entries,strict=True):
            if not isinstance(row,dict) or tuple(row.get(k) for k in ("destination_scope","destination","source","sha256","size"))!=(item.destination_scope,item.destination,item.source,item.sha256,item.size):
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_SUCCESSOR_DENOMINATOR_MISMATCH")
        classification=_classification({k:getattr(selected,k) for k in ("product_id","profile_id","version","channel","fixture")})
        if origin and classification!=_classification(actual):
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_CLASSIFICATION_MISMATCH")
    else:
        classification=_classification(actual)
        _standard_receipt_rows(actual,exports or {},os.name=="nt")
        if manifest is not None and classification!=_classification({k:getattr(manifest,k) for k in ("product_id","profile_id","version","channel","fixture")}):
            raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_CLASSIFICATION_MISMATCH")
        if manifest is not None:
            expected={(item.destination_scope,item.destination):item for item in manifest.entries}
            if len(expected)!=len(actual["entries"]):
                raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_DENOMINATOR_MISMATCH")
            for row in actual["entries"]:
                item=expected.get((row.get("destination_scope"),row.get("destination")))
                if item is None or row.get("source")!=item.source or row.get("installed_sha256")!=item.sha256 or row.get("expected_mode")!=item.mode:
                    raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_DENOMINATOR_MISMATCH")
    return {"install_receipt_path":str(path),"install_receipt_sha256":digest,**classification,
            "install_receipt_custody_verified":True}

def _verify_install_receipt_fields(binding,exports,required,adoption_proof):
    present=_INSTALL_CLASSIFICATION_FIELDS.intersection(binding)
    if not present:
        if required:raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_REQUIRED")
        return {}
    if present!=_INSTALL_CLASSIFICATION_FIELDS or binding.get("install_receipt_custody_verified") is not True:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_CUSTODY_INCOMPLETE")
    path=Path(_text(binding.get("install_receipt_path"),"DEPENDENCY_INSTALL_RECEIPT_PATH_REQUIRED"))
    if not path.is_absolute() or binding.get("install_receipt")!=str(path):
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_PATH_MISMATCH")
    digest=binding.get("install_receipt_sha256")
    if not isinstance(digest,str) or not re.fullmatch("[0-9a-f]{64}",digest):
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_RECEIPT_SHA_INVALID")
    proof=binding.get("install_content_readback")
    if os.name=="nt" and (adoption_proof is None or not isinstance(proof,dict) or proof.get("receipt")!=str(path) or proof.get("receipt_sha256")!=digest):
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_WINDOWS_NATIVE_ADOPTION_REQUIRED")
    successor=proof if adoption_proof is not None and isinstance(proof,dict) and proof.get("schema") in ("xiio.installer-windows-native-successor-adoption/v1","xiio.installer-windows-native-origin-adoption/v1") else None
    if successor is None and "install_receipt_manifest" in binding:
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_SUCCESSOR_MANIFEST_UNEXPECTED")
    actual=install_receipt_owner_fields(path,exports=exports,exact_digest=digest,successor=successor,successor_manifest=binding.get("install_receipt_manifest"))
    if any(actual[k]!=binding.get(k) for k in actual) or actual["install_receipt_product_id"]!=binding.get("product_id"):
        raise DependencyReceiptVerificationError("DEPENDENCY_INSTALL_CLASSIFICATION_MISMATCH")
    return actual

def _verify_windows_adopted_content(receipt, env):
 from .windows_file_custody import read_windows_private_receipt, observe_windows_bound_file
 from .windows_transaction import _receipt_path, read_committed_windows_upgrade_successor, hold_native_windows_origin_adoption, resolve_windows_destination, windows_roots
 proof=receipt.get("install_content_readback")
 if not isinstance(proof,dict) or proof.get("schema") not in (
     "xiio.installer-windows-content-adoption/v1","xiio.installer-windows-native-successor-adoption/v1","xiio.installer-windows-native-origin-adoption/v1"):
  raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_LINEAGE_INVALID")
 path=Path(_text(proof.get("receipt"),"DEPENDENCY_ADOPTION_INSTALL_RECEIPT_REQUIRED"))
 if proof["schema"] in ("xiio.installer-windows-native-successor-adoption/v1","xiio.installer-windows-native-origin-adoption/v1"):
  if proof["schema"]=="xiio.installer-windows-native-origin-adoption/v1":
   from .manifest import parse_manifest
   selected=parse_manifest(receipt.get("install_receipt_manifest"))
   with hold_native_windows_origin_adoption(selected,path,proof.get("receipt_sha256"),env) as origin:
    successor=origin
  else:
   successor=read_committed_windows_upgrade_successor(
      path,proof.get("receipt_sha256"),env,expected_manifest_sha256=proof.get("manifest_sha256"))
  if successor!=proof:
   raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_SUCCESSOR_LINEAGE_DRIFT")
  available={(r["destination_scope"],r["destination"],r["sha256"]):r for r in successor["denominator"]}
  for export in receipt["runtime_exports"].values():
   if not isinstance(export,dict):
    raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_SUCCESSOR_EXPORT_DRIFT")
   row=available.get((export.get("destination_scope"),export.get("destination"),export.get("sha256")))
   if row is None or row.get("mode_semantics","WINDOWS_CONTENT_ONLY")!=export.get("mode_semantics"):
    raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_SUCCESSOR_EXPORT_DRIFT")
  payload=[]
  for row in successor["denominator"]:
   entry={key:row[key] for key in ("destination_scope","destination","source","sha256","size")}
   modes={"WINDOWS_OWNER_PRIVATE":"0600","WINDOWS_OWNER_PRIVATE_READ_ONLY":"0400",
          "WINDOWS_OWNER_PRIVATE_READ_EXECUTE":"0500","WINDOWS_CONTENT_ONLY":"0644"}
   semantics=row.get("mode_semantics","WINDOWS_CONTENT_ONLY")
   if semantics not in modes:raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_SUCCESSOR_EXPORT_DRIFT")
   entry["mode"]=modes[semantics]
   payload.append(entry)
  raw_payload=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")
  return {"installed_content_files_verified":len(payload),
          "installed_manifest_sha256":successor["manifest_sha256"],
          "installed_payload_sha256":hashlib.sha256(raw_payload).hexdigest()}
 _receipt_path(path,windows_roots(env))
 raw=read_windows_private_receipt(path)
 if hashlib.sha256(raw).hexdigest()!=proof.get("receipt_sha256"):
  raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_INSTALL_RECEIPT_DRIFT")
 installed=json.loads(raw.decode("utf-8"))
 rows=installed.get("entries");expected=proof.get("denominator")
 if (installed.get("schema_version")!="xiio-installer-receipt-v1"
     or installed.get("platform_family")!="windows" or installed.get("mode_semantics")!="WINDOWS_CONTENT_ONLY"
     or installed.get("product_id")!=receipt.get("product_id")
     or not isinstance(rows,list) or not isinstance(expected,list) or not rows or len(rows)!=len(expected)):
  raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_INSTALL_DENOMINATOR_MISMATCH")
 seen=set()
 for row,item in zip(rows,expected,strict=True):
  if not isinstance(row,dict) or not isinstance(item,dict):
   raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_INSTALL_ROW_MISMATCH")
  identity=(item.get("destination_scope"),item.get("destination"))
  if (not all(isinstance(part,str) and part for part in identity)
      or row.get("destination_scope")!=identity[0] or row.get("destination")!=identity[1]
      or row.get("source")!=item.get("source") or row.get("action")!=item.get("action")
      or row.get("installed_sha256")!=item.get("sha256")):
   raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_INSTALL_ROW_MISMATCH")
  target=resolve_windows_destination(*identity,env)
  key=os.path.normcase(str(target))
  if key in seen or observe_windows_bound_file(target)!={k:item.get(k) for k in ("file_id","size","sha256")}:
   raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_INSTALL_READBACK_MISMATCH")
  seen.add(key)
 return {"installed_content_files_verified":len(seen)}

def verify_dependency_binding_receipt(path:Path,*,expected_dependency_id:str,expected_owner_repo:str,expected_generation:str,env:dict[str,str]|None=None,require_install_receipt_custody:bool=False)->dict[str,Any]:
 windows=os.name=="nt"
 if windows:
  from .windows_file_custody import _open_file,read_windows_private_receipt,hash_windows_content,observe_windows_bound_file,WindowsFileCustodyError
  from .windows_transaction import resolve_windows_destination,TransactionError
  receipt_path=Path(path)
  try: body=read_windows_private_receipt(receipt_path)
  except (WindowsFileCustodyError,OSError) as exc: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_CUSTODY_INVALID:"+str(exc)) from exc
 else:
  receipt_path=path.resolve(strict=True)
  st=os.lstat(receipt_path)
  if not os.path.isfile(receipt_path) or os.path.islink(receipt_path): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_CUSTODY_INVALID")
  if st.st_mode & 0o077: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_MODE_INVALID")
  body=receipt_path.read_bytes()
 try: r=json.loads(body.decode("utf-8"))
 except Exception as exc: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_JSON_INVALID") from exc
 if not isinstance(r,dict) or r.get("schema")!="xiio.installer-dependency-binding-receipt/v1" or r.get("state")!="BOUND" or r.get("provider_effect") is not False or r.get("effect_authority") is not False: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_INVALID")
 if r.get("platform_family","linux")!=("windows" if windows else "linux"): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_PLATFORM_MISMATCH")
 declared_path=Path(_text(r.get("binding_receipt_path"),"DEPENDENCY_RECEIPT_SELF_PATH_REQUIRED"))
 if (declared_path if windows else declared_path.resolve())!=receipt_path: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_SELF_PATH_MISMATCH")
 if r.get("dependency_id")!=_text(expected_dependency_id,"DEPENDENCY_EXPECTED_ID_REQUIRED") or r.get("owner_repo")!=_text(expected_owner_repo,"DEPENDENCY_EXPECTED_OWNER_REQUIRED") or r.get("accepted_generation")!=_text(expected_generation,"DEPENDENCY_EXPECTED_GENERATION_REQUIRED"): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_IDENTITY_MISMATCH")
 fields=r.get("fields");exports=r.get("runtime_exports")
 if not isinstance(fields,dict) or not isinstance(exports,dict) or not exports or set(fields)!=set(exports): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_FIELDS_MISMATCH")
 adoption_proof=None
 if "install_content_readback" in r:
  if not windows: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_PLATFORM_MISMATCH")
  try: adoption_proof=_verify_windows_adopted_content(r,env)
  except (WindowsFileCustodyError,TransactionError,ValueError,TypeError,AttributeError,OSError) as exc:
   raise DependencyReceiptVerificationError("DEPENDENCY_ADOPTION_INSTALL_CUSTODY_INVALID") from exc
 verified={}
 for name,spec in exports.items():
  if not isinstance(spec,dict): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_METADATA_INVALID")
  target=Path(_text(fields.get(name),"DEPENDENCY_RECEIPT_EXPORT_PATH_REQUIRED"))
  if not target.is_absolute(): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_PATH_INVALID")
  expected_sha=_text(spec.get("sha256"),"DEPENDENCY_RECEIPT_EXPORT_SHA_REQUIRED");mode=_text(spec.get("mode"),"DEPENDENCY_RECEIPT_EXPORT_MODE_REQUIRED")
  if windows:
   lineage=r.get("install_content_readback") or {}
   private=(mode=="private" and spec.get("mode_semantics")=="WINDOWS_OWNER_PRIVATE"
            and spec.get("destination_scope")=="xdg_config" and "installed_mode" in spec and spec["installed_mode"] is None
            and lineage.get("schema")=="xiio.installer-windows-native-successor-adoption/v1")
   immutable_modes={"private-read-only":(0o400,"WINDOWS_OWNER_PRIVATE_READ_ONLY"),"private-read-execute":(0o500,"WINDOWS_OWNER_PRIVATE_READ_EXECUTE")}
   immutable=immutable_modes.get(mode)
   if immutable and (spec.get("mode_semantics")!=immutable[1] or spec.get("destination_scope")!="xdg_data"
                     or "installed_mode" not in spec or spec["installed_mode"] is not None
                     or lineage.get("schema")!="xiio.installer-windows-native-origin-adoption/v1"
                     or adoption_proof is None):
    raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_MODE_INVALID")
   if not private and not immutable and (mode!="content" or spec.get("mode_semantics")!="WINDOWS_CONTENT_ONLY"):
    raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_MODE_INVALID")
   scope=spec.get("destination_scope");destination=spec.get("destination")
   if not isinstance(scope,str) or not isinstance(destination,str) or not destination or "\\" in destination or ":" in destination:
    raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_PATH_INVALID")
   try:
    if resolve_windows_destination(scope,destination,env)!=target:
     raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_PATH_MISMATCH")
    if immutable:
     digest=observe_windows_bound_file(target,immutable_mode=immutable[0])["sha256"]
    elif private:
     with _open_file(target,private=True) as stream:
      digest=hashlib.file_digest(stream,"sha256").hexdigest()
    else:
     digest=hash_windows_content(target)
   except (WindowsFileCustodyError,TransactionError,OSError) as exc: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_CUSTODY_INVALID:"+str(exc)) from exc
   if digest!=expected_sha: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_READBACK_MISMATCH")
   verified[name]=str(target)
   continue
  try: ts=os.lstat(target)
  except OSError as exc: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_CUSTODY_INVALID") from exc
  if not os.path.isfile(target) or os.path.islink(target): raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_CUSTODY_INVALID")
  try: expected_mode=int(mode,8)
  except ValueError as exc: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_MODE_INVALID") from exc
  if (ts.st_mode & 0o777)!=expected_mode or _sha256(target)!=expected_sha: raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_EXPORT_READBACK_MISMATCH")
  verified[name]=str(target.resolve())
 result={"schema":r["schema"],"state":"VERIFIED","dependency_id":r["dependency_id"],"owner_repo":r["owner_repo"],"accepted_generation":r["accepted_generation"],"binding_receipt_path":str(receipt_path),"binding_sha256":hashlib.sha256(body).hexdigest(),"runtime_exports":exports,"fields":verified,"provider_effect":False,"effect_authority":False,"custody_verified":True}
 if adoption_proof is not None: result.update(adoption_proof)
 result.update(_verify_install_receipt_fields(r,exports,require_install_receipt_custody,adoption_proof))
 if require_install_receipt_custody or _INSTALL_CLASSIFICATION_FIELDS.intersection(r):
  if read_native_private_receipt(Path(path))!=body:
   raise DependencyReceiptVerificationError("DEPENDENCY_RECEIPT_CUSTODY_CHANGED")
 return result
