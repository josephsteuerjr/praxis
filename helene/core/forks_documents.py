"""The existing room profile is mutable evidence, not a frozen Life event.

Each active Telegram room has exactly one authoritative UTF-8 Markdown path.
Topics share the peer's profile, never another peer's profile or its Life alias.
The frame and manual search take the same point snapshot, including deletions.
Only manual search needs the disposable FTS row. It may never supply frame text.
Publish edits atomically (like rooms._profile_write); an uncoordinated in-place
write still in progress cannot be distinguished from a completed partial file.
"""
from __future__ import annotations
import frame_language

from dataclasses import dataclass
from hashlib import sha256
import os
import re
import stat

from core.secrets import credential_floor
import rooms
import telegram_topics


# Stable frame ID even for frozen profiles written before enrollment.
TIER = 'Эта комната'


def tier():
    return frame_language.text('label.44180896d59f')


def init(db):
    db.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS profile_fts USING fts5(
        text, version UNINDEXED, tokenize='unicode61 remove_diacritics 0')""")


@dataclass(frozen=True)
class Profile:
    peer: str
    raw: str
    version: str

    @property
    def text(self):
        return rooms.context_from_text(self.raw).strip()

    @property
    def title(self):
        return f'{TIER} (sha256={self.version})' if self.version else TIER

    @property
    def address(self):
        return f'memory/rooms/{self.peer}.md'


def _read(root, peer):
    # Never follow a name supplied to a tool, or redirect into another room.
    if os.name == 'nt':
        from forks_io import windows_source
        with windows_source(root, 'rooms/' + peer + '.md') as stream:
            return stream.read()
    directory = os.open(root / 'rooms', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(peer + '.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'rb') as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ValueError('not a regular room profile')
        data = file.read()
        after = os.fstat(fd)
        if info.st_ctime_ns != after.st_ctime_ns or info.st_size != len(data):
            raise RuntimeError('room profile changed during read')
        return data


def snapshot(store, chat):
    chat = str(chat)
    if not re.fullmatch(r'-[1-9][0-9]*(?:__topic__[1-9][0-9]*)?', chat):
        raise ValueError('expected Telegram group')
    peer = telegram_topics.route_from_conversation_id(chat).peer_id
    with store.lock:
        store.check(chat)
        try:
            data = _read(store.root, peer)
        except FileNotFoundError:
            return Profile(peer, '', '')
        raw = data.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        if '\0' in raw or credential_floor(raw):
            raise ValueError('invalid room profile or credential')
        return Profile(peer, raw, sha256(data).hexdigest())


def require_version(root, peer, expected):
    """Validate the rendered bytes at first dispatch, without consulting FTS.

    The peer comes from snapshot(), not the request. No Store lock here: the
    caller may hold the inbox lock, and an external editor takes neither lock.
    A missing file is distinct from the digest of an existing empty file.
    """
    try:
        current = sha256(_read(root, peer)).hexdigest()
    except FileNotFoundError:
        current = ''
    if current != expected:
        raise RuntimeError('room profile changed before provider request')


def navigate(store, chat, *, action, query='', address='', version='', mode='hybrid', limit=5):
    """Literal token OR search, or exact-version open of this peer's rendered profile."""
    if action not in ('search', 'open') or mode not in ('fts', 'hybrid'):
        raise ValueError('profile supports lexical search and exact open only')
    if limit <= 0:
        return []
    with store.lock:
        doc = snapshot(store, chat)
        text = doc.text
        if action == 'open':
            if not text or (address, version) != (doc.address, doc.version):
                return []
        else:
            db = store.db
            key = -int(doc.peer)
            row = db.execute('SELECT text,version FROM profile_fts WHERE rowid=?', (key,)).fetchone()
            if not text:
                if row:
                    db.execute('DELETE FROM profile_fts WHERE rowid=?', (key,))
                return []
            if not row or tuple(row) != (text, doc.version):
                db.execute('INSERT OR REPLACE INTO profile_fts(rowid,text,version) VALUES(?,?,?)',
                           (key, text, doc.version))
            words = sorted(set(re.findall(r'[^\W_]+', query.lower())))
            expr = ' OR '.join(f'"{word}"' for word in words)
            if not expr or not db.execute('SELECT 1 FROM profile_fts WHERE rowid=? AND profile_fts MATCH ?',
                                          (key, expr)).fetchone():
                return []
        return [dict(address=doc.address, version=doc.version, text=text, chat=doc.peer,
                     visibility='room:' + doc.peer, links=[], incoming=[], unresolved=False)]
