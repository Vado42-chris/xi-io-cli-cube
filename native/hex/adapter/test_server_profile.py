import hashlib, importlib.util, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

ADAPTER=Path(__file__).resolve().parent
KERNEL=ADAPTER/'kernel'
sys.path.insert(0,str(KERNEL));sys.path.insert(0,str(ADAPTER))
import permission_profile
import server_profile

def h(b): return hashlib.sha256(b).hexdigest()


def _approved(root, binding=None):
    # Owner-approved runtime for fixtures: the package's own services, and a stated
    # binding source. Real installs pass the runtime owner's selected profile.
    doc = json.loads((Path(root) / 'server-package.json').read_text())
    return {'services': [{k: s.get(k) for k in ('service_id', 'unit', 'probe')} for s in doc['services']],
            'runtime_binding': binding or {'not_applicable': 'fixture server declares no runtime dependency binding'},
            'steps': FIXTURE_STEPS}

# Fixtures install into a temporary home, not a DevForge cube, from a local package
# with no published artifact, pins, product receipt or data stores. Each step says so.
FIXTURE_STEPS = {k: {'not_applicable': 'fixture: ' + why} for k, why in (
    ('devforge_target', 'temporary home, not a DevForge cube'), ('accepted_pins', 'local fixture package, no owner pins'),
    ('artifact', 'package read from disk, not downloaded'), ('product_binding', 'fixture product has no binding receipt'),
    ('data_authority', 'fixture product opens no data store'))}

class ServerProfileTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.root=Path(self.tmp.name)/'package';self.root.mkdir()
  self.home=Path(self.tmp.name)/'home';self.home.mkdir()
  unit=b'[Unit]\nDescription=XIIO test\n[Service]\nExecStart=/usr/bin/true\n'
  cfg=b'{"ok":true}\n'
  (self.root/'unit.service').write_bytes(unit);(self.root/'config.json').write_bytes(cfg)
  manifest={
   'schema_version':'xiio-installer-product-manifest-v1',
   'profile_id':'fixture-server',
   'product_id':'xiio-test-server',
   'display_name':'XIIO test server','version':'1','channel':'fixture','fixture':True,
   'payload':[
    {'source':'unit.service','sha256':h(unit),'size':len(unit),'destination_scope':'xdg_config','destination':'systemd/user/xiio-test.service','mode':'0644','overwrite':'backup_replace'},
    {'source':'config.json','sha256':h(cfg),'size':len(cfg),'destination_scope':'xdg_data','destination':'xiio/test/config.json','mode':'0600','overwrite':'backup_replace'},
   ]}
  (self.root/'manifest.json').write_text(json.dumps(manifest))
  package={'schema':server_profile.SCHEMA,'package_id':'fixture','version':'1','channel':'fixture',
   'source_ref':'fixture:1','payload_manifest':'manifest.json',
   'services':[{'service_id':'api-glass-private','unit':'xiio-test.service','probe':'http://127.0.0.1:8870/health','required':True}]}
  (self.root/'server-package.json').write_text(json.dumps(package))
  self.permissions=permission_profile.compile_profile({
   'profile_id':'managed','capabilities':['install_files','configure_services','start_services','stop_services','receive_central_updates','apply_hotpatches'],
   'service_scopes':['api-glass-private'],'update_policy':'review_each','central_updates':True,'remote_access':False,'revoked':False})
  self.active=False
  def fake_run(args):
   if args[:3]==['systemctl','--user','show']:
    state='active' if self.active else 'inactive'
    return SimpleNamespace(returncode=0,stdout='LoadState=loaded\nActiveState='+state+'\nSubState='+('running' if self.active else 'dead')+'\n',stderr='')
   if args[:3]==['systemctl','--user','start']:
    self.active=True;return SimpleNamespace(returncode=0,stdout='',stderr='')
   if args[:3]==['systemctl','--user','stop']:
    self.active=False;return SimpleNamespace(returncode=0,stdout='',stderr='')
   if args==['systemctl','--user','daemon-reload']:
    return SimpleNamespace(returncode=0,stdout='',stderr='')
   return SimpleNamespace(returncode=1,stdout='',stderr='unexpected')
  self.run=fake_run

 def install(self):
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run), \
       patch.object(server_profile,'_probe',return_value={'state':'PASS','status':200}):
   plan=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
   receipt=self.home/'receipt.json'
   effect=server_profile.apply_server_package(self.root,self.home,self.permissions,plan,receipt,True, approved_runtime=_approved(self.root))
  return plan,receipt,effect

 def test_server_descriptor_is_read_once_per_load(self):
  original=server_profile._read
  with patch.object(server_profile,'_read',wraps=original) as read:
   server_profile.load_server_package(self.root)
  self.assertEqual(read.call_count,1)

 def test_two_service_ids_cannot_claim_one_unit(self):
  package_path=self.root/'server-package.json'
  package=json.loads(package_path.read_text())
  package['services'].append({'service_id':'second-logical-service','unit':'xiio-test.service','probe':None,'required':True})
  package_path.write_text(json.dumps(package))
  with self.assertRaisesRegex(ValueError,'SERVER_USER_UNIT_IDENTITY_DUPLICATE:xiio-test.service'):
   server_profile.load_server_package(self.root)

 def test_required_flag_must_be_boolean(self):
  package_path=self.root/'server-package.json'
  package=json.loads(package_path.read_text());package['services'][0]['required']='false'
  package_path.write_text(json.dumps(package))
  with self.assertRaisesRegex(ValueError,'SERVER_SERVICE_REQUIRED_FLAG_INVALID'):
   server_profile.load_server_package(self.root)

 def test_prepare_requires_service_grant(self):
  denied=permission_profile.compile_profile()
  with self.assertRaisesRegex(ValueError,'CAPABILITY_NOT_GRANTED'):
   server_profile.prepare_server_package(self.root,self.home,denied, approved_runtime=_approved(self.root))

 def test_prepare_requires_stop_authority_before_start_is_admissible(self):
  no_stop=permission_profile.compile_profile({
   'profile_id':'no-stop','capabilities':['configure_services','start_services'],
   'service_scopes':['api-glass-private'],'update_policy':'review_each',
   'central_updates':False,'remote_access':False,'revoked':False})
  with self.assertRaisesRegex(ValueError,'CAPABILITY_NOT_GRANTED:stop_services'):
   server_profile.prepare_server_package(self.root,self.home,no_stop, approved_runtime=_approved(self.root))

 def test_prepare_is_review_only(self):
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
  self.assertFalse(p['effect_authorized']);self.assertEqual(p['payload_files'],2)
  self.assertEqual(p['installer_identity'],{
   'product_id':'xiio-test-server','profile_id':'fixture-server','version':'1','channel':'fixture','fixture':True})

 def test_apply_uses_one_loaded_package_generation(self):
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
  receipt=self.home/'receipt.json';original=server_profile.load_server_package
  with patch.object(server_profile,'load_server_package',wraps=original) as load, \
       patch.object(server_profile.service_profile,'_run',side_effect=self.run), \
       patch.object(server_profile,'_probe',return_value={'state':'PASS','status':200}):
   result=server_profile.apply_server_package(self.root,self.home,self.permissions,p,receipt,True, approved_runtime=_approved(self.root))
  self.assertEqual(load.call_count,1)
  self.assertEqual(result['package_sha256'],p['package_sha256'])
  self.assertEqual(result['installer_identity'],p['installer_identity'])
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_changed_package_after_review_refuses(self):
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
   (self.root/'config.json').write_text('changed')
   with self.assertRaises(Exception):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,self.home/'receipt.json',True, approved_runtime=_approved(self.root))

 def test_apply_starts_and_reads_back_then_rollback(self):
  p,receipt,result=self.install()
  self.assertEqual(result['state'],'INSTALLED_STARTED_READBACK_VERIFIED')
  self.assertEqual(result['installer_identity'],p['installer_identity'])
  self.assertTrue(self.active);self.assertTrue(receipt.exists())
  self.assertTrue((self.home/'.config/systemd/user/xiio-test.service').exists())
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   rb=server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)
  self.assertEqual(rb['state'],'ROLLED_BACK_READBACK_VERIFIED')
  self.assertEqual(rb['installer_identity'],p['installer_identity'])
  self.assertEqual(rb['services'][0]['final']['active_state'],'inactive')
  self.assertFalse(self.active);self.assertTrue(receipt.exists())
  self.assertEqual(json.loads(receipt.read_text())['schema_version'],'xiio-installer-receipt-v1')
  self.assertFalse((self.home/'.config/systemd/user/xiio-test.service').exists())

 def test_unrelated_installer_receipt_refuses_before_service_stop(self):
  p,receipt,_effect=self.install();original=receipt.read_text();row=json.loads(original)
  row['product_id']='unrelated-product';receipt.write_text(json.dumps(row));receipt.chmod(0o600)
  with self.assertRaisesRegex(ValueError,'SERVER_ROLLBACK_RECEIPT_IDENTITY_MISMATCH:product_id'):
   server_profile._bound_installer_receipt(p,receipt)
  with patch.object(server_profile.service_profile,'_run',side_effect=AssertionError('STOP_BEFORE_RECEIPT_BINDING')):
   with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_ROLLBACK_FAILED_OR_UNVERIFIED'):
    server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)
  self.assertTrue(self.active);self.assertTrue((self.home/'.config/systemd/user/xiio-test.service').exists())
  receipt.write_text(original);receipt.chmod(0o600)
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_installer_receipt_file_plan_mismatch_refuses(self):
  p,receipt,_effect=self.install();original=receipt.read_text();row=json.loads(original)
  row['entries'][0]['destination']='systemd/user/unrelated.service';receipt.write_text(json.dumps(row));receipt.chmod(0o600)
  with self.assertRaisesRegex(ValueError,'SERVER_ROLLBACK_RECEIPT_PLAN_MISMATCH:destination'):
   server_profile._bound_installer_receipt(p,receipt)
  with patch.object(server_profile.service_profile,'_run',side_effect=AssertionError('STOP_BEFORE_RECEIPT_BINDING')):
   with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_ROLLBACK_FAILED_OR_UNVERIFIED'):
    server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)
  self.assertTrue(self.active);self.assertTrue((self.home/'.config/systemd/user/xiio-test.service').exists())
  receipt.write_text(original);receipt.chmod(0o600)
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_hard_linked_installer_receipt_is_untrusted(self):
  p,receipt,_effect=self.install();alias=self.home/'receipt-alias.json';os.link(receipt,alias)
  with self.assertRaisesRegex(ValueError,'SERVER_ROLLBACK_RECEIPT_UNTRUSTED'):
   server_profile._bound_installer_receipt(p,receipt)
  alias.unlink()
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_stop_failure_refuses_file_rollback(self):
  p,receipt,_effect=self.install()
  def fail_stop(args):
   if args[:3]==['systemctl','--user','stop']:
    return SimpleNamespace(returncode=1,stdout='',stderr='refused')
   return self.run(args)
  with patch.object(server_profile.service_profile,'_run',side_effect=fail_stop):
   with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_ROLLBACK_FAILED_OR_UNVERIFIED'):
    server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)
  self.assertTrue(self.active);self.assertTrue(receipt.exists())
  self.assertTrue((self.home/'.config/systemd/user/xiio-test.service').exists())
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_ambiguous_stop_restores_preexisting_active_service_before_refusal(self):
  p,receipt,_effect=self.install();events=[]
  def ambiguous_stop(args):
   if args[:3]==['systemctl','--user','stop']:
    events.append('stop');self.active=False
    return SimpleNamespace(returncode=1,stdout='',stderr='ambiguous')
   if args[:3]==['systemctl','--user','start']:
    events.append('start');self.active=True
    return SimpleNamespace(returncode=0,stdout='',stderr='')
   return self.run(args)
  with patch.object(server_profile.service_profile,'_run',side_effect=ambiguous_stop):
   with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_ROLLBACK_FAILED_OR_UNVERIFIED'):
    server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)
  self.assertEqual(events,['stop','start']);self.assertTrue(self.active)
  self.assertTrue(receipt.exists());self.assertTrue((self.home/'.config/systemd/user/xiio-test.service').exists())
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_start_failure_still_stops_attempt_and_rolls_back(self):
  def partial_start(args):
   if args[:3]==['systemctl','--user','start']:
    self.active=True;return SimpleNamespace(returncode=1,stdout='',stderr='ambiguous')
   return self.run(args)
  with patch.object(server_profile.service_profile,'_run',side_effect=partial_start), \
       patch.object(server_profile,'_probe',return_value={'state':'PASS','status':200}):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
   receipt=self.home/'receipt.json'
   with self.assertRaisesRegex(ValueError,'SERVER_SERVICE_START_FAILED'):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,receipt,True, approved_runtime=_approved(self.root))
  self.assertFalse(self.active);self.assertTrue(receipt.exists())
  self.assertFalse((self.home/'.config/systemd/user/xiio-test.service').exists())

 def test_failed_required_probe_rolls_back_files_and_service(self):
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run), \
       patch.object(server_profile,'_probe',return_value={'state':'UNREACHABLE'}):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
   receipt=self.home/'receipt.json'
   with self.assertRaisesRegex(ValueError,'SERVER_SERVICE_PROBE_FAILED'):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,receipt,True, approved_runtime=_approved(self.root))
  self.assertFalse(self.active);self.assertTrue(receipt.exists())
  self.assertFalse((self.home/'.config/systemd/user/xiio-test.service').exists())

 def test_failed_probe_with_stop_failure_is_rollback_uncertain_and_keeps_files(self):
  def fail_stop(args):
   if args[:3]==['systemctl','--user','stop']:
    return SimpleNamespace(returncode=1,stdout='',stderr='refused')
   return self.run(args)
  with patch.object(server_profile.service_profile,'_run',side_effect=fail_stop), \
       patch.object(server_profile,'_probe',return_value={'state':'UNREACHABLE'}):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions, approved_runtime=_approved(self.root))
   receipt=self.home/'receipt.json'
   with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_APPLY_FAILED_ROLLBACK_UNCERTAIN'):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,receipt,True, approved_runtime=_approved(self.root))
  self.assertTrue(self.active);self.assertTrue(receipt.exists())
  self.assertTrue((self.home/'.config/systemd/user/xiio-test.service').exists())

 def test_rollback_rejects_changed_permission_digest_before_stop(self):
  p,receipt,_effect=self.install()
  changed=permission_profile.compile_profile({
   'profile_id':'changed','capabilities':['configure_services','start_services','stop_services'],
   'service_scopes':['api-glass-private'],'update_policy':'review_each',
   'central_updates':False,'remote_access':False,'revoked':False})
  with patch.object(server_profile.service_profile,'_run',side_effect=AssertionError('STOP_BEFORE_PLAN_CURRENTNESS')):
   with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_PERMISSION_DIGEST_CHANGED'):
    server_profile.rollback_server_package(self.home,changed,p,receipt,True)
  self.assertTrue(self.active);self.assertTrue(receipt.exists())
  with patch.object(server_profile.service_profile,'_run',side_effect=self.run):
   server_profile.rollback_server_package(self.home,self.permissions,p,receipt,True)

 def test_revoked_grant_blocks_start(self):
  revoked=permission_profile.compile_profile({'profile_id':'revoked','capabilities':[],'service_scopes':[],
   'update_policy':'off','central_updates':False,'remote_access':False,'revoked':True})
  with self.assertRaisesRegex(ValueError,'PERMISSION_PROFILE_REVOKED'):
   server_profile.prepare_server_package(self.root,self.home,revoked, approved_runtime=_approved(self.root))

if __name__=='__main__':unittest.main()


class ServerPlanWithholdsUnresolvedRuntime(unittest.TestCase):
 def setUp(self):
  ServerProfileTests.setUp(self)
  p=patch.object(server_profile,'_port_listening',return_value=False);p.start();self.addCleanup(p.stop)
 """9.5 regression: verified files never make a server plan Ready while its service
 profile or runtime binding is unresolved; the approval path enforces it before any write."""
 def _set_probe(self,url):
  p=json.loads((self.root/'server-package.json').read_text());p['services'][0]['probe']=url
  (self.root/'server-package.json').write_text(json.dumps(p))
 def _calls(self):
  calls=[]
  def rec(args):calls.append(args);return self.run(args)
  return calls,rec
 def test_files_verified_but_profile_and_binding_unresolved_withholds_install(self):
  self._set_probe('http://127.0.0.1:5201/health')
  calls,rec=self._calls()
  with patch.object(server_profile.service_profile,'_run',side_effect=rec):
   plan=server_profile.prepare_server_package(self.root,self.home,self.permissions)
   states={r['requirement']:r['state'] for r in plan['readiness']}
   self.assertEqual(states['payload_files'],'VERIFIED');self.assertEqual(plan['payload_files'],2)
   self.assertEqual(states['service_profile:api-glass-private'],'UNRESOLVED')
   self.assertEqual(states['runtime_binding'],'UNRESOLVED');self.assertEqual(states['runtime_check'],'PLANNED')
   self.assertEqual(plan['first_red'],'SERVER_SERVICE_PROFILE_UNRESOLVED:api-glass-private')
   self.assertIs(plan['install_ready'],False)
   row=[r for r in plan['readiness'] if r['requirement']=='service_profile:api-glass-private'][0]
   self.assertEqual(row['detail']['declared_probe_port'],5201)
   with self.assertRaisesRegex(ValueError,'SERVER_INSTALL_WITHHELD:SERVER_SERVICE_PROFILE_UNRESOLVED'):
    server_profile.apply_server_package(self.root,self.home,self.permissions,plan,self.home/'r.json',True)
  self.assertEqual(calls,[]);self.assertEqual([p for p in self.home.rglob('*')],[])
 def test_approved_profile_resolves_template_port_but_unresolved_binding_still_withholds(self):
  self._set_probe('http://127.0.0.1:5201/health')
  approved={'services':[{'service_id':'api-glass-private','unit':'xiio-test.service','probe':'http://127.0.0.1:17422/health'}],'reserved_ports':[5201]}
  plan=server_profile.prepare_server_package(self.root,self.home,self.permissions,approved)
  row=[r for r in plan['readiness'] if r['requirement']=='service_profile:api-glass-private'][0]
  self.assertEqual((row['state'],row['detail']['declared_probe_port'],row['detail']['approved_probe_port']),('VERIFIED',5201,17422))
  self.assertEqual(plan['first_red'],'SERVER_RUNTIME_BINDING_UNRESOLVED')
  with self.assertRaisesRegex(ValueError,'SERVER_INSTALL_WITHHELD:SERVER_RUNTIME_BINDING_UNRESOLVED'):
   server_profile.apply_server_package(self.root,self.home,self.permissions,plan,self.home/'r.json',True,approved)
  self.assertFalse((self.home/'r.json').exists())
 def test_reserved_approved_port_and_unit_mismatch_are_unresolved(self):
  base={'runtime_binding':{'not_applicable':'fixture'}}
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,
    {**base,'services':[{'service_id':'api-glass-private','unit':'xiio-test.service','probe':'http://127.0.0.1:5201/health'}],'reserved_ports':[5201]})
  self.assertEqual(p['first_red'],'SERVER_SERVICE_PORT_RESERVED:api-glass-private')
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,
    {**base,'services':[{'service_id':'api-glass-private','unit':'other.service','probe':'http://127.0.0.1:8870/health'}]})
  self.assertEqual(p['first_red'],'SERVER_SERVICE_PROFILE_MISMATCH:api-glass-private')
 def test_receipt_shaped_object_is_not_a_verified_binding(self):
  svc={'services':[{'service_id':'api-glass-private','unit':'xiio-test.service','probe':'http://127.0.0.1:8870/health'}]}
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,
    {**svc,'runtime_binding':{'state':'VERIFIED','custody_verified':True,'dependency_id':'x','owner_repo':'o/r','accepted_generation':'a'*40}})
  self.assertEqual(p['first_red'],'SERVER_RUNTIME_BINDING_UNRESOLVED')
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,
    {**svc,'runtime_binding':{'receipt_path':str(self.home/'missing.binding.json'),'dependency_id':'x','owner_repo':'o/r','accepted_generation':'a'*40}})
  self.assertEqual(p['first_red'],'SERVER_RUNTIME_BINDING_UNVERIFIED')
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,{**svc,'runtime_binding':{'not_applicable':'  '}})
  self.assertEqual(p['first_red'],'SERVER_RUNTIME_BINDING_UNRESOLVED')
 def test_a_plan_edited_to_say_ready_is_refused(self):
  plan=server_profile.prepare_server_package(self.root,self.home,self.permissions)
  forged={**plan,'first_red':None,'install_ready':True}
  with self.assertRaisesRegex(ValueError,'SERVER_PACKAGE_PLAN_CHANGED_SINCE_REVIEW'):
   server_profile.apply_server_package(self.root,self.home,self.permissions,forged,self.home/'r.json',True)
  self.assertFalse((self.home/'r.json').exists())


class ServerPlanApplicationRootUnits(unittest.TestCase):
 """A unit shipped on the managed application root loads, but the plan stays withheld
 until the application root is supplied and the unit's registration can be performed."""
 def setUp(self):
  ServerProfileTests.setUp(self)
  p=patch.object(server_profile,'_port_listening',return_value=False);p.start();self.addCleanup(p.stop)
 def _to_application_scope(self):
  m=json.loads((self.root/'manifest.json').read_text())
  m['payload'][0]['destination_scope']='application';m['payload'][0]['destination']='systemd/user/xiio-test.service'
  (self.root/'manifest.json').write_text(json.dumps(m))
 def test_missing_application_root_is_unresolved_and_plans_no_files(self):
  self._to_application_scope()
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,_approved(self.root))
  self.assertEqual(p['first_red'],'SERVER_APPLICATION_ROOT_UNRESOLVED');self.assertEqual(p['file_plan'],[])
 def test_application_root_unit_registration_verified_only_when_link_target_free(self):
  self._to_application_scope();app=Path(self.tmp.name)/'approot';app.mkdir()
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,{**_approved(self.root),'application_root':str(app)})
  states={r['requirement']:(r['state'],r.get('code')) for r in p['readiness']}
  self.assertEqual(states['payload_files'][0],'VERIFIED')
  self.assertEqual(states['service_registration:api-glass-private'],('VERIFIED',None))
  (self.home/'.config/systemd/user').mkdir(parents=True,exist_ok=True)
  (self.home/'.config/systemd/user/xiio-test.service').write_text('[Unit]\n')
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,{**_approved(self.root),'application_root':str(app)})
  self.assertIs(p['install_ready'],False)
  self.assertEqual(p['first_red'],'SERVER_UNIT_REGISTRATION_OCCUPIED:api-glass-private')
  with self.assertRaisesRegex(ValueError,'SERVER_INSTALL_WITHHELD:SERVER_UNIT_REGISTRATION_OCCUPIED'):
   server_profile.apply_server_package(self.root,self.home,self.permissions,p,self.home/'r.json',True,{**_approved(self.root),'application_root':str(app)})
  self.assertEqual(list(app.iterdir()),[])


class ServerPlanPredecessorSwitch(unittest.TestCase):
 """A service replacing a predecessor on the same port: an occupied port with no declared
 predecessor is unresolved; a declared predecessor is stopped before start and restored
 (active readback) when the new service fails."""
 def setUp(self):
  ServerProfileTests.setUp(self)
  self.units={'xiio-old.service':'active','xiio-test.service':'inactive'};self.events=[]
 def _run(self,args):
  from types import SimpleNamespace as N
  if args[:3]==['systemctl','--user','show']:
   st=self.units.get(args[3],'inactive')
   return N(returncode=0,stdout='LoadState=loaded\nActiveState=%s\nSubState=x\n'%st,stderr='')
  if args[:3]==['systemctl','--user','stop']:self.events.append(('stop',args[3]));self.units[args[3]]='inactive'
  elif args[:3]==['systemctl','--user','start']:self.events.append(('start',args[3]));self.units[args[3]]='active'
  else:self.events.append(tuple(args[2:3]))
  return N(returncode=0,stdout='',stderr='')
 def _rt(self,**k):return {**_approved(self.root,{'produced_by_install':True}),**k}
 def test_occupied_port_without_predecessor_is_unresolved(self):
  with patch.object(server_profile,'_port_listening',return_value=True),patch.object(server_profile.service_profile,'_run',side_effect=self._run):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self._rt())
  self.assertTrue(p['first_red'].startswith('SERVER_PROBE_PORT_OCCUPIED'))
 def test_predecessor_stopped_then_restored_when_new_service_probe_fails(self):
  rt=self._rt(predecessors=[{'service_id':'api-glass-private','unit':'xiio-old.service'}])
  with patch.object(server_profile,'_port_listening',return_value=True),patch.object(server_profile.service_profile,'_run',side_effect=self._run),\
       patch.object(server_profile,'_probe',return_value={'state':'FAIL','status':None}):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,rt)
   self.assertIsNone(p['first_red']);self.assertIs(p['install_ready'],True)
   with self.assertRaisesRegex(ValueError,'SERVER_SERVICE_PROBE_FAILED'):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,self.home/'r.json',True,rt)
  self.assertLess(self.events.index(('stop','xiio-old.service')),self.events.index(('start','xiio-test.service')))
  self.assertEqual(self.events[-1],('start','xiio-old.service'))
  self.assertEqual(self.units,{'xiio-old.service':'active','xiio-test.service':'inactive'})


class ServerPlanRequiredSettingsFiles(unittest.TestCase):
 """A unit's required EnvironmentFile is unresolved unless the approved runtime pins its
 owner input; an existing file from an earlier generation never counts."""
 def setUp(self):
  ServerProfileTests.setUp(self)
  p=patch.object(server_profile,'_port_listening',return_value=False);p.start();self.addCleanup(p.stop)
  m=json.loads((self.root/'manifest.json').read_text());e=m['payload'][0]
  unit=b'[Service]\nEnvironmentFile=%h/.config/xi-io/t/runtime.env\nEnvironmentFile=-%h/.config/xi-io/t/optional.env\nExecStart=/usr/bin/true\n'
  (self.root/e['source']).write_bytes(unit);e['sha256']=hashlib.sha256(unit).hexdigest();e['size']=len(unit)
  (self.root/'manifest.json').write_text(json.dumps(m))
 def test_existing_settings_file_without_pinned_input_is_unresolved(self):
  f=self.home/'.config/xi-io/t/runtime.env';f.parent.mkdir(parents=True);f.write_text('OLD=1\n')
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,_approved(self.root,{'produced_by_install':True}))
  self.assertEqual(p['first_red'],'SERVER_RUNTIME_CONFIG_UNRESOLVED:xi-io/t/runtime.env')
  self.assertNotIn('runtime_config:xi-io/t/optional.env',[r['requirement'] for r in p['readiness']])
 def _profile_and_input(self,env):
  d=Path(self.tmp.name)
  src=(Path(server_profile.__file__).parent/'test_runtime_config.py').read_text()
  prof=json.loads(src.split("p.write_text('",1)[1].split("')",1)[0])
  pp=d/'profile.json';pp.write_text(json.dumps(prof))
  ip=d/'input.json';ip.write_text(json.dumps({'destination':'xi-io/t/runtime.env','environment':env}))
  return {'destination':'xi-io/t/runtime.env','input':str(ip),'sha256':hashlib.sha256(ip.read_bytes()).hexdigest(),
          'runtime_profile':str(pp),'runtime_profile_sha256':hashlib.sha256(pp.read_bytes()).hexdigest(),'grants':['SERVER_CONFIG_UPDATE']}
 def test_pinned_owner_input_is_materialized_by_installer_and_old_bytes_restored_on_failure(self):
  from types import SimpleNamespace as N
  f=self.home/'.config/xi-io/t/runtime.env';f.parent.mkdir(parents=True);f.write_bytes(b'OLD=1\n')
  rt={**_approved(self.root,{'produced_by_install':True}),'runtime_config':[self._profile_and_input({'XIIO_A':'/data/a'})]}
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,rt)
  self.assertIsNone(p['first_red']);row=[r for r in p['readiness'] if r['requirement']=='runtime_config:xi-io/t/runtime.env'][0]
  self.assertEqual((row['detail']['action'],row['detail']['keys'],row['detail']['replaces_existing']),('materialize',['XIIO_A'],True))
  self.assertNotIn('/data/a',json.dumps(p))
  seen={}
  def run(a):
   if a[:3]==['systemctl','--user','start']: seen['during']=f.read_bytes()
   return N(returncode=0,stdout='LoadState=loaded\nActiveState=inactive\nSubState=dead\n',stderr='')
  with patch.object(server_profile.service_profile,'_run',side_effect=run):
   with self.assertRaises(ValueError):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,self.home/'r.json',True,rt)
  self.assertEqual(seen['during'],b'XIIO_A=/data/a\n')
  self.assertEqual(f.read_bytes(),b'OLD=1\n')


class ServerPlanApplicationRootBridgeFile(unittest.TestCase):
 """SAM_LAW service bridge: application-root.env is one line naming the application root.
 Absent: planned for creation. A different existing root: conflict, never overwritten."""
 def setUp(self):
  ServerPlanRequiredSettingsFiles.setUp(self)
  self.app=Path(self.tmp.name)/'approot';self.app.mkdir()
  m=json.loads((self.root/'manifest.json').read_text());e=m['payload'][0]
  unit=b'[Service]\nEnvironmentFile=%h/.config/xi-io/t/application-root.env\nExecStart=/usr/bin/true\n'
  (self.root/e['source']).write_bytes(unit);e['sha256']=hashlib.sha256(unit).hexdigest();e['size']=len(unit)
  (self.root/'manifest.json').write_text(json.dumps(m))
  self.rt={**_approved(self.root,{'produced_by_install':True}),'application_root':str(self.app),
           'application_root_env':{'destination':'xi-io/t/application-root.env','key':'XIIO_APP_ROOT'}}
 def test_different_existing_root_is_a_conflict_and_untouched(self):
  f=self.home/'.config/xi-io/t/application-root.env';f.parent.mkdir(parents=True);f.write_text('XIIO_APP_ROOT=/old/root\n')
  with patch.object(server_profile.service_profile,'_run',return_value=SimpleNamespace(returncode=0,stdout='',stderr='')) as manager:
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self.rt)
  manager.assert_called_once_with(['systemctl','--user','show','*','-p','Id','-p','EnvironmentFiles'])
  self.assertEqual(p['first_red'],'SERVER_APPLICATION_ROOT_ENV_CONFLICT:xi-io/t/application-root.env')
  self.assertEqual(f.read_text(),'XIIO_APP_ROOT=/old/root\n')
 def test_unobservable_user_manager_refuses_and_leaves_existing_root_untouched(self):
  f=self.home/'.config/xi-io/t/application-root.env';f.parent.mkdir(parents=True);f.write_text('XIIO_APP_ROOT=/old/root\n')
  before=f.read_bytes()
  with patch.object(server_profile.service_profile,'_run',return_value=SimpleNamespace(returncode=1,stdout='',stderr='Unavailable')) as manager:
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self.rt)
  manager.assert_called_once_with(['systemctl','--user','show','*','-p','Id','-p','EnvironmentFiles'])
  self.assertEqual(p['first_red'],'SERVER_APPLICATION_ROOT_ENV_IN_USE:xi-io/t/application-root.env')
  row=next(r for r in p['readiness'] if r['requirement']=='runtime_config:xi-io/t/application-root.env')
  self.assertEqual(row['detail']['loaded_by_units'],['UNOBSERVABLE'])
  self.assertEqual(f.read_bytes(),before)
 def test_absent_bridge_file_is_planned_from_application_root(self):
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self.rt)
  row=[r for r in p['readiness'] if r['requirement']=='runtime_config:xi-io/t/application-root.env'][0]
  self.assertEqual((row['state'],row['detail']['action']),('VERIFIED','create_bridge'))


class ServerPlanReplacesPinnedUnusedBridgeFile(unittest.TestCase):
 """A different existing bridge file is replaced only when approval pins its exact bytes and
 no loaded unit uses it; rollback restores those exact bytes."""
 def setUp(self):
  ServerPlanApplicationRootBridgeFile.setUp(self)
  self.f=self.home/'.config/xi-io/t/application-root.env';self.f.parent.mkdir(parents=True,exist_ok=True)
  self.old=b'XIIO_APP_ROOT=/old/root\n';self.f.write_bytes(self.old)
  self.sha=hashlib.sha256(self.old).hexdigest()
 def _run(self,users):
  from types import SimpleNamespace as N
  def run(a):
   if a[:4]==['systemctl','--user','show','*']:
    out=''.join('Id=%s\nEnvironmentFiles=%s (ignore_errors=no)\n'%(u,self.f) for u in users)
    return N(returncode=0,stdout=out,stderr='')
   return N(returncode=0,stdout='LoadState=loaded\nActiveState=inactive\nSubState=dead\n',stderr='')
  return run
 def _rt(self,pin):
  return {**self.rt,'application_root_env':{**self.rt['application_root_env'],'replace_existing_sha256':pin}}
 def test_unpinned_or_in_use_stays_unresolved(self):
  with patch.object(server_profile.service_profile,'_run',side_effect=self._run([])):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self._rt('0'*64))
  self.assertTrue(p['first_red'].startswith('SERVER_APPLICATION_ROOT_ENV_CONFLICT'))
  with patch.object(server_profile.service_profile,'_run',side_effect=self._run(['xiio-other.service'])):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self._rt(self.sha))
  self.assertTrue(p['first_red'].startswith('SERVER_APPLICATION_ROOT_ENV_IN_USE'))
  self.assertEqual(self.f.read_bytes(),self.old)
 def test_pinned_unused_file_is_replaced_then_exact_bytes_restored_on_failure(self):
  with patch.object(server_profile.service_profile,'_run',side_effect=self._run([])):
   p=server_profile.prepare_server_package(self.root,self.home,self.permissions,self._rt(self.sha))
   self.assertIsNone(p['first_red'])
   row=[r for r in p['readiness'] if r['requirement'].endswith('application-root.env')][0]
   self.assertEqual((row['detail']['action'],row['detail']['rollback']),('replace_bridge','restore_exact_existing_bytes'))
   with self.assertRaises(ValueError):
    server_profile.apply_server_package(self.root,self.home,self.permissions,p,self.home/'r.json',True,self._rt(self.sha))
  self.assertEqual(self.f.read_bytes(),self.old)


class ServerPlanAcceptsOwnerCompilerFlatOutput(unittest.TestCase):
 """The owner compiler emits a flat KEY->value object; it is accepted as the input, values never echoed."""
 def setUp(self):ServerPlanRequiredSettingsFiles.setUp(self)
 def test_flat_compiler_output_is_accepted(self):
  pin=ServerPlanRequiredSettingsFiles._profile_and_input(self,{'XIIO_A':'/data/a'})
  Path(pin['input']).write_text(json.dumps({'XIIO_A':'/data/a'}));pin['sha256']=hashlib.sha256(Path(pin['input']).read_bytes()).hexdigest()
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,{**_approved(self.root,{'produced_by_install':True}),'runtime_config':[pin]})
  self.assertIsNone(p['first_red']);self.assertNotIn('/data/a',json.dumps(p))
 def test_flat_output_with_invalid_key_refuses(self):
  pin=ServerPlanRequiredSettingsFiles._profile_and_input(self,{'XIIO_A':'/data/a'})
  Path(pin['input']).write_text(json.dumps({'bad key':'x'}));pin['sha256']=hashlib.sha256(Path(pin['input']).read_bytes()).hexdigest()
  p=server_profile.prepare_server_package(self.root,self.home,self.permissions,{**_approved(self.root,{'produced_by_install':True}),'runtime_config':[pin]})
  self.assertTrue(p['first_red'].startswith('SERVER_RUNTIME_CONFIG_INPUT_INVALID'))
