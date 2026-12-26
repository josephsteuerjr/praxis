"""Parity across a hot event day, full epoch rewrites and external edits."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import frame_epoch as epoch
import memory_life as life


class Epoch(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(epoch, STORE=root, _RECEIPT_CACHE=None))
        self.path = epoch.path_for("room")
        self.base = dict(pending_id="v0", tape=dict(rows=[], residuals=[
            dict(offset=k, row=dict(text="Пример\n🙂" + str(k))) for k in range(1100)]))

    def store(self, rec, hit=None):
        expected = json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode()
        epoch._save_prepared(self.path, rec, hit)
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(epoch.load("room"), rec)

    def test_append_receipt_scope_change_and_new_input_alias(self):
        self.store(self.base)
        self.base["tape"]["residuals"][0]["row"]["text"] = "outside"
        rec, hit = epoch._read_for_prepare("room")
        self.assertIsNotNone(hit)
        self.assertEqual(rec, epoch.load("room"))
        extra = dict(offset=1200, row=dict(text="extra"))
        rec["tape"]["residuals"].append(extra)
        self.store(rec, hit)
        extra["row"]["text"] = "changed"
        other = epoch.load("room")
        other["tape"]["residuals"][1]["row"]["text"] = "also outside"
        rec, hit = epoch._read_for_prepare("room")
        self.assertEqual(rec, epoch.load("room"))
        rec["tape"]["residuals"].reverse()
        self.store(rec, hit)
        rec, hit = epoch._read_for_prepare("room")
        rec["dossier_accumulator"] = {"entries": [{"identity": "change"}]}
        epoch._save_envelope(self.path, rec, hit)
        self.assertEqual(epoch.load("room"), rec)
        self.assertEqual(epoch._read_for_prepare("room")[0], rec)

    def test_same_size_mtime_rewrite_unreadable_and_recovery(self):
        self.store(self.base)
        original = self.path.read_bytes()
        stamp = self.path.stat().st_mtime_ns
        self.path.write_bytes(original.replace(b'"offset":77,', b'"offset":88,', 1))
        os.utime(self.path, ns=(stamp,stamp))
        rec, hit = epoch._read_for_prepare("room")
        self.assertIsNone(hit)
        self.assertEqual(rec["tape"]["residuals"][77]["offset"],88)
        self.store(rec)
        with patch.object(Path, "open", side_effect=OSError("read failure")):
            self.assertEqual(epoch._read_for_prepare("room"), ({},None))
        self.assertEqual(epoch._read_for_prepare("room")[0], rec)
        self.store(rec)
        self.path.unlink()
        self.assertEqual(epoch._read_for_prepare("room"), ({},None))

    def test_optional_decode_and_durable_failure(self):
        with patch.object(epoch.json, "loads", side_effect=ValueError("test")):
            epoch._save_prepared(self.path, self.base, None)
        self.assertIsNone(epoch._RECEIPT_CACHE)
        self.assertEqual(epoch.load("room"), self.base)
        self.store(self.base)
        rec, hit = epoch._read_for_prepare("room")
        rec["tape"]["residuals"].append({"offset": 3000})
        with patch.object(epoch, "_write_atomic", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                epoch._save_prepared(self.path, rec, hit)
        self.assertEqual(epoch._read_for_prepare("room")[0],self.base)

    def test_marker_collision_and_small_tape(self):
        self.base["tape"]["label"] = "repeat"
        with patch.object(epoch.uuid, "uuid4", return_value=SimpleNamespace(hex="repeat")):
            self.store(self.base)
        self.assertIsNone(epoch._RECEIPT_CACHE)
        self.store(self.base)
        self.base["tape"]["residuals"].clear()
        self.store(self.base)
        self.assertIsNone(epoch._RECEIPT_CACHE)


class Days(unittest.TestCase):
    def test_rebind_same_timestamp_mutating_reader_and_replacement(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(life, EVENTS_DIR=root, _EVENTS_CACHE={},
                                         _EVENTS_CACHE_LIMIT=1000000))
        self.enterContext(patch.dict(os.environ, PRAXIS_EVENTS_CACHE="on"))
        mapping = {"b":"a"}
        self.enterContext(patch.object(life, "_place_read_resolver",
                                     side_effect=lambda: (mapping,lambda key:mapping.get(key,key))))
        paths = [root / (str(i) + ".jsonl") for i in range(2)]
        def row(label,chat,ts):
            return json.dumps(dict(id="tie",ts=ts,kind="conversation_message",
                                   chat_id=chat,text=label,meta=dict(test=True)))
        when="2026-01-02T03:04:05.001Z"
        paths[0].write_text("\n".join([row("b0","b",when),row("a0","a",when)])+"\n")
        paths[1].write_text(row("a1","a",when)+"\n"+row("old","a",0)+"\n")
        def see(**kw):
            return [r["text"] for r in life.iter_events(chat_id="a",kinds={"conversation_message"},**kw)]
        self.assertEqual(see(),["old","b0","a0","a1"])
        self.assertEqual(see(),see(strict=True))
        self.assertEqual(see(limit=2),["a0","a1"])
        self.assertEqual(see(limit=0),see())
        self.assertEqual(see(limit=-2),see()[2:])
        life.iter_events(where=lambda rec: rec.update(chat_id="bad") or False)
        mapping.clear()
        self.assertEqual(see(),["old","a0","a1"])
        path=paths[0]
        stamp=path.stat().st_mtime_ns
        other=path.with_suffix(".tmp")
        other.write_bytes(path.read_bytes().replace(b"a0",b"xx"))
        os.utime(other,ns=(stamp,stamp))
        other.replace(path)
        self.assertEqual(see(),["old","xx","a1"])
        with path.open("ab") as f:
            f.write(b"broken\n")
        self.assertEqual(see(),["old","xx","a1"])
        with self.assertRaises(ValueError):
            see(strict=True)
        path.unlink()
        self.assertEqual(see(),["old","a1"])

    def test_failure_during_deletion_is_healed_on_second_projection(self):
        from test_deep_group_context import TempGroupMemory
        fixture=TempGroupMemory()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        room="-10012894207"
        with patch("keat_live.invalidate_native"):
            original=life.record_message(room,"Probe: original",source_id="33",dedupe_key="unique",ts=100000,is_dm=False)
            day=life._event_file(100000)
            real, load=life.iter_events, life._event_file_records
            missed=[]
            def flaky(path,*a,**kw):
                if path==day and not missed:
                    missed.append(1)
                    with patch.object(Path,"stat",side_effect=OSError("synthetic read failure")):
                        return load(path,*a,**kw)
                return load(path,*a,**kw)
            def read(*a,**kw):
                with patch.object(life,"_event_file_records",flaky):
                    return real(*a,**kw)
            with patch.object(life,"iter_events",read):
                life.record_message(room,"Probe: deleted",source_id="33:delete",dedupe_key="deleted",ts=200000,is_dm=False)
            self.assertEqual(missed,[1])
            life.note_message_revision(room,33,"Probe: deleted")
            self.assertNotIn(original["id"],[row.get("id") for row in life._load_state(room)["hot"]])


class Timing(unittest.TestCase):
    def test_stream_separates_first_packet_from_output(self):
        import llm
        def chunk(text=None,finish=None):
            delta=SimpleNamespace(content=text)
            return SimpleNamespace(choices=[SimpleNamespace(delta=delta,finish_reason=finish)])
        marks=[10,None,None]
        with patch.object(llm._time,"monotonic",side_effect=[11,13]):
            answer=llm._openai_from_stream(iter([chunk(),chunk("ok"),chunk(finish="stop")]),"sample",marks=marks)
        self.assertEqual(marks,[10,11,13])
        self.assertEqual(answer.text,"ok")
        self.assertNotIn("stream_ms",answer.provider_observation)
