"""The ten DevForge install steps as predefined modules (docs/devforge-install/steps.json).

Each step is one module, imported only when its step runs, and every row it emits
names its step, its module and the module's sha256, so a receipt shows exactly
which code judged it. Steps the server plan already accounts for inline are tagged
by requirement; steps with no inline check (1, 2, 3, 6, 9) run their own module.
A step with no input and no not_applicable reason is UNRESOLVED: silence never
counts as verified.
"""
from __future__ import annotations
import hashlib, importlib
from pathlib import Path

STEP_NAMES = {1: 'devforge_target', 2: 'accepted_pins', 3: 'artifact', 4: 'payload_plan',
              5: 'dependencies', 6: 'product_binding', 7: 'settings', 8: 'service',
              9: 'data_authority', 10: 'runtime_check_and_rollback'}
# Steps checked by their own module (lazy). The rest are checked inline by the plan.
STEP_MODULES = {1: 'step01_devforge_target', 2: 'step02_accepted_pins', 3: 'step03_artifact',
                6: 'step06_product_binding', 9: 'step09_data_authority'}
# Inline readiness requirement (prefix before ':') -> step.
REQUIREMENT_STEP = {'application_root': 4, 'payload_files': 4, 'runtime_binding': 5,
                    'runtime_config': 7, 'service_profile': 8, 'service_registration': 8,
                    'predecessor': 8, 'probe_port': 8, 'runtime_check': 10}

def module_identity(name: str) -> dict:
    p = Path(__file__).with_name(name + '.py')
    return {'module': name, 'module_sha256': hashlib.sha256(p.read_bytes()).hexdigest()}

def load_step(step: int):
    """Import the module for one step, only when that step runs."""
    name = STEP_MODULES.get(step)
    if name is None:
        raise KeyError('SERVER_STEP_MODULE_UNDEFINED:%s' % step)
    return importlib.import_module(__name__ + '.' + name)

def step_of(requirement: str):
    return REQUIREMENT_STEP.get(str(requirement).split(':', 1)[0])

def run_step(step: int, inputs: dict, context: dict) -> list:
    key = STEP_NAMES[step]
    ident = module_identity(STEP_MODULES[step])
    value = (inputs or {}).get(key)
    if isinstance(value, dict) and isinstance(value.get('not_applicable'), str) and value['not_applicable'].strip():
        rows = [{'requirement': key, 'state': 'NOT_APPLICABLE', 'detail': {'reason': value['not_applicable'].strip()[:200]}}]
    elif value is None:
        rows = [{'requirement': key, 'state': 'UNRESOLVED', 'code': 'SERVER_STEP_INPUT_MISSING:' + key}]
    else:
        try:
            rows = load_step(step).check(value, context)
        except Exception as e:  # a crashing check never verifies
            rows = [{'requirement': key, 'state': 'UNRESOLVED', 'code': 'SERVER_STEP_CHECK_FAILED:' + key,
                     'detail': {'cause': str(e)[:160]}}]
    for r in rows:
        r['step'] = step
        r.update(ident)
    return rows

def step_rows(inputs: dict, context: dict) -> list:
    rows = []
    for step in sorted(STEP_MODULES):
        rows.extend(run_step(step, inputs, context))
    return rows

def tag_inline(rows: list) -> list:
    for r in rows:
        s = step_of(r.get('requirement', ''))
        if s is not None:
            r.setdefault('step', s)
    return rows

def step_summary(rows: list) -> list:
    """One line per step: worst state of its rows. A step with no row is UNRESOLVED."""
    rank = {'UNRESOLVED': 3, 'PLANNED': 2, 'VERIFIED': 1, 'NOT_APPLICABLE': 0}
    out = []
    for step, name in STEP_NAMES.items():
        mine = [r for r in rows if r.get('step') == step]
        if not mine:
            out.append({'step': step, 'name': name, 'state': 'UNRESOLVED', 'code': 'SERVER_STEP_NOT_ACCOUNTED:' + name})
            continue
        worst = max(mine, key=lambda r: rank.get(r['state'], 3))
        line = {'step': step, 'name': name, 'state': worst['state']}
        if worst.get('code'):
            line['code'] = worst['code']
        out.append(line)
    return out
