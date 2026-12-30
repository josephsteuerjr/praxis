"""Host-bound linked starts and opt-in tool definitions."""
from __future__ import annotations

import json
from pathlib import Path

import frame_language
import run_manager
import work_lifecycle as work
import work_receipts as receipts


def _json(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def start(base, execution, ctx, channel, choice, goal, options):
    # A name seen in a group, an inner Python call or an internal battery is not assent.
    proof = work.accept(execution, ctx, channel, goal=goal,
                        criteria=options["success_criteria"], choice=choice)
    origin = proof["origin"]
    # A start is owned by a verified (run, call), never by the whole installation.
    # Leave the old single-slot receipts intact, including refusals and unknowns.
    legacy = work.work_store._root(base=base) / "linked" / ".pilot-start"
    key = origin["call_key"]
    folder = legacy / "calls" / key
    with work.work_store._Lock(folder):
        declined = legacy / ("declined-" + work.digest(key) + ".json")
        if declined.exists():
            saved = json.loads(declined.read_bytes())
            work._check(saved["origin"] == origin, "changed start arguments")
            return saved["response"]
        first = legacy / "intent.json"
        if first.exists() and json.loads(first.read_bytes())["call_key"] == key:
            folder = legacy
        intent = folder / "intent.json"
        refusal = folder / "refused.json"
        if intent.exists():
            work._check(json.loads(intent.read_bytes()) == origin, "changed start arguments")
            if refusal.exists():
                return json.loads(refusal.read_bytes())["response"]
            root = work.locate(base, origin)
            work._check(root, "start outcome unknown, inspect original call")
            result = "[work] " + root + " · повтор квитанции"
        else:
            import forge
            work._check(Path(forge.TASKS_DIR).resolve() ==
                        (Path(base) / "memory/.forge/tasks").resolve(), "wrong Forge store")
            work._check(not refusal.exists(), "start refusal missing its intent")
            # Recover a stamped root even if the intent alone is missing.
            root = work.locate(base, origin)
            run_manager._atomic_json(intent, origin)
            if root:
                result = "[work] " + root + " · повтор квитанции"
            else:
                issued = {}
                result = forge.start(goal, **options, _linked=(proof, issued))
                root = issued.get("root")
                if not root:
                    run_manager._atomic_json(refusal, {"response": result})
                    return result
        import work_exit
        if work_exit.enabled():
            import agent
            work_exit.bind(agent._runs(), ctx, origin['call_key'], root, kind='accept')
        try:
            row = work.materialize(base, root)
            # The start receipt is immutable. Never echo a later private decision on group retry.
            return result + "\n" + _json({"work": {"id": row["id"], "root_id": root,
                                         "revision": 1, "phase": "active",
                                         "reporting_choice": row.get("reporting_choice")}, "timer_created": False})
        except Exception:
            # Forge succeeded. Never present an attempt to repair the projection as a new start.
            return result + "\n" + _json({"root_id": root, "work": "reconcile_from_task",
                                          "repeat_start": False})


def _row(base, root, ctx):
    if not work.enabled() or not isinstance(root, str) or not work.ROOT.fullmatch(root):
        return None
    row = work.read(base, root)
    if row is None:
        try:
            record = work.task(base, root)
        except FileNotFoundError:
            return None
        if not record.get("linked_work"):
            return None
        row = work.materialize(base, root)
    return row if work.admit(row, ctx) else None


def verify(base, fact):
    if fact["kind"] == "verify" and fact["status"] == "passed_unbound":
        return receipts.verify_exit(base, fact["task_id"], fact["unit_id"])
    if fact["kind"] == "loss":
        import work_return
        return work_return.confirmed_loss(base, fact["loss_event"]) or {}
    return receipts.recover(base, fact["review_task_id"] if fact["kind"] == "review"
                            else fact["task_id"], fact["unit_id"])


def status(base, root, ctx, manager=None):
    row = _row(base, root, ctx)
    if not row:
        return ""
    from core import events
    if row["address"]["scope"] != "owner" and ctx.run_id == row["source_run"]:
        return "\n" + _json({"work": {"id": row["id"], "revision": row["revision"]}})
    if manager is not None:
        import work_return
        work_return.sync_polls(base, root, manager)
        if (row["claim"] or {}).get("run_id") == ctx.run_id:
            work_return.capture(base, root, manager, ctx.run_id)
        row = work.read(base, root)
    return "\n" + _json({"work": work.view(row, base=base), "events_enabled": events.enabled(),
                         "results": [dict(key=k, status=r["fact"]["status"],
                                          shown=bool(r["shown"]), decided=bool(r["decision"]))
                                     for k, r in row["results"].items()]})


def agenda(base, ctx):
    if not work.enabled() or ctx is None or ctx.scope != "owner" or ctx.principal_id != "praxis:self":
        return ""
    from core import events
    from datetime import datetime, timezone
    import work_overview
    cards = work.list_cards(base)
    report = work_overview.collect(base, now=datetime.now(timezone.utc), limit=6, lifecycle=cards)
    selected = {row["id"] for row in report["items"] if row["kind"] == "forge"}
    detail = [c for c in cards if c["root_id"] in selected]
    decisions = {c["root_id"]: c["last_decision"] for c in detail}
    progress = ''.join(f"\n{b['id']} · {len(b['received'])}/{len(b['targets'])} · {b['state']}"
                       for card in detail if (b := card.get('return_barrier')))
    return ("\n" + work_overview.render(report, decisions=decisions) + progress + "\n"
            + _json({"linked": detail, "events_enabled": events.enabled()}))


def wait_all(base, execution, ctx, kind, goal, members, manager):
    """Never fall through to the timer path, including on an invalid member."""
    import work_barrier
    work._check(isinstance(members, list) and 2 <= len(members) <= 4
                and all(isinstance(m, dict) and set(m) == {"task_id", "agent_id"}
                        and all(isinstance(v, str) and v for v in m.values()) for m in members),
                "supply 2–4 exact Forge task_id / agent_id pairs")
    args = dict(kind=kind, goal=goal, after_forge_members=members)
    return _json(work_barrier.register(base, execution, ctx, args, manager))


def wait(base, execution, ctx, tid, uid, goal):
    from core import events
    if not work.enabled():
        return None
    fact = receipts.lookup(base, tid, uid)
    if not fact["verified"]:
        try:
            record = work.task(base, tid)
        except (FileNotFoundError, work.Conflict):
            return None
        if record.get("linked_work"):
            raise work.Conflict("target cannot be verified, no timer created")
        return None
    if not _row(base, fact["root"], ctx):
        if work.task(base, fact["root"]).get("linked_work"):
            raise work.Conflict("no authority in this conversation")
        return None
    import agent
    return _json(work.wait(base, fact, execution, ctx, goal=goal, available=events.enabled(),
                           manager=agent._runs()))


@frame_language.pinned
def decide(base, root, execution, ctx, choice, manager):
    if not work.enabled():
        raise work.Conflict("linked work is off")
    row = _row(base, root, ctx)
    work._check(row, "no linked work in this run")
    import work_return
    work_return.sync_polls(base, root, manager, deciding=True)
    claim = row.get("claim") or {}
    if claim.get("run_id") == ctx.run_id:
        work_return.capture(base, root, manager, ctx.run_id)
    if isinstance(choice, dict) and choice.get("action") == "observe":
        import work_observations
        return work_observations.observe(base, root, execution, ctx, choice, manager)

    def verify_shown(proof):
        try:
            if not work_return._shown_valid(manager, proof):
                return False
            # A result that joined the active run as a supplement is proved by
            # the call of its supplement, not by the first bundle's response.
            current = work.read(base, root)
            return all(work_return.presentation_valid(manager, current, key)
                       for key in ((choice.get("results") or []) if isinstance(choice, dict) else [])
                       if (current["results"].get(key) or {}).get("shown") == proof)
        except (OSError, ValueError, KeyError, TypeError, run_manager.RunError):
            return False

    import work_exit
    if work_exit.enabled() and isinstance(choice, dict) and isinstance(choice.get('action'), str) and choice['action'] in work.CHOICES:
        # A previous sibling can expose a new result without changing TASK.md
        # (payload pages). Its text has not yet reached the deciding model.
        for event in manager.iter_events(ctx.run_id, strict=True, reverse=True):
            if event['kind'] == 'model_output':
                break
            if (event['kind'] == 'work_exit_subject' and event['source'] == 'poll'
                    and event['subject'] == root):
                raise work.Conflict(frame_language.text('work.linked.poll_first'))
        linked = work_return._LINKED_GOAL.fullmatch(ctx.goal or '')
        if linked and linked[1] != root and (work.last_decision(row) or {}).get('condition') == 'manual':
            raise work.Conflict(frame_language.text('work.linked.manual_foreign'))
    if work_exit.enabled() and isinstance(choice, dict) and choice.get('action') in ('defer', 'drop', 'block', 'finish'):
        linked = work_return._LINKED_GOAL.fullmatch(ctx.goal or '')
        if linked and linked[1] != root and any(p.get('return_root') == linked[1]
                and p['origin']['run_id'] == ctx.run_id for item in row['results'].values()
                for p in item.get('polls', ())):
            raise work.Conflict(frame_language.text('work.linked.stop_foreign'))
    if work_exit.enabled() and isinstance(choice, dict) and (
            (claim.get('run_id') == ctx.run_id and choice.get('action') in ('block', 'defer', 'finish', 'drop'))
            or (row.get('report') and choice.get('action') in ('block', 'finish', 'drop'))):
        work_exit.before_seal(base, ctx, manager, root)
    decision = work.decide(base, root, execution, ctx, choice,
                           resolve_result=lambda fact: verify(base, fact),
                           verify_shown=verify_shown, manager=manager,
                           reconcile=lambda row, keys: work_return.reconcile(base, row, manager, keys))
    repaired = (decision.get('problem') or {}).get('reconciled_run') or {}
    if (decision['action'] in ('continue', 'resume') or
            (decision['action'] == 'reconcile' and decision['phase'] in ('ready', 'active', 'waiting')
             and repaired.get('proof') and repaired.get('run_unverified'))):
        work_exit.bind(manager, ctx, execution['call_id'], root)
    return _json(decision)



def direct_block(output, call_id, name, args):
    """A durable resume must prove the same direct model call as the first dispatch."""
    blocks = [b for b in (output or {}).get("blocks", ()) if isinstance(b, dict)
              and b.get("type") == "tool_use" and b.get("id") == call_id]
    if (len(blocks) == 1 and blocks[0].get("name") == name
            and work.matches_dispatch(name, blocks[0].get("input"), args)):
        return blocks[0]
    return None


def owns(base, tid, uid):
    if not work.enabled():
        return False
    fact = receipts.lookup(base, tid, uid)
    if not fact["verified"]:
        return False
    return bool(work.task(base, fact["root"]).get("linked_work"))


def poll_response(origin, fact, out):
    """One canonical representation for both rendering and verifying a direct poll."""
    marker = "linked-result:" + work.digest([origin, fact["key"], work.digest(out)])
    summary = dict(key=fact["key"], source=fact["kind"], status=fact["status"],
                   verdict=fact.get("verdict"), sha256=fact["result_sha"])
    return marker, out + "\n" + marker + "\n" + _json(summary)


def _read_hold(execution, linked, row, fact, origin, *, page=None, preview=False):
    """Refuse locally before a new read can strand this or another window."""
    import agent
    import work_return
    foreign = linked and linked[1] != fact['root']
    if foreign and (row['phase'] in work.STOPPED or row.get('claim')):
        return '[work] ' + frame_language.text('work.linked.busy')
    if row['author_phase'] in work.PAUSED:
        return '[work] ' + frame_language.text('work.linked.paused')
    if (foreign and row.get('report')) or execution.get('_decision_tools') is False:
        item = row['results'].get(fact['key'], dict(fact=fact))
        if preview or work_return.needs_decision(agent._runs(), item, origin, row, page):
            return ('[work] ' + frame_language.text('work.linked.promised')
                    if foreign and row.get('report') else
                    '[work] ' + frame_language.text('work.linked.need_tools'))
    return ''


def selector_error():
    return '[work] ' + frame_language.text('work.linked.selector')


def canonical_read(tid, action):
    # Forge strips and lowercases selectors; the evidence journal must instead
    # match the exact arguments the model saw. Never render under two identities.
    return (isinstance(tid, str) and tid == tid.strip() and tid not in ('', '.', '..')
            and '/' not in tid and '\\' not in tid and ':' not in tid
            and isinstance(action, str) and action == action.strip().lower())


def review_route(base, tid, *, launching=False):
    """Only aggregate status can present a linked review, not a launch or a child."""
    if not isinstance(tid, str) or not work.ROOT.fullmatch(tid):
        return None
    try:
        task = work.task(base, tid)
    except FileNotFoundError:
        return None  # Keep the original Forge diagnostic for a missing task.
    if launching:
        return tid if task.get('linked_work') else None
    if not task.get('self_review') or not task.get('coordinator_task_id'):
        return None
    root = task['coordinator_task_id']
    if work.ROOT.fullmatch(root) and work.task(base, root).get('linked_work'):
        return review_pointer(root, task['coordinator_review_id'])


def review_pointer(root, rid, **detail):
    return _json(dict(**detail, read_via=dict(tool='coding_review', action='status',
                                              task_id=root, review_id=rid),
                      hint=frame_language.text('work.linked.review_pointer')))


def nested_hold(base, ctx, tid):
    """Diagnostics have no direct proof, so cannot prove a cross-case reread."""
    import work_exit
    import work_return
    if not work_exit.enabled() or not isinstance(tid, str) or not work.ROOT.fullmatch(tid):
        return ''
    linked = work_return._LINKED_GOAL.fullmatch(getattr(ctx, 'goal', '') or '')
    if linked and linked[1] != tid:
        try:
            if work.task(base, tid).get('linked_work'):
                return '[work] ' + frame_language.text('work.linked.nested_other')
        except (OSError, ValueError, work.Conflict):
            return '[work] ' + frame_language.text('work.linked.unknown_other')
    return ''


@frame_language.pinned
def poll(base, execution, ctx, tid, uid, render, *, tool="coding_agent"):
    """Render once, within a verified version. Never certify a pre-rendered string."""
    if not callable(render):
        return render
    if not work.enabled() or not execution:
        return render()
    args = execution.get("args") or {}
    action, field = {"coding_agent": ("poll", "agent_id"),
                     "coding_review": ("status", "review_id"),
                     "coding_verify": ("poll", "verification_id")}[tool]
    default = "status" if tool == "coding_review" else ""
    if not uid or (args.get("action") or default, args.get("task_id"), args.get(field)) != (
            action, tid, uid):
        return render()
    try:
        origin = work._identity(execution, ctx, tool, args)
    except work.Conflict:
        if tool == 'coding_agent' and (hold := nested_hold(base, ctx, tid)):
            return hold
        import work_exit
        if (tool == 'coding_review' and work_exit.enabled() and isinstance(uid, str)
                and uid.startswith('review-') and review_route(base, tid, launching=True)):
            return review_pointer(tid, uid)
        return render()
    fact, matches = receipts.prepare_poll(base, tid, uid, tool)
    out = render()
    if not work.enabled():
        return out
    import work_return
    linked = work_return._LINKED_GOAL.fullmatch(getattr(ctx, "goal", "") or "")
    import work_exit
    guarded = bool(linked or work_exit.enabled())
    if not receipts.Outcome.read(fact).can_finish_wait:
        # A nested worker reports to its immediate parent. Its diagnostic
        # poll, even in a return, isn't evidence for the coordinator.
        if tool == 'coding_agent' and fact.get('reason') == 'nested_unit':
            if linked and receipts.lookup(base, tid, uid).get('reason') != 'nested_unit':
                return '[work] ' + frame_language.text('work.linked.nested_changed')
            return nested_hold(base, ctx, tid) or out
        # A critic can finish before Forge publishes the common result. Keep
        # progress visible, but do not expose an unbound full report as a read.
        if (work_exit.enabled() and tool == 'coding_review' and work.ROOT.fullmatch(tid)
                and isinstance(uid, str) and uid.startswith('review-')):
            view = json.loads(out)
            critics = view.get('critics') or []
            if (any('report' in part or 'unverified_notes' in part for part in critics)
                    or view.get('unverified_checkpoint_notes') or view.get('review_leads')) and work.task(base, tid).get('linked_work'):
                return _json(dict(task_id=tid, id=uid, result_pending=True,
                                  executions=[part.get('execution') for part in critics],
                                  reason=fact.get('reason'),
                                  hint=frame_language.text('work.linked.aggregate')))
        # Host/Windows Forge tasks can be polled but cannot own a linked card.
        if not (guarded and tool == "coding_agent" and receipts.worker_result_rendered(out)
                and work.ROOT.fullmatch(tid) and work.task(base, tid).get("linked_work")):
            return out
        # The worker may have finished inside render(). Bind these exact bytes
        # or refuse them locally. Never render a second time or rebind a prior result.
        completed = receipts.completed_worker_poll(base, tid, uid, fact)
        if not completed and work_exit.enabled():
            return '[work] ' + frame_language.text('work.linked.unconfirmed')
        work._check(completed, "unconfirmed worker result during linked poll")
        fact, matches = completed
    preview = not matches(out)
    if preview and not (guarded and matches(out, preview=True)):
        if guarded and work.ROOT.fullmatch(fact["root"]) and work.task(base, fact["root"]).get("linked_work") and (
                tool != "coding_agent" or fact["kind"] == "worker"):
            if work_exit.enabled():
                return '[work] ' + frame_language.text('work.linked.revision')
            raise work.Conflict("linked poll changed during rendering")
        return out
    try:
        row = _row(base, fact["root"], ctx)
        if not row:
            return out
        marker, text = ("", out) if preview else poll_response(origin, fact, out)
        # A short answer can fit in a preview that omits its trace. It changes
        # the reader's decision, never the evidence used to certify completion.
        answer = preview and work_exit.enabled() and 'result' in json.loads(out.partition('\n--- worker log ---\n')[0])
        inline = dict(origin=origin, marker=marker, response_sha256=work.digest(text))
        if linked:
            inline["return_root"] = linked[1]
            if preview:
                inline["preview_only"] = True
        if work_exit.enabled() and (not linked or linked[1] != fact['root']):
            import agent
            if (work.last_decision(row) or {}).get('condition') == 'manual':
                # A read of an already presented version belongs to the reader's
                # journal. It must not revise the paused task, even for a poll.
                try:
                    repeat = not preview and work_return.manual_repeat(base, row, agent._runs(), fact, out)
                except (work.Conflict, run_manager.RunError, OSError):
                    return '[work] ' + frame_language.text('work.linked.read_changed')
                if not repeat:
                    return '[work] ' + frame_language.text('work.linked.manual_read')
                execution['_linked_poll'] = dict(root=fact['root'], key=fact['key'], reread=inline)
                return text
            if hold := _read_hold(execution, linked, row, fact, origin, preview=preview):
                return hold
            if preview and not linked:
                if answer:
                    item = row['results'].get(fact['key'], dict(fact=fact))
                    if work.barrier.withhold_poll(row, item, inline):
                        return '[work] ' + frame_language.text('work.linked.group')
                    _bind_read(base, ctx, origin, fact, item, preview=True)
                return out
        item = work.observe(base, fact, inline=inline)
        if item is None or (inline not in item.get("polls", ()) and item.get("barrier_id")):
            return "[work] " + frame_language.text("work.linked.closing" if item is None else "work.linked.group")
        if linked:
            work._check(inline in item["polls"], "linked poll not recorded")
            execution["_linked_poll"] = dict(root=fact["root"], key=fact["key"])
        if not preview or answer:
            _bind_read(base, ctx, origin, fact, item, preview=preview)
        return text
    except work.Conflict:
        if guarded:
            raise
        return out


def _bind_read(base, ctx, origin, fact, item, page=None, *, preview=False):
    import work_exit
    if not work_exit.enabled():
        return
    import agent
    import work_return
    row = work.read(base, fact['root'])
    manager = agent._runs()
    if page is not None:
        manager.append_event_once(ctx.run_id, 'work_exit_page', 'page:' + origin['call_key'],
                                  origin=origin, result_key=fact['key'], subject=fact['root'])
    if preview:
        manager.append_event_once(ctx.run_id, 'work_exit_answer', 'answer:' + origin['call_key'],
                                  origin=origin, result_key=fact['key'], subject=fact['root'])
    if work_return.needs_decision(manager, item, origin, row, page, preview=preview):
        work_exit.bind(manager, ctx, origin['call_key'], fact['root'], kind='poll', revision=row['revision'])


@frame_language.pinned
def result_page(base, execution, ctx, tid, uid, text):
    """Direct, pinned result pages affect exit only, never evidence for finish."""
    if not execution or not isinstance(text, str):
        return text
    args = execution.get('args') or {}
    try:
        origin = work._identity(execution, ctx, 'coding_agent', args)
        page = json.loads(text)
    except (work.Conflict, json.JSONDecodeError):
        return nested_hold(base, ctx, tid) or text
    if (not isinstance(page, dict) or not page.get('text') or args.get('kind') != 'result'
            or args.get('action') != 'payload' or args.get('task_id') != tid or args.get('agent_id') != uid):
        return text
    fact = receipts.recover(base, tid, uid)
    if not fact.get('verified'):
        if (fact.get('reason') != 'nested_unit' and work.ROOT.fullmatch(tid)
                and work.task(base, tid).get('linked_work')):
            return '[work] ' + frame_language.text('work.linked.missing_result')
        return nested_hold(base, ctx, tid) or text
    if fact.get('kind') != 'worker' or not _row(base, fact['root'], ctx):
        return text
    if page.get('sha256') != fact['result_sha']:
        return '[work] ' + frame_language.text('work.linked.page_changed')
    # A Forge page can exceed the host's inline budget. Return a real cursor
    # instead of letting ResultRef silently remove the middle of the page.
    import agent
    budget = agent._tool_inline_chars('coding_agent', text)
    while len(text) > budget and len(page['text']) > 1:
        page['text'] = page['text'][:len(page['text']) // 2]
        page['next_offset'] = page['offset'] + len(page['text'])
        text = json.dumps(page, ensure_ascii=False)
    row = work.read(base, fact['root'])
    if (work.last_decision(row) or {}).get('condition') == 'manual':
        return '[work] ' + frame_language.text('work.linked.manual_page')
    item = row['results'].get(fact['key'], dict(fact=fact, polls=[]))
    import work_return
    linked = work_return._LINKED_GOAL.fullmatch(ctx.goal or '')
    if work.barrier.withhold_poll(row, item, dict(origin=origin)):
        return '[work] ' + frame_language.text('work.linked.group')
    if hold := _read_hold(execution, linked, row, fact, origin, page=page):
        return hold
    _bind_read(base, ctx, origin, fact, item, page)
    return text


@frame_language.pinned
def describe_pilot(tools, reminder, agenda_tool):
    """Extend a translated per-turn copy. Never mutate shared stock tools."""
    import work_exit
    if reminder:
        if work_exit.enabled():
            kind = reminder['input_schema']['properties']['kind']
            if 'linked_window' not in kind['enum']:
                kind['enum'].append('linked_window')
            kind['description'] = ' | '.join(kind['enum'])
            reminder['description'] += ' ' + frame_language.text('work.linked.alarm')
        reminder["description"] += " " + frame_language.text("work.wait")
        reminder["input_schema"]["properties"]["after_forge_members"] = {
            "type": "array", "minItems": 2, "maxItems": 4,
            "description": frame_language.text("work.linked.members"),
            "items": {"type": "object", "additionalProperties": False, "required": ["task_id", "agent_id"],
                      "properties": {"task_id": {"type": "string"}, "agent_id": {"type": "string"}}}}

    if agenda_tool:
        agenda_tool["description"] += " " + frame_language.text("work.agenda")
    session = next((x for x in tools if x.get("name") == "coding_session"), None)
    if not session:
        return
    props = session["input_schema"]["properties"]
    if "work" not in props["action"]["enum"]:
        props["action"]["enum"].append("work")
    field = props["work"] = {
      "type": "object",
      "additionalProperties": False,
      "required": [
        "action"
      ],
      "properties": {
        "action": {
          "type": "string",
          "enum": [
            "accept",
            "continue",
            "defer",
            "block",
            "resume",
            "drop",
            "finish",
            "reconcile",
            "observe"
          ]
        },
        "bounds": {
          "type": "string"
        },
        "next_move": {
          "type": "string"
        },
        "revision": {
          "type": "integer",
          "minimum": 1
        },
        "reason": {
          "type": "string"
        },
        "resume_on": {
          "type": "string"
        },
        "requirements": {
          "type": "array",
          "items": {
            "type": "object",
            "additionalProperties": False,
            "required": [
              "kind"
            ],
            "properties": {
              "kind": {
                "type": "string",
                "enum": [
                  "research",
                  "worker",
                  "review",
                  "verify"
                ]
              },
              "sources": {
                "type": "array",
                "items": {
                  "type": "object",
                  "additionalProperties": False,
                  "required": [
                    "path",
                    "sha256"
                  ],
                  "properties": {
                    "path": {
                      "type": "string"
                    },
                    "sha256": {
                      "type": "string"
                    },
                    "start": {
                      "type": "integer",
                      "minimum": 0
                    },
                    "end": {
                      "type": "integer",
                      "minimum": 1
                    }
                  }
                }
              }
            }
          }
        },
        "observation": {
          "type": "object",
          "additionalProperties": False,
          "required": [
            "criterion",
            "path",
            "offset",
            "limit"
          ],
          "properties": {
            "criterion": {
              "type": "integer",
              "minimum": 1
            },
            "path": {
              "type": "string"
            },
            "offset": {
              "type": "integer",
              "minimum": 0
            },
            "limit": {
              "type": "integer",
              "minimum": 1,
              "maximum": 1000
            }
          }
        },
        "results": {
          "type": "array",
          "items": {
            "type": "string"
          }
        },
        "checks": {
          "type": "array",
          "items": {
            "type": "object",
            "required": [
              "key",
              "detail"
            ],
            "additionalProperties": False,
            "properties": {
              "key": {
                "type": "string"
              },
              "also": {
                "type": "array",
                "items": {
                  "type": "string"
                }
              },
              "detail": {
                "type": "string"
              }
            }
          }
        }
      }
    }
    field["description"] = frame_language.text("work.schema")
    fields = field["properties"]
    fields["requirements"]["description"] = frame_language.text("work.requirements")
    fields["observation"]["description"] = frame_language.text("work.observe")
    fields["checks"]["description"] = frame_language.text("work.checks")
    for name in ("resume_barrier", "blocked_by", "report_required", "report_text"):
        fields[name] = {"type": "boolean" if name == "report_required" else "string",
                        "description": frame_language.text("work.linked." + name)}
    if work_exit.enabled():
        field['description'] = frame_language.text('work.linked.schema')
        fields['automatic_return'] = dict(type='boolean', description=frame_language.text('work.linked.automatic_return'))
        fields['next_move']['description'] = frame_language.text('work.linked.next_move')
        fields['resume_on']['description'] = frame_language.text('work.linked.resume_on')
