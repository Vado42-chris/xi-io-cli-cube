"""Opt-in POSIX executable-only migration; ordinary Installer apply is unchanged.

The immutable source manifest stays intact. A reviewed plan names ONE executable
row and its occupied predecessor. An independent backup and the captured
original inode are retained until explicit rollback/reaping. A peer destination
is never overwritten, including during recovery.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .discovery import xdg_roots
from .manifest import parse_manifest, verify_payload
from .transaction import TransactionError

PLAN_SCHEMA = "xiio-installer-executable-migration-plan-v1"
INTENT_SCHEMA = "xiio-installer-executable-migration-intent-v1"
MAX_EXECUTABLE_BYTES = 64 * 1024
MAX_METADATA_BYTES = 1024 * 1024


def _fail(code):
    raise TransactionError(code)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _encoded(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _identity(st):
    return {"dev": st.st_dev, "ino": st.st_ino, "uid": st.st_uid,
            "gid": st.st_gid, "mode": stat.S_IMODE(st.st_mode)}


def _file_at(fd, name, limit=MAX_EXECUTABLE_BYTES):
    f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        before = os.fstat(f)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink!=1 or before.st_uid!=os.getuid():
            _fail("EXECUTABLE_MIGRATION_FILE_CUSTODY_INVALID")
        if before.st_size>limit:_fail("EXECUTABLE_MIGRATION_INPUT_SIZE_LIMIT")
        with os.fdopen(os.dup(f), "rb") as reader:
            data = reader.read(limit+1)
        if len(data)>limit or len(data)!=before.st_size:
            _fail("EXECUTABLE_MIGRATION_INPUT_SIZE_LIMIT")
        after = os.fstat(f)
        observed = os.stat(name, dir_fd=fd, follow_symlinks=False)
        def state(st):
            return (st.st_dev,st.st_ino,st.st_mode,st.st_uid,st.st_gid,st.st_nlink,
                    st.st_size,st.st_mtime_ns,st.st_ctime_ns)
        if state(before)!=state(after) or state(observed)!=state(after):
            _fail("EXECUTABLE_MIGRATION_FILE_CHANGED")
        return data, {**_identity(after), "sha256":_digest(data), "size":len(data)}
    finally:
        os.close(f)


def _exists(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


@contextmanager
def _migration_lock(pfd):
    import fcntl
    # One cooperative lock per held parent, irrespective of receipt name.
    fd=os.open(".xiio-executable-migration.lock",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600,dir_fd=pfd)
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o600:
            _fail("EXECUTABLE_MIGRATION_LOCK_UNTRUSTED")
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:_fail("EXECUTABLE_MIGRATION_LOCK_HELD")
        observed=os.stat(".xiio-executable-migration.lock",dir_fd=pfd,follow_symlinks=False)
        if (observed.st_dev,observed.st_ino)!=(st.st_dev,st.st_ino):_fail("EXECUTABLE_MIGRATION_LOCK_CHANGED")
        yield
    finally:os.close(fd)


@contextmanager
def _open_parent(root, relative):
    """Hold every directory component, no symlinks, then hold target parent."""
    root = Path(root)
    rel = PurePosixPath(relative)
    if not root.is_absolute() or root.resolve()!=root or rel.is_absolute() or ".." in rel.parts or len(rel.parts)<2:
        _fail("EXECUTABLE_MIGRATION_DESTINATION_UNTRUSTED")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for part in rel.parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd); fd=child
        st=os.fstat(fd)
        if st.st_uid!=os.getuid() or st.st_mode & 0o7000:
            _fail("EXECUTABLE_MIGRATION_PARENT_CUSTODY_INVALID")
        yield fd, rel.name
    finally:
        os.close(fd)


def _strict_read(path,limit=MAX_METADATA_BYTES):
    p=Path(path)
    if not p.is_absolute() or p.resolve()!=p or not p.parent.is_dir():
        _fail("EXECUTABLE_MIGRATION_INPUT_PATH_INVALID")
    fd=os.open(p.parent, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:return _file_at(fd,p.name,limit)
    finally:os.close(fd)


def _put(fd, name, data, mode):
    f=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
    try:
        with os.fdopen(os.dup(f),"wb") as w:w.write(data);w.flush()
        os.fchmod(f,mode);os.fsync(f)
    finally:os.close(f)
    os.fsync(fd)


def _read_private_json(path):
    b, identity = _strict_read(path)
    if identity["mode"] != 0o600:_fail("EXECUTABLE_MIGRATION_RECEIPT_CUSTODY_INVALID")
    return json.loads(b), b


def _receipt_parent(receipt):
    receipt=Path(receipt)
    if not receipt.is_absolute() or receipt.parent.resolve()!=receipt.parent:
        _fail("EXECUTABLE_MIGRATION_RECEIPT_PATH_INVALID")
    fd=os.open(receipt.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    st=os.fstat(fd)
    if st.st_uid!=os.getuid() or st.st_mode&0o077:
        os.close(fd);_fail("EXECUTABLE_MIGRATION_RECEIPT_PARENT_NOT_PRIVATE")
    return fd


def _select(manifest_path, payload_root, destination, expected_manifest_sha256):
    if os.name!="posix" or not hasattr(os,"O_NOFOLLOW"):
        _fail("EXECUTABLE_MIGRATION_NATIVE_POSIX_REQUIRED")
    manifest_path=Path(manifest_path).absolute()
    raw, _ = _strict_read(manifest_path)
    if not re.fullmatch(r"[0-9a-f]{64}",expected_manifest_sha256 or "") or _digest(raw)!=expected_manifest_sha256:
        _fail("EXECUTABLE_MIGRATION_MANIFEST_PIN_MISMATCH")
    m=parse_manifest(json.loads(raw))
    verify_payload(m, Path(payload_root))
    rows=[r for r in m.entries if r.destination_scope=="xdg_data" and r.destination==destination]
    if len(rows)!=1 or rows[0].mode not in (0o700,0o755):
        _fail("EXECUTABLE_MIGRATION_SINGLE_EXECUTABLE_REQUIRED")
    row=rows[0]
    src=Path(payload_root).absolute()/row.source
    b, _=_strict_read(src,MAX_EXECUTABLE_BYTES)
    if len(b)!=row.size or _digest(b)!=row.sha256:_fail("EXECUTABLE_MIGRATION_PAYLOAD_PIN_MISMATCH")
    return m,row,b


def plan_executable_migration(manifest_path, payload_root, destination, expected_manifest_sha256,
                              *, receipt_path, requested_parent_mode, env=None):
    m,row,source=_select(manifest_path,payload_root,destination,expected_manifest_sha256)
    root=Path(xdg_roots(env)["xdg_data"])
    if isinstance(requested_parent_mode,bool) or requested_parent_mode not in (0o700,0o755):
        _fail("EXECUTABLE_MIGRATION_EXPLICIT_SAFE_PARENT_MODE_REQUIRED")
    receipt_path=Path(receipt_path).absolute()
    rfd=_receipt_parent(receipt_path)
    try:
        if _exists(rfd,receipt_path.name) or _exists(rfd,receipt_path.name+".intent"):
            _fail("EXECUTABLE_MIGRATION_RECEIPT_OR_INTENT_EXISTS")
    finally:os.close(rfd)
    with _open_parent(root,row.destination) as (pfd,name):
        parent=_identity(os.fstat(pfd))
        if requested_parent_mode | parent["mode"] != parent["mode"]:
            _fail("EXECUTABLE_MIGRATION_PARENT_MODE_CANNOT_ADD_PERMISSION")
        old,preimage=_file_at(pfd,name)
        if preimage["mode"]&0o022 or not preimage["mode"]&0o100:
            _fail("EXECUTABLE_MIGRATION_PREDECESSOR_MODE_INVALID")
        if preimage["sha256"]==row.sha256:
            _fail("EXECUTABLE_MIGRATION_ALREADY_DESIRED")
        plan={"schema":PLAN_SCHEMA,"manifest_sha256":expected_manifest_sha256,"product_id":m.product_id,
              "profile_id":m.profile_id,"version":m.version,"destination_scope":"xdg_data",
              "destination":row.destination,"source":row.source,"desired":{"sha256":row.sha256,"size":row.size,"mode":row.mode},
              "data_root":str(root),"target_parent":parent,"requested_parent_mode":requested_parent_mode,
              "predecessor":preimage,"receipt_path":str(receipt_path),"effect_authority":False,"provider_effect":False}
        return {"plan":plan,"plan_sha256":_digest(_encoded(plan))}


def _parent_matches(pfd, plan, allowed_modes):
    obs=_identity(os.fstat(pfd)); want=plan["target_parent"]
    return all(obs[k]==want[k] for k in ("dev","ino","uid","gid")) and obs["mode"] in allowed_modes


def _require_coordinate(pfd,plan,allowed_modes):
    """A held inode is not proof that its original visible route still names it."""
    if not _parent_matches(pfd,plan,allowed_modes):
        _fail("EXECUTABLE_MIGRATION_PARENT_DRIFT")
    try:
        with _open_parent(plan["data_root"],plan["destination"]) as (visible,_):
            if not _parent_matches(visible,plan,allowed_modes) or _identity(os.fstat(visible))!=_identity(os.fstat(pfd)):
                _fail("EXECUTABLE_MIGRATION_COORDINATE_DRIFT")
    except (OSError,TransactionError) as exc:
        raise TransactionError("EXECUTABLE_MIGRATION_COORDINATE_DRIFT") from exc


def _withdraw_receipt(fd,name,data):
    # A terminal receipt written just before a detected route drift must not
    # remain canonical. Keep the exact bytes under a nonterminal audit name.
    # The receipt directory is private owner-only; never replace an existing
    # retained receipt or remove a changed peer receipt.
    before,identity=_file_at(fd,name,MAX_METADATA_BYTES)
    if before!=data:_fail("EXECUTABLE_MIGRATION_RECEIPT_PEER_PRESERVED")
    retained=name+".coordinate-drift"
    os.link(name,retained,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
    live=os.stat(name,dir_fd=fd,follow_symlinks=False)
    alias=os.stat(retained,dir_fd=fd,follow_symlinks=False)
    if ((live.st_dev,live.st_ino)!=(identity["dev"],identity["ino"])
        or (alias.st_dev,alias.st_ino)!=(live.st_dev,live.st_ino)
        or live.st_nlink!=2 or alias.st_nlink!=2):
        _fail("EXECUTABLE_MIGRATION_RECEIPT_PEER_PRESERVED")
    retained_fd=os.open(retained,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
    try:
        live_before=os.fstat(retained_fd)
        with os.fdopen(os.dup(retained_fd),"rb") as reader: retained_bytes=reader.read(MAX_METADATA_BYTES+1)
        live_after=os.fstat(retained_fd)
        if retained_bytes!=data or (live_before.st_dev,live_before.st_ino,live_before.st_ctime_ns)!=(live_after.st_dev,live_after.st_ino,live_after.st_ctime_ns):
            _fail("EXECUTABLE_MIGRATION_RECEIPT_PEER_PRESERVED")
    finally:os.close(retained_fd)
    os.unlink(name,dir_fd=fd);os.fsync(fd)


def _open_operation(pfd, op):
    fd=os.open(op,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=pfd)
    st=os.fstat(fd)
    if st.st_uid!=os.getuid() or stat.S_IMODE(st.st_mode)!=0o700:
        os.close(fd);_fail("EXECUTABLE_MIGRATION_OPERATION_DIR_UNTRUSTED")
    return fd


def _recover_held(pfd,name,ofd,intent):
    plan=intent["plan"]; old=plan["predecessor"]; desired=intent["staged"]
    if not _parent_matches(pfd,plan,{plan["target_parent"]["mode"],plan["requested_parent_mode"]}):
        _fail("EXECUTABLE_MIGRATION_PARENT_DRIFT")
    backup, backup_id=_file_at(ofd,"backup")
    if backup_id["sha256"]!=old["sha256"] or backup_id["mode"]!=0o600:
        _fail("EXECUTABLE_MIGRATION_BACKUP_DRIFT")
    # Recover exactly the two journal-owned names after a crash between
    # exclusive link publication and unlink. Unknown aliases never normalize.
    if _exists(pfd,name) and _exists(ofd,"captured"):
        live=os.stat(name,dir_fd=pfd,follow_symlinks=False)
        cap=os.stat("captured",dir_fd=ofd,follow_symlinks=False)
        if (live.st_dev,live.st_ino)==(cap.st_dev,cap.st_ino) and live.st_nlink==cap.st_nlink==2:
            if (cap.st_dev,cap.st_ino)!=(old["dev"],old["ino"]):_fail("EXECUTABLE_MIGRATION_CAPTURE_CHANGED")
            os.unlink("captured",dir_fd=ofd);os.fsync(ofd)
    if _exists(ofd,"captured"):
        actual, captured=_file_at(ofd,"captured")
        if captured!=old:_fail("EXECUTABLE_MIGRATION_CAPTURE_CHANGED")
        if _exists(pfd,name):
            # The exclusive link publication can be interrupted before unlink.
            live=os.stat(name,dir_fd=pfd,follow_symlinks=False)
            if _exists(ofd,"staged"):
                staged=os.stat("staged",dir_fd=ofd,follow_symlinks=False)
                if (live.st_dev,live.st_ino)==(staged.st_dev,staged.st_ino) and live.st_nlink==staged.st_nlink==2:
                    os.unlink("staged",dir_fd=ofd)
            _, live_id=_file_at(pfd,name)
            if live_id!=desired:
                _fail("EXECUTABLE_MIGRATION_PEER_PRESERVED")
            # Preserve exact actually displaced inode, not a check-then-unlink.
            if _exists(ofd,"displaced"):_fail("EXECUTABLE_MIGRATION_DISPLACED_OCCUPIED")
            os.rename(name,"displaced",src_dir_fd=pfd,dst_dir_fd=ofd)
            _, displaced=_file_at(ofd,"displaced")
            if displaced!=desired:
                try:os.link("displaced",name,src_dir_fd=ofd,dst_dir_fd=pfd,follow_symlinks=False)
                except FileExistsError:pass
                _fail("EXECUTABLE_MIGRATION_PEER_PRESERVED")
        os.link("captured",name,src_dir_fd=ofd,dst_dir_fd=pfd,follow_symlinks=False)
        os.unlink("captured",dir_fd=ofd)
        os.fsync(pfd);os.fsync(ofd)
    else:
        if not _exists(pfd,name):_fail("EXECUTABLE_MIGRATION_ORIGINAL_MISSING")
        _, live_id=_file_at(pfd,name)
        if live_id!=old:_fail("EXECUTABLE_MIGRATION_PEER_PRESERVED")
    _, restored=_file_at(pfd,name)
    if restored!=old:_fail("EXECUTABLE_MIGRATION_ORIGINAL_READBACK_FAILED")
    os.fchmod(pfd,plan["target_parent"]["mode"]);os.fsync(pfd)
    if not _parent_matches(pfd,plan,{plan["target_parent"]["mode"]}):
        _fail("EXECUTABLE_MIGRATION_PARENT_RESTORE_FAILED")
    return {"state":"RESTORED","predecessor":restored,"parent_mode":plan["target_parent"]["mode"],
            "effect_authority":False,"provider_effect":False}


def apply_executable_migration(manifest_path,payload_root,destination,expected_manifest_sha256,
                               *,receipt_path,requested_parent_mode,approved_plan_sha256,env=None):
    selected=plan_executable_migration(manifest_path,payload_root,destination,expected_manifest_sha256,
                       receipt_path=receipt_path,requested_parent_mode=requested_parent_mode,env=env)
    if selected["plan_sha256"]!=approved_plan_sha256:
        _fail("EXECUTABLE_MIGRATION_APPROVED_PREIMAGE_CHANGED")
    plan=selected["plan"]; _,row,source=_select(manifest_path,payload_root,destination,expected_manifest_sha256)
    receipt=Path(receipt_path).absolute();rfd=_receipt_parent(receipt)
    try:
        with _open_parent(plan["data_root"],plan["destination"]) as (pfd,name), _migration_lock(pfd):
            old,old_id=_file_at(pfd,name)
            if old_id!=plan["predecessor"] or not _parent_matches(pfd,plan,{plan["target_parent"]["mode"]}):
                _fail("EXECUTABLE_MIGRATION_APPROVED_PREIMAGE_CHANGED")
            op=".xiio-executable-migration-"+secrets.token_hex(12)
            os.mkdir(op,0o700,dir_fd=pfd);ofd=_open_operation(pfd,op)
            intent=None
            try:
                _put(ofd,"backup",old,0o600);_put(ofd,"staged",source,row.mode)
                _,staged=_file_at(ofd,"staged")
                intent={"schema":INTENT_SCHEMA,"plan":plan,"plan_sha256":approved_plan_sha256,
                        "operation":op,"staged":staged}
                blob=_encoded(intent)
                _put(rfd,receipt.name+".intent",blob,0o600)
                _require_coordinate(pfd,plan,{plan["target_parent"]["mode"]})
                os.fchmod(pfd,requested_parent_mode);os.fsync(pfd)
                if not _parent_matches(pfd,plan,{requested_parent_mode}):
                    _fail("EXECUTABLE_MIGRATION_PARENT_CHANGED")
                _, now=_file_at(pfd,name)
                if now!=old_id:_fail("EXECUTABLE_MIGRATION_APPROVED_PREIMAGE_CHANGED")
                _require_coordinate(pfd,plan,{requested_parent_mode})
                os.rename(name,"captured",src_dir_fd=pfd,dst_dir_fd=ofd)
                _, captured=_file_at(ofd,"captured")
                if captured!=old_id:
                    # A peer wrote after final check. Preserve actual captured
                    # bytes and restore only to a vacant destination.
                    try:os.link("captured",name,src_dir_fd=ofd,dst_dir_fd=pfd,follow_symlinks=False);os.unlink("captured",dir_fd=ofd)
                    except FileExistsError:pass
                    _fail("EXECUTABLE_MIGRATION_PEER_PRESERVED")
                os.fsync(pfd);os.fsync(ofd)
                _require_coordinate(pfd,plan,{requested_parent_mode})
                os.link("staged",name,src_dir_fd=ofd,dst_dir_fd=pfd,follow_symlinks=False)
                os.unlink("staged",dir_fd=ofd);os.fsync(pfd);os.fsync(ofd)
                _, live=_file_at(pfd,name)
                if live!=staged or not _parent_matches(pfd,plan,{requested_parent_mode}):
                    _fail("EXECUTABLE_MIGRATION_READBACK_FAILED")
                result={"schema_version":"xiio-installer-receipt-v1","product_id":plan["product_id"],
                        "profile_id":plan["profile_id"],"version":plan["version"],
                        "transaction_kind":"guarded-executable-migration",
                        "plan_sha256":approved_plan_sha256,"intent_sha256":_digest(blob),
                        "entries":[{"source":row.source,"destination_scope":"xdg_data","destination":row.destination,
                                    "action":"guarded_executable_migration","installed_sha256":live["sha256"],"installed_mode":live["mode"],
                                    "existing_sha256":old_id["sha256"],"existing_mode":old_id["mode"]}],
                        "manifest_sha256":plan["manifest_sha256"],"predecessor":old_id,
                        "installed_identity":live,"parent_predecessor":plan["target_parent"],
                        "installed_parent_mode":requested_parent_mode,
                        "rollback_custody":{"operation":op,"backup":"backup","captured":"captured","predecessor_sha256":old_id["sha256"],"predecessor_mode":old_id["mode"]},
                        "absolute_paths_redacted":True,
                        "full_manifest_applied":False,"native_launch_verified":False,"rollback_eligible":True,
                        "effect_authority":False,"provider_effect":False}
                result_blob=_encoded(result)
                _require_coordinate(pfd,plan,{requested_parent_mode})
                _put(rfd,receipt.name,result_blob,0o600)
                try:_require_coordinate(pfd,plan,{requested_parent_mode})
                except TransactionError:
                    _withdraw_receipt(rfd,receipt.name,result_blob)
                    raise
                return result
            except BaseException as original_error:
                # The intent remains durable. Never overwrite a peer; recovery
                # on the next explicitly approved rollback is still possible.
                if intent is not None and _exists(rfd,receipt.name+".intent"):
                    try:
                        actual, actual_blob = _read_private_json(receipt.with_name(receipt.name+".intent"))
                        if actual!=intent or actual_blob!=_encoded(intent):
                            _fail("EXECUTABLE_MIGRATION_INTENT_CHANGED")
                        _recover_held(pfd,name,ofd,intent)
                    except Exception as recovery_error:
                        raise TransactionError(f"{original_error}; recovery=NEEDS_REVIEW; intent_sha256={_digest(_encoded(intent))}; {recovery_error}") from original_error
                    try:_require_coordinate(pfd,plan,{plan["target_parent"]["mode"]})
                    except TransactionError:
                        raise TransactionError(f"{original_error}; recovery=RESTORED_HELD_ONLY_ROUTE_DRIFT; intent_sha256={_digest(_encoded(intent))}") from original_error
                    raise TransactionError(f"{original_error}; recovery=RESTORED; intent_sha256={_digest(_encoded(intent))}") from original_error
                # No durable intent and no current mutation: clean only the
                # exact owned preparation files, never an unknown peer.
                for scratch,wanted in (("backup",old_id["sha256"]),("staged",row.sha256)):
                    if _exists(ofd,scratch):
                        _, observed = _file_at(ofd,scratch)
                        if observed["sha256"]!=wanted:
                            _fail("EXECUTABLE_MIGRATION_PREPARATION_PEER_PRESERVED")
                        os.unlink(scratch,dir_fd=ofd)
                os.fsync(ofd)
                os.rmdir(op,dir_fd=pfd);os.fsync(pfd)
                raise
            finally:os.close(ofd)
    finally:os.close(rfd)


def rollback_executable_migration(receipt_path, approved_plan_sha256, expected_intent_sha256, *,env=None):
    receipt=Path(receipt_path).absolute();rfd=_receipt_parent(receipt)
    try:
        intent,blob=_read_private_json(receipt.with_name(receipt.name+".intent"))
        if _digest(blob)!=expected_intent_sha256 or intent.get("schema")!=INTENT_SCHEMA or intent.get("plan_sha256")!=approved_plan_sha256:
            _fail("EXECUTABLE_MIGRATION_RECOVERY_INTENT_PIN_MISMATCH")
        plan=intent["plan"]
        if plan["schema"]!=PLAN_SCHEMA or _digest(_encoded(plan))!=approved_plan_sha256 or plan["receipt_path"]!=str(receipt) or str(Path(xdg_roots(env)["xdg_data"]))!=plan["data_root"]:
            _fail("EXECUTABLE_MIGRATION_RECOVERY_SCOPE_MISMATCH")
        op=intent["operation"]
        if not re.fullmatch(r"\.xiio-executable-migration-[0-9a-f]{24}",op):
            _fail("EXECUTABLE_MIGRATION_RECOVERY_OPERATION_INVALID")
        if _exists(rfd,receipt.name):
            recorded,_=_read_private_json(receipt)
            if recorded.get("transaction_kind")!="guarded-executable-migration" or recorded.get("intent_sha256")!=expected_intent_sha256 or recorded.get("plan_sha256")!=approved_plan_sha256:
                _fail("EXECUTABLE_MIGRATION_RECEIPT_PIN_MISMATCH")
        with _open_parent(plan["data_root"],plan["destination"]) as (pfd,name), _migration_lock(pfd):
            ofd=_open_operation(pfd,op)
            try:
                result=_recover_held(pfd,name,ofd,intent)
                _require_coordinate(pfd,plan,{plan["target_parent"]["mode"]})
                # Leave preimage and receipts for independently approved reaping.
                result.update({"plan_sha256":approved_plan_sha256,"intent_sha256":expected_intent_sha256})
                if not _exists(rfd,receipt.name+".rollback-result"):
                    result_blob=_encoded(result)
                    _put(rfd,receipt.name+".rollback-result",result_blob,0o600)
                    try:_require_coordinate(pfd,plan,{plan["target_parent"]["mode"]})
                    except TransactionError:
                        _withdraw_receipt(rfd,receipt.name+".rollback-result",result_blob)
                        raise
                else:
                    old,_=_read_private_json(receipt.with_name(receipt.name+".rollback-result"))
                    if old!=result:_fail("EXECUTABLE_MIGRATION_ROLLBACK_RESULT_DRIFT")
                return result
            finally:os.close(ofd)
    finally:os.close(rfd)
