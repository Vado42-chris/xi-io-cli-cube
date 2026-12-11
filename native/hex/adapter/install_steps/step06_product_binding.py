"""Step 6: the product's own binding receipt reopens through the canonical verifier now."""
from __future__ import annotations
from pathlib import Path
from xiio_installer.dependency_receipt_verification import verify_dependency_binding_receipt

def check(value, context):
    req = 'product_binding'
    b = value if isinstance(value, dict) else {}
    if not b.get('receipt_path'):
        return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_PRODUCT_BINDING_UNDECLARED'}]
    try:
        v = verify_dependency_binding_receipt(Path(str(b['receipt_path'])), expected_dependency_id=str(b.get('dependency_id') or ''),
                                              expected_owner_repo=str(b.get('owner_repo') or ''),
                                              expected_generation=str(b.get('accepted_generation') or ''))
    except Exception as e:
        return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_PRODUCT_BINDING_UNVERIFIED', 'detail': {'cause': str(e)[:120]}}]
    if v.get('state') == 'VERIFIED' and v.get('custody_verified') is True:
        return [{'requirement': req, 'state': 'VERIFIED', 'detail': {k: v.get(k) for k in ('dependency_id', 'owner_repo', 'accepted_generation')}}]
    return [{'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_PRODUCT_BINDING_UNVERIFIED'}]
