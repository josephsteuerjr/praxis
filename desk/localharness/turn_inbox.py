"""Same-room inbox batches at model boundaries. Files remain until checkpoint ACK.

One runner thread consumes inbox; this is not a second scheduler. A sidecar binds
claimed files to their run before checkpointing. Resume reuses that binding and
exact message bytes; unrelated rooms and unsealed bytes never enter the turn.
"""
from pathlib import Path
import json
import os
if __package__:
    from .voice_admission import VoicePending
else:
    from voice_admission import VoicePending


def _message(runner, name, text, messages, *, replay, current, source_room=None):
    prefix = '[Сообщение владельца; inbox ' + name + ']\n'
    if replay:
        # Only the run's checkpoint is authoritative for already prepared input.
        # Never trust derived text in the editable binding sidecar, and never
        # transcribe again after a crash between checkpoint and ACK.
        for message in messages:
            content = message.get('content')
            head = content if isinstance(content, str) else (
                content[0].get('text', '') if isinstance(content, list) and content
                and isinstance(content[0], dict) and content[0].get('type') == 'text' else '')
            if message.get('role') == 'user' and head.startswith(prefix):
                return message, head[len(prefix):]
    body, attached = runner._split_attachments(text)
    source_room = str(source_room if source_room is not None else current.delivery_chat_id)
    if attached:
        runner._archive_inputs(attached,source_room,'note:'+Path(name).stem)
    heard, remaining = runner._hear_attachments(attached) if attached else ([], [])
    if heard:
        body = (body + '\n' + '\n'.join(heard)).strip()
    # Слово владельца 01.10: вложения — папка хода. Зрение — только картинкам;
    # прочие файлы копируются в runs/<id>/files и называются путями, без
    # притворства, что модель их «видит».
    images = [p for p in remaining if Path(p).suffix.lower() in runner._IMAGE_EXT]
    files = [p for p in remaining if p not in images]
    if files:
        body = (body + '\n' + '\n'.join(
            runner._batch_files(files, run_id=current.run_id))).strip()
    if images:
        content, archive = runner._batch_images(
            prefix + body, images, room=source_room,
            source_id='note:' + Path(name).stem, run_id=current.run_id)
        if archive.startswith(prefix):
            archive = archive[len(prefix):]
        return {'role': 'user', 'content': content}, archive
    content = body
    # The next turn reads life history: store the words we delivered, not just
    # the audio filename. Keep the original note on disk as source evidence.
    return {'role': 'user', 'content': prefix + content}, content if heard else text


def collect(runner, current, messages, *, source_room=None, owner_direct=False, bound_only=False):
    if current is None:
        return [], lambda: None
    room = str(source_room if source_room is not None else current.delivery_chat_id or '')
    if not runner.transport.is_room(room):
        return [], lambda: None
    inbox = runner._tree / 'memory' / '.control' / 'desk_inbox'
    processed = inbox / 'processed'
    processed.mkdir(parents=True, exist_ok=True)
    ready = []
    # Snapshot once: messages arriving later stay for the next boundary.
    paths = sorted([*inbox.glob('*.md'), *processed.glob('*.md')], key=lambda p: p.name)
    for path in paths:
        if path.name.startswith('.tmp-') or runner._inbox_target(path.stem) != room:
            continue
        target = processed / path.name
        if Path(str(target) + '.done').exists():
            continue
        binding = Path(str(target) + '.batch.json')
        replay = binding.exists()
        if (bound_only or path.parent == processed) and not replay:
            continue  # preserve pre-upgrade bindings, never take a new note on a scoped run
        from deskd import freeze
        if not replay and freeze.blocked(runner._tree,room,when=path.stat().st_mtime):
            continue
        if replay:
            record = json.loads(binding.read_text(encoding='utf-8'))
            if record['run_id'] != current.run_id:
                continue
            blob = runner._note_bytes(target if target.exists() else path)
            valid, _why = runner._seal_claim(target, blob=blob)
            if valid is not True:
                continue
            text = runner._message_text(blob)
            try:message, archive = _message(
                runner, path.name, text, messages, replay=True, current=current, source_room=room)
            except VoicePending:continue
            if path.parent == inbox: os.replace(path, target)
        else:
            blob = runner._note_bytes(path)
            valid, _why = runner._seal_claim(path, blob=blob)
            if valid is not True:
                continue
            text = runner._message_text(blob)
            try:message, archive = _message(
                runner, path.name, text, messages, replay=False, current=current, source_room=room)
            except VoicePending:continue
            # Exact source is durable before rename; attachment paths remain in source.
            record = {'run_id': current.run_id, 'message': message}
            temp = Path(str(binding) + '.tmp')
            temp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            os.replace(temp, binding)
            os.replace(path, target)
        # A binding proves ownership, not that either write finished. Replay
        # both by source ID even when a checkpoint already contains the input.
        desk = runner._room(room)
        runtime = getattr(getattr(runner, '_life', None) or getattr(desk, '_life', None), 'forks_runtime', None)
        enrolled = runtime is not None and runtime.active() is not None
        if not replay or enrolled:
            if replay and not runner._split_attachments(text)[1]:
                archive = text  # exclude the checkpoint's owner_direct routing note
            now = runner._now()
            source_id = 'note:' + path.stem
            try:
                desk.archive(archive, outgoing=False, now=now, source_id=source_id)
                desk.life(archive, direction='in', actor=runner._speaker, source_id=source_id,
                          now=now, required=enrolled)
            except Exception as exc:
                # Like a failed checkpoint: retain the binding for this run's
                # resume. A terminal failure would strand all its pending notes.
                stop = getattr(getattr(runner, '_agent', None), '_stop_for_durability', None)
                if enrolled and stop is not None:
                    stop(current.run_id, phase='window_life_admission', uncertain_effect=False, error=exc)
                raise
        observe = getattr(runner, '_observe_case_input', None)
        if observe is not None:
            body, attached = runner._split_attachments(text)
            observe(room, 'note:' + path.stem, body, attached)
        if owner_direct and not message.get('owner_direct'):
            if __package__:
                from .owner_direct import mark
            else:
                from owner_direct import mark
            message = mark(message, room=room, current=current, source="window")
        ready.append((target, message))
        observation = getattr(getattr(runner, '_agent', None), 'addressed_replies', None)
        if observation is not None and not runner._split_attachments(text)[1]:
            observation.stage([message], ['note:' + path.stem])
        # Preserve the local inbox's existing FIFO batch semantics. Every
        # occurrence gets its own exact observation; none is a max-ID frontier.
    additions = [m for _, m in ready if m not in messages]
    def ack():
        for path, _ in ready:
            runner._mark_done(processed, path.name, 'batched into checkpoint of ' + current.run_id)
    return additions, ack
