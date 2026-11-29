"""Actual existing adapter -> installed CLI -> admitted native refusal -> rollback.
No credentials, ports implementation, device enrollment, service or network supplied.
The existing PR15 fixture supplies prior six-file generations; no parallel installer.
"""
import hashlib,json,os,shutil,subprocess,tempfile,unittest
from unittest.mock import patch
from pathlib import Path
from test_launcher_repair import Fixture,FIXTURE_ROOT,NODE,fixture_module
HERE=Path(__file__).resolve().parent
SOURCE=HERE.parent/'cli-source'
MANIFEST=json.loads((SOURCE/'packaged-source.json').read_text())
REF=MANIFEST['source_sha']
SB='ffbcd216d4c673de826242662271add63112c49a'
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def snapshot(root):
 return {str(p.relative_to(root)):(sha(p) if p.is_file() else None,p.stat().st_mode,p.stat().st_uid,p.stat().st_gid,p.stat().st_ino,p.stat().st_nlink,p.stat().st_mtime_ns) for p in root.rglob('*')}
class ConnectionDelivery(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.home=Path(self.tmp.name);self.prefix=self.home/'selected/cli'
  self.env={'HOME':str(self.home),'XDG_STATE_HOME':str(self.home/'state'),'PATH':'/usr/bin:/bin','XIIO_CONFIG_DIR':str(self.home/'config')}
  self.adapter=HERE/'installer_adapter.py'
 def tearDown(self):self.tmp.cleanup()
 def call(self,req):
  r=subprocess.run(['/usr/bin/python3','-I',str(self.adapter)],input=json.dumps(req),text=True,capture_output=True,env=self.env,timeout=110)
  self.assertEqual(r.returncode,0,r.stderr);return json.loads(r.stdout)
 def prepare(self):
  r=self.call({'action':'prepare','prefix':str(self.prefix),'node':NODE,'components':['cli']});self.assertTrue(r['ok'],r);return r['result']
 def act(self,p,action='apply'):
  return self.call({'action':action,'plan_id':p['plan_id'],'approval_digest':p['approval_digest'],'approved':True})
 def assert_connection_payload_installed(self):
  m=json.loads((SOURCE/'connection/SOURCE.json').read_text());self.assertEqual(m['ref'],SB);self.assertEqual(len(m['files']),5)
  for row in m['files']:
   p=self.prefix/'connection/switchboard'/SB/row['path'];self.assertEqual(sha(p),row['sha256']);self.assertEqual(p.stat().st_nlink,1);self.assertEqual(p.stat().st_mode&0o022,0)
 def assert_native_reachable(self):
  self.assert_connection_payload_installed()
  launcher=self.prefix/'bin/xi-io-cli'
  for extra,want in [({},'EXISTING_DEVICE_BROKER_AND_WARD_PORTS_REQUIRED'),({'XIIO_DEVICE_REF':'invalid-negative-test','XIIO_DEVICE_BROKER_URL':'https://invalid.example','XIIO_DEVICE_PORTS_MODULE':str(self.home/'absent-ports.mjs')},'NATIVE_DEVICE_REF_UNBOUND')]:
   r=subprocess.run([str(launcher),'connect'],env={**self.env,**extra},capture_output=True,text=True,timeout=15);self.assertEqual(r.returncode,3,r.stdout+r.stderr);v=json.loads(r.stdout)
   self.assertEqual(v['firstRed'],want);self.assertFalse(v['connected']);self.assertFalse(v['execution_verified']);self.assertFalse(v['returnCertified'])
   if extra:self.assertEqual(v['native_exit'],3)
  self.assertFalse((self.home/'absent-ports.mjs').exists());self.assertFalse((self.home/'config').exists())
 def test_fresh_offline_install_reaches_exact_native_without_auth(self):
  p=self.prepare();self.assertEqual(p['payload']['manifest']['source_sha'],REF);self.assertEqual(len(p['payload']['manifest']['files']),len(MANIFEST['files']))
  r=self.act(p);self.assertTrue(r['ok'],r);self.assertEqual(r['result']['phase'],'INSTALLED_READBACK_VERIFIED');self.assert_native_reachable()
 def test_six_file_prior_receipts_survive_seven_file_update_and_rollback(self):
  # The launcher-repair helper intentionally reports a different generation.
  # Bind its offline installer input to the vendored historical source before
  # either generation is installed. Never rewrite an installation receipt.
  legacy=json.loads((FIXTURE_ROOT/'SOURCE.json').read_text())
  self.assertEqual(legacy['repository'],'Vado42-chris/xi-io-cli')
  self.assertIs(legacy['modified'],False)
  for rel,entry in legacy['files'].items():
   file=FIXTURE_ROOT/rel;self.assertEqual(file.stat().st_size,entry['size'],rel);self.assertEqual(sha(file),entry['sha256'],rel)
  legacy_files={k:v['sha256'] for k,v in legacy['files'].items() if k not in {'install.mjs','test/launcher_repair_fixture.py'}}
  self.assertEqual(len(legacy_files),6)
  with patch.object(fixture_module,'SOURCE',legacy['ref']), Fixture() as f:
   self.prefix=f.prefix
   # Existing fixture's real canonical launcher is moved only within its disposable root.
   (self.prefix/'bin').mkdir();shutil.move(str(f.bin/'xi-io-cli'),self.prefix/'bin/xi-io-cli')
   old=(self.prefix/'current').read_text();before=snapshot(self.prefix/'versions');launcher=(self.prefix/'bin/xi-io-cli').read_bytes();node=sha(Path(NODE))
   for generation in [old,(self.prefix/'previous').read_text()]:
    receipt=json.loads((self.prefix/'versions'/generation.strip()/'install-receipt.json').read_text())
    self.assertEqual(receipt['source_sha'],legacy['ref']);self.assertEqual(receipt['ref'],legacy['ref']);self.assertEqual(receipt['files'],legacy_files)
   p=self.prepare();r=self.act(p);self.assertTrue(r['ok'],r);self.assertEqual(r['result']['phase'],'INSTALLED_READBACK_VERIFIED')
   self.assert_connection_payload_installed()
   current=(self.prefix/'current').read_text();self.assertEqual((self.prefix/'previous').read_text(),old)
   readback=self.call({'action':'readback','plan_id':p['plan_id']});self.assertTrue(readback['ok'],readback);self.assertEqual(readback['result']['readback']['source_sha'],REF)
   self.assertEqual(set(readback['result']['readback']['files']),set(MANIFEST['files']))
   r=self.act(p,'rollback');self.assertTrue(r['ok'],r);self.assertEqual(r['result']['phase'],'ROLLED_BACK');self.assertEqual((self.prefix/'current').read_text(),old);self.assertEqual((self.prefix/'previous').read_text(),current)
   after=snapshot(self.prefix/'versions');self.assertEqual({k:after[k] for k in before},before);self.assertEqual((self.prefix/'bin/xi-io-cli').read_bytes(),launcher);self.assertEqual(sha(Path(NODE)),node)
   self.assertFalse((self.prefix/'connection/switchboard'/SB/'scripts/device-native-consumer.mjs').exists())
   readback=self.call({'action':'readback','plan_id':p['plan_id']});self.assertTrue(readback['ok'],readback)
   self.assertEqual(readback['result']['readback']['source_sha'],legacy['ref']);self.assertEqual(readback['result']['readback']['files'],legacy_files)
 def test_changed_prior_receipt_is_not_accepted_as_rollback_denominator(self):
  p=self.prepare();self.assertTrue(self.act(p)['ok']);old=(self.prefix/'current').read_text().strip();p2=self.prepare();self.assertTrue(self.act(p2)['ok']);current=(self.prefix/'current').read_bytes()
  receipt=self.prefix/'versions'/old/'install-receipt.json';value=json.loads(receipt.read_text());value['files'].pop('src/runtime-gate.mjs');receipt.write_text(json.dumps(value))
  r=self.act(p2,'rollback');self.assertFalse(r['ok']);self.assertEqual(r['error'],'INSTALLED_STATE_DRIFT');self.assertEqual((self.prefix/'current').read_bytes(),current)
 def test_missing_current_module_refuses_without_destination_effect(self):
  bundle=self.home/'isolated-bundle';shutil.copytree(HERE,bundle/'adapter',ignore=shutil.ignore_patterns('__pycache__'));shutil.copytree(SOURCE,bundle/'cli-source');self.adapter=bundle/'adapter/installer_adapter.py'
  (bundle/'cli-source/src/runtime-gate.mjs').unlink();r=self.call({'action':'prepare','prefix':str(self.prefix),'node':NODE,'components':['cli']});self.assertFalse(r['ok']);self.assertFalse(self.prefix.exists())
 def test_precommand_refusal_blocks_connection_component_and_node_installer(self):
  p=self.prepare()
  import installer_adapter as native
  from xiio_installer.transaction import TransactionError
  request={'action':'apply','plan_id':p['plan_id'],'approval_digest':p['approval_digest'],'approved':True}
  with patch.dict(os.environ,self.env,clear=True):
   with patch.object(native,'qualify_precommand_install_plans',
                     side_effect=TransactionError('NTFS reported 0664 instead of 0755')) as qualification:
    with patch.object(native.connection_profile,'apply') as connection_effect:
     with patch.object(native,'run') as node_command:
      with self.assertRaisesRegex(native.Refused,'INSTALLER_PRECOMMAND_FILESYSTEM_UNQUALIFIED'):
       native.handle(request)
      qualification.assert_called_once()
      connection_effect.assert_not_called()
      node_command.assert_not_called()
  self.assertFalse(self.prefix.exists())
  self.assertFalse((self.home/'state/xi-io/installer/operations'/
                   (p['plan_id']+'-apply.jsonl')).exists())

 def test_unknown_machine_family_cannot_install_even_with_local_approval(self):
  p=self.prepare()
  import installer_adapter as native
  request={'action':'apply','plan_id':p['plan_id'],'approval_digest':p['approval_digest'],'approved':True}
  with patch.dict(os.environ,self.env,clear=True):
   with patch.object(native.platform,'system',return_value='Unknown'):
    with patch.object(native.connection_profile,'apply') as connection_effect:
     with patch.object(native,'run') as node_command:
      with self.assertRaisesRegex(native.Refused,'INSTALLER_PRECOMMAND_FILESYSTEM_UNQUALIFIED'):
       native.handle(request)
      connection_effect.assert_not_called()
      node_command.assert_not_called()
  self.assertFalse(self.prefix.exists())

 def test_old_repair_verifier_remains_exact_and_separate_from_current_payload(self):
  m=json.loads((SOURCE/'launcher-repair.SOURCE.json').read_text());self.assertEqual(m['verification_resource']['path'],'launcher-repair.runtime-integrity.mjs');self.assertEqual(sha(SOURCE/m['verification_resource']['path']),'de15e26e26ad52c1bab3fd3fc7a0a389bec3c8dbe6a06666f51de075a0dd4912')
  self.assertNotEqual(sha(SOURCE/'src/runtime-integrity.mjs'),m['verification_resource']['sha256'])
if __name__=='__main__':unittest.main()
