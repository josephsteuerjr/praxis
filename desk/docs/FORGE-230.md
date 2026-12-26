# Forge observations and ordinary review

## One journal, two views

`deskd/forge_reader.py` reads Forge's own task/unit directories; there is no UI task store. The compact read-only roster is **above Turns** in the chat's right column. Its **Открыть обзор →** button navigates to **Сейчас** and opens the **Субагенты** disclosure, whose separate shared-controller instance exposes the existing explicit owner intent/receipt controls. Plans no longer owns this viewer. Now observes only while mounted and the disclosure is open; closing it or leaving Now aborts reads and releases the activity listener, never cancels work. The same owner's disclosure/expansion state survives navigation, while changing owner/agent scope discards the former audience's DOM. Changing conversation keeps the selected agent's team tree. Both views read canonical Forge records, not a duplicate task/status store.

The owner-only `GET /api/forge/tasks?view=active&limit=20&cursor=…` returns `{active,recent,next_cursor}`. `active` contains every unfinished participant tree, including an old worker and a child whose parent task/result ended. It is not cropped by the recent page. Unknown, queued, paused, waiting and Stop-pending remain nonterminal. Recently completed teams are keyset-paged by observed completion/identity; the cursor never authorizes an effect. The legacy no-view list remains for existing consumers.

The runtime owner writes dated `liveness.json` observations bound to `task_id`, `unit_id`, exact supervisor PID and captured process birth. `forge_liveness` uses the installed psutil OS adapter; absent adapter, denied process read, legacy missing birth, or damaged identity means **unknown**, not dead. `alive` says the exact process was observed alive at the recorded time, not that it remains alive after disconnect. These presentation records never authorize Stop, replacement or custody transfer. The existing runtime maintenance tick observes even while admission is paused. It reuses bounded admission discovery for current units, not a full terminal-history scan; old unfinished children and new units remain discoverable. Already observed live identities stay tracked across result publication until an exact exit observation. Legacy missing birth stays unknown. A result is not process-exit evidence.

The viewer retains keyed nodes, selected content and focusable references when a poll changes only observations. Complete arguments/results use existing hash-addressed endpoints; Unicode offsets count code points. A cursor/generation/hash mismatch is an error, not a partial success. A network failure keeps the last tree; changing owner/agent scope aborts reads and discards the former audience's DOM. Details are owner-only over HTTP and the tunnel. Paired/public clients do not receive private text or locators; the older sanitized `/api/forge` projection remains separate.

## Teams, waits and current attempts

`coding_swarm(action="cast", task_id=…, plan='{"team":"trace","brief":"Check both import paths"}')` returns editable assignments. It neither saves a plan nor starts a process. `studio` gives five design perspectives, `trace` four investigative ones and `jury` three advisory ones, all read-only. Change the returned JSON, add other roles or dependency edges, then call `plan` and `start`. These are starting points, not a limit on the number of workers in a role. A reviewer in this plan is not a frozen-source review verdict.

`max_active_workers` on the task and `max_parallel` on the plan are optional positive ceilings. Omitting them on new work enables memory-based admission. Linux uses the tightest visible host/cgroup headroom; Windows uses available physical memory and macOS the packaged psutil adapter. Each new process needs a planning allowance (192 MiB) after a reserve of 10% or 128 MiB, whichever is larger. The scheduler also accounts for siblings still starting. This is a per-task estimate, not a machine-wide quota. When a sample is missing or insufficient, the request keeps its place and its identity in the durable queue. Launching a new writer also requires exclusive access to the physical workspace. Existing explicit ceilings, ordinary editor checks and dedicated update/review routes remain in force.

An ordinary participant can use `mesh` to spawn children, send addressed notes, wait for `any` or `all`, view the roster, read paged answers and cancel descendants. A wait releases its slot, not its journal. Receiving an answer by mail does not accept it as a prerequisite. The coordinator records the decision on the exact `result_sha256` through `coding_agent(action="disposition", …)`. Rework can invalidate dependent results even when the old answers still exist. `coding_swarm` can also `spawn`, `send` or `cancel` with a stable `request_id` in the JSON `plan`; reusing a key with different arguments is refused. `view` and `read` are observations. `admission_failed` requires explicit attention; the automatic queue does not retry a refusal as a new assignment.

Open a team in **Now → Subagents** to see pending assignments and results awaiting a decision. Expand participant details for logical parent, dependency IDs, current wait and physical owner. Only the current attempt inherits the logical plan's state. **Stop branch** still addresses an exact physical ID and observed generation. Descendant custody is checked separately from the existence of an answer. A directory containing only the publisher's temporary request is not yet a worker. A damaged request or a missing request beside existing results remains an error.

## Integration evidence

Check the team completion record separately from individual answers. A closed task is not necessarily a merge. The owner reader uses the shipped verifier for the exact operation and task before displaying a merge SHA or verification ID. An interruption while publishing keeps the result unconfirmed. Recovery may recognize the same two parents, tree and operation marker in the last 256 first-parent commits; it does not issue a second merge. Divergent branches require a Git version supporting `merge-tree --write-tree`. A detached verification matrix retains its launch claim; a repeated delivery cannot create another check tree. See [proposal checks and recovery](PROPOSAL-RECOVERY.md) and [linked work and reporting](WORK_RETURNS_2612.md).

## Ordinary review is a capability, not a completion permission

Ordinary self-development can finish without a reviewer, skip or BLOCKED override. Critics' actual findings are retained, never rewritten into PASS. `self_review` extends the existing frozen-subject panel to plans, changes and task results; supplied effect descriptions are authored claims, not independently observed effect receipts. Explicit configured automatic self-edit review remains supported; the default is opt-in. Seed guidance is delivered through the existing kit proposal flow, not a silent overwrite of authored Markdown.

Modified-preserve source updates have their own full-composition test/review gate. An ordinary review/disposition cannot open that gate. See the source-update contract for required coverage and final-byte binding.

The obsolete incompatible-extension update bypass is removed from Settings rather than hidden. Python Update submits one `update_start` job before network/extraction/model work, requires durable admission with a stable job ID and an observer-close receipt, and then reads progress. It never falls back to the old window-owned download/install path after an unconfirmed reply. Legacy non-Python installers retain their separate normal path.

## Focused consumers

From the repository root, using a dependency-complete Python:

```text
python desk/tests/t_forge_activity_230.py
python desk/tests/t_forge_mesh_2612.py
python desk/tests/t_forge_owner_220.py
python desk/tests/t_forge_tree_ui.py
python desk/tests/t_forge_runner_220.py
node desk/app/test/forge-panel-220.test.mjs
node desk/app/test/browser/forge-mesh-2612.browser.mjs path/to/temporary/screenshots
node desk/app/test/update-admission-230.test.mjs
node desk/app/test/self-review-192.test.mjs
```

The visual fixture uses the real production `panel.ts`, shared Forge controller, production CSS/fonts, and actual journal/reader against a **synthetic disposable profile**, not a live agent:

```text
node desk/app/test/fixtures/forge-230-build.mjs path/to/existing/node_modules
python desk/app/test/fixtures/forge-230-serve.py 5687
```

Open `http://127.0.0.1:5687/`. It includes a terminal parent, unfinished worker/grandchild, 35 terminal teams, long Unicode output, narrow-column/theme/room/disconnect/dispose controls. Generated browser assets are rebuildable test evidence, not product distribution bytes. Source fixtures do not qualify installed Windows/macOS/Linux or a physical phone.
