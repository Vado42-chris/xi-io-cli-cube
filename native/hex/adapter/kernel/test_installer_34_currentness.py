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
 kernel=ADOPTION["kernel"]
 assert kernel["ref"]=="85f606daa804c2d6d47014b6446f52eac7d8bf11"
 assert kernel["owner_pr"]==55
 assert kernel["acceptance_state"]=="ACCEPTED_MAIN"
 expected=kernel["files_unchanged_git_blob"]
 assert set(expected)=={p.name for p in KERNEL.glob("*.py")}
 for name,blob in expected.items():
  assert git_blob(KERNEL/name)==blob, name
 assert OWNER_SOURCES["owner_repository"]==kernel["repository"]
 for name,row in OWNER_SOURCES["files"].items():
  assert row["installer_generation"]==kernel["ref"], name
  assert row["git_blob"]==expected[name], name
  assert hashlib.sha256((KERNEL/name).read_bytes()).hexdigest()==row["sha256"], name
 private=OWNER_SOURCES["files"]["private_acquisition.py"]
 assert private["corroborating_owner_pr"]==59
 assert private["corroborating_owner_merge"]=="547d8718b8208dddab882e440bb68709ada76493"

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

 def test_corroboration_cannot_replace_whole_kernel_pin(self):
  row=OWNER_SOURCES["files"]["private_acquisition.py"]
  with patch.dict(row,installer_generation=row["corroborating_owner_merge"]):
   with self.assertRaises(AssertionError): test_latest_installer_custody_and_currentness_are_pinned()
 def test_changed_module_sha256_refuses(self):
  with patch.dict(OWNER_SOURCES["files"]["private_acquisition.py"],sha256="0"*64):
   with self.assertRaises(AssertionError): test_latest_installer_custody_and_currentness_are_pinned()

if __name__=="__main__":
 unittest.main()
