import hashlib
from pathlib import Path
import tempfile
import unittest
from native.hex.adapter.private_bins_acquisition import (
    PrivateBinsAcquisition, PrivateBinsAcquisitionError, parse_bins_version)

BYTES=b'private C7 test bytes'
SHA=hashlib.sha256(BYTES).hexdigest()
REF='bins:resource:ec9ee9eb-78a6-4b97-89f9-6d5cf4f875d9'
URL=REF+':sha256:'+SHA
LOCK='a'*64
GEN='f7074a36a387537a6dbe220766406e18b64e4ca7'

class PrivateBinsReceivingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'artifact.bin'
        self.calls=[]
        def release(**kw):
            self.calls.append('release')
            return dict(schema='xiio.release-distribution-lock/v1',product_ref='xiio:sam-law',
                consumer_ref='hex:aries',release_generation=GEN,approved_lock_sha256=LOCK,
                lifecycle='DISTRIBUTABLE',adopter_current=True,installed=False,
                artifact_refs=[URL],manifest_refs=[URL],
                release_ref='release:1',release_qualification_ref='qual:1',
                adopter_currentness_ref='current:1',entrypoint_qualification_ref='entry:1')
        def ward(**scope):
            self.calls.append('ward')
            return dict(admitted=True,session_state='VERIFIED',grant_state='ADMITTED',
                        grant_ref='grant:1',ward_receipt_ref='ward:1',scope=scope)
        def bins(**kw):
            self.calls.append('bins')
            return dict(schema='xiio.bins.local-file-custody-read/v1',
               resource_ref=kw['resource_ref'],version_ref=kw['version_ref'],sha256=kw['expected_sha256'],
               byte_length=len(BYTES),bytes=BYTES)
        self.release=release
        self.ward=ward
        self.bins=bins
        self.make=lambda **kw:PrivateBinsAcquisition(
            read_release=kw.get('release',self.release),
            authorize_read=kw.get('ward',self.ward),
            read_version=kw.get('bins',self.bins),
            product_ref='xiio:sam-law',consumer_ref='hex:aries',
            release_generation=GEN,approved_lock_sha256=LOCK)

    def test_exact_authorized_readback(self):
        result=self.make().fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)
        self.assertEqual(self.path.read_bytes(),BYTES)
        self.assertEqual(result['version_ref'],URL)
        self.assertEqual(self.calls,['release','ward','bins'])

    def test_untrusted_locators_refused(self):
        for locator in ('https://example.com/a','file:///a',REF,URL.upper(),URL+'?x=1'):
            with self.assertRaisesRegex(PrivateBinsAcquisitionError,'LOCATOR_INVALID'):
                parse_bins_version(locator)

    def test_missing_lock_refuses_before_effect(self):
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'APPROVED_LOCK_MISMATCH'):
            self.make().fetch(URL,self.path,len(BYTES),approved_lock_sha256='b'*64)
        self.assertEqual(self.calls,[])

    def test_stale_adopter_refuses(self):
        def stale(**kw):
            return {'schema':'xiio.release-distribution-lock/v1','adopter_current':False}
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'AUTHORITY_UNVERIFIED'):
            self.make(release=stale).fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)
        self.assertFalse(self.path.exists())

    def test_foreign_resource_grant_refuses(self):
        def bad(**scope):
            grant=self.ward(**scope)
            grant['scope']={**scope,'resource_ref':'bins:resource:foreign'}
            return grant
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'RESOURCE_AUTHORITY_UNVERIFIED'):
            self.make(ward=bad).fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)
        self.assertEqual(self.calls,['release','ward'])

    def test_substituted_bytes_refuse_without_staging(self):
        def bad(**kw):return {**self.bins(**kw),'bytes':b'x'*len(BYTES)}
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'CUSTODY_BYTES_MISMATCH'):
            self.make(bins=bad).fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)
        self.assertFalse(self.path.exists())

    def test_mismatched_custody_reference_refuses(self):
        def bad(**kw):return {**self.bins(**kw),'resource_ref':'bins:resource:foreign'}
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'CUSTODY_READBACK_MISMATCH'):
            self.make(bins=bad).fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)

    def test_wrong_size_refuses(self):
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'CUSTODY_READBACK_MISMATCH'):
            self.make().fetch(URL,self.path,len(BYTES)-1,approved_lock_sha256=LOCK)
        self.assertFalse(self.path.exists())

    def test_existing_destination_survives(self):
        self.path.write_bytes(b'preserve')
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'DESTINATION_OCCUPIED'):
            self.make().fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)
        self.assertEqual(self.path.read_bytes(),b'preserve')

    def test_unlisted_version_refuses_before_ward(self):
        def unrelated(**kw):
            row=self.release(**kw)
            row['artifact_refs']=['bins:resource:other:sha256:'+SHA]
            row['manifest_refs']=[]
            return row
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'VERSION_NOT_IN_APPROVED_RELEASE'):
            self.make(release=unrelated).fetch(URL,self.path,len(BYTES),approved_lock_sha256=LOCK)
        self.assertEqual(self.calls,['release'])
        self.assertFalse(self.path.exists())

    def test_unbound_owner_ports_refuse(self):
        with self.assertRaisesRegex(PrivateBinsAcquisitionError,'OWNER_PORTS_UNBOUND'):
            PrivateBinsAcquisition(read_release=None,authorize_read=None,read_version=None,
                product_ref='xiio:sam-law',consumer_ref='hex:aries',
                release_generation=GEN,approved_lock_sha256=LOCK)

if __name__=='__main__':unittest.main()
