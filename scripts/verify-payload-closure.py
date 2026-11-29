#!/usr/bin/env python3
"""Verify the current CLI receiver's exact package, not historical SOURCE fields."""
import argparse
import ast
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import sys

def require(condition, reason):
    if not condition:
        raise ValueError(reason)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def read_regular(root, rel):
    item = PurePosixPath(rel)
    require(not item.is_absolute() and '..' not in item.parts and item.as_posix() == rel,
            'PAYLOAD_PATH_INVALID:' + rel)
    p = root
    for part in item.parts:
        p = p / part
        require(not p.is_symlink(), 'PAYLOAD_SYMLINK:' + rel)
    require(stat.S_ISREG(p.stat().st_mode), 'PAYLOAD_NOT_REGULAR:' + rel)
    return p.read_bytes()

def verify(root):
    source = root / 'cli-source'
    meta = json.loads(read_regular(source, 'SOURCE.json'))
    current = meta['current_packaged_payload']
    installer = read_regular(source, 'install.mjs')
    manifest_bytes = read_regular(source, 'packaged-source.json')
    manifest = json.loads(manifest_bytes)
    receipt = json.loads(read_regular(root, 'COMPOSED-packaged-source.receipt.json'))
    download = ast.parse(read_regular(root, 'download-install-cli.py'))
    names = {'SOURCE_SHA', 'INSTALLER_SHA', 'MANIFEST_SHA', 'FILES'}
    pins = {}
    for expr in download.body:
        if isinstance(expr, ast.Assign):
            for target in expr.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    require(target.id not in pins, 'DOWNLOADER_PIN_DUPLICATE:' + target.id)
                    pins[target.id] = ast.literal_eval(expr.value)
    require(pins.keys() == names, 'DOWNLOADER_PIN_SET_INVALID')
    declarations = re.findall(rb'const PAYLOAD_FILES=Object\.freeze\((\[[^;]+?\])\);', installer)
    require(len(declarations) == 1, 'INSTALLER_CLOSURE_DECLARATION_INVALID')
    declared = ast.literal_eval(declarations[0].decode())
    files = current['files']
    require(isinstance(declared, list) and len(declared) == 7 and len(set(declared)) == 7
            and declared == pins['FILES'] and set(declared) == files.keys()
            and files == manifest['files'], 'CURRENT_PAYLOAD_CLOSURE_MISMATCH')
    ref = current['ref']
    require(bool(re.fullmatch(r'[0-9a-f]{40}', ref)) and
            ref == manifest['source_sha'] == pins['SOURCE_SHA'] == receipt['source_sha'],
            'CURRENT_PAYLOAD_SOURCE_MISMATCH')
    require(current['manifest'] == 'packaged-source.json' and current['repository'] == manifest['repository'],
            'CURRENT_PAYLOAD_AUTHORITY_MISMATCH')
    require(digest(manifest_bytes) == pins['MANIFEST_SHA'] == receipt['manifest_sha256'],
            'MANIFEST_DIGEST_MISMATCH')
    require(digest(installer) == pins['INSTALLER_SHA'] == receipt['installer_sha256']
            == meta['offline_installer_successor']['sha256'], 'INSTALLER_DIGEST_MISMATCH')
    require(receipt['state'] == 'COMPOSED_NOT_ACTIVATED' and receipt['payload_files'] == len(declared)
            and receipt['destination'] == 'native/hex/cli-source', 'COMPOSITION_RECEIPT_MISMATCH')
    for rel in declared:
        data = read_regular(source, rel)
        require(bool(data) and files[rel] == {'size': len(data), 'sha256': digest(data)},
                'PAYLOAD_BYTES_MISMATCH:' + rel)
    print(f'PAYLOAD_CLOSURE=PASS source={ref} files={len(declared)} installer=VERIFIED')

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--hex-root', type=Path,
                        default=Path(__file__).resolve().parents[1] / 'native' / 'hex')
    args = parser.parse_args()
    try:
        verify(args.hex_root.resolve())
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as error:
        print(f'PAYLOAD_CLOSURE=FAIL {error}', file=sys.stderr)
        return 1
    return 0

if __name__ == '__main__':
    sys.exit(main())
