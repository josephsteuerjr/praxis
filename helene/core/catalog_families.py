"""Explicit action families; no aliases for retired model-facing tool names."""
from __future__ import annotations

import json


class PreflightRefusal(ValueError):
    """Arguments refused before invoking any backend effect, never an uncertain failure."""


def _required(**values):
    missing = [name for name, value in values.items() if not str(value or "").strip()]
    if missing:
        raise PreflightRefusal("Required for this action: " + ", ".join(missing))


def proposal(action: str, id: str = "", reason: str = "", title: str = "",
             why: str = "", review: str = "", checked: str = "",
             override_reason: str = "", reviewer: str = "",
             risk_action: str = "list", pattern: str = "", review_task_id: str = "",
             review_id: str = "", skip_tests: bool = False) -> str:
    import agent as a
    if action == "start":
        return a.tool_start_proposal(reason)
    if action == "list":
        return a.tool_list_proposals()
    if action == "diff":
        _required(id=id)
        return a.tool_proposal_diff(id)
    if action == "submit":
        _required(id=id, title=title)
        evidence = {"review_task_id": review_task_id, "review_id": review_id} if review_task_id or review_id else {}
        if type(skip_tests) is not bool:
            raise PreflightRefusal("skip_tests: true | false")
        if skip_tests:
            evidence["skip_tests"] = True
        return a.tool_submit_proposal(id, title, why, review, checked, override_reason, reviewer, **evidence)
    if action == "test":
        _required(id=id)
        return json.dumps(a.selfdev.run_tests(id.strip()), ensure_ascii=False)
    if action == "risk":
        if risk_action not in {"list", "add", "remove"}:
            raise PreflightRefusal("risk_action: list | add | remove")
        if risk_action != "list":
            _required(pattern=pattern)
        return a.tool_manage_autonomy(risk_action, pattern)
    raise PreflightRefusal("action: start | list | diff | submit | test | risk")


def project(action: str, name: str = "", brief: str = "", packages: str = "") -> str:
    import workshop as w
    if action == "list":
        return w.project_list()
    if action not in {"create", "status", "test", "pip"}:
        raise PreflightRefusal("action: create | list | status | test | pip")
    _required(name=name)
    if action == "create":
        return w.project_create(name, brief)
    if action == "status":
        return w.project_status(name)
    if action == "test":
        if name.strip().lower() == "self":
            raise PreflightRefusal("proposal(action='test', id=...)")
        return w.run_tests(name)
    _required(packages=packages)
    return w.pip_install(name, packages)


def memory_graph(action: str, name: str, to: str = "", depth: int = 1) -> str:
    import agent as a
    bound = a._catalog_for_turn().get("memory_graph")
    if bound is not None:
        offered = bound["input_schema"]["properties"]["action"]["enum"]
        if action not in offered:
            raise PreflightRefusal("Action outside this observer's offered memory_graph schema")
    _required(name=name)
    if action == "look":
        if to:
            raise PreflightRefusal("Use action='path' with to")
        return a.tool_connections(name, depth)
    if action not in {"path", "alias", "forget"}:
        raise PreflightRefusal("action: look | path | alias | forget")
    _required(to=to)
    if action == "path":
        return a.tool_connections(name, depth, to)
    if action == "alias":
        return a.tool_add_alias(name, to)
    return a.tool_forget_connection(name, to)


def field(description, type="string", **extra):
    return {"type": type, "description": description, **extra}


def schema(name, description, properties, required=()):
    return {"name": name, "description": description, "input_schema": {
        "type": "object", "properties": properties, "required": list(required)}}


PROPOSAL_TOOL = schema("proposal",
    "start opens a core proposal worktree and its Forge coordinator. Edit that copy and inspect diff. "
    "test starts or polls checks for that id without merging. submit checks the existing result and can apply "
    "the reviewed revision immediately; it never starts tests. Your own review is required; independent "
    "criticism is optional. list shows proposals. risk manages advisory patterns only.", {
        "action": field("Operation", enum=["start", "diff", "test", "submit", "list", "risk"]),
        "id": field("Proposal ID required for diff, test and submit."),
        "reason": field("Why to open a new proposal"),
        "title": field("Submit: concise change title"),
        "why": field("Submit: purpose and expected behavior"),
        "review": field("Submit: review evidence"),
        "checked": field("Submit: actual verification evidence"),
        "override_reason": field("Submit: explicit reason to override an advisory result"),
        "reviewer": field("Submit: informal reviewer note; not a verified verdict."),
        "review_task_id": field("Submit: optional original Forge task_id used for coding_review prepare, not the critic's child task."),
        "review_id": field("Submit: optional exact review ID from that task."),
        "skip_tests": field("Submit: explicitly omit an unattempted test run only. Does not bypass failures, unknown results or review.", type="boolean"),
        "risk_action": field("risk: list (default), add or remove a pattern", enum=["list", "add", "remove"]),
        "pattern": field("risk add/remove: exact path pattern"),
    }, ["action"])

PROJECT_TOOL = schema("project",
    "Create/list/inspect workshop projects; run their tests or install pip dependencies into "
    "their venv. Use python or shell with cwd for execution; proposal(action='test', id=...) tests core without merging.", {
        "action": field("Operation", enum=["create", "list", "status", "test", "pip"]),
        "name": field("Project name, required except for list"),
        "brief": field("create: project purpose"),
        "packages": field("pip: package requirements, space separated"),
    }, ["action"])

MEMORY_GRAPH_TOOL = schema("memory_graph",
    "Inspect memory neighbors (look) or shortest path between two nodes (path); record an "
    "alias (name -> canonical to), or forget their edge and the related dossier entry. "
    "Uses the same memory scope and provenance as the original graph operations.", {
        "action": field("Operation", enum=["look", "path", "alias", "forget"]),
        "name": field("Person/topic node; alias uses the alternate spelling"),
        "to": field("Second node for path/forget; canonical spelling for alias"),
        "depth": field("look: neighbor depth, default 1", type="integer", enum=[1, 2]),
    }, ["action", "name"])

PYTHON_TOOL = schema("python",
    "Run Python directly, without shell quoting. h is already praxis_hands: h.read, h.edit, "
    "h.write, h.search use the same editor, version checks and receipts. "
    "h.hand('name', **args) calls any hand in this turn's authorized catalogue through the live "
    "parent dispatcher, with its rights, durable receipts and Stop. r['outcome'] is the hand's own "
    "outcome (confirmed/refused/in_doubt/partial/ok/failed, unknown if it reports none); print "
    "r['content'] for its reply; r also has result_ref, call_id and image_count. "
    "h.describe('name')['content'] gives the full schema. InDoubt means check the receipt, never "
    "repeat the effect blindly. The bridge expires when this outer call returns or reaches its "
    "ceiling; a nested hand already started when the script stops waiting still finishes and its "
    "receipt follows [exit N]. Standalone workers/background survivors have no live bridge. "
    "Print results you need. "
    "cwd defaults to your local home, or the local Forge task root with task_id. Local task execution "
    "inherits custody and Stop; remote tasks are refused before execution. At home timeout=0 "
    "uses the configured shell default (normally 30s), capped at 600s; in a task 0 means unlimited. "
    "The output ends with [exit N]; a timeout closes the ordinary process group. Background "
    "descendants survive normal completion. Prefer h.edit to whole-file string replacement. "
    "To run one program with exact arguments, call run_command instead of subprocess glue.", {
        "code": field("Python source, exact line numbers preserved; h is preloaded"),
        "cwd": field("Working directory; task paths are relative to the task root"),
        "timeout": field("Seconds; 0 uses home default or no task deadline", type="integer"),
        "task_id": field("Optional local Forge task; omitted means home"),
    }, ["code"])

RUN_COMMAND_TOOL = schema("run_command",
    "Run one program with exact arguments and no shell: argv[0] is the program (PATH name or "
    "a path relative to cwd), every other item reaches it as one argument, byte for byte. "
    "Quotes, spaces, ;, $(), *, ~, backslashes and newlines are plain data, never expanded. "
    "Choose it for an ordinary program call (git show 'HEAD:a b.py', pytest -k x, ffmpeg ...); "
    "python for computation, loops or h; shell only when you want shell grammar "
    "(pipes, redirects, globs, &&, background &). It never falls back to shell. "
    "Routes: home (the Linux container, cwd defaults to /app, same rights and autocommit as "
    "shell) or, with task_id, a local Forge task (task root, admission, custody, Stop and its "
    "full log). Host and Windows tasks are refused before anything is sent: their backends "
    "take only shell strings; use coding_run there, or computer for the Windows laptop. "
    "At home timeout=0 uses the configured default (normally 30s), capped at 600s; in a task "
    "0 means no deadline. stdin_text is sent exactly as UTF-8 then EOF; omitted means closed "
    "stdin. stdout and stderr arrive combined in one stream; the full output is kept. "
    "The reply ends with a [run_command {...}] facts line (executor, cwd, argv, resolved "
    "program, exit_code or signal, timed_out and tree_stop), [changes] and [exit N]. "
    "[exit unobserved] means no exit status was seen (timeout): never read it as success. "
    "refused: nothing was launched (bad argv, missing program or cwd). in_doubt: it may have "
    "run; check before repeating. A non-zero exit does not mean nothing changed. "
    "Optional env, outputs and scratch: see their fields; the facts line reports them.", {
        "argv": field("Program then its arguments, one array item per argument",
                      type="array", items={"type": "string"}),
        "cwd": field("Working directory; home default /app, task paths are relative to the task root"),
        "timeout": field("Seconds; 0 uses the home default or no task deadline", type="integer"),
        "task_id": field("Optional local Forge task; omitted means home"),
        "stdin_text": field("Optional exact standard input text; omitted means closed stdin"),
        "env": field("Optional extra environment for this one program: [{name, value}]. The facts line and task receipts name variables only; like any tool argument, the values stay in this run's call record. PRAXIS_* is runtime-owned and refused. Nothing is read from settings.", type="array", items={"type": "object", "properties": {
            "name": {"type": "string", "description": "Variable name"},
            "value": {"type": "string", "description": "Exact value"}},
            "required": ["name", "value"]}),
        "outputs": field("Optional files this program should produce; after the run each is reported as created/modified/unchanged/deleted/missing with sha256 and size", type="array", items={"type": "string"}),
        "scratch": field("Optional throwaway paths inside cwd (untracked by Git): removed after the program exits and left out of [changes]; kept if nothing ran or the stop was not proven", type="array", items={"type": "string"}),
    }, ["argv"])

CODE_QUERY_TOOL = schema("code_query",
    "Read-only code evidence in home, a local Forge task, or an absolute external tree; "
    "never creates a task/project or a write right. Python AST definitions, calls, references "
    "and import bindings; unknown receivers and shadowing stay ambiguous, never proven edges. "
    "JS/TS use disclosed regex symbols and text mentions; no LSP/type or re-export resolution. "
    "Returns snapshot, rows, total, next_cursor, coverage and methods. Empty incomplete scans "
    "do not prove absence. line is 1-based, char Unicode code points, byte UTF-8 column; end "
    "exclusive, CRLF excluded. Page limit is independent of the named Forge scan budget "
    "(normally 12000 files/90 seconds). Cursor binds query and file hashes: changed files "
    "refuse with paths; restart expires parent-held cursors. Structural cache is disposable "
    "and stores no snippets/source/literals; external roots use process RAM only. "
    "Heavy work uses the run-owned search process and stops with run reset. "
    "Remote host/Windows tasks are explicitly unsupported. impact is heuristic; its "
    "verification_plan(full=True) remains the full gate, overview is factual inventory.", {
        "op": field("Evidence operation", enum=["symbols","definition","references","callers","callees","impact","overview"]),
        "root": field("home (default), task:<id>, or an absolute local read-only tree"),
        "path": field("Optional relative file/directory narrowing the scan; impact treats it as changed path"),
        "name": field("Symbol name, dotted allowed; required for definition/references/callers/callees"),
        "module": field("Defining module when known; distinguishes import bindings and same-name targets"),
        "limit": field("Rows shown per page: default40, maximum200, independent of scan budget", type="integer"),
        "cursor": field("Exact next_cursor snapshot:offset; keep root/path/op/name/module unchanged"),
    }, ["op"])
