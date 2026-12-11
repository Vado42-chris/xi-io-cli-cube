"""Step 3: the downloaded artifact's bytes match the published digest, computed here."""
from __future__ import annotations
import hashlib
from pathlib import Path

def check(value, context):
    req = 'artifact'
    path, want = (value or {}).get('path'), str((value or {}).get('sha256') or '').lower()
    if not path or len(want) != 64:
        return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_ARTIFACT_UNDECLARED'}]
    p = Path(path)
    if not p.is_file():
        return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_ARTIFACT_MISSING'}]
    h = hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    got = h.hexdigest()
    if got != want:
        return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_ARTIFACT_DIGEST_MISMATCH', 'detail': {'expected': want, 'observed': got}}]
    return [{'requirement': req, 'state': 'VERIFIED', 'detail': {'sha256': got}}]
