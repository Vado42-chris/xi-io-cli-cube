import hashlib,json,unittest
from unittest.mock import patch
from pathlib import Path
ROOT=Path(__file__).resolve().parent
KERNEL=ROOT/"xiio_installer"
ADOPTION=json.loads((ROOT.parent.parent/"SOURCE-ADOPTION.json").read_text())
OWNER_SOURCES=json.loads((ROOT/"installer-owner-sources.json").read_text())
def git_blob(path:Path)->str:
 data=path.read_bytes();return hashlib.sha1(f"blob {len(data)}\0".encode()+data).hexdigest()

def test_latest_installer_custody_and_currentness_are_pinned():
 assert ADOPTION["kernel"]["ref"]=="7768544865e6429c10da32153b41a22d7dfabefe"
 assert ADOPTION["kernel"]["owner_pr"]==51
 assert ADOPTION["kernel"]["acceptance_state"]=="ACCEPTED_MAIN"
 expected=ADOPTION["kernel"]["files_unchanged_git_blob"]
 selective=set(OWNER_SOURCES["files"])
 for name in ["cli.py","dependency_binding.py","runtime_profile.py","runtime_binding.py","runtime_activation.py","running_generation.py","dependency_receipt_verification.py"]:
  if name in selective:
   assert git_blob(KERNEL/name)==OWNER_SOURCES["files"][name]["git_blob"]
  else:
   assert git_blob(KERNEL/name)==expected[name]
 for name,row in OWNER_SOURCES["files"].items():
  assert git_blob(KERNEL/name)==row["git_blob"]
 private=OWNER_SOURCES["files"]["private_acquisition.py"]
 assert private["owner_pr"]==59
 assert private["owner_merge"]=="547d8718b8208dddab882e440bb68709ada76493"
 assert private["installer_generation"]==private["owner_merge"]

def test_runtime_binding_consumes_persisted_verifier_and_activation_requires_component_generation():
 binding=(KERNEL/"runtime_binding.py").read_text();activation=(KERNEL/"runtime_activation.py").read_text();profile=(KERNEL/"runtime_profile.py").read_text();dependency=(KERNEL/"dependency_binding.py").read_text();cli=(KERNEL/"cli.py").read_text()
 assert "verify_dependency_binding_receipt" in binding
 assert "RUNTIME_BINDING_RECEIPT_UNVERIFIED" in binding
 assert "verify_running_generation" in activation
 assert "verify_dependency_binding_receipt" in activation
 assert "RUNTIME_DEPENDENCY_BINDING_UNVERIFIED" in activation
 assert "xiio.installer-dependency-descriptor/v1" in dependency
 assert "--descriptor" in cli
 assert "sha256_file(target) != expected.sha256" in dependency
 assert "target.stat().st_mode & 0o777" in dependency
 assert "service.declared_generation or profile.generation" in activation
 assert '"profile_generation":profile.generation' in activation
 assert '"declared_component_generation":service.declared_generation or profile.generation' in activation
 assert "declared_generation:str|None" in profile
 assert 'row.get("declared_generation")' in profile

class AcceptedInstallerCurrentnessTests(unittest.TestCase):
 def test_accepted_installer_custody(self): test_latest_installer_custody_and_currentness_are_pinned()
 def test_runtime_binding_consumer(self): test_runtime_binding_consumes_persisted_verifier_and_activation_requires_component_generation()
 def test_predecessor_pin_is_not_current(self):
  with patch.dict(ADOPTION["kernel"],ref="6567f0b135d7a08971c6fa48fde1c6045dc037d1"):
   with self.assertRaises(AssertionError): test_latest_installer_custody_and_currentness_are_pinned()
 def test_changed_embedded_bytes_refuse(self):
  with patch(__name__+".git_blob",return_value="0"*40):
   with self.assertRaises(AssertionError): test_latest_installer_custody_and_currentness_are_pinned()

if __name__=="__main__": unittest.main()
