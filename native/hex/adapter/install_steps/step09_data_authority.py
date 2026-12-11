"""Step 9: every store the product opens is bound to the approved provider for that data.

Input: a list of the product's required stores, each
  {store, requires: 'local_file'|'provider', approved_provider: 'local'|<provider ref>, binding_ref}.
A store that requires a local file where the approved provider is not local is refused:
no placeholder store, no second authoritative store.
"""
from __future__ import annotations

def check(value, context):
    if not isinstance(value, list) or not value:
        return [{'requirement': 'data_authority', 'state': 'UNRESOLVED', 'code': 'SERVER_DATA_AUTHORITY_UNDECLARED'}]
    rows = []
    for s in value:
        name = str((s or {}).get('store') or '?')
        req = 'data_authority:' + name
        requires, approved, binding = (s or {}).get('requires'), (s or {}).get('approved_provider'), (s or {}).get('binding_ref')
        if requires not in ('local_file', 'provider') or not approved:
            rows.append({'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_DATA_AUTHORITY_STORE_INCOMPLETE:' + name})
        elif requires == 'local_file' and approved != 'local':
            rows.append({'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_DATA_AUTHORITY_LOCAL_STORE_FORBIDDEN:' + name,
                         'detail': {'requires': requires, 'approved_provider': approved}})
        elif not binding:
            rows.append({'requirement': req, 'state': 'UNRESOLVED', 'code': 'SERVER_DATA_AUTHORITY_BINDING_MISSING:' + name})
        else:
            rows.append({'requirement': req, 'state': 'VERIFIED', 'detail': {'requires': requires, 'approved_provider': approved, 'binding_ref': binding}})
    return rows
