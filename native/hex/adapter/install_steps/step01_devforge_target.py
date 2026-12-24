"""Step 1: the install lands only on the registered DevForge mount (ext4, read-write)."""
from __future__ import annotations
import os
from pathlib import Path

def _mounts(mountinfo):
    out = []
    for line in Path(mountinfo).read_text().splitlines():
        left, _, right = line.partition(' - ')
        f = left.split(); r = right.split()
        if len(f) >= 6 and r:
            out.append({'mount': f[4].replace('\\040', ' '), 'options': f[5].split(','), 'fstype': r[0]})
    return out

def check(value, context):
    req = 'devforge_target'
    mount = value.get('mount') if isinstance(value, dict) else None
    if not isinstance(mount, str) or not os.path.isabs(mount):
        return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_DEVFORGE_TARGET_UNDECLARED'}]
    mounts = _mounts(context.get('mountinfo', '/proc/self/mountinfo'))
    rows = []
    # The application root holds the installed product; only when there is none does the
    # home-scoped payload itself have to be on DevForge. Unit registrations live in home.
    app_root = context.get('app_root')
    for label, p in ((('application_root', app_root),) if app_root else (('home', context.get('home')),)):
        if not p:
            continue
        real = os.path.realpath(str(p))
        if not (real == mount or real.startswith(mount.rstrip('/') + '/')):
            rows.append({'requirement': req + ':' + label, 'state': 'UNRESOLVED', 'code': 'SERVER_DEVFORGE_TARGET_OUTSIDE_MOUNT:' + label,
                         'detail': {'path': real, 'mount': mount}})
            continue
        top = max((m for m in mounts if real == m['mount'] or real.startswith(m['mount'].rstrip('/') + '/')),
                  key=lambda m: len(m['mount']), default=None)
        if top is None or top['mount'] != mount:
            code = 'SERVER_DEVFORGE_TARGET_NOT_MOUNTED'
        elif top['fstype'] != value.get('fstype', 'ext4'):
            code = 'SERVER_DEVFORGE_TARGET_FSTYPE_MISMATCH'
        elif 'rw' not in top['options']:
            code = 'SERVER_DEVFORGE_TARGET_READ_ONLY'
        else:
            code = None
        row = {'requirement': req + ':' + label, 'state': 'UNRESOLVED' if code else 'VERIFIED',
               'detail': {'path': real, 'mount': top['mount'] if top else None, 'fstype': top['fstype'] if top else None}}
        if code:
            row['code'] = code + ':' + label
        rows.append(row)
    return rows or [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_DEVFORGE_TARGET_NO_INSTALL_ROOT'}]
