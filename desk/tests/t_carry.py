# -*- coding: utf-8 -*-
"""Стенд переноса агента (carry.py): экспорт → импорт в другое место.

Запуск:  python tests/t_carry.py

Всё во временных папках. Проверяется ровно то, что обещает шапка carry.py:
что едет и что нет (body/, журналы, замок и ключ окна, стыки mnt/), паспорт с
поимённым списком секретов, слияние конфига (агент из архива, хост местный),
прежняя data/ на месте назначения отходит в data.before-* и не удаляется,
обратный перенос тем же архивом.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parent / "localharness")]

import carry  # noqa: E402


def _home(base: Path, name: str, *, agent: str, key: str = "sk-секрет") -> Path:
    root = base / name
    data = root / "data"
    for rel in ("memory/.state", "memory/groups", "soul/skills", "workspace/inbox",
                "workspace/mnt", "body/state", "relay/local_auth", "relay/logs", "telegram"):
        (data / rel).mkdir(parents=True, exist_ok=True)
    (data / "soul" / "SOUL.md").write_text(f"# {agent}\nконституция", encoding="utf-8")
    (data / "soul" / "skills" / "INDEX.md").write_text("навыки", encoding="utf-8")
    (data / "memory" / "groups" / "window.jsonl").write_text('{"a":1}\n', encoding="utf-8")
    (data / "memory" / ".state" / "anatomy.json").write_text("{}", encoding="utf-8")
    (data / "memory" / ".state" / "harness.lock").write_text("{}", encoding="utf-8")
    (data / "memory" / ".state" / "desk-token").write_text("ключ-окна", encoding="utf-8")
    (data / "memory" / ".state" / "body.json").write_text("{}", encoding="utf-8")
    (data / "memory" / "llm.json").write_text("{}", encoding="utf-8")
    (data / "body" / "state" / "body.db").write_bytes(b"\x00" * 16)
    (data / "relay" / "local_auth" / "auth.json").write_text("{}", encoding="utf-8")
    (data / "relay" / "logs" / "relay.log").write_text("лог", encoding="utf-8")
    (data / "runner.log").write_text("лог", encoding="utf-8")
    (data / "telegram" / "account.session").write_bytes(b"s")
    (data / "workspace" / "inbox" / "a.txt").write_text("вложение", encoding="utf-8")
    cfg = {
        "mode": "local", "agent_mode": "sandbox", "python": "runtime/python.exe",
        "app": "app/deskapp.py", "runner": "app/localharness/runner.py",
        "tree": "data", "code": "tree", "port": 8094,
        "agent": {"name": agent}, "owner": {"name": "Алекс", "room": "Hélène"},
        "model": {"framework": "anthropic", "base_url": "https://api.z.ai/api/anthropic",
                  "model": "glm-5.3", "key": key},
        "telegram": {"bot_token": "111:AAA", "owner_id": 7},
        "sandbox": {"enabled": True, "network": True},
        "service": {"session0": False, "firewall": True},
        "computer": {"enabled": True, "port": 9480, "scopes": ["computer.read"]},
        "installed": {"version": "0.3.1", "service": False},
        "update": {"url": "https://example.invalid/latest"},
        "env": {"TZ": "Europe/Samara"},
        "voice": {"enabled": False, "speak": False, "model": "turbo", "language": "ru"},
    }
    (root / "helene.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="helene-carry-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.src = _home(self.base, "Helene", agent="Мира")

    def test_archive_carries_the_agent_and_not_the_host(self):
        passport = carry.export(self.src / "helene.json")
        archive = Path(passport["archive"])
        self.assertTrue(archive.is_file())
        self.assertIn("helene-Мира-", archive.name)
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
        self.assertIn("data/soul/SOUL.md", names)
        self.assertIn("data/memory/groups/window.jsonl", names)
        self.assertIn("data/relay/local_auth/auth.json", names)
        self.assertIn("data/telegram/account.session", names)
        self.assertIn("data/workspace/inbox/a.txt", names)
        self.assertIn(carry.CONFIG_NAME, names)
        self.assertIn(carry.PASSPORT, names)
        for gone in ("data/body/state/body.db", "data/relay/logs/relay.log", "data/runner.log",
                     "data/memory/.state/harness.lock", "data/memory/.state/desk-token",
                     "data/memory/.state/body.json"):
            self.assertNotIn(gone, names, gone)
        self.assertEqual(passport["agent"], "Мира")
        self.assertEqual(passport["version"], "0.3.1")
        joined = " ".join(passport["secrets"])
        for spot in ("model.key", "bot_token", "local_auth", "telegram", "llm.json"):
            self.assertIn(spot, joined)

    def test_unreadable_data_refuses_partial_export_and_preserves_previous_archive(self):
        archive=self.src/'previous.zip';archive.write_bytes(b'previous export')
        with patch.object(zipfile.ZipFile,'write',side_effect=PermissionError('file locked')):
            with self.assertRaises(PermissionError):carry.export(self.src/'helene.json',archive)
        self.assertEqual(archive.read_bytes(),b'previous export')
        self.assertFalse(archive.with_suffix('.zip.part').exists())

    def test_invalid_import_leaves_the_current_agent_and_config_in_place(self):
        archive=self.src/'bad.zip'
        with zipfile.ZipFile(archive,'w') as zf:
            zf.writestr(carry.PASSPORT,json.dumps({'schema':carry.SCHEMA}))
            zf.writestr(carry.CONFIG_NAME,'{}')
            zf.writestr('data/../outside.txt','wrong')
        before=(self.src/'helene.json').read_bytes()
        with self.assertRaises(ValueError):carry.import_(self.src/'helene.json',archive)
        self.assertEqual((self.src/'helene.json').read_bytes(),before)
        self.assertTrue((self.src/'data/soul/SOUL.md').is_file())
        self.assertFalse(list(self.src.glob('data.before-*')))

    def test_partial_enrollment_never_enters_a_portable_archive(self):
        state = self.src / 'data/memory/.state'
        (state / 'harness.lock').unlink()
        archive = self.base / 'saved.zip'
        archive.write_bytes(b'previous')
        for name, value in [('forks.mode', b'active\n'), ('forks.mode', b'rollback\n'),
                            ('forks.mode', b'legacy\n'), ('forks.service', b'enrolled\n'),
                            ('forks.epoch', b'')]:
            marker = state / name
            marker.write_bytes(value)
            with self.subTest(name=name, value=value), patch.object(carry, '_scan', wraps=carry._scan) as scan:
                with self.assertRaises(RuntimeError):
                    carry.export(self.src / 'helene.json', archive)
                scan.assert_not_called()
                self.assertEqual(archive.read_bytes(), b'previous')
                self.assertFalse(archive.with_suffix('.zip.part').exists())
            marker.unlink()

    def test_enrollment_during_export_does_not_replace_a_previous_archive(self):
        archive = self.base / 'saved.zip'
        archive.write_bytes(b'previous')
        scan = carry._scan
        def enrolling(data, projects):
            result = scan(data, projects)
            (data / 'memory/.state/forks.mode').write_bytes(b'active\n')
            return result
        with patch.object(carry, '_scan', enrolling), self.assertRaises(RuntimeError):
            carry.export(self.src / 'helene.json', archive)
        self.assertEqual(archive.read_bytes(), b'previous')
        self.assertFalse(archive.with_suffix('.zip.part').exists())

    def test_archive_cannot_rebind_life(self):
        from localharness import carry_inventory
        config = self.src / 'helene.json'
        before = config.read_bytes()
        archive = self.base / 'older.zip'
        for member, value in [('data/memory/.state/forks.mode', b'active\n'),
                              ('data/Memory/.State/FORKS.MODE', b'active\n'),
                              ('data/memory/.state/forks.service', b'enrolled\n'),
                              ('data/memory/.state/forks.archive-only.json', b'{}'),
                              (carry.LINKS, json.dumps({'links': [{'path': 'memory/.state',
                                  'target': 'other', 'directory': True}]}))]:
            for sealed in (False, True):
                with zipfile.ZipFile(archive, 'w') as zf:
                    zf.writestr(carry.PASSPORT, json.dumps({'schema': carry.SCHEMA}))
                    zf.writestr(carry.CONFIG_NAME, '{"agent":{"name":"other"}}')
                    zf.writestr('data/other/forks.mode', b'active\n')
                    zf.writestr(member, value)
                    if sealed:
                        carry_inventory.seal(zf)
                with self.subTest(member=member, sealed=sealed):
                    with self.assertRaises(RuntimeError):
                        carry.import_(config, archive)
                    self.assertFalse(list(self.src.glob('data.before-*')))
                    self.assertEqual(config.read_bytes(), before)
                    self.assertTrue((self.src / 'data/soul/SOUL.md').is_file())

    def test_empty_lease_is_portable_but_partial_destination_is_not_displaced(self):
        (self.src / 'data/memory/.state/forks.service').touch()
        archive = Path(carry.export(self.src / 'helene.json')['archive'])
        dst = _home(self.base, 'other', agent='Other')
        marker = dst / 'data/memory/.state/forks.mode'
        (marker.parent / 'harness.lock').unlink()
        marker.write_bytes(b'active\n')
        config = dst / 'helene.json'
        before = config.read_bytes()
        with self.assertRaises(RuntimeError):
            carry.import_(config, archive, keep_config=True)
        self.assertEqual(marker.read_bytes(), b'active\n')
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse(list(dst.glob('data.before-*')))
        marker.unlink()
        receipt = carry.import_(config, archive)
        self.assertTrue(receipt['integrity']['verified'])
        self.assertEqual((marker.parent / 'forks.service').read_bytes(), b'')

    @unittest.skipUnless(os.name == "nt", "стыки — только Windows")
    def test_junction_in_mnt_is_not_followed(self):
        outside = self.base / "Документы"
        outside.mkdir()
        (outside / "секрет.txt").write_text("чужое", encoding="utf-8")
        link = self.src / "data" / "workspace" / "mnt" / "docs"
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                              capture_output=True)  # cmd output uses the console OEM page, not UTF-8
        if done.returncode != 0:
            self.skipTest(f"mklink не удался: {done.stderr or done.stdout}")
        passport = carry.export(self.src / "helene.json")
        with zipfile.ZipFile(passport["archive"]) as zf:
            names = zf.namelist()
        # 12.11: the (now empty) mnt folder itself is kept; the junction is never followed
        # and the passport names the owner's folder as left on this computer.
        self.assertFalse(any(n.startswith("data/workspace/mnt/docs") for n in names), names)
        self.assertNotIn("data/workspace/mnt/docs/секрет.txt", names)
        left = {row["path"]: row["reason"] for row in passport["not_carried"]}
        self.assertEqual(left["workspace/mnt/docs"], "проект остался на этом компьютере")


class Life(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='carry-life-')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.source, self.target = self.home('source'), self.home('target')
        self.archive = self.base / 'carry.zip'

    def home(self, name):
        root = self.base / name
        data = self.base / (name + ' data')
        (root / 'tree').mkdir(parents=True)
        (root / 'tree/forks_service.py').touch()
        (root / 'tree/forks_runtime.py').write_bytes(b'VERSION=11\nPORTABLE_LIFE=1\n')
        (data / 'memory/.state').mkdir(parents=True)
        (data / 'memory/story').write_text(name)
        config = root / 'helene.json'
        config.write_text(json.dumps({'tree':str(data),'code':'tree','agent':{'name':name}}))
        return config, data

    def enroll(self, home, epoch='a'*32):
        state = home[1] / 'memory/.state'
        (state / 'forks.mode').write_bytes(b'active\n')
        (state / 'forks.service').write_bytes(b'enrolled\n')
        (state / 'forks.archive-only.json').write_bytes(b'{}\n')
        (state / 'forks.epoch').write_bytes((epoch+'\n').encode())
        (state / 'epoch' / ('sql-'+epoch)).mkdir(parents=True)
        with closing(sqlite3.connect(state / 'forks2.sqlite3')) as db:
            db.execute('PRAGMA user_version=11')
            db.execute('CREATE TABLE control(id,incarnation,status,root)')
            db.execute("INSERT INTO control VALUES(1,?,'ready','former machine')", (epoch,))
            db.commit()
        return state

    def test_desktop_export_proves_cold_then_preserves_committed_wal(self):
        from localharness import boot, python_desktop_commands
        from types import SimpleNamespace
        from threading import Lock
        config, data = self.source
        state = self.enroll(self.source)
        owner = SimpleNamespace(root=config.parent, current=lambda:SimpleNamespace(tree=data,config=config),
                                transfer_lock=Lock(), resume_lock=Lock())
        def export():
            return Path(python_desktop_commands.invoke(owner, 'carry_export', {}))
        for lock in (owner.transfer_lock, owner.resume_lock):
            with lock, self.assertRaises(RuntimeError):
                export()
        with boot.birth_custody(data), self.assertRaises(RuntimeError):
            export()
        with carry._life_locks(data), self.assertRaises(RuntimeError):
            export()
        for path in carry.EPHEMERAL:
            (data / path).parent.mkdir(exist_ok=True, parents=True)
            (data / path).write_bytes(b'host')
        with closing(sqlite3.connect(state/'forks2.sqlite3')) as writer:
            writer.execute('PRAGMA journal_mode=wal')
            writer.execute('CREATE TABLE recent(value)')
            writer.execute('INSERT INTO recent VALUES(99)')
            writer.commit()
            self.assertTrue((state/'forks2.sqlite3-wal').stat().st_size)
            archive = export()
        self.assertEqual(archive.parent, data.parent)
        self.assertEqual(carry.read_passport(archive)['schema'], carry.LIFE_SCHEMA)
        with zipfile.ZipFile(archive) as zf:
            self.assertFalse(any(n.endswith(('-wal','-shm','-journal')) for n in zf.namelist()))
            for path in carry.EPHEMERAL:
                self.assertNotIn('data/'+path, zf.namelist())
        receipt = carry.import_(self.target[0], archive)
        self.assertTrue(receipt['integrity']['verified'])
        with closing(sqlite3.connect(self.target[1]/'memory/.state/forks2.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT value FROM recent').fetchall(), [(99,)])
        self.assertFalse(boot.tree_lock_path(self.target[1]).exists())

    @patch.object(carry, '_stamp', return_value='20261231T064616')
    def test_local_stop_survives_import_and_failed_publication(self, stamp):
        local = self.target[1] / 'owner-stop.json'
        local.write_bytes(b'{"id":"local"}\n')
        (self.source[1]/local.name).write_bytes(b'{"id":"sender"}')
        for life in (False, True):
            if life:
                self.enroll(self.source)
            carry.export(self.source[0], self.archive)
            with zipfile.ZipFile(self.archive) as zf:
                self.assertNotIn('data/owner-stop.json', zf.namelist())
            with patch.object(carry, '_write_config', side_effect=OSError('full')) as save, self.assertRaisesRegex(OSError, 'full'):
                carry.import_(self.target[0], self.archive)
            save.assert_called_once()
            self.assertEqual(local.read_bytes(), b'{"id":"local"}\n')
            kept = Path(carry.import_(self.target[0], self.archive)['backup'])
            self.assertTrue(kept.name[-1].isdigit())
            self.assertEqual(local.read_bytes(), b'{"id":"local"}\n')
        self.assertEqual(len(list(self.base.glob('target data.before-20261231T064616*'))), 2)

    def test_new_stop_during_admission_and_failed_import(self):
        from localharness import life_storage
        self.enroll(self.target)
        self.enroll(self.source)
        carry.export(self.source[0], self.archive)
        config, data = self.target
        latch = data/'owner-stop.json'
        original = life_storage.check_portable
        def late(tree, *args, **kwargs):
            if tree == data:
                latch.write_bytes(b'late stop')
            return original(tree, *args, **kwargs)
        with patch.object(life_storage, 'check_portable', late):
            carry.import_(config, self.archive)
        self.assertEqual(latch.read_bytes(), b'late stop')
        def failed(*args):
            latch.write_bytes(b'latest stop')
            raise OSError('fixture')
        with patch.object(carry,'_write_config',failed), self.assertRaisesRegex(OSError,'fixture'):
            carry.import_(config, self.archive)
        self.assertEqual(latch.read_bytes(), b'latest stop')

    def test_repeated_stop_recreates_home_between_renames(self):
        self.enroll(self.source)
        carry.export(self.source[0], self.archive)
        config, data = self.target
        rename = os.rename
        stops = [b'first stop', b'second stop']
        def intervene(source, target):
            rename(source, target)
            if source == data and target.name.startswith(data.name+'.before-') and stops:
                data.mkdir()
                (data/'owner-stop.json').write_bytes(stops.pop(0))
        with patch.object(os, 'rename', intervene), self.assertRaises(OSError):
            carry.import_(config, self.archive)
        self.assertFalse(stops)
        self.assertEqual((data/'memory/story').read_text(), 'target')
        self.assertEqual((data/'owner-stop.json').read_bytes(), b'second stop')

    def test_no_export_without_archive_receipt(self):
        state = self.enroll(self.source)
        (state / 'forks.archive-only.json').unlink()
        with self.assertRaises(RuntimeError):
            carry.export(self.source[0], self.archive)
        self.assertFalse(self.archive.exists())

    def test_legacy_without_projection_and_active_destination(self):
        from localharness import portable_profile, boot
        state = self.enroll(self.source)
        (state / 'forks.mode').write_bytes(b'legacy\n')
        (state / 'forks2.sqlite3').unlink()
        self.enroll(self.target, 'b'*32)
        src, dst = self.source[0].parent, self.target[0].parent
        profile = portable_profile.bind_program(src)['profiles']['helene.json']['id']
        portable_profile.bind_program(dst)
        self.assertEqual(carry.export(self.source[0], self.archive)['life'], 'legacy')
        with boot.birth_custody(self.target[1]), self.assertRaises(RuntimeError):
            carry.import_(self.target[0], self.archive)
        receipt = carry.import_(self.target[0], self.archive)
        self.assertEqual((Path(receipt['backup']) / 'memory/story').read_text(), 'target')
        self.assertEqual(portable_profile.bind_program(dst)['profiles']['helene.json']['id'], profile)
        self.assertEqual((self.target[1] / 'memory/.state/forks.mode').read_bytes(), b'legacy\n')

    def test_plain_archive_still_imports_over_cold_enrolled_destination(self):
        self.enroll(self.target)
        self.assertEqual(carry.export(self.source[0], self.archive)['schema'], carry.SCHEMA)
        receipt = carry.import_(self.target[0], self.archive)
        self.assertTrue((Path(receipt['backup']) / 'memory/.state/forks2.sqlite3').is_file())
        self.assertFalse((self.target[1] / 'memory/.state/forks.mode').exists())

    def test_import_prepared_peer_undo_failed_publication_then_consume_birth(self):
        from localharness import portable_profile
        self.enroll(self.source)
        config, data = self.target
        birth = config.with_name('kit-birth.json')
        birth.write_text(json.dumps(dict(schema=1, state='prepared', tree=str(data), source='agents.create')))
        prior = portable_profile.bind_program(config.parent)['profiles']
        portable_profile.bind_program(self.source[0].parent)
        carry.export(self.source[0], self.archive)
        with patch.object(carry, '_write_config', side_effect=OSError('disk full')), self.assertRaises(OSError):
            carry.import_(config, self.archive)
        self.assertEqual((data / 'memory/story').read_text(), 'target')
        self.assertEqual(json.loads(birth.read_bytes())['state'], 'prepared')
        self.assertEqual(portable_profile.bind_program(config.parent)['profiles'], prior)
        carry.import_(config, self.archive)
        self.assertEqual(json.loads(birth.read_bytes())['state'], 'complete')
        self.assertEqual((data / 'memory/story').read_text(), 'source')

    def test_rejects_bad_epoch_pre_portable_code_unsealed_and_mislabeled_archives(self):
        from localharness.carry_inventory import NAME, seal
        state = self.enroll(self.source)
        carry.export(self.source[0], self.archive)
        (state / 'forks.epoch').write_bytes(b'c'*32)
        with self.assertRaises(RuntimeError):
            carry.export(self.source[0], self.archive)
        dst = self.target[0]
        runtime = dst.parent / 'tree/forks_runtime.py'
        with patch.object(carry, '_import_code') as code:
            for runtime_code in (b'VERSION=11', b'VERSION=10\nPORTABLE_LIFE=1'):
                runtime.write_bytes(runtime_code)
                with self.assertRaises(RuntimeError):
                    carry.import_(dst, self.archive)
            code.assert_not_called()
        runtime.write_bytes(b'VERSION=11\nPORTABLE_LIFE=1')
        for case in ('unsealed', 'epoch', 'v1'):
            bad = self.base / 'bad.zip'
            with zipfile.ZipFile(self.archive) as source, zipfile.ZipFile(bad,'w') as archive:
                for name in source.namelist():
                    if name == NAME: continue
                    raw = source.read(name)
                    if case == 'epoch' and name.endswith('forks.epoch'): raw = b'c'*32
                    if case == 'v1' and name == carry.PASSPORT: raw = raw.replace(b'carry.v2', b'carry.v1')
                    archive.writestr(name, raw)
                if case != 'unsealed': seal(archive)
            with self.assertRaises((ValueError,RuntimeError)):
                carry.import_(dst,bad)
        self.assertEqual((self.target[1] / 'memory/story').read_text(), 'target')
        self.assertFalse(list(self.base.glob('target data.before-*')))


class Import(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="helene-carry-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.src = _home(self.base, "Helene", agent="Мира")
        self.archive = Path(carry.export(self.src / "helene.json")["archive"])

    def test_agent_blocks_win_host_blocks_stay(self):
        dst = self.base / "server"
        dst.mkdir()
        local = {"mode": "local", "agent_mode": "interactive", "python": "python",
                 "app": "app/deskapp.py", "runner": "app/localharness/runner.py",
                 "tree": "data", "code": "tree", "port": 8095,
                 "sandbox": {"enabled": False}, "computer": {"enabled": False},
                 "phone": {"enabled": True}, "agent": {"name": ""},
                 "model": {"framework": "openai", "key": ""}}
        (dst / "helene.json").write_text(json.dumps(local), encoding="utf-8")
        receipt = carry.import_(dst / "helene.json", self.archive)
        self.assertEqual(receipt["backup"], "")
        self.assertTrue((dst / "data" / "soul" / "SOUL.md").is_file())
        self.assertTrue((dst / "data" / "relay" / "local_auth" / "auth.json").is_file())
        self.assertFalse((dst / "data" / "body").exists())
        merged = json.loads((dst / "helene.json").read_text("utf-8"))
        self.assertEqual(merged["agent"]["name"], "Мира")
        self.assertEqual(merged["model"]["model"], "glm-5.3")
        self.assertEqual(merged["model"]["key"], "sk-секрет")
        self.assertEqual(merged["telegram"]["owner_id"], 7)
        self.assertEqual(merged["env"]["TZ"], "Europe/Samara")
        self.assertEqual(merged["voice"], {"enabled":False,"speak":False,"model":"turbo","language":"ru"})
        # Хост остаётся хостом.
        self.assertEqual(merged["agent_mode"], "interactive")
        self.assertEqual(merged["port"], 8095)
        self.assertEqual(merged["python"], "python")
        self.assertEqual(merged["sandbox"], {"enabled": False})
        self.assertEqual(merged["computer"], {"enabled": False})
        self.assertEqual(merged["phone"], {"enabled": True})
        self.assertNotIn("installed", merged)

    def test_enabled_hearing_preference_survives_transfer_without_model_files(self):
        source = self.src / 'helene.json'
        cfg = json.loads(source.read_text(encoding='utf-8'))
        cfg['voice']['enabled'] = True
        source.write_text(json.dumps(cfg),encoding='utf-8')
        model = self.src / 'data/models/whisper/old-host-model.bin'
        model.parent.mkdir(parents=True); model.write_bytes(b'host model')
        tunnel=self.src/'data/memory/.state/phone-access/cloudflared/old-platform.bin'
        tunnel.parent.mkdir(parents=True);tunnel.write_bytes(b'host tunnel binary')
        archive = Path(carry.export(source)['archive'])
        dst = _home(self.base,'VoiceTarget',agent='Другой агент')
        carry.import_(dst/'helene.json',archive)
        merged=json.loads((dst/'helene.json').read_text(encoding='utf-8'))
        self.assertTrue(merged['voice']['enabled'])
        self.assertFalse((dst/'data/models/whisper/old-host-model.bin').exists())
        self.assertFalse((dst/'data/memory/.state/phone-access').exists())

    def test_existing_data_is_kept_aside_and_round_trip_works(self):
        dst = _home(self.base, "Other", agent="Вера", key="sk-другой")
        old_soul = (dst / "data" / "soul" / "SOUL.md").read_text("utf-8")
        receipt = carry.import_(dst / "helene.json", self.archive)
        self.assertTrue(receipt["backup"].endswith(tuple("0123456789")))
        backup = Path(receipt["backup"])
        self.assertTrue(backup.is_dir())
        self.assertEqual((backup / "soul" / "SOUL.md").read_text("utf-8"), old_soul)
        self.assertIn("Мира", (dst / "data" / "soul" / "SOUL.md").read_text("utf-8"))
        merged = json.loads((dst / "helene.json").read_text("utf-8"))
        self.assertEqual(merged["agent"]["name"], "Мира")
        self.assertEqual(merged["model"]["key"], "sk-секрет")
        # Обратно — тем же архивом.
        back = carry.export(dst / "helene.json")
        self.assertEqual(back["agent"], "Мира")
        self.assertGreater(back["files"], 3)

    def test_keep_config_leaves_the_file_alone(self):
        dst = self.base / "keep"
        dst.mkdir()
        (dst / "helene.json").write_text(json.dumps({"tree": "data", "agent": {"name": "Х"}}),
                                         encoding="utf-8")
        receipt = carry.import_(dst / "helene.json", self.archive, keep_config=True)
        self.assertFalse(receipt["config_merged"])
        self.assertEqual(json.loads((dst / "helene.json").read_text("utf-8"))["agent"]["name"], "Х")

    def test_foreign_zip_is_refused(self):
        bad = self.base / "чужой.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("data/x.txt", "x")
        with self.assertRaises(SystemExit):
            carry.read_passport(bad)

    def test_cli_show_and_export(self):
        code = carry.main(["show", str(self.archive)])
        self.assertEqual(code, 0)
        out = self.base / "явный.zip"
        self.assertEqual(carry.main(["export", "--config", str(self.src / "helene.json"),
                                     "--out", str(out)]), 0)
        self.assertTrue(out.is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
