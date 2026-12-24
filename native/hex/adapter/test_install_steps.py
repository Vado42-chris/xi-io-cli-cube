import hashlib, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_steps  # noqa: E402

REPO = Path(__file__).resolve().parents[3]


def _mountinfo(tmp, mount, fstype='ext4', opts='rw,relatime'):
    p = Path(tmp) / 'mountinfo'
    p.write_text('22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n'
                 f'90 22 7:0 / {mount} {opts} shared:9 - {fstype} /dev/loop0 rw\n')
    return str(p)


class StepRegistryTests(unittest.TestCase):
    def test_every_step_is_accounted_inline_or_by_its_own_module(self):
        inline = set(install_steps.REQUIREMENT_STEP.values())
        self.assertEqual(inline | set(install_steps.STEP_MODULES), set(range(1, 11)))
        self.assertFalse(inline & set(install_steps.STEP_MODULES), 'a step is checked twice')
        for name in install_steps.STEP_MODULES.values():
            self.assertTrue((Path(install_steps.__file__).parent / (name + '.py')).is_file(), name)

    def test_names_match_the_runbook_registry(self):
        steps = json.loads((REPO / 'docs/devforge-install/steps.json').read_text())
        for s in steps['plan']:
            self.assertEqual(s.get('module_step'), install_steps.STEP_NAMES[s['step']], s['step'])

    def test_step_modules_load_only_when_their_step_runs(self):
        code = ('import sys; sys.path.insert(0, %r); import install_steps as s; '
                'before=[m for m in sys.modules if m.startswith("install_steps.")]; '
                's.run_step(9, {"data_authority": [{"store": "x", "requires": "provider", "approved_provider": "p", "binding_ref": "b"}]}, {}); '
                'after=sorted(m for m in sys.modules if m.startswith("install_steps.")); print(before, after)'
                % str(Path(install_steps.__file__).parent.parent))
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "[] ['install_steps.step09_data_authority']")

    def test_rows_name_their_step_module_and_its_hash(self):
        rows = install_steps.run_step(3, {'artifact': {'not_applicable': 'n/a for test'}}, {})
        p = Path(install_steps.__file__).with_name('step03_artifact.py')
        self.assertEqual((rows[0]['step'], rows[0]['module'], rows[0]['module_sha256']),
                         (3, 'step03_artifact', hashlib.sha256(p.read_bytes()).hexdigest()))

    def test_missing_input_is_unresolved_and_blank_reason_is_not_na(self):
        self.assertEqual(install_steps.run_step(1, {}, {})[0]['code'], 'SERVER_STEP_INPUT_MISSING:devforge_target')
        r = install_steps.run_step(1, {'devforge_target': {'not_applicable': '  '}}, {})[0]
        self.assertEqual(r['state'], 'UNRESOLVED')

    def test_a_crashing_check_never_verifies(self):
        r = install_steps.run_step(2, {'accepted_pins': 'not-a-list-but-truthy'}, {})[0]
        self.assertEqual(r['state'], 'UNRESOLVED')

    def test_summary_marks_a_step_without_rows_unresolved(self):
        s = install_steps.step_summary([{'requirement': 'payload_files', 'state': 'VERIFIED', 'step': 4}])
        self.assertEqual([x['state'] for x in s if x['step'] == 4], ['VERIFIED'])
        self.assertEqual([x['code'] for x in s if x['step'] == 1], ['SERVER_STEP_NOT_ACCOUNTED:devforge_target'])


class StepChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.mount = os.path.realpath(self.tmp.name) + '/cube'
        Path(self.mount, 'home').mkdir(parents=True)

    def _target(self, fstype='ext4', opts='rw,relatime', home=None):
        ctx = {'home': home or self.mount + '/home', 'mountinfo': _mountinfo(self.tmp.name, self.mount, fstype, opts)}
        return install_steps.run_step(1, {'devforge_target': {'mount': self.mount}}, ctx)[0]

    def test_application_root_is_checked_instead_of_home_when_present(self):
        ctx = {'home': self.tmp.name, 'app_root': self.mount + '/home', 'mountinfo': _mountinfo(self.tmp.name, self.mount)}
        r = install_steps.run_step(1, {'devforge_target': {'mount': self.mount}}, ctx)
        self.assertEqual([(x['requirement'], x['state']) for x in r], [('devforge_target:application_root', 'VERIFIED')])

    def test_devforge_target(self):
        self.assertEqual(self._target()['state'], 'VERIFIED')
        self.assertEqual(self._target(fstype='fuseblk')['code'], 'SERVER_DEVFORGE_TARGET_FSTYPE_MISMATCH:home')
        self.assertEqual(self._target(opts='ro,relatime')['code'], 'SERVER_DEVFORGE_TARGET_READ_ONLY:home')
        self.assertEqual(self._target(home=self.tmp.name)['code'], 'SERVER_DEVFORGE_TARGET_OUTSIDE_MOUNT:home')

    def test_artifact_digest(self):
        f = Path(self.tmp.name, 'a.tar.gz'); f.write_bytes(b'bytes')
        good = hashlib.sha256(b'bytes').hexdigest()
        run = lambda sha: install_steps.run_step(3, {'artifact': {'path': str(f), 'sha256': sha}}, {})[0]
        self.assertEqual(run(good)['state'], 'VERIFIED')
        self.assertEqual(run('0' * 64)['code'], 'SERVER_ARTIFACT_DIGEST_MISMATCH')

    def test_accepted_pins_require_the_commit_on_the_accepted_ref(self):
        g = Path(self.tmp.name, 'repo'); g.mkdir()
        git = lambda *a: subprocess.run(['git', '-C', str(g), '-c', 'user.name=t', '-c', 'user.email=t@t', *a],
                                        capture_output=True, text=True, check=True).stdout.strip()
        git('init', '-q', '-b', 'main'); git('commit', '-q', '--allow-empty', '-m', 'a')
        on_main = git('rev-parse', 'HEAD')
        git('checkout', '-q', '-b', 'draft'); git('commit', '-q', '--allow-empty', '-m', 'b')
        draft = git('rev-parse', 'HEAD')
        pin = lambda c: {'name': 'p', 'repo_dir': str(g), 'commit': c, 'accepted_ref': 'main'}
        self.assertEqual(install_steps.run_step(2, {'accepted_pins': [pin(on_main)]}, {})[0]['state'], 'VERIFIED')
        self.assertEqual(install_steps.run_step(2, {'accepted_pins': [pin(draft)]}, {})[0]['code'],
                         'SERVER_ACCEPTED_PIN_NOT_ON_ACCEPTED_REF:p')

    def test_data_authority_refuses_a_local_store_where_the_provider_is_remote(self):
        # SAM_LAW 2a632992: structured records require a local SQLite file; matter data stays on Aries.
        stores = [{'store': 'structured_record', 'requires': 'local_file', 'approved_provider': 'aries-dataforge'}]
        r = install_steps.run_step(9, {'data_authority': stores}, {})[0]
        self.assertEqual(r['code'], 'SERVER_DATA_AUTHORITY_LOCAL_STORE_FORBIDDEN:structured_record')
        ok = [{'store': 'structured_record', 'requires': 'provider', 'approved_provider': 'aries-dataforge', 'binding_ref': 'b1'}]
        self.assertEqual(install_steps.run_step(9, {'data_authority': ok}, {})[0]['state'], 'VERIFIED')
        nob = [{'store': 's', 'requires': 'provider', 'approved_provider': 'p'}]
        self.assertEqual(install_steps.run_step(9, {'data_authority': nob}, {})[0]['code'], 'SERVER_DATA_AUTHORITY_BINDING_MISSING:s')


if __name__ == '__main__':
    unittest.main()
