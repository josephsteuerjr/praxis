# Life, Activity and returns in the local edition

This change is an overlay for the 3.8.1 sources. Compose `praxis/` first and `helene/core/` second with `desk/installer/portable_sources.py`. Updating just `agent.py`, using the server mirror as the edition, or copying a server database is not supported. The desktop has its own `forks_runtime.VERSION` (11): a Telegram peer alone does not identify a Bot API conversation. The reviewed UI strings, prompt catalogs, schemas, tests and application layer belong with this core.

## Which store owns what?

* Life preserves the original files. The persistent, root-bound `.state/forks2.sqlite3` under `memory/` projects current versions, coverage, cursors, links, search and proofs. A correction can retire a selection or invalidate a recap without making every covered record hot. The SQL reader checks its cut again before dispatch. `memory_navigate` follows an address **and** its version, including folded history, places and notes; `memory_link` is an annotation, not an edit or a transport receipt. Direct Telegram reply evidence needs a verified archive. A flat Bot API mirror is not an MTProto reply record. Optional semantic ranking requires the exact local model files pinned by `forks_recall.LocalMiniLM`, runtime dependencies and `PRAXIS_FORKS_MINILM_DIR`; the port does not download assets. Automatic hints remain off by default.
* `activity_sql` is a separate disposable SQLite projection. On desktop the runner starts a local process by default (`PRAXIS_ACTIVITY_RAM=0` disables it). No listener or persistent Activity database. `stop` unloads the index, not the history or earlier results. In the dormant state (`PRAXIS_ACTIVITY_RAM=choice` to start that way), `schema` and `status` do not start a scan. `start` chooses periodic updates. A first `sql` or `refresh` instead starts a one-off full scan: wait for `coverage.passes >= 1` before querying, use `refresh` for later changes and `stop` then `start` to return to periodic scans. A runner restart follows its configured startup mode. `PRAXIS_ACTIVITY_RAM_MIB` defaults to 3072; the SQLite heap limit is **not** a total process memory guarantee on Windows or macOS. A closed runner pipe ends the worker. After loss, explicitly request `refresh` and wait for `status`; the previous query is not replayed. A new process assigns new IDs. `coverage.partial`, per-source issues and gap views matter; this is a file-by-file observation, not an atomic snapshot of all history. `original(id)` reopens bytes, and `result` uses the ordinary run reader. There is no 256-turn selection or per-record approval. History includes obsolete versions and the personal desk. Activity is available to the agent in ordinary Window, DM and group turns, during its own hours and on focused returns. The current run and channel must match; an obsolete catalog does not grant access. This does not add the tool to unattended mail or to old frozen catalogs that lack it. The model may consult private history even in a group. Results enter the model context and local run logs, not the public chat automatically. The agent must judge what it may disclose. Reading does not confer any new authority to send, repair or change data.
* A Window commitment is a durable work card, **not** an Activity row. In a verified local owner conversation `reply(text=..., commitment={goal, next_move, report_required})` takes the case before sending. `slot` separates commitments; `wait_for=time` also needs an explicit zoned `when`. Alternatively `linked_task_id` refers to an already accepted Forge root with a scheduled return. Ordinary speech does not create cases. There is no phrase detector. Acknowledging the opening reply does not settle a report. A blocker notification does not settle it either. An unknown delivery is reconciled against the exact Window archive; do not resend merely because the caller lost its response. A linked alarm hands off after durable model output. An uncertain origin may require attention rather than another execution. Existing Telegram and guest channels do not acquire Window authority.

Example: find text inside a stored model request, not just its journal preview. Narrow by run or time for large archives. For an exact match containing JSON escapes, inspect the text leaves with `json_tree` instead.

```sql
SELECT s.bucket, s.run_id, s.call_id, s.result_id, s.body_sha256, f.record_id
FROM step s JOIN run_file f USING(bucket,run_id,body_path,result_id)
WHERE s.kind IN ('model_input','model_input_fallback') AND f.kind='result'
  AND instr(json_extract(original(f.record_id),'$.messages'),'amber bridge')>0
ORDER BY s.at,s.run_id,s.seq;
```

This is the recorded pre-transport input, not proof of dispatch. Follow the call ID to its outcome. Use `action=result` with `run_id`, `result_id` and the next byte offset to read pages; check the digest. The SQL statement has a time budget (15 s), and individual values are limited to 16 MiB. Read larger bodies in ranges. A cold locator is not a searchable body; check `missing_body`, `run_gap` and coverage before interpreting an empty result.

Example: distinguish the opening reply and the final report:

```sql
SELECT c.task_id, c.source_run, p.state AS opening,
       r.interim, r.card_state, r.state AS report_evidence, r.message_id
FROM window_commitment AS c
LEFT JOIN window_reply_receipt AS p USING(record_id)
LEFT JOIN window_report_receipt AS r USING(record_id)
ORDER BY c.task_id, r.revision;
```

A receipt proves a matching local archive write, not a human read. An absent row may mean the scan is incomplete. For an investigation follow `task_run` and `step` by run and sequence, not by timestamp or by assuming every `work` call finished a case.

## Offline transition, per local profile

1. Start on a disposable copy. Stop Hélène and every process able to write that profile, including old binaries. Resolve pending Telegram changes, unfinished group wakes and unmigrated legacy buffers. Make a private, restorable backup of the **entire** profile including hidden files, sidecars and configuration. Use local storage with locking and hard links. Confirm that the selected `helene.json` points to the intended `tree` (data) and `code` (composed core). Do not point the command at a live or remote profile. Never switch modes during the trial stage of an application update.
2. From the assembled program root use its runtime (`runtime/python.exe` on Windows, `runtime/bin/python3` on POSIX). Run exactly one action at a time:

   ```text
   <python> -I -B -X utf8 app/localharness/life_storage.py enable --config <absolute-path-to-helene.json> --offline --backup-confirmed
   ```

   `--backup-confirmed` is an operator assertion; the command does not create that backup. On success check `mode=active` and `check.verified=true`. `verify` checks without authorizing a cutover. The CLI acquires profile custody and the offline service lease. Do not remove locks, markers or sidecars to resolve a refusal. A profile containing mixed private Telegram identities requires reconciliation. An ambiguous legacy revision is not a new message. `migrate-preserving` is a separate historical migration on a fresh offline stage; it may append corrective evidence and preserve unresolved versions outside the active history. It is not a retry of `enable`.
3. Restart only the matching edition. Ordinary startup does not import history, silently rebuild a lost database or fall back from an invalid active store. Desktop exit 3 denotes a configuration/storage refusal. On a copied profile confirm a known old message, a previously folded original, a new edit, a deletion, and that repeated delivery creates no second reply. The standalone service and the local Window do not use interchangeable Telegram accounts.
4. **Return to files with this code first.** Stop all writers again, take a fresh backup and run `rollback` instead of `enable`. Wait for `mode=legacy` and successful verification. This transfers cursors and epochs; it does not undo new events. An interrupted `rollback` must finish offline. After file-mode writes, `enable` may refuse an outdated projection: `rebuild` explicitly derives and verifies a new one and retains the old set. Do not restore an older profile over later messages. Do not move an active profile, merge enrolled profiles file by file, or start a pre-protocol reader on enrolled data, **even after returning to files**. Older programs cannot enforce these constraints. Reversing a source patch is not a data rollback.

## Limits of this transition

* Carry v1 cannot establish that the receiver understands the protocol. It refuses to export or replace an enrolled profile, even after `rollback`. This is not a backup mechanism. For a compatible local relocation in file mode, check the selected destination after startup and retain the original. Do not mix profiles. The pre-existing first-start policy for an unregistered legacy installation may discard executable queues: drain pending inputs first.
* A direct-message archive with conflicting account evidence can still be read through the current scoped view in file mode. Whole-place authoring and repair must refuse rather than include an earlier account's recap. Reconcile the profile offline. Journal framing replacement and undo also refuse while SQL owns the journal.
* A linked report draft held because its source or author failed or was cancelled needs manual attention. Its presence does not authorize delivery. Inspect the work and the archived receipt before any decision to resume or replace it.
* The Activity process is disposable; the original logs and results read during a turn are not. RAM storage does not prevent OS paging. Disable the worker before startup if this is unsuitable. Generic result cursors still distinguish personal desk observations from ordinary results. Use the Activity reader for historical evidence. A restored model request keeps its original tool list, but a Python bridge without a saved pointer catalog can discover the current hands.

## Verification entry points

Run `node desk/qa/localize.mjs check all` from the repository. The release's composed-core battery is distinct from Desk tests. Useful isolated tests include `desk/tests/t_sql_storage_3012.py` (actual CLI and runner), `t_window_life_sql.py`, `t_sql_search_3012.py`, `t_present_dm_guard.py`, `t_forks_telegram.py`, `t_sql_group_handoff_3012.py`, `t_reply_commitment_3012.py`, and `helene/core/test_{activity_hour,activity_ram,activity_desktop,forks_edition,forks_service,forge_review_view}.py`. Supply the composed core, its pyhands, application, localharness and Desk test imports in a disposable sandbox. Do not run these against an installed profile. Credentials and live services are not required. These tests script provider decisions, not the agent's judgment about when to take a case.
