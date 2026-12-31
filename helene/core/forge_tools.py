"""Forge team schema additions, kept separate from Praxis's authored tool text."""


def delegate_pages_enabled(request: dict) -> bool:
    """The waiting parent must have been offered the descendant page reader."""
    return (request.get('worker_context') or {}).get('delegate_pages') == 1


def agent_paging_schema():
    return {
        'offset': {'type': 'integer', 'description': 'Zero-based list row or payload Unicode character; continue with next_offset until null.'},
        'limit': {'type': 'integer', 'description': 'Maximum rows (list: up to 30) or characters (payload: up to 8000). Pages may be shorter to fit.'},
        'list_sha256': {'type': 'string', 'description': 'Pass the list page hash on continuation to refuse changed membership/order. Status is live.'},
    }


def source_selection_schema(*, nested=False):
    guidance = ("Select only a subset of the exact source revisions already granted to you; "
                "omitted carries no source bytes." if nested else
                "Grant exact non-private UTF-8 task workspace files; obtain the full hash with "
                "coding_inspect(action=source_revision,path=...). Never attach secrets or private records.")
    return {'type': 'array', 'maxItems': 8, 'description': guidance,
            'items': {'type': 'object', 'additionalProperties': False,
                      'properties': {'path': {'type': 'string'}, 'sha256': {'type': 'string'}},
                      'required': ['path', 'sha256']}}


def extend(tools,obj):
    by_name={t['name']:t for t in tools}
    def properties(name):return by_name[name]['input_schema']['properties']
    properties('coding_session')['max_active_workers']={'type':'integer','description':'Optional positive cap across this task and nested agents. Omit for memory-based process admission. Not a total tree size.'}
    agent=properties('coding_agent')
    agent['action']['enum']+=['disposition','tick','payload','events']
    agent.update({'result_sha256':{'type':'string','description':'Exact hash of the observed result.json bytes.'},
                  'disposition':{'type':'string','enum':['integrated','irrelevant','deferred']},
                  'phase':{'type':'string'},'success_criteria':{'type':'array','items':{'type':'string'}}})
    agent.update({'payload_sha256':{'type':'string'},'kind':{'type':'string','enum':['payload','result','request']},
                  **agent_paging_schema(),'after_seq':{'type':'integer'}})
    agent['sources']=source_selection_schema()
    by_name['coding_agent']['description']=(
        'Spawn/poll/stop/list fresh-context team members, record exact-result disposition or drain the queue. '
        'list shows unfinished agents first; continue with list_sha256 and offset=next_offset. '
        'payload pages the exact result/request/payload: pass payload_sha256 (or result_sha256 for kind=result); '
        'follow next_offset until null. events reads ordered durable events. The runtime sets the parent. '
        'Editing workers share one root. Critics advise; acceptance never changes their findings.')
    swarm=properties('coding_swarm');swarm['action']['enum']+=['checkpoint','rework','spawn','send','cancel','view','cast','read']
    swarm['result_sha256']={'type':'string'}
    by_name['coding_swarm']['description']=(
        'Launch a wave via plan then start. Repeat roles freely. Pass JSON nodes or {"team":"studio","brief":"..."} '
        'for read-only starting teams: studio (5 design), trace (4 investigation), jury (3 advisory). '
        'cast previews editable nodes without saving. Omit max_parallel for adaptive width. Workers can spawn recursively, '
        'send across branches, wait for any/all and cancel descendants. view returns roster and addressed inbox. '
        'To extend a running team pass a JSON object in plan with a stable unique request_id: '
        'spawn adds id, brief, optional role (worker/scout/reviewer), model, phase, success_criteria, owns or deps; '
        'send adds target and message; cancel adds target (subtree). Queued is not started. '
        'Only deps require exact accepted results. File claims are advisory. '
        'checkpoint takes next_action/unresolved_reviews JSON in plan or message. '
        'rework needs node_id, current result_sha256 and a correction message.')
    properties('coding_inspect')['action']['enum']+=['coordination','source_revision']
    tools.extend([
        {'name':'coding_control','description':'Control a task or selected agent subtree. Stop proves exact Windows Job extinction when a durable binding exists; historical results remain unchanged. Resume needs current generation and proven old-writer exit and creates a new identity. For unknown Windows custody or damaged Linux history, prepare_recovery records a pre-reboot witness only after independently confirming the original execution host (host_binding=verified-local-execution-host, reason required); it never reboots. After the owner restarts that host, recover verifies a later boot on the same host and releases only process custody. Damaged bytes remain intact. Missing PID, unlocked journal and elapsed time are not proof. summary_in_flight remains unsafe to replay.',
         'input_schema':obj({'task_id':{'type':'string'},'action':{'type':'string','enum':['pause','stop','resume','prepare_recovery','recover']},
            'agent_id':{'type':'string'},'expected_generation':{'type':'string'},
            'host_binding':{'type':'string','enum':['verified-local-execution-host'],
                'description':'For prepare_recovery only: explicit independent confirmation that the old work ran on this exact original Windows or Linux host. Never infer this from absent PIDs or a copied task directory.'},
            'reason':{'type':'string','description':'Concrete reason for legacy custody recovery; required for prepare_recovery.'}},['task_id','action'])},
        {'name':'coding_review','description':(
            'list returns unchecked review and merge IDs. Use status with review_id to verify a verdict. '
            'Check review_leads even on insufficient: try to reproduce concrete issues before retrying; notes alone are not proof. '
            'Prepare, start or inspect a frozen review or isolated A/L/B/M merge (A=base, L=local, B=incoming, M=candidate). '
            'For core proposals prepare reviews the exact diff by default. Keep findings, request a review of fixes and '
            'record the author decision separately. This tool never applies code. Critics advise; the required '
            'source_update panel is a separate process.'),
         'input_schema':obj({'task_id':{'type':'string'},'action':{'type':'string','enum':['list','prepare','start','status','decide','prepare_merge','start_merge','rework_merge','verification_plan','bind_verification']},
            'review_id':{'type':'string'},'criteria':{'type':'string'},'previous_review_id':{'type':'string'},'merge_id':{'type':'string'},
            'paths':{'type':'array','items':{'type':'string'}},'base':{'type':'string'},'local':{'type':'string'},'incoming':{'type':'string'},
            'critics':{'type':'integer'},'max_iters':{'type':'integer'},'model':{'type':'string'},
            'expected_subject_sha256':{'type':'string'},'decision':{'type':'string','enum':['accept','defer','reject','override']},'reason':{'type':'string'}},['task_id','action'])}
    ])
    descriptions={
        'task_id':'Durable Forge task identity.','action':'Requested typed operation.',
        'agent_id':'Selected participant identity; empty selects the task.',
        'expected_generation':'Generation observed in the latest participant progress; stale control is refused.',
        'disposition':'Author decision about this exact result; independent findings retain their own verdict.',
        'phase':'Concrete stage of the assigned work.','success_criteria':'Observable conditions for completing this assignment.',
        'result_sha256':'SHA-256 of the exact observed result.json bytes, not a Git or subject hash.',
        'review_id':'Identity returned by the frozen review or merge preparation.',
        'criteria':'Concrete review criteria or correction brief.',
        'previous_review_id':'Previous review whose findings the new revision must address.',
        'merge_id':'Finished isolated merger whose exact A/L/B/M composition should be reviewed.',
        'paths':('For a core proposal, omit to review the exact diff from target_old to the integrated tree, '
                 'including deletions and file modes. Frozen originals and the candidate are available for context. '
                 'If supplied, list all and only changed paths. Other snapshots: optional exact relative paths.'),
        'base':'Directory of original base A.','local':'Directory of authored local source L.',
        'incoming':'Directory of incoming source B.','critics':'Explicit independent critic count, from 1 through 8; default 1.',
        'max_iters':'Per-unit model turn allowance; zero retains the configured Forge default.',
        'model':'Optional configured model; empty retains the voice-role route.',
        'expected_subject_sha256':'Exact frozen review subject hash returned by preparation.',
        'decision':'Explicit author disposition; override never changes the critic verdict.',
        'reason':'Concrete reason for the author decision.'}
    descriptions.update({'payload_sha256':'Exact SHA of the full immutable payload or result/request record.',
        'kind':'Record type to page: immutable payload or exact result/request JSON.',
        'after_seq':'Last consumed event sequence, for ordered journal paging.'})
    review_schema=next(t for t in tools if t['name']=='coding_review')['input_schema']['properties']
    review_schema.update({'verification_id':{'type':'string'},'expected_candidate_sha256':{'type':'string'}})
    descriptions.update({'verification_id':'Actual canonical verification matrix identity from the exported stand.',
        'expected_candidate_sha256':'Exact planned source composition SHA; distinct from review subject and result hashes.'})
    for tool in tools:
        if tool['name'] not in {'coding_agent','coding_swarm','coding_control','coding_review'}:continue
        for key,value in tool['input_schema']['properties'].items():
            if not value.get('description') and key in descriptions:value['description']=descriptions[key]
