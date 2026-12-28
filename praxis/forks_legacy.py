"""Point-updated Markdown compatibility lane for explicit recall, never prompts.

A global legacy chunk may span revisions, topics and complete stream windows.
It cannot be proved locally. Keep those indexes offline; room, profile, archive
and run readers have their own admission protocols. Only the directories below
are inventoried, once at Store startup. Writers can then supply one path. As with
other manual accelerators, an omission can lose a hit, never authorize text.
"""
from __future__ import annotations

import contextlib
from hashlib import sha256
import os
from pathlib import Path
import stat

from core.secrets import credential_floor
import memory_fts as fts
import memory_provenance as proof

COVERAGE = ('Forks: ограниченный ручной поиск по словам в Markdown верхнего уровня memory, '
            'people, journal, навыков и истории self. Без Life, комнат, JSONL, inventory и runs; '
            'memory_navigate: history для Life здесь, places без адреса и notes для своих записок в личном окне; для архива группы — group_context. '
            'Внешние правки без upsert могут не найтись до старта.')
OFFLINE = 'Full legacy recall/catalog maintenance requires offline legacy mode'
_DIRECTORIES = {'memory', 'memory/people', 'memory/journal', 'soul/skills', 'soul/self/history'}


def _eligible(rel):
    if not isinstance(rel, str) or any(c in rel for c in '\0\r\n\\#'):
        return False
    folder, _, name = rel.rpartition('/')
    return (folder in _DIRECTORIES and name.endswith('.md') and not name.startswith(('.', '_'))
            and name.casefold() != 'index.md' and not credential_floor(rel))


def _read(store, rel):
    """Read only canonical regular files, without following any locator symlink."""
    if not _eligible(rel):
        return None
    try:
        raw = _original(store, rel)
        text = raw.decode('utf8').replace('\r\n', '\n').replace('\r', '\n')
    except (OSError, UnicodeError):
        return None
    if ('\0' in text or credential_floor(text) or not text.strip()
            or text.lstrip().startswith('<!-- praxis-generated:')):
        return None
    return sha256(raw).hexdigest(), text


def _original(store, rel):
    # Only internal, fixed or _eligible paths. Notes never enter legacy_fts.
    with contextlib.ExitStack() as stack:
        directory = None
        for part in (store.root.parent, *Path(rel).parts[:-1]):
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(Path(rel).name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                     dir_fd=directory)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise OSError('not a regular source')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read()
        after = os.stat(Path(rel).name, dir_fd=directory, follow_symlinks=False)
        if (not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns
                or before.st_size != len(raw)):
            raise OSError('source changed during read')
    return raw


def _put(store, rel):
    doc = _read(store, rel)
    db = store.db
    old = db.execute('SELECT id,version FROM legacy_doc WHERE path=?', (rel,)).fetchone()
    if old:
        if doc and doc[0] == old['version']:
            return True
        db.execute('DELETE FROM legacy_fts WHERE rowid=?', (old['id'],))
        db.execute('DELETE FROM legacy_doc WHERE id=?', (old['id'],))
    if not doc:
        return False
    version, text = doc
    key = db.execute('INSERT INTO legacy_doc(path,version) VALUES(?,?)', (rel, version)).lastrowid
    db.execute('INSERT INTO legacy_fts(rowid,terms) VALUES(?,?)', (key, fts._terms(text)))
    return True


def startup(store):
    """Reconcile Markdown on open only. No dependency on the Life event roster."""
    with store.transaction():
        store.check()
        db = store.db
        db.execute('CREATE TABLE IF NOT EXISTS legacy_doc(id INTEGER PRIMARY KEY, path TEXT UNIQUE, version TEXT)')
        db.execute('''CREATE VIRTUAL TABLE IF NOT EXISTS legacy_fts USING fts5(
            terms, tokenize="unicode61 remove_diacritics 0 tokenchars '_'" )''')
        known = {row[0] for row in db.execute('SELECT path FROM legacy_doc')}
        for folder in sorted(_DIRECTORIES):
            root = store.root.parent / folder
            if not root.is_dir() or root.resolve() != root:
                continue
            for file in sorted(root.glob('*.md')):
                rel = f'{folder}/{file.name}'
                if _eligible(rel):
                    _put(store, rel)
                    known.discard(rel)
        for rel in known:
            _put(store, rel)


def _bound(store, base, memory_dir):
    if Path(base).resolve() != store.root.parent or Path(memory_dir).resolve() != store.root:
        raise RuntimeError('legacy recall root does not match active Store')


def upsert(store, path, *, base, memory_dir):
    _bound(store, base, memory_dir)
    try:
        rel = Path(path).absolute().relative_to(store.root.parent).as_posix()
    except ValueError:
        return {'ok': False, 'indexed': False, 'coverage': COVERAGE}
    if not _eligible(rel):
        return {'ok': True, 'indexed': False, 'coverage': COVERAGE}
    with store.transaction():
        store.check()
        indexed = _put(store, rel)
    return {'ok': True, 'indexed': indexed, 'path': rel, 'coverage': COVERAGE}


def _candidates(db, words, cap):
    # bm25 / ORDER BY rank would score the entire posting list before LIMIT.
    # Exact stem seeks only; give each query stem a bounded slice of recent ids.
    hits = {}
    for word in words:
        for key, in db.execute('SELECT rowid FROM legacy_fts WHERE legacy_fts MATCH ? '
                               'ORDER BY rowid DESC LIMIT ?', (f'"{word}"', cap)):
            hits[key] = hits.get(key, 0) + 1
    for key in sorted(hits, key=lambda k: (-hits[k], -k))[:cap]:
        row = db.execute('SELECT path,version FROM legacy_doc WHERE id=?', (key,)).fetchone()
        if row:
            yield tuple(row)


def search(store, query, *, base, memory_dir, skills_dir, limit, scope, purpose):
    _bound(store, base, memory_dir)
    if purpose == 'automatic' or limit <= 0:
        return []
    words = list(dict.fromkeys(fts._terms(query).split()))[:32]
    if not words:
        return []
    cap = min(500, int(limit))
    whole = fts.whole_docs_enabled()
    skills = skills_dir is not None and skills_dir.resolve() == store.root.parent / 'soul/skills'
    out = []
    with store.lock:
        store.check()
        for rel, version in _candidates(store.db, words, max(24, cap * 2)):
            doc = _read(store, rel)
            if not doc or doc[0] != version:
                continue
            if rel.startswith('soul/skills/'):
                if not skills:
                    continue
                kind, visibility = 'skill', 'public'
            elif rel.startswith('soul/self/history/'):
                kind, visibility = proof.ARCHIVED_SELF_KIND, 'owner'
            else:
                kind = proof.episodic_kind(rel) or 'markdown'
                visibility = ('mixed' if rel.startswith('memory/people/') else
                              'public' if rel == 'memory/graph.md' else 'owner')
            # Chunk splitting can separate a private tag and a continuation.
            if '[private]' in doc[1].casefold():
                visibility = 'owner'
            chunks = [doc[1].strip()] if whole else fts._markdown_chunks(doc[1])
            for i, text in enumerate(chunks):
                access = fts._chunk_visibility(text, visibility)
                if len(text) < 3 or (scope != 'owner' and access != 'public'):
                    continue
                matches = len(set(words).intersection(fts._terms(text).split()))
                if not matches:
                    continue
                key = 'doc' if whole else f'md:{i}'
                out.append(dict(id=f'{rel}#{key}', path=rel, source=Path(rel).stem,
                                visibility=access, source_type=kind, text=text,
                                lexical=matches / len(words), version=version,
                                provenance=[f'{rel}#{key} sha256={version}'],
                                automatic_canonical=False, automatic_eligible=False,
                                at='', event_id='', run_id='', desire_id='', refs=[],
                                supersedes=[], index='forks-markdown', coverage=COVERAGE))
    return sorted(out, key=lambda row: -row['lexical'])[:cap]


def current(store, rows):
    """A hosted rerank can outlive a document edit. Do not release that version."""
    with store.lock:
        store.check()
        versions = {}
        for rel in {r['path'] for r in rows}:
            doc = _read(store, rel)
            if doc:
                versions[rel] = doc[0]
        return [r for r in rows if r['path'] in versions and versions[r['path']] == r.get('version')]
