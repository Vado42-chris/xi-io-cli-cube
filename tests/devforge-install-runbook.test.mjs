// The DevForge install runbook is executable data, not prose: every step names its
// tool, pass receipt, owner and stop rule; every code it names has one plain meaning;
// and every refusal code HEX's server plan can emit is registered with a meaning, so a
// new code shipped without an explanation fails here.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const root = new URL('../', import.meta.url);
const read = (p) => fs.readFileSync(new URL(p, root), 'utf8');
const steps = JSON.parse(read('docs/devforge-install/steps.json'));
const codes = JSON.parse(read('docs/devforge-install/codes.json'));
const byCode = new Map(codes.codes.map((c) => [c.code, c]));

test('plan is steps 1..10, then the 9.5 gate, then execute 10..1 and rollback', () => {
  assert.deepEqual(steps.plan.map((s) => s.step), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
  assert.equal(steps.gate.step, 9.5);
  assert.deepEqual(steps.execute.map((s) => s.order), [10, 9, 8, 7, 6, 5, 4, 3, 2, 1]);
  assert.ok(steps.rollback.actions.length > 0);
});

test('every plan step and the gate are complete', () => {
  for (const s of [...steps.plan, steps.gate]) {
    for (const field of ['name', 'purpose', 'tool', 'pass_receipt', 'owner', 'stop_rule']) {
      assert.ok(typeof s[field] === 'string' && s[field].trim().length > 0, `step ${s.step} missing ${field}`);
    }
    assert.ok(Array.isArray(s.refusal_codes) && Array.isArray(s.product_inputs), `step ${s.step} lists`);
  }
});

test('every code the runbook names has a plain meaning', () => {
  const named = new Set([
    ...steps.plan.flatMap((s) => s.refusal_codes),
    ...steps.gate.refusal_codes,
    ...steps.execute.flatMap((s) => s.codes),
    ...steps.rollback.codes,
  ]);
  for (const code of named) {
    const c = byCode.get(code);
    assert.ok(c, `no meaning registered for ${code}`);
    for (const f of ['owner', 'what_happened', 'what_changed', 'what_next']) {
      assert.ok(typeof c[f] === 'string' && c[f].trim().length > 0, `${code} missing ${f}`);
    }
    assert.ok(!c.what_happened.includes(code), `${code}: the meaning must not just repeat the code`);
  }
});

test('every refusal code HEX server plan emits is registered with a meaning', () => {
  const stepDir = 'native/hex/adapter/install_steps/';
  const sources = ['native/hex/adapter/server_profile_core.py', 'native/hex/adapter/server_profile_binding.py',
    ...fs.readdirSync(new URL(stepDir, root)).filter((f) => f.endsWith('.py')).map((f) => stepDir + f)];
  const emitted = new Set();
  for (const s of sources) {
    for (const m of read(s).matchAll(/['"]((?:SERVER|SYSTEMD)_[A-Z0-9_]+)/g)) emitted.add(m[1]);
  }
  // Codes that predate the runbook and are tracked as known gaps, not silently passed.
  const known = new Set(JSON.parse(read('docs/devforge-install/unexplained-baseline.json')).codes);
  const missing = [...emitted].filter((c) => !byCode.has(c) && !known.has(c)).sort();
  assert.deepEqual(missing, [], 'new HEX server codes need a meaning in codes.json');
  const stale = [...known].filter((c) => byCode.has(c) || !emitted.has(c));
  assert.deepEqual(stale, [], 'baseline lists a code that is now explained or no longer emitted: remove it');
});

test('RUNBOOK.md is generated from the registry and current', async () => {
  const { execFileSync } = await import('node:child_process');
  const out = execFileSync(process.execPath, [new URL('../docs/devforge-install/render-runbook.mjs', import.meta.url).pathname, '--check'], { encoding: 'utf8' });
  assert.match(out, /RUNBOOK_CURRENT/);
});
