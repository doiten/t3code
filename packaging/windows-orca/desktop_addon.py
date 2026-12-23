"""Optional desktop adapter. Only swap a known stock module while T3 is closed."""
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zipfile

MAIN = 'apps/desktop/dist-electron/main.cjs'
MODULE = 'desktop-addon/fixed-forward.json'
HOME = Path.home() / '.t3'


def unpack(raw):
    a, b, c, size = struct.unpack_from('<4I', raw)
    if a != 4 or b != c + 4 or not 0 <= c - size - 4 < 4:
        raise ValueError('Unsupported ASAR header')
    header = json.loads(raw[16:16 + size])
    files = {}

    def walk(folder, prefix):
        for key, entry in folder['files'].items():
            if 'files' in entry:
                walk(entry, prefix + key + '/')
            elif 'offset' in entry:
                files[prefix + key] = entry

    walk(header, '')
    return header, files, raw[b + 8:]


def content(files, body, name):
    entry = files[name]
    offset = int(entry['offset'])
    data = body[offset:offset + entry['size']]
    if len(data) != entry['size']:
        raise ValueError('Truncated ASAR member')
    return data


def version_of(files, body):
    version = json.loads(content(files, body, 'package.json'))['version']
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('Not a stable desktop release')
    return version


def build(raw, module):
    header, files, body = unpack(raw)
    if module['version'] != version_of(files, body):
        raise ValueError('Desktop version mismatch')
    before, after = (module[k].encode() for k in ('before', 'after'))
    marker = b'// src/preview/LoopbackTunnel.ts\n'
    if not all(p.startswith(marker) for p in (before, after)) or b'fixed-forward.json' not in after:
        raise ValueError('Invalid module')
    old = content(files, body, MAIN)
    if old.count(before) != 1 or b'fixed-forward.json' in old:
        raise ValueError('Stock module mismatch')
    new = old.replace(before, after, 1)
    entry = files[MAIN]
    integrity = entry['integrity']
    if integrity['algorithm'] != 'SHA256' or integrity['hash'] != sha256(old).hexdigest():
        raise ValueError('Desktop integrity mismatch')
    block = integrity['blockSize']
    integrity.update(hash=sha256(new).hexdigest(), blocks=[
        sha256(new[i:i + block]).hexdigest() for i in range(0, len(new), block)
    ])
    offset = int(entry['offset'])
    entry['size'] = len(new)
    for record in files.values():
        if int(record['offset']) > offset:
            record['offset'] = str(int(record['offset']) + len(new) - len(old))
    encoded = json.dumps(header, ensure_ascii=False, separators=(',', ':')).encode()
    padded = encoded + b'\0' * (-len(encoded) % 4)
    result = (struct.pack('<4I', 4, 8 + len(padded), 4 + len(padded), len(encoded)) +
              padded + body[:offset] + new + body[offset + len(old):])
    _, original, _ = unpack(raw)
    _, updated, data = unpack(result)
    for name in original:
        expected = new if name == MAIN else content(original, body, name)
        if content(updated, data, name) != expected:
            raise ValueError('ASAR member changed unexpectedly')
    return result


def verified_module(local, version):
    # Read the fork's private archive, not a mutable unpacked copy of its executable code.
    runtime = HOME / 'runtime' / 'versions' / version
    stem = f't3-{version}-win32-x64'
    archive = local / 'Doiten' / 'JiraUpdater' / 'cache' / ('v' + version) / (stem + '.zip')
    # PowerShell Get-FileHash writes uppercase hex, hashlib returns lowercase.
    digest = (runtime / '.jira-digest').read_text().strip().lower()
    with archive.open('rb') as stream:
        if 'sha256:' + file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError('Runtime digest mismatch')
        with zipfile.ZipFile(stream) as package:
            return json.loads(package.read(stem + '/' + MODULE))


def running():
    tool = Path(os.environ['SystemRoot']) / 'System32' / 'tasklist.exe'
    result = subprocess.check_output(
        [str(tool), '/FI', 'IMAGENAME eq T3 Code (Beta).exe', '/FO', 'CSV', '/NH'],
        creationflags=subprocess.CREATE_NO_WINDOW)
    return b't3 code (beta).exe' in result.lower()


def update(folder):
    if running() or not (HOME / 'userdata/fixed-forward.json').is_file():
        return 'waiting'
    local = Path(os.environ['LOCALAPPDATA'])
    archive = local / 'Programs/t3code/resources/app.asar'
    raw = archive.read_bytes()
    _, files, body = unpack(raw)
    if b'fixed-forward.json' in content(files, body, MAIN):
        return 'current'
    version = version_of(files, body)
    candidate = build(raw, verified_module(local, version))
    backup = folder / ('stock-' + version + '-' + sha256(raw).hexdigest()[:16] + '.asar')
    if not backup.exists():
        with backup.open('xb') as out:
            out.write(raw)
    if backup.read_bytes() != raw:
        raise ValueError('Backup mismatch')
    with tempfile.NamedTemporaryFile(dir=archive.parent, delete=False) as out:
        tmp = Path(out.name)
        out.write(candidate)
    try:
        if not running() and archive.read_bytes() == raw and tmp.read_bytes() == candidate:
            os.replace(tmp, archive)
            return 'updated'
        return 'waiting'
    finally:
        tmp.unlink(missing_ok=True)
