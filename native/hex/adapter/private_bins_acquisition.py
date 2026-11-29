"""Authenticated private BINS acquisition port for the existing HEX bundle Installer.

The installed Framework supplies release readback, Ward supplies a scoped grant,
and the authenticated BINS owner supplies exact-version bytes. No identity,
credential store, public endpoint or second installer is created.
"""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import re
import stat

SHA = re.compile(r"[0-9a-f]{64}\Z")
VERSION = re.compile(r"(?P<resource>bins:resource:[A-Za-z0-9][A-Za-z0-9_-]{0,127}):sha256:(?P<digest>[0-9a-f]{64})\Z")

class PrivateBinsAcquisitionError(ValueError):
    pass

def refuse(reason):
    raise PrivateBinsAcquisitionError(reason)

def parse_bins_version(locator):
    if not isinstance(locator,str) or len(locator)>256:
        refuse("PRIVATE_BINS_LOCATOR_INVALID")
    m=VERSION.fullmatch(locator)
    if not m:
        refuse("PRIVATE_BINS_LOCATOR_INVALID")
    return m.group("resource"),locator,m.group("digest")

class PrivateBinsAcquisition:
    """Injected owner ports; never caller-supplied approvals or ambient credentials."""
    def __init__(self, *, read_release, authorize_read, read_version, product_ref, consumer_ref,
                 release_generation, approved_lock_sha256):
        if not all(callable(f) for f in (read_release,authorize_read,read_version)):
            refuse("PRIVATE_BINS_OWNER_PORTS_UNBOUND")
        if not all(isinstance(x,str) and x.strip() for x in (product_ref,consumer_ref,release_generation)):
            refuse("PRIVATE_BINS_RELEASE_IDENTITY_UNBOUND")
        if not isinstance(approved_lock_sha256,str) or not SHA.fullmatch(approved_lock_sha256):
            refuse("PRIVATE_BINS_RELEASE_LOCK_UNBOUND")
        self._release_reader=read_release
        self._ward=authorize_read
        self._bins=read_version
        self.product_ref=product_ref
        self.consumer_ref=consumer_ref
        self.generation=release_generation
        self.lock=approved_lock_sha256

    def qualify(self,actual_lock_sha256):
        if actual_lock_sha256!=self.lock:
            refuse("PRIVATE_BINS_APPROVED_LOCK_MISMATCH")
        result=self._release_reader(product_ref=self.product_ref,consumer_ref=self.consumer_ref)
        if (not isinstance(result,dict) or
            result.get("schema")!="xiio.release-distribution-lock/v1" or
            result.get("release_generation")!=self.generation or
            result.get("approved_lock_sha256")!=self.lock or
            result.get("product_ref")!=self.product_ref or
            result.get("consumer_ref")!=self.consumer_ref or
            result.get("adopter_current") is not True or
            result.get("lifecycle")!="DISTRIBUTABLE" or
            result.get("installed") is not False):
            refuse("PRIVATE_BINS_RELEASE_AUTHORITY_UNVERIFIED")
        for key in ("release_ref","release_qualification_ref","adopter_currentness_ref","entrypoint_qualification_ref"):
            if not isinstance(result.get(key),str) or not result[key]:
                refuse("PRIVATE_BINS_RELEASE_AUTHORITY_UNVERIFIED")
        return result

    def fetch(self,locator,destination,size,*,approved_lock_sha256=None):
        release=self.qualify(approved_lock_sha256)
        resource,version,digest=parse_bins_version(locator)
        # Even a valid Ward grant cannot authorize bytes absent from the
        # approved release projection. Bind acquisition to exact version refs.
        artifact_refs=release.get("artifact_refs")
        manifest_refs=release.get("manifest_refs")
        if not isinstance(artifact_refs,list) or not isinstance(manifest_refs,list) or (
                version not in artifact_refs and version not in manifest_refs):
            refuse("PRIVATE_BINS_VERSION_NOT_IN_APPROVED_RELEASE")
        if not isinstance(size,int) or isinstance(size,bool) or size<1 or size>256*1024*1024:
            refuse("PRIVATE_BINS_SIZE_INVALID")
        dest=Path(destination)
        if dest.is_symlink() or dest.exists():
            refuse("PRIVATE_BINS_STAGING_DESTINATION_OCCUPIED")
        if not dest.parent.is_dir() or dest.parent.is_symlink():
            refuse("PRIVATE_BINS_STAGING_PARENT_UNTRUSTED")
        scope={"operation":"BINS_RELEASE_ARTIFACT_READ","product_ref":self.product_ref,
               "consumer_ref":self.consumer_ref,"release_generation":self.generation,
               "approved_lock_sha256":self.lock,"resource_ref":resource,
               "version_ref":version,"expected_sha256":digest,"max_bytes":size}
        grant=self._ward(**scope)
        if (not isinstance(grant,dict) or grant.get("admitted") is not True or
            grant.get("session_state")!="VERIFIED" or grant.get("grant_state")!="ADMITTED" or
            not isinstance(grant.get("grant_ref"),str) or not grant["grant_ref"] or
            not isinstance(grant.get("ward_receipt_ref"),str) or not grant["ward_receipt_ref"] or
            grant.get("scope")!=scope):
            refuse("PRIVATE_BINS_RESOURCE_AUTHORITY_UNVERIFIED")
        receipt=self._bins(resource_ref=resource,version_ref=version,expected_sha256=digest,
                           max_bytes=size,grant=grant)
        if (not isinstance(receipt,dict) or
            receipt.get("schema")!="xiio.bins.local-file-custody-read/v1" or
            receipt.get("resource_ref")!=resource or receipt.get("version_ref")!=version or
            receipt.get("sha256")!=digest or receipt.get("byte_length")!=size):
            refuse("PRIVATE_BINS_CUSTODY_READBACK_MISMATCH")
        payload=receipt.get("bytes")
        if not isinstance(payload,bytes) or len(payload)!=size or hashlib.sha256(payload).hexdigest()!=digest:
            refuse("PRIVATE_BINS_CUSTODY_BYTES_MISMATCH")
        fd=None
        try:
            flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY
            if hasattr(os,"O_NOFOLLOW"): flags|=os.O_NOFOLLOW
            fd=os.open(dest,flags,0o600)
            with os.fdopen(fd,"wb",closefd=True) as stream:
                fd=None
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            st=os.lstat(dest)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_mode&0o077:
                refuse("PRIVATE_BINS_STAGING_CUSTODY_INVALID")
            if hashlib.sha256(dest.read_bytes()).hexdigest()!=digest:
                refuse("PRIVATE_BINS_STAGING_DIGEST_MISMATCH")
        except BaseException:
            if fd is not None: os.close(fd)
            try: dest.unlink(missing_ok=True)
            except OSError: pass
            raise
        return {"resource_ref":resource,"version_ref":version,"sha256":digest,"bytes":size,
                "ward_receipt_ref":grant["ward_receipt_ref"]}
