"""Step 2: every pin is an accepted generation: its commit is on the owner's accepted ref."""
from __future__ import annotations
import subprocess

def check(value, context):
    if not isinstance(value, list) or not value:
        return [{'requirement': 'accepted_pins', 'state': 'UNRESOLVED', 'code': 'SERVER_ACCEPTED_PINS_UNDECLARED'}]
    rows = []
    for pin in value:
        name = str((pin or {}).get('name') or (pin or {}).get('commit') or '?')
        req = 'accepted_pins:' + name
        repo, commit, ref = (pin or {}).get('repo_dir'), (pin or {}).get('commit'), (pin or {}).get('accepted_ref')
        if not (repo and commit and ref):
            rows.append({'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_ACCEPTED_PIN_INCOMPLETE:' + name}); continue
        r = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', str(commit), str(ref)],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            rows.append({'requirement': req, 'state': 'VERIFIED', 'detail': {'commit': commit, 'accepted_ref': ref}})
        else:
            rows.append({'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_ACCEPTED_PIN_NOT_ON_ACCEPTED_REF:' + name,
                         'detail': {'commit': commit, 'accepted_ref': ref}})
    return rows
