"""Transactional HEX server-profile package adapter.

A server package is a reviewed, hash-pinned set of user-owned files plus
systemd --user service identities and loopback probes. The existing installer
kernel owns file mutation/rollback. This module owns only package qualification,
user-service activation and independent local readback.

No sudo. No system units. No arbitrary shell. No central authority.
"""
from __future__ import annotations
import hashlib, json, os, re, urllib.request, urllib.error, urllib.parse
from pathlib import Path
from xiio_installer.manifest import load_manifest, verify_payload
from xiio_installer.transaction import plan_install, apply_install, rollback
from xiio_installer.dependency_receipt_verification import verify_dependency_binding_receipt
import permission_profile
import service_profile
import install_steps

SCHEMA='xiio.hex.server-package/v1'
PLAN_SCHEMA='xiio.hex.server-package-plan/v1'
INSTALLER_RECEIPT_SCHEMA='xiio-installer-receipt-v1'
UNIT=re.compile(r'^[A-Za-z0-9_.@:-]+\.service$')
LOOPBACK={'127.0.0.1','localhost','::1','[::1]'}

def sha(b): return hashlib.sha256(b).hexdigest()
def _read(p):
 p=Path(p)
 if p.is_symlink() or not p.is_file() or p.stat().st_nlink!=1: raise ValueError('SERVER_PACKAGE_FILE_UNTRUSTED')
 return p.read_bytes()
def _roots(home):
 h=Path(home)
 # The reviewed server plan binds deterministic user-owned destinations.
 # Ambient process XDG variables may differ between prepare/apply contexts and
 # must not silently redirect a consequential install.
 return {'HOME':str(h),
         'XDG_CONFIG_HOME':str(h/'.config'),
         'XDG_DATA_HOME':str(h/'.local/share'),
         'XDG_STATE_HOME':str(h/'.local/state'),
         'XDG_CACHE_HOME':str(h/'.cache')}

def _manifest_identity(manifest):
 return {'product_id':manifest.product_id,'profile_id':manifest.profile_id,
         'version':manifest.version,'channel':manifest.channel,'fixture':manifest.fixture}

def load_server_package(root):
 root=Path(root)
 if not root.is_absolute() or root.is_symlink() or not root.is_dir(): raise ValueError('SERVER_PACKAGE_ROOT_UNTRUSTED')
 manifest_path=root/'server-package.json'
 descriptor_bytes=_read(manifest_path)
 doc=json.loads(descriptor_bytes)
 allowed={'schema','package_id','version','channel','source_ref','payload_manifest','services'}
 if set(doc)-allowed or doc.get('schema')!=SCHEMA: raise ValueError('SERVER_PACKAGE_SCHEMA_INVALID')
 if not isinstance(doc.get('package_id'),str) or not doc['package_id']: raise ValueError('SERVER_PACKAGE_ID_INVALID')
 if not isinstance(doc.get('version'),str) or not doc['version']: raise ValueError('SERVER_PACKAGE_VERSION_INVALID')
 rel=doc.get('payload_manifest')
 if not isinstance(rel,str) or '/' in rel or rel in ('','.','..'): raise ValueError('SERVER_PAYLOAD_MANIFEST_INVALID')
 payload_manifest=root/rel
 manifest=load_manifest(payload_manifest)
 verify_payload(manifest,root)
 services=doc.get('services')
 if not isinstance(services,list) or not services: raise ValueError('SERVER_SERVICES_REQUIRED')
 seen=set();seen_units=set()
 for row in services:
  if not isinstance(row,dict) or set(row)-{'service_id','unit','probe','required'}: raise ValueError('SERVER_SERVICE_FIELDS_INVALID')
  sid=row.get('service_id');unit=row.get('unit');probe=row.get('probe')
  if not isinstance(sid,str) or not sid or sid in seen: raise ValueError('SERVER_SERVICE_ID_INVALID')
  seen.add(sid)
  if not isinstance(unit,str) or not UNIT.fullmatch(unit): raise ValueError('SERVER_USER_UNIT_INVALID')
  if unit in seen_units: raise ValueError('SERVER_USER_UNIT_IDENTITY_DUPLICATE:'+unit)
  seen_units.add(unit)
  if 'required' in row and not isinstance(row['required'],bool): raise ValueError('SERVER_SERVICE_REQUIRED_FLAG_INVALID:'+sid)
  # User units must be installed by this exact payload under systemd/user.
  # A user unit is installed by this exact payload under systemd/user, either in the
  # user's config scope or on the managed application root (then registered by link).
  matches=[e for e in manifest.entries if e.destination_scope in ('xdg_config','application') and e.destination=='systemd/user/'+unit]
  if len(matches)!=1: raise ValueError('SERVER_USER_UNIT_NOT_IN_PAYLOAD:'+sid)
  if probe is not None:
   try:u=urllib.parse.urlparse(probe)
   except Exception: raise ValueError('SERVER_PROBE_INVALID')
   if u.scheme not in ('http','https') or u.hostname not in LOOPBACK or u.username or u.password or u.fragment:
    raise ValueError('SERVER_PROBE_NOT_LOOPBACK:'+sid)
 return {'document':doc,'manifest':manifest,'manifest_path':payload_manifest,
         'package_sha256':sha(descriptor_bytes),'root':root}

def _port(url):
 try:return urllib.parse.urlparse(url).port
 except Exception:return None

def _unit_scope(manifest,unit):
 return next((e.destination_scope for e in manifest.entries if e.destination=='systemd/user/'+unit and e.destination_scope in ('xdg_config','application')),None)

def _application_root(manifest,approved_runtime):
 # The application root is an install input, never inferred from HOME.
 if not any(e.destination_scope=='application' for e in manifest.entries):return None,None
 rt=approved_runtime if isinstance(approved_runtime,dict) else {}
 v=rt.get('application_root')
 if not isinstance(v,str) or not v.startswith('/'):return None,'SERVER_APPLICATION_ROOT_UNRESOLVED'
 p=Path(v)
 if p.is_symlink() or not p.is_dir():return None,'SERVER_APPLICATION_ROOT_UNRESOLVED'
 return p,None

def _registration_paths(unit,home,app_root):
 return Path(home)/'.config/systemd/user'/unit, Path(app_root)/'systemd/user'/unit

def _registration_row(sid,unit,home,app_root):
 # SAM_LAW service bridge: the versioned unit stays on the application root and one
 # registration link is created in the user's unit directory at install.
 link,target=_registration_paths(unit,home,app_root)
 if link.is_symlink():
  state=('VERIFIED',None,'present') if os.readlink(link)==str(target) else ('UNRESOLVED','SERVER_UNIT_REGISTRATION_OCCUPIED:'+sid,'other_link')
 elif link.exists(): state=('UNRESOLVED','SERVER_UNIT_REGISTRATION_OCCUPIED:'+sid,'file')
 else: state=('VERIFIED',None,'create_link')
 row={'requirement':'service_registration:'+sid,'state':state[0],'detail':{'unit':unit,'link':str(link),'target':str(target),'action':state[2]}}
 if state[1]: row['code']=state[1]
 return row

def _port_listening(port):
 import socket
 if not port: return False
 try:
  with socket.create_connection(('127.0.0.1',port),timeout=1): return True
 except OSError: return False

def _predecessors(approved_runtime,sid=None):
 rt=approved_runtime if isinstance(approved_runtime,dict) else {}
 rows=rt.get('predecessors') or []
 return [r for r in rows if isinstance(r,dict) and (sid is None or r.get('service_id')==sid)]

def _predecessor_rows(sid,probe,approved_runtime):
 # A service may replace a predecessor unit serving the same probe port. Install stops it
 # before start and restores it on any failure; an occupied port with no declared
 # predecessor is unresolved, never discovered at start time.
 out=[];preds=_predecessors(approved_runtime,sid)
 for pr in preds:
  unit=pr.get('unit')
  if not isinstance(unit,str) or not service_profile.UNIT.fullmatch(unit):
   out.append({'requirement':'predecessor:'+sid,'state':'UNRESOLVED','code':'SERVER_PREDECESSOR_UNIT_INVALID:'+sid});continue
  seen=service_profile.observe_user_unit(unit)
  if seen.get('observed') is not True:
   out.append({'requirement':'predecessor:'+unit,'state':'UNRESOLVED','code':'SERVER_PREDECESSOR_NOT_OBSERVED:'+unit,'detail':seen});continue
  out.append({'requirement':'predecessor:'+unit,'state':'VERIFIED','detail':{'service_id':sid,'unit':unit,'active_state':seen['active_state'],
              'action':'stop_before_start_restore_on_failure'}})
 if not preds and _port_listening(_port(probe)):
  out.append({'requirement':'probe_port:'+sid,'state':'UNRESOLVED','code':'SERVER_PROBE_PORT_OCCUPIED:'+sid,'detail':{'port':_port(probe)}})
 return out

def _required_environment_files(unit_bytes,home):
 # Required (not '-'-prefixed) EnvironmentFile= entries of a unit, %h resolved to home.
 out=[]
 for line in unit_bytes.decode('utf-8','replace').splitlines():
  line=line.strip()
  if not line.startswith('EnvironmentFile='): continue
  v=line.split('=',1)[1].strip()
  if v.startswith('-'): continue
  out.append(v.replace('%h',str(home)))
 return out

def _app_root_env(rt):
 a=rt.get('application_root_env')
 if isinstance(a,dict) and isinstance(a.get('destination'),str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}',str(a.get('key') or '')): return a
 return None

def _load_runtime_config_input(pin,rel):
 # Owner runtime-config input (e.g. xiio.sam-law.runtime-config-input/v1), pinned by sha256,
 # plus the runtime profile the Installer materializes it against. Values are never echoed.
 ip=Path(str(pin.get('input') or ''));pp=Path(str(pin.get('runtime_profile') or ''))
 for path,sha in ((ip,pin.get('sha256')),(pp,pin.get('runtime_profile_sha256'))):
  if not path.is_absolute() or path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=sha:
   return None,'SERVER_RUNTIME_CONFIG_INPUT_PIN_MISMATCH:'+rel
 try: doc=json.loads(ip.read_text(encoding='utf-8'))
 except (ValueError,UnicodeError): return None,'SERVER_RUNTIME_CONFIG_INPUT_INVALID:'+rel
 # Either a wrapped input {destination, environment} or the owner compiler's flat
 # verified bindings object (KEY -> value), whose destination is the pin's.
 if isinstance(doc,dict) and 'environment' in doc:
  env=doc.get('environment')
  if doc.get('destination')!=rel: return None,'SERVER_RUNTIME_CONFIG_INPUT_INVALID:'+rel
 else: env=doc
 if not isinstance(env,dict) or not env or not all(isinstance(k,str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}',k) and isinstance(v,str) and v for k,v in env.items()):
  return None,'SERVER_RUNTIME_CONFIG_INPUT_INVALID:'+rel
 if not isinstance(pin.get('grants'),list): return None,'SERVER_RUNTIME_CONFIG_GRANTS_REQUIRED:'+rel
 # The Installer loads the profile (release-lock generation when it declares one) and
 # compiles consent at 9.5 too, so a profile or grant the Installer refuses is red here.
 from xiio_installer.runtime_profile import load_runtime_profile, compile_user_consent
 rg=pin.get('release_generation')
 try:
  profile=load_runtime_profile(pp,release_generation=str(rg) if rg else None)
  consent=compile_user_consent(profile,grants=[str(g) for g in pin['grants']])
 except Exception as exc:
  return None,'SERVER_RUNTIME_CONFIG_PROFILE_REFUSED:'+rel+':'+str(exc).split(':')[0][:80]
 if 'SERVER_CONFIG_UPDATE' not in set(consent['permissions']): return None,'SERVER_RUNTIME_CONFIG_GRANT_MISSING:'+rel
 return {'environment':env,'runtime_profile':pp,'profile':profile,'grants':[str(g) for g in pin['grants']]},None

def _units_loading_file(path):
 # Loaded user units whose EnvironmentFile list names this exact path (read-only).
 r=service_profile._run(['systemctl','--user','show','*','-p','Id','-p','EnvironmentFiles'])
 if r.returncode!=0: return ['UNOBSERVABLE']
 users=[];unit=None
 for line in r.stdout.splitlines():
  if line.startswith('Id='): unit=line[3:]
  elif line.startswith('EnvironmentFiles=') and str(path) in line.split('=',1)[1].split(): users.append(unit)
 return sorted(set(u for u in users if u))

def _runtime_config_rows(doc,manifest,root,home,approved_runtime,app_root=None):
 # Each required settings file of the registered unit must be produced by this install:
 # the application-root bridge file (one line naming the application root; a different
 # existing root is a conflict, never overwritten), or an owner input materialized by the
 # Installer. A file left by an earlier generation never counts.
 rt=approved_runtime if isinstance(approved_runtime,dict) else {}
 pins={r.get('destination'):r for r in (rt.get('runtime_config') or []) if isinstance(r,dict)}
 bridge=_app_root_env(rt)
 cfg_home=Path(home)/'.config';rows=[]
 for svc in doc['services']:
  entry=next((e for e in manifest.entries if e.destination=='systemd/user/'+svc['unit'] and e.destination_scope in ('xdg_config','application')),None)
  if entry is None: continue
  for f in _required_environment_files((Path(root)/entry.source).read_bytes(),home):
   path=Path(f)
   try: rel=str(path.relative_to(cfg_home))
   except ValueError:
    rows.append({'requirement':'runtime_config:'+f,'state':'UNRESOLVED','code':'SERVER_RUNTIME_CONFIG_OUTSIDE_CONFIG_HOME'});continue
   req='runtime_config:'+rel
   if bridge and bridge['destination']==rel:
    if app_root is None:
     v=rt.get('application_root');cand=Path(v) if isinstance(v,str) and v.startswith('/') else None
     if cand is not None and not cand.is_symlink() and cand.is_dir(): app_root=cand
    if app_root is None:
     rows.append({'requirement':req,'state':'UNRESOLVED','code':'SERVER_APPLICATION_ROOT_UNRESOLVED'});continue
    line='%s=%s\n'%(bridge['key'],app_root)
    if path.is_symlink() or (path.exists() and not path.is_file()):
     rows.append({'requirement':req,'state':'UNRESOLVED','code':'SERVER_APPLICATION_ROOT_ENV_UNTRUSTED:'+rel});continue
    if path.exists():
     cur=path.read_text(encoding='utf-8',errors='replace')
     if cur==line: rows.append({'requirement':req,'state':'VERIFIED','detail':{'action':'present','key':bridge['key']}})
     else:
      other=[l.split('=',1)[1] for l in cur.splitlines() if l.startswith(bridge['key']+'=')]
      existing_sha=hashlib.sha256(path.read_bytes()).hexdigest()
      users=_units_loading_file(path)
      detail={'existing_root':other[0] if len(other)==1 else None,'expected_root':str(app_root),
              'existing_sha256':existing_sha,'loaded_by_units':users}
      # Replacing a different existing bridge file is a managed step only when the
      # approval pins its exact bytes and no loaded unit uses it; rollback restores
      # those exact bytes. Otherwise it is a conflict and is never overwritten.
      if bridge.get('replace_existing_sha256')==existing_sha and not users:
       rows.append({'requirement':req,'state':'VERIFIED','detail':{**detail,'action':'replace_bridge','key':bridge['key'],'path':str(path),
                    'line_sha256':hashlib.sha256(line.encode()).hexdigest(),'rollback':'restore_exact_existing_bytes'}})
      else:
       code='SERVER_APPLICATION_ROOT_ENV_IN_USE:'+rel if users else 'SERVER_APPLICATION_ROOT_ENV_CONFLICT:'+rel
       rows.append({'requirement':req,'state':'UNRESOLVED','code':code,'detail':detail})
     continue
    rows.append({'requirement':req,'state':'VERIFIED','detail':{'action':'create_bridge','key':bridge['key'],'path':str(path),'line_sha256':hashlib.sha256(line.encode()).hexdigest()}})
    continue
   pin=pins.get(rel)
   if pin is None:
    rows.append({'requirement':req,'state':'UNRESOLVED','code':'SERVER_RUNTIME_CONFIG_UNRESOLVED:'+rel,'detail':{'existing_file_ignored':path.exists()}});continue
   loaded,code=_load_runtime_config_input(pin,rel)
   if code: rows.append({'requirement':req,'state':'UNRESOLVED','code':code});continue
   rows.append({'requirement':req,'state':'VERIFIED','detail':{'action':'materialize','path':str(path),'input_sha256':pin['sha256'],
                'keys':sorted(loaded['environment']),'replaces_existing':path.exists()}})
 return rows

def _readiness(doc,plan,approved_runtime,manifest=None,app_code=None,home=None,app_root=None):
 # 9.5 accounting. Each requirement is VERIFIED, NOT_APPLICABLE (with reason) or
 # UNRESOLVED; a runtime check is PLANNED until the apply run records it. Verified
 # file progress never implies Ready: an unresolved service profile or runtime
 # binding withholds Install regardless of how many files verified.
 rt=approved_runtime if isinstance(approved_runtime,dict) else {}
 reserved={int(p) for p in rt.get('reserved_ports',()) if isinstance(p,int) or str(p).isdigit()}
 approved={r.get('service_id'):r for r in rt.get('services',()) if isinstance(r,dict)}
 rows=[]
 if app_code:rows.append({'requirement':'application_root','state':'UNRESOLVED','code':app_code})
 rows.append({'requirement':'payload_files','state':'VERIFIED' if not app_code else 'UNRESOLVED',
              **({} if not app_code else {'code':'SERVER_PAYLOAD_PLAN_REQUIRES_APPLICATION_ROOT'}),'detail':{'files':len(plan)}})
 for svc in doc['services']:
  sid=svc['service_id'];declared=svc.get('probe');a=approved.get(sid)
  if a is None:
   rows.append({'requirement':'service_profile:'+sid,'state':'UNRESOLVED','code':'SERVER_SERVICE_PROFILE_UNRESOLVED:'+sid,
                'detail':{'declared_probe_port':_port(declared),'approved_profile':None}})
   continue
  ap=a.get('probe')
  if a.get('unit')!=svc['unit'] or (ap is not None and _port(ap) is None):
   rows.append({'requirement':'service_profile:'+sid,'state':'UNRESOLVED','code':'SERVER_SERVICE_PROFILE_MISMATCH:'+sid,
                'detail':{'declared_unit':svc['unit'],'approved_unit':a.get('unit')}})
   continue
  if ap is not None and _port(ap) in reserved:
   rows.append({'requirement':'service_profile:'+sid,'state':'UNRESOLVED','code':'SERVER_SERVICE_PORT_RESERVED:'+sid,
                'detail':{'approved_probe_port':_port(ap)}})
   continue
  rows.append({'requirement':'service_profile:'+sid,'state':'VERIFIED',
               'detail':{'declared_probe_port':_port(declared),'approved_probe_port':_port(ap),'unit':svc['unit']}})
  if manifest is not None and _unit_scope(manifest,svc['unit'])=='application' and not app_code:
   rows.append(_registration_row(sid,svc['unit'],home,app_root))
  rows.extend(_predecessor_rows(sid,ap,approved_runtime))
 # The binding counts only when the persisted receipt reopens through the canonical
 # verifier now (Installer #33): a receipt-shaped object is not a persisted receipt.
 b=rt.get('runtime_binding')
 state,code,detail='UNRESOLVED','SERVER_RUNTIME_BINDING_UNRESOLVED',None
 if isinstance(b,dict) and b.get('receipt_path'):
  try:
   v=verify_dependency_binding_receipt(Path(str(b['receipt_path'])),expected_dependency_id=str(b.get('dependency_id') or ''),
     expected_owner_repo=str(b.get('owner_repo') or ''),expected_generation=str(b.get('accepted_generation') or ''))
   if v.get('state')=='VERIFIED' and v.get('custody_verified') is True:
    state,code,detail='VERIFIED',None,{k:v.get(k) for k in ('dependency_id','owner_repo','accepted_generation')}
   else:code='SERVER_RUNTIME_BINDING_UNVERIFIED'
  except Exception as e:
   code='SERVER_RUNTIME_BINDING_UNVERIFIED';detail={'cause':str(e)[:120]}
 if isinstance(b,dict) and not b.get('receipt_path'):
  na=b.get('not_applicable')
  if isinstance(na,str) and na.strip():
   state,code,detail='NOT_APPLICABLE',None,{'reason':na.strip()[:200]}
  elif b.get('produced_by_install') is True:
   state,code,detail='PLANNED',None,{'produced_by':'install apply, verified before services start'}
 row={'requirement':'runtime_binding','state':state}
 if code:row['code']=code
 if detail:row['detail']=detail
 rows.append(row)
 rows.append({'requirement':'runtime_check','state':'PLANNED'})
 first=next((r['code'] for r in rows if r['state']=='UNRESOLVED'),None)
 return rows,first

def _prepare_loaded_server_package(pkg,home,permissions,approved_runtime=None):
 doc=pkg['document'];manifest=pkg['manifest']
 service_ids=[x['service_id'] for x in doc['services']]
 for sid in service_ids:
  permission_profile.require_capability(permissions,'configure_services',sid)
  permission_profile.require_capability(permissions,'start_services',sid)
  # A service must never be started unless the same reviewed ceiling can stop it.
  permission_profile.require_capability(permissions,'stop_services',sid)
 roots=_roots(home)
 app_root,app_code=_application_root(manifest,approved_runtime)
 plan=[] if app_code else [x.__dict__ for x in plan_install(manifest,pkg['root'],roots,app_root)]
 readiness,first_red=_readiness(doc,plan,approved_runtime,manifest,app_code,home,app_root)
 cfg=_runtime_config_rows(doc,manifest,pkg['root'],home,approved_runtime,app_root)
 if cfg:
  # Settings rows sit before runtime_check; any unresolved one withholds Install.
  at=next((i for i,r in enumerate(readiness) if r['requirement']=='runtime_check'),len(readiness))
  readiness[at:at]=cfg
 # The ten install steps: inline rows are tagged with their step; steps with no inline
 # check run their own module, loaded only now. Missing step input is UNRESOLVED.
 install_steps.tag_inline(readiness)
 rt=approved_runtime if isinstance(approved_runtime,dict) else {}
 at=next((i for i,r in enumerate(readiness) if r['requirement']=='runtime_check'),len(readiness))
 readiness[at:at]=install_steps.step_rows(rt.get('steps') or {},{'home':home,'app_root':app_root})
 steps=install_steps.step_summary(readiness)
 first_red=next((r.get('code') for r in readiness if r['state']=='UNRESOLVED'),None)
 return {
  'schema':PLAN_SCHEMA,
  'package_id':doc['package_id'],'version':doc['version'],'source_ref':doc.get('source_ref'),
  'package_sha256':pkg['package_sha256'],'permission_digest':permissions['permission_digest'],
  'installer_identity':_manifest_identity(manifest),
  'services':doc['services'],'file_plan':plan,
  'payload_files':len(plan),'effect_authorized':False,
  'readiness':readiness,'steps':steps,'install_ready':first_red is None,
  'first_red':first_red,
  'hard':['PACKAGE_PRESENT!=INSTALLED','INSTALL_PLAN!=INSTALL_APPLY',
          'START_ALLOWED!=START_APPROVED','CENTRAL_REQUEST!=LOCAL_AUTHORITY',
          'USER_SERVICE_ONLY','ROLLBACK_REQUIRED'],
 }

def prepare_server_package(package_root,home,permissions,approved_runtime=None):
 return _prepare_loaded_server_package(load_server_package(package_root),home,permissions,approved_runtime)

class _NoProbeRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,req,fp,code,msg,headers,newurl):
  return None

def _probe(url):
 if url is None:return {'state':'NO_PROBE_DECLARED'}
 try:
  parsed=urllib.parse.urlparse(url)
  if parsed.scheme not in ('http','https') or parsed.hostname not in LOOPBACK or parsed.username or parsed.password or parsed.fragment:
   return {'state':'PROBE_NOT_LOOPBACK'}
  # Health qualification is local-only. Disable ambient proxies and redirects so
  # a loopback service cannot turn its probe into external network access.
  opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),_NoProbeRedirect())
  with opener.open(url,timeout=3) as r:
   final=urllib.parse.urlparse(r.geturl())
   if final.scheme not in ('http','https') or final.hostname not in LOOPBACK or final.username or final.password or final.fragment:
    return {'state':'PROBE_REDIRECT_FORBIDDEN','status':getattr(r,'status',None)}
   status=getattr(r,'status',None)
   if not isinstance(status,int) or status<200 or status>=300:
    return {'state':'HTTP_FAIL','status':status}
   body=r.read(4097)
   if len(body)>4096:return {'state':'PROBE_RESPONSE_TOO_LARGE','status':status}
   return {'state':'PASS','status':status}
 except urllib.error.HTTPError as e:
  if 300<=e.code<400:return {'state':'PROBE_REDIRECT_FORBIDDEN','status':e.code}
  return {'state':'HTTP_FAIL','status':e.code}
 except Exception:return {'state':'UNREACHABLE'}

def _reviewed_services(reviewed_plan,permissions):
 if not isinstance(reviewed_plan,dict) or reviewed_plan.get('schema')!=PLAN_SCHEMA:
  raise ValueError('SERVER_PACKAGE_PLAN_SCHEMA_INVALID')
 if reviewed_plan.get('permission_digest')!=permissions.get('permission_digest'):
  raise ValueError('SERVER_PACKAGE_PERMISSION_DIGEST_CHANGED')
 services=reviewed_plan.get('services')
 if not isinstance(services,list) or not services: raise ValueError('SERVER_ROLLBACK_SERVICES_REQUIRED')
 seen=set();seen_units=set()
 for row in services:
  if (not isinstance(row,dict) or not isinstance(row.get('service_id'),str)
      or not isinstance(row.get('unit'),str) or not UNIT.fullmatch(row['unit'])):
   raise ValueError('SERVER_ROLLBACK_SERVICE_IDENTITY_INVALID')
  if row['service_id'] in seen or row['unit'] in seen_units:
   raise ValueError('SERVER_ROLLBACK_SERVICE_IDENTITY_DUPLICATE')
  seen.add(row['service_id']);seen_units.add(row['unit'])
 return services

def _bound_installer_receipt(reviewed_plan,receipt_path):
 path=Path(receipt_path)
 if (not path.is_absolute() or path.is_symlink() or not path.is_file()
     or path.stat().st_nlink!=1 or (path.stat().st_mode & 0o777)!=0o600
     or path.stat().st_uid!=os.getuid()):
  raise ValueError('SERVER_ROLLBACK_RECEIPT_UNTRUSTED')
 try: receipt=json.loads(path.read_bytes())
 except (OSError,ValueError,UnicodeError) as exc: raise ValueError('SERVER_ROLLBACK_RECEIPT_INVALID') from exc
 if receipt.get('schema_version')!=INSTALLER_RECEIPT_SCHEMA or receipt.get('absolute_paths_redacted') is not True:
  raise ValueError('SERVER_ROLLBACK_RECEIPT_INVALID')
 identity=reviewed_plan.get('installer_identity')
 if not isinstance(identity,dict) or set(identity)!={'product_id','profile_id','version','channel','fixture'}:
  raise ValueError('SERVER_ROLLBACK_PLAN_INSTALLER_IDENTITY_INVALID')
 for key in identity:
  if receipt.get(key)!=identity[key]: raise ValueError('SERVER_ROLLBACK_RECEIPT_IDENTITY_MISMATCH:'+key)
 expected=reviewed_plan.get('file_plan');observed=receipt.get('entries')
 if not isinstance(expected,list) or not isinstance(observed,list) or len(expected)!=len(observed):
  raise ValueError('SERVER_ROLLBACK_RECEIPT_PLAN_MISMATCH')
 for plan_item,receipt_item in zip(expected,observed):
  if not isinstance(plan_item,dict) or not isinstance(receipt_item,dict):
   raise ValueError('SERVER_ROLLBACK_RECEIPT_PLAN_MISMATCH')
  for key,value in plan_item.items():
   if receipt_item.get(key)!=value:
    raise ValueError('SERVER_ROLLBACK_RECEIPT_PLAN_MISMATCH:'+str(key))
 return receipt

def _restore_stop_attempts(attempts,permissions):
 failures=[];restored=[]
 for row in reversed(attempts):
  sid=row['service_id'];unit=row['unit'];before=row['before']
  try:
   current=service_profile.observe_user_unit(unit)
   wanted=before.get('active_state')
   if wanted=='active' and current.get('active_state')!='active':
    permission_profile.require_capability(permissions,'start_services',sid)
    r=service_profile._run(['systemctl','--user','start',unit])
    if r.returncode!=0: raise ValueError('SERVER_SERVICE_STOP_COMPENSATION_START_FAILED:'+sid)
    current=service_profile.observe_user_unit(unit)
   elif wanted=='inactive' and current.get('active_state')!='inactive':
    permission_profile.require_capability(permissions,'stop_services',sid)
    r=service_profile._run(['systemctl','--user','stop',unit])
    if r.returncode!=0: raise ValueError('SERVER_SERVICE_STOP_COMPENSATION_STOP_FAILED:'+sid)
    current=service_profile.observe_user_unit(unit)
   if current.get('active_state')!=wanted:
    raise ValueError('SERVER_SERVICE_STOP_COMPENSATION_READBACK_FAILED:'+sid)
   row['compensation']={'state':'RESTORED','after':current};restored.append(row)
  except Exception as exc:
   failures.append((sid,exc))
 if failures:
  raise ValueError('SERVER_SERVICE_STOP_COMPENSATION_UNCERTAIN:'+','.join(x[0] for x in failures)) from failures[0][1]
 return restored

def _stop_services(rows,permissions):
 attempts=[];failures=[]
 for row in reversed(rows):
  sid=row.get('service_id');unit=row.get('unit')
  try:
   permission_profile.require_capability(permissions,'stop_services',sid)
   before=service_profile.observe_user_unit(unit)
   if before.get('observed') is not True or before.get('active_state') not in {'active','inactive'}:
    raise ValueError('SERVER_SERVICE_PRE_ROLLBACK_STATE_UNVERIFIED:'+sid)
   attempt={'service_id':sid,'unit':unit,'before':before,'after':None,'stop_returncode':None}
   attempts.append(attempt)
   r=service_profile._run(['systemctl','--user','stop',unit]);attempt['stop_returncode']=r.returncode
   after=service_profile.observe_user_unit(unit);attempt['after']=after
   if r.returncode!=0: raise ValueError('SERVER_SERVICE_STOP_FAILED:'+sid)
   if after['active_state']!='inactive': raise ValueError('SERVER_SERVICE_STOP_READBACK_FAILED:'+sid)
  except Exception as exc:
   failures.append((str(sid),exc))
 if failures:
  try:_restore_stop_attempts(attempts,permissions)
  except Exception as compensation:
   raise ValueError('SERVER_SERVICE_STOP_PARTIAL_EFFECT_UNCERTAIN') from compensation
  raise ValueError('SERVER_SERVICE_STOP_OR_READBACK_FAILED:'+','.join(x[0] for x in failures)) from failures[0][1]
 return attempts

def _service_unit_plan_action(reviewed_plan,unit):
 file_plan=reviewed_plan.get('file_plan')
 if not isinstance(file_plan,list): raise ValueError('SERVER_ROLLBACK_FILE_PLAN_INVALID')
 target='systemd/user/'+unit
 matches=[row for row in file_plan if isinstance(row,dict)
          and row.get('destination_scope')=='xdg_config' and row.get('destination')==target]
 if len(matches)!=1: raise ValueError('SERVER_ROLLBACK_UNIT_PLAN_NOT_UNIQUE:'+unit)
 action=matches[0].get('action')
 if action not in {'create','backup_replace','noop_same_hash'}:
  raise ValueError('SERVER_ROLLBACK_UNIT_PLAN_ACTION_INVALID:'+unit)
 return action

def _rollback_with_readback(home,permissions,reviewed_plan,services,receipt_path):
 # Receipt identity, unit actions and exact file plan are verified before effects.
 _bound_installer_receipt(reviewed_plan,receipt_path)
 unit_actions={row['unit']:_service_unit_plan_action(reviewed_plan,row['unit']) for row in services}
 stopped=_stop_services(services,permissions)
 rollback(Path(receipt_path),_roots(home))
 r=service_profile._run(['systemctl','--user','daemon-reload'])
 if r.returncode!=0: raise ValueError('SYSTEMD_USER_DAEMON_RELOAD_FAILED')
 for row in stopped:
  sid=row['service_id'];unit=row['unit'];action=unit_actions[unit]
  restore_active=row['before']['active_state']=='active' and action!='create'
  if restore_active:
   permission_profile.require_capability(permissions,'start_services',sid)
   r=service_profile._run(['systemctl','--user','start',unit])
   if r.returncode!=0: raise ValueError('SERVER_SERVICE_ROLLBACK_RESTART_FAILED:'+sid)
  final=service_profile.observe_user_unit(unit)
  expected='active' if restore_active else 'inactive'
  if action!='create' and final.get('observed') is not True:
   raise ValueError('SERVER_SERVICE_ROLLBACK_UNIT_NOT_OBSERVED:'+sid)
  if final.get('active_state')!=expected:
   raise ValueError('SERVER_SERVICE_ROLLBACK_READBACK_FAILED:'+sid)
  row['unit_plan_action']=action
  row['restored_previous_active_state']=restore_active
  row['final']=final
 return stopped

def apply_server_package(package_root,home,permissions,reviewed_plan,receipt_path,approved,approved_runtime=None):
 if approved is not True: raise ValueError('EXPLICIT_SERVER_PACKAGE_APPROVAL_REQUIRED')
 # Load once, compile the review from that exact object, and apply the same
 # manifest/payload identity. A second package read cannot replace reviewed bytes.
 if not isinstance(reviewed_plan,dict) or reviewed_plan.get('install_ready') is not True or reviewed_plan.get('first_red') is not None:
  raise ValueError('SERVER_INSTALL_WITHHELD:'+str((reviewed_plan or {}).get('first_red') if isinstance(reviewed_plan,dict) else 'PLAN_INVALID'))
 pkg=load_server_package(package_root)
 live=_prepare_loaded_server_package(pkg,home,permissions,approved_runtime)
 if live!=reviewed_plan: raise ValueError('SERVER_PACKAGE_PLAN_CHANGED_SINCE_REVIEW')
 services=_reviewed_services(live,permissions)
 app_root=_application_root(pkg['manifest'],approved_runtime)[0]
 apply_install(pkg['manifest'],pkg['root'],Path(receipt_path),_roots(home),application_root=app_root)
 started=[];linked=[];stopped_predecessors=[];written=[]
 try:
  _bound_installer_receipt(live,receipt_path)
  for r in live['readiness']:
   d=r.get('detail') or {}
   if r['requirement'].startswith('service_registration:') and d.get('action')=='create_link':
    link=Path(d['link']);link.parent.mkdir(parents=True,exist_ok=True)
    os.symlink(d['target'],link);linked.append(link)
    if os.readlink(link)!=d['target']: raise ValueError('SERVER_UNIT_REGISTRATION_READBACK_FAILED')
  _write_runtime_config(live,approved_runtime,home,written)
  r=service_profile._run(['systemctl','--user','daemon-reload'])
  if r.returncode!=0: raise ValueError('SYSTEMD_USER_DAEMON_RELOAD_FAILED')
  for pr in _predecessors(approved_runtime):
   permission_profile.require_capability(permissions,'stop_services',pr['service_id'])
   before=service_profile.observe_user_unit(pr['unit'])
   stopped_predecessors.append({**pr,'before':before})
   if before['active_state']=='active':
    r=service_profile._run(['systemctl','--user','stop',pr['unit']])
    if r.returncode!=0 or service_profile.observe_user_unit(pr['unit'])['active_state']=='active':
     raise ValueError('SERVER_PREDECESSOR_STOP_FAILED:'+pr['unit'])
  for row in services:
   sid=row['service_id'];unit=row['unit']
   permission_profile.require_capability(permissions,'start_services',sid)
   before=service_profile.observe_user_unit(unit)
   attempt={'service_id':sid,'unit':unit,'before':before,'after':None,'probe':None}
   # Once a start command is issued, the unit belongs to rollback custody even
   # when the command or immediate active-state readback reports failure.
   started.append(attempt)
   r=service_profile._run(['systemctl','--user','start',unit])
   if r.returncode!=0: raise ValueError('SERVER_SERVICE_START_FAILED:'+sid)
   after=service_profile.observe_user_unit(unit);attempt['after']=after
   if after['active_state']!='active': raise ValueError('SERVER_SERVICE_ACTIVE_READBACK_FAILED:'+sid)
   probe=_probe(row.get('probe'));attempt['probe']=probe
   if row.get('required',True) is not False and row.get('probe') and probe['state']!='PASS':
    raise ValueError('SERVER_SERVICE_PROBE_FAILED:'+sid)
  return {'schema':'xiio.hex.server-package-effect/v1','state':'INSTALLED_STARTED_READBACK_VERIFIED',
          'package_id':live['package_id'],'package_sha256':live['package_sha256'],
          'installer_identity':live['installer_identity'],
          'permission_digest':permissions['permission_digest'],'services':started,
          'registered_links':[str(x) for x in linked],'runtime_config':[{'path':str(w['path']),'sha256':w['after_sha256']} for w in written],'stopped_predecessors':stopped_predecessors,
          'installer_receipt':str(receipt_path),'effect_authorized':True}
 except Exception:
  try:
   _rollback_with_readback(home,permissions,live,started,receipt_path)
   _restore_runtime_config(written)
   _restore_registration_and_predecessors(linked,stopped_predecessors,permissions)
  except Exception as rb:
   raise ValueError('SERVER_PACKAGE_APPLY_FAILED_ROLLBACK_UNCERTAIN') from rb
  raise

def _write_private_bytes(path,data):
 path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
 tmp=path.with_name('.'+path.name+'.hex-tmp');tmp.write_bytes(data);os.chmod(tmp,0o600);os.replace(tmp,path)
 if path.read_bytes()!=data: raise ValueError('SERVER_RUNTIME_CONFIG_READBACK_MISMATCH')

def _write_runtime_config(live,approved_runtime,home,written):
 from xiio_installer.runtime_profile import load_runtime_profile
 from xiio_installer.runtime_config import materialize_runtime_config
 rt=approved_runtime if isinstance(approved_runtime,dict) else {}
 pins={r.get('destination'):r for r in (rt.get('runtime_config') or []) if isinstance(r,dict)}
 bridge=_app_root_env(rt);app_root=rt.get('application_root')
 for r in live['readiness']:
  d=r.get('detail') or {}
  if not r['requirement'].startswith('runtime_config:') or d.get('action') not in ('create_bridge','replace_bridge','materialize'): continue
  rel=r['requirement'].split(':',1)[1];path=Path(home)/'.config'/rel
  before=path.read_bytes() if path.is_file() and not path.is_symlink() else None
  rec={'path':path,'before':before,'after_sha256':None};written.append(rec)
  if d['action'] in ('create_bridge','replace_bridge'):
   if d['action']=='create_bridge' and before is not None: raise ValueError('SERVER_APPLICATION_ROOT_ENV_APPEARED:'+rel)
   if d['action']=='replace_bridge' and (before is None or hashlib.sha256(before).hexdigest()!=d['existing_sha256']):
    raise ValueError('SERVER_APPLICATION_ROOT_ENV_CHANGED_SINCE_REVIEW:'+rel)
   data=('%s=%s\n'%(bridge['key'],app_root)).encode()
   if hashlib.sha256(data).hexdigest()!=d['line_sha256']: raise ValueError('SERVER_APPLICATION_ROOT_ENV_CHANGED_SINCE_REVIEW')
   _write_private_bytes(path,data)
  else:
   loaded,code=_load_runtime_config_input(pins.get(rel) or {},rel)
   if code: raise ValueError(code)
   materialize_runtime_config(loaded['profile'],bindings=loaded['environment'],destination=rel,
                              grants=loaded['grants'],xdg_config_home=Path(home)/'.config')
  rec['after_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()

def _restore_runtime_config(written):
 # Restore exactly what was there before; remove only what this install created and
 # only while it still holds the bytes this install wrote.
 for rec in reversed(written):
  path=rec['path']
  if rec['before'] is not None: _write_private_bytes(path,rec['before'])
  elif path.is_file() and rec['after_sha256'] and hashlib.sha256(path.read_bytes()).hexdigest()==rec['after_sha256']: path.unlink()

def _restore_registration_and_predecessors(linked,stopped_predecessors,permissions):
 for link in linked:
  if link.is_symlink(): link.unlink()
 if linked:
  r=service_profile._run(['systemctl','--user','daemon-reload'])
  if r.returncode!=0: raise ValueError('SYSTEMD_USER_DAEMON_RELOAD_FAILED')
 for pr in stopped_predecessors:
  if pr['before']['active_state']!='active': continue
  permission_profile.require_capability(permissions,'start_services',pr['service_id'])
  r=service_profile._run(['systemctl','--user','start',pr['unit']])
  if r.returncode!=0: raise ValueError('SERVER_PREDECESSOR_RESTORE_FAILED:'+pr['unit'])
  if service_profile.observe_user_unit(pr['unit'])['active_state']!='active':
   raise ValueError('SERVER_PREDECESSOR_RESTORE_READBACK_FAILED:'+pr['unit'])

def rollback_server_package(home,permissions,reviewed_plan,receipt_path,approved):
 if approved is not True: raise ValueError('EXPLICIT_SERVER_ROLLBACK_APPROVAL_REQUIRED')
 services=_reviewed_services(reviewed_plan,permissions)
 try:
  stopped=_rollback_with_readback(home,permissions,reviewed_plan,services,receipt_path)
 except Exception as exc:
  raise ValueError('SERVER_PACKAGE_ROLLBACK_FAILED_OR_UNVERIFIED') from exc
 return {'schema':'xiio.hex.server-package-effect/v1','state':'ROLLED_BACK_READBACK_VERIFIED',
         'package_id':reviewed_plan.get('package_id'),'installer_identity':reviewed_plan.get('installer_identity'),
         'permission_digest':permissions['permission_digest'],'services':stopped,'effect_authorized':True}
