"""Additional evidence for opt-in activity, never a grant to read run bodies."""
import hashlib

import forks_runs as runs
import run_snapshot


def _authority(document):
    # Unlike resumption, do not recover a malformed sealed snapshot as legacy.
    parsed = run_snapshot.parse(document)
    if parsed is not None:
        runs._require(parsed['seal_ok'])
        body = parsed[run_snapshot.AUTHORITY]
    else:
        # render_v1 puts the authority *before* any unquoted guest text. Never
        # search the conversation for a usable block or accept an ambiguous one.
        heading = '\n## ' + run_snapshot.AUTHORITY
        prefix = run_snapshot.TITLE_LINE + '\n' + heading + '\n\n```json\n'
        runs._require(document.startswith(prefix) and document.count(heading) == 1)
        body, sep, rest = document[len(prefix):].partition('\n```\n\n## Goal\n\n')
        runs._require(sep and '\n## Full available conversation\n' in rest)
    return runs._object(body.encode('utf-8'))


def eligible(snapshot, data, *, report_missing=False) -> bool:
    """Only for the private, ordinary snapshot and projection returned by facts.load."""
    if data['kind'] == 'chat_turn':
        return True  # Exact owner DM already established; no context read needed.
    try:
        manifest = runs._object(snapshot.raw)
        ctx, ref = manifest['context'], manifest['context_snapshot_ref']
        path = snapshot.path.with_name('context.md')
        runs._require(ctx['kind'] == data['kind'] and ctx['kind'] in ('wake', 'task_window', 'coding_window')
                      and ctx['run_id'] == data['run_id'] == path.parent.name and ctx['origin_message_ids'] == []
                      and ctx['context_snapshot'] == f'memory/runs/{path.parent.parent.name}/{path.parent.name}/context.md'
                      and ref['schema'] == 'praxis.run.context-snapshot.v1' and ref['path'] == path.name
                      and type(ref['size']) is int and 0 < ref['size'] <= 16 * 1024 * 1024)
        # run_created already pins this ref in the checked WAL. Verify before parsing.
        raw = runs.read_evidence_bytes(path, max_bytes=ref['size'])
        runs._require(len(raw) == ref['size'] and hashlib.sha256(raw).hexdigest() == ref['sha256'])
        document = raw.decode('utf-8')
        runs._require(not runs._DESK.search(document))
        authority = _authority(document)
        # Exact channel emitted by agent._run_context_markdown for private self
        # turns. Older mail turns lack the flag but have a nonempty origin_text.
        # Unknown profiles are gaps, not invitations to infer from goal prose.
        expected = dict(schema='praxis.run.authority.v2', kind=ctx['kind'], principal_id='praxis:self',
                        scope='owner', origin_chat_id=None, origin_message_ids=[], origin_message_id=None,
                        origin_text='', delivery_chat_id=None, room_id=None, is_dm=True, owner=False,
                        known=True, family=False, addressed=False, address_message_id=None,
                        address_kind=None, address_age_sec=None, title=None, size=None,
                        missed_hours=None, reply_targets=[])
        runs._require(authority.pop('unattended_mail', False) is False and authority == expected
                      and all(type(authority[k]) is bool for k in ('is_dm', 'owner', 'known', 'family', 'addressed')))
        runs._stable(snapshot)
        return True
    except runs.AmbiguousManifest:
        raise  # the worker must compare against its pre-read bucket inventory
    except (*runs._UNAVAILABLE, run_snapshot.SnapshotFormatError) as exc:
        if runs._io_failure(exc) or (report_missing and runs._missing_member(exc)):
            raise
        return False
