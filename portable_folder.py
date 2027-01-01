"""Make a human download beside the canonical Helene/ updater ZIP.

Run: python -IB portable_folder.py Helene-4.0.3.zip
Only the outer directory changes. No extraction, profile or local build tools.
"""
import argparse
import copy
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import tempfile
import zipfile

ROOT = 'Helene/'
CHUNK = 1024 * 1024


def _copy_member(raw, entry, output, name):
    # The local header can have different extras from the central directory
    # (e.g. forced ZIP64). Copy *only* its already-compressed data stream.
    raw.seek(entry.header_offset)
    header = raw.read(30)
    if len(header) != 30 or header[:4] != b'PK\x03\x04':
        raise ValueError('Bad local ZIP header')
    raw.seek(sum(struct.unpack_from('<HH', header, 26)), os.SEEK_CUR)
    result = copy.copy(entry)
    result.filename = result.orig_filename = name
    result.extra = b''  # never carry a stale Unicode path or a ZIP64 offset
    result.flag_bits &= ~8  # sizes and CRC are known; no trailing descriptor
    result.header_offset = output.fp.tell()
    output.fp.write(result.FileHeader())
    left = entry.compress_size
    while left:
        data = raw.read(min(left, CHUNK))
        if not data:
            raise ValueError('Truncated ZIP data stream')
        output.fp.write(data)
        left -= len(data)
    # As in desk/installer/portable_zip.py, leave directory and ZIP64 encoding
    # to zipfile. A normal writestr here would recompress differently per host.
    output.filelist.append(result)
    output.NameToInfo[name] = result
    output.start_dir = output.fp.tell()


def _verify(source, staged, root):
    with zipfile.ZipFile(staged) as archive:
        for before, after in zip(source.infolist(), archive.infolist(), strict=True):
            if (after.filename != root + before.filename[len(ROOT):]
                    or after.file_size != before.file_size or after.external_attr != before.external_attr
                    or after.create_system != before.create_system or after.compress_type != before.compress_type):
                raise ValueError('Portable ZIP member metadata differs: ' + before.filename)
            with source.open(before) as a, archive.open(after) as b:
                while True:
                    block = a.read(CHUNK)
                    if block != b.read(CHUNK):
                        raise ValueError('Portable ZIP content differs: ' + before.filename)
                    if not block:
                        break


def repack(src: Path, dst: Path, version: str) -> Path:
    """Publish an exclusive, verified sibling copy from one known desktop build."""
    src, dst = Path(src), Path(dst)
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version):
        raise ValueError('Expected a three-part release version')
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    root = 'Helene ' + version + '/'
    with zipfile.ZipFile(src) as source, tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
        meta = json.loads(source.read(ROOT + 'python-app.json'))
        if (meta.get('format') != 'helene-python-app.v1' or meta.get('server') or meta.get('version') != version
                or meta.get('delivery') != 'portable' or meta.get('desktop_profile') != 'helene-desktop-profile.v1'):
            raise ValueError('Expected the matching portable desktop build')
        staged = Path(tmp) / 'portable.zip'
        with src.open('rb') as raw, zipfile.ZipFile(staged, 'x') as output:
            for entry in source.infolist():
                name = entry.filename
                path = PurePosixPath(name)
                renamed = root + name[len(ROOT):]
                if (not name.startswith(ROOT) or name != entry.orig_filename or ':' in name or '\\' in name
                        or '..' in path.parts or path.as_posix() != name.removesuffix('/')
                        or entry.flag_bits & 1 or renamed in output.NameToInfo
                        or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFDIR, stat.S_IFREG)):
                    raise ValueError('Unexpected desktop ZIP member: ' + repr(name))
                _copy_member(raw, entry, output, renamed)
        _verify(source, staged, root)
        os.link(staged, dst)
    return dst


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    archive = parser.parse_args().archive.absolute()
    match = re.fullmatch(r'Helene-([0-9]+\.[0-9]+\.[0-9]+)(?:-[A-Za-z0-9_-]+)?\.zip', archive.name)
    if not match:
        parser.error('Supply the canonical Helene-<version> desktop ZIP')
    print(repack(archive, archive.with_name('Portable-' + archive.name), match[1]))
