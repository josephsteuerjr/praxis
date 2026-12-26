"""An authored set of exact Forge inputs. The linked card owns every transition."""
from __future__ import annotations

import work_receipts
from forge_outcome import Execution, Outcome

SCHEMA = "praxis.linked-return-barrier.v1"


def _identity(root, targets, origin):
    from work_lifecycle import digest
    return "barrier-" + digest([root, targets, origin["run_id"], origin["call_id"]])


def members(row):
    """Current, non-superseded keys in declaration order. Never choose a conflict."""
    b = row.get("return_barrier")
    if not b:
        return {}
    found = {}
    for key, item in row["results"].items():
        if item.get("barrier_id") == b["id"] and not item.get("superseded"):
            target = item["fact"]["target"]
            found[target] = key if target not in found else None
    return {target: found[target] for target in b["targets"] if found.get(target)}


def resolved(row):
    b = row.get("return_barrier")
    if not b:
        return True
    group = members(row)
    return len(group) == len(b["targets"]) and all(row["results"][k]["decision"] for k in group.values())


def validate(row):
    """Bind the mutable projection to the original direct call and first ready revision."""
    import work_lifecycle as work
    b = row.setdefault("return_barrier", None)
    resume = row.get("resume_barrier", "")
    if b is None:
        work._check(not resume and not any(e["action"] == "wait_all" for e in row["history"]),
                    "missing return barrier")
        return
    rev = b["created_revision"]
    targets = b["targets"]
    work._check(b["schema"] == SCHEMA and b["kind"] == "all" and b["root"] == row["root_id"]
                and type(rev) is int and 1 <= rev <= row["revision"]
                and 2 <= len(targets) <= 4 and sorted(set(targets)) == targets,
                "invalid return barrier")
    entry = row["history"][rev - 1]
    origin = entry["origin"]
    work._check(entry["action"] == "wait_all" and entry["revision"] == rev
                and not any(e["action"] == "wait_all" for e in row["history"][rev:])
                and work._authored(row, entry, "remind_self")
                and b["created_run"] == origin["run_id"] and b["created_call"] == origin["call_id"]
                and b["id"] == entry["barrier_id"] == _identity(b["root"], targets, origin)
                and entry["targets"] == targets and entry["wait_goal"] == b["goal"]
                and (not resume or (resume == b["id"] and not row.get("resume_on")
                                     and row["author_phase"] == "deferred")),
                "unverified barrier declaration")
    decision = next((e for e in reversed(row["history"]) if e["action"] in work.CHOICES), {})
    named = decision.get("resume_barrier")
    if resume or named:
        work._check(decision.get("action") == "defer" and named == b["id"]
                    and not decision.get("resume_on") and decision["revision"] > rev
                    and work._authored(row, decision, "coding_session")
                    and (resume or row["author_phase"] == "active"),
                    "unverified barrier pause")
    group = members(row)
    if named and not resume:
        work._check(b["ready_revision"] and len(group) == len(targets)
                    and all(row["results"][key].get("via_barrier") == named for key in group.values()),
                    "unverified barrier release")
    decisions = {e.get("origin", {}).get("call_key"): e for e in row["history"][rev:]
                 if e["action"] in work.CHOICES}
    for key in group.values():
        item = row["results"][key]
        if item["decision"]:
            chosen = decisions.get(item["decision"])
            work._check(item["shown"] and chosen and key in chosen["results"]
                        and work._authored(row, chosen, "coding_session"),
                        "unverified barrier decision")
    ready = b["ready_revision"]
    markers = [e["revision"] for e in row["history"][rev-1:] if e.get("ready_barrier") == b["id"]]
    work._check(markers == ([] if ready is None else [ready]), "missing or repeated ready revision")
    if ready is not None:
        work._check(type(ready) is int and rev <= ready <= row["revision"]
                    and row["history"][ready-1].get("ready_barrier") == b["id"],
                    "unverified barrier readiness")
    if row.get("reconciliation"):
        return
    for target in targets:
        key = group.get(target)
        wait = row["waits"].get(target)
        item = row["results"].get(key)
        fact = item["fact"] if item else wait
        work._check(bool(wait) != bool(item) and fact["target"] == target and fact["root"] == b["root"]
                    and (item or wait).get("barrier_id") == b["id"]
                    and (not item or (item["expected"] and (ready or item["muted"]))),
                    "barrier member changed")
    if ready is not None:
        work._check(len(group) == len(targets) and row["history"][ready-1]["ready_keys"] == list(group.values()),
                    "barrier input version changed")


def available(fact, pairs):
    # All critics on this child designate one review, including for legacy alarms.
    agents = fact["members"] if fact["kind"] == "review" else [fact["agent_id"]]
    return all((fact["task_id"], uid) not in pairs for uid in agents)


def _poll_busy(manager, item):
    """A rendered poll in a running batch can still enter its next model input."""
    import work_lifecycle as work
    import work_return
    for inline in item.get("polls", ()):
        rid = inline["origin"]["run_id"]
        if work_return._dir_state(manager, rid) is None:
            return True
        if (manager.manifest(rid)["status"] not in work.run_manager.TERMINAL_STATUSES
                or work_return._poll_proof(manager, inline, fact=item["fact"])):
            return True
    return False


def register(base, execution, ctx, args, manager):
    """Serialize group creation across roots. The only receipt lives in TASK.md."""
    import work_lifecycle as work
    origin = work._identity(execution, ctx, "remind_self", args)
    goal = work._text(args["goal"])
    work._check(work.enabled() and ctx.scope == "owner" and ctx.principal_id == "praxis:self" and not ctx.work_id
                and not ctx.origin_chat_id and not ctx.delivery_chat_id and not ctx.origin_message_ids
                and args.get("kind") in ("wake", "window"), "direct private Forge reminder required")
    try:
        with work.work_store._Lock(work.work_store._root(base=base) / "linked"):
            return _register(base, origin, ctx, args, goal, manager)
    except work.Conflict:
        raise
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            work.run_manager.RunError, work.work_store.WorkConflict) as exc:
        # A failed fsync may follow a successful replace. Only replay this call.
        raise work.Conflict("cannot verify registration; inspect this call before retrying") from exc


def _register(base, origin, ctx, args, goal, manager):
    from core import events
    import tasks
    import work_lifecycle as work
    import work_reporting
    import work_return
    # A retry can outlive its worker files or encounter reassigned coordinates.
    # Never derive the scope of an existing call from today's first worker.
    root = None
    for tid in work.roots(base):
        try:
            prior = work.read(base, tid)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue  # A damaged sibling cannot authorize a replay.
        if prior and origin["call_key"] in prior["calls"]:
            work._check(root is None, "ambiguous reminder identity")
            root = tid
    replay = root is not None
    if not replay:
        first = work_receipts.lookup(base, **args["after_forge_members"][0])
        root = first["root"] if first["verified"] else None
    work._check(root and work.read(base, root), "unverified or unlinked target")
    with work.work_store._Lock(work._location(base, root)):
        row = work.read(base, root)
        work._check(work.enabled() and row and work.admit(row, ctx)
                    and work._verified(work.task(base, root))["seal"] == row["start_seal"], "no selected work")
        old = work._call(row, origin)
        if old:
            work._check(old["action"] == "wait_all", "different reminder")
            return old
        if replay:
            raise work.Conflict("missing reminder receipt")
        claim = row.get("claim")
        work._check(not claim or (claim["run_id"] == ctx.run_id and "close_only" not in claim),
                    "another run owns this work or the decision is closing")
        work._check(events.enabled() and not row.get("reconciliation") and row["phase"] != "reporting"
                    and row["author_phase"] not in work.CLOSED, "linked return unavailable")
        work_reporting.require_release(row)
        work._check(resolved(row), "another barrier still awaits a decision")
        pairs = tasks.selected_forge_pairs()
        facts = {}
        for index, member in enumerate(args["after_forge_members"]):
            fact = first if index == 0 else work_receipts.lookup(base, **member)
            target = fact["target"]
            work._check(fact["verified"] and fact["kind"] in ("worker", "review", "verify")
                        and fact["root"] == root and target not in facts
                        and available(fact, pairs) and target != row.get("resume_on"),
                        "distinct available targets of one linked root required")
            prior = row["waits"].get(target)
            work._check(not prior or work_receipts.matches_target(prior, fact), "assignment changed")
            facts[target] = fact
        targets = sorted(facts)
        bid = _identity(root, targets, origin)
        b = dict(schema=SCHEMA, id=bid, kind="all", root=root, targets=targets, goal=goal,
                 created_run=ctx.run_id, created_call=origin["call_id"],
                 created_revision=row["revision"] + 1, ready_revision=None)
        for target, fact in facts.items():
            current = [(k, i) for k, i in row["results"].items()
                       if i["fact"]["target"] == target and not i.get("superseded")]
            if not current:
                row["waits"][target] = dict(fact, barrier_id=bid, wait_goal=goal)
                continue
            work._check(len(current) == 1, "ambiguous barrier member")
            key, item = current[0]
            work._check(key not in work.claim_keys(claim) and not item.get("decision")
                        and not item.get("shown") and not item.get("settled")
                        and work_receipts.matches_target(fact, item["fact"])
                        and work_return._source_state(base, row, key) is True
                        and not work_return._foreign_pending(manager, row, key)
                        and not _poll_busy(manager, item), "member already used or unverifiable")
            item.update(expected=True, muted=True, wait_goal=goal, barrier_id=bid)
        row["return_barrier"] = b
        refresh(base, row)
        state = view(row)
        # The card lock cannot freeze external assignments or the Forge link.
        # Re-read in reverse order so the first observed member is checked last.
        pairs = tasks.selected_forge_pairs()
        for member in reversed(args["after_forge_members"]):
            fresh = work_receipts.lookup(base, **member)
            saved = facts.get(fresh["target"])
            work._check(fresh["verified"] and saved and available(fresh, pairs)
                        and saved["agent_id"] == fresh["agent_id"]
                        and work_receipts.matches_target(saved, fresh)
                        and work_receipts.matches_target(fresh, saved), "barrier assignment changed")
        work._check(work.enabled() and events.enabled() and not row.get("reconciliation")
                    and work._verified(work.task(base, root))["seal"] == row["start_seal"],
                    "barrier evidence or route unavailable")
        return work.register(base, row, origin, action="wait_all", reason=row["reason"],
                             next_move=row["next_move"], wait_goal=goal, targets=targets, barrier_id=bid,
                             received=state["received"], missing=state["missing"], state=state["state"],
                             route="forge_event", timer_created=False,
                             **work.wait_effect(row, members(row).values()))


def withhold_poll(row, item, inline):
    """A poll may observe a member, but cannot take its first presentation alone."""
    import work_lifecycle as work
    b = row.get("return_barrier")
    fact = item["fact"]
    if not inline or not b or fact["target"] not in b["targets"]:
        return False
    # A bound verification report has a new key. Its matched terminal exit
    # belongs to the bundle; the report must earn its own proof by polling.
    if item.get("report_for"):
        original = members(row).get(fact["target"])
        return original != item["report_for"] or not row["results"][original]["shown"]
    key = fact["key"]
    if row["results"].get(key, {}).get("shown"):
        return False
    # Inside the owning run she may inspect the bodies from her bundle even
    # before capture() pins its response. An unrelated claim is not that bundle.
    claim = row.get("claim") or {}
    return not (claim.get("run_id") == inline["origin"]["run_id"] and key in work.claim_keys(claim))


def mute_group(row, item):
    """A late quiet notice withdraws the pending set, not just the last arrival."""
    b = row.get("return_barrier")
    if b and item.get("barrier_id") == b["id"]:
        for key in members(row).values():
            peer = row["results"][key]
            if not peer["shown"]:
                peer.update(muted=True, paused=False)


def refresh(base, row):
    """Run inside an existing card transaction. No independent save or dispatch."""
    import work_lifecycle as work
    import work_return
    b = row.get("return_barrier")
    if not b or row.get("reconciliation") or row["author_phase"] in work.CLOSED:
        return False
    group = members(row)
    if len(group) != len(b["targets"]):
        return False
    keys = list(group.values())
    items = [row["results"][k] for k in keys]
    outcomes = [Outcome.read(i["fact"]) for i in items]
    release = (row.get("resume_barrier") == b["id"] and row["author_phase"] == "deferred"
               and all(o.can_release_pause for o in outcomes)
               and "close_only" not in (row.get("claim") or {}))
    if b["ready_revision"] and not release:
        return False
    if any(i.get("quiet") or i["shown"] or i.get("settled") or i["decision"] for i in items):
        return False
    if not all(o.can_finish_wait for o in outcomes):
        return False
    states = [work_return._source_state(base, row, k) for k in keys]
    if False in states:
        work.hold(row, "barrier evidence changed before readiness", keys)
        return True
    if None in states:
        return False
    if not b["ready_revision"]:
        b["ready_revision"] = row["revision"] + 1
    if release:
        row["author_phase"] = "active"
        row["resume_barrier"] = ""
    for item in items:
        item["muted"] = item["paused"] = row["author_phase"] != "active"
        if release:
            item["via_barrier"] = b["id"]
    return True


def view(row, base=None):
    b = row.get("return_barrier")
    if not b:
        return None
    group = members(row)
    invalid = bool(row.get("reconciliation"))
    if base is not None and group:
        import work_return
        current = {t: k for t, k in group.items() if work_return._source_state(base, row, k) is True}
        invalid |= len(current) != len(group)
        group = current
    items = [row["results"][k] for k in group.values()]
    cancelled = any(Outcome.read(i["fact"]).execution == Execution.CANCELLED for i in items)
    quiet = any(i.get("quiet") and not i["shown"] for i in items)
    from work_lifecycle import claim_keys
    keys = set(claim_keys(row.get("claim")))
    if any(i["shown"] for i in items) and not (b["ready_revision"] and all(i["shown"] for i in items)):
        invalid = True  # An independent poll cannot supply a partial barrier presentation.
    state = ("needs_reconciliation" if invalid else
             "settled" if items and all(i.get("settled") for i in items) and b["ready_revision"] else
             "presented" if items and all(i["shown"] for i in items) and b["ready_revision"] else
             "reserved" if keys.intersection(group.values()) else
             "cancelled" if cancelled or row["author_phase"] == "dropped" else
             "ready" if b["ready_revision"] and not quiet else "pending")
    return dict(b, state=state, selected=row.get("resume_barrier") == b["id"], held_quiet=quiet,
                received=list(group), missing=[t for t in b["targets"] if t not in group],
                outcomes=[dict(target=t, key=k, status=row["results"][k]["fact"]["status"],
                               **Outcome.read(row["results"][k]["fact"]).fields()) for t, k in group.items()])


def page(row, candidates, limit=50):
    """Put a complete group first or withhold the entire group, including on retries."""
    b = row.get("return_barrier")
    if not b:
        return candidates[:limit]
    keys = list(members(row).values())
    tagged = set(keys)
    rest = [k for k in candidates if k not in tagged]
    if b["ready_revision"] and len(keys) == len(b["targets"]) and tagged.issubset(candidates):
        if all(row["results"][k].get("via_barrier") for k in keys):
            return keys
        return (keys + rest)[:limit]
    return rest[:limit]


def bundle_fields(row, keys):
    """Also verify old presentations after a later step installs another declaration."""
    import work_lifecycle as work
    first = row["results"][keys[0]].get("barrier_id")
    ids = {row["results"][k].get("barrier_id") for k in keys} - {None}
    if not ids:
        return {}
    work._check(ids == {first}, "mixed or reordered barrier")
    declaration = next((e for e in row["history"] if e.get("barrier_id") == first), None)
    ready = next((e for e in row["history"] if e.get("ready_barrier") == first), None)
    work._check(declaration and declaration["action"] == "wait_all"
                and work._authored(row, declaration, "remind_self") and ready
                and ready["ready_keys"] == keys[:len(declaration["targets"])]
                and [row["results"][k]["fact"]["target"] for k in ready["ready_keys"]] == declaration["targets"],
                "incomplete barrier bundle")
    return dict(barrier_id=first, ready_revision=ready["revision"], barrier_goal=declaration["wait_goal"],
                barrier_targets=declaration["targets"])
