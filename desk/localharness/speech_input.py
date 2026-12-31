"""Admission for opt-in speech. Deduplicate paid attempts even across lost replies."""
from contextvars import ContextVar
import hashlib
import logging
import os
from pathlib import Path
import threading

from localharness import voice_admission
from localharness.media_metadata import path_for

TELEGRAM_DM = ContextVar("telegram_owner_voice", default=False)
_LOCKS = [threading.RLock() for _ in range(32)]
log = logging.getLogger(__name__)


def recognize(source, local, *, settings, owner_dm, unavailable, signature, codex=None):
    source = Path(source)
    mode = settings.get("recognition", "whisper")
    enabled = settings.get("enabled") is True
    allowed = enabled and (mode == "astra" or mode == "auto" and owner_dm)
    with _LOCKS[hash(source) % len(_LOCKS)]:
        with source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        previous = voice_admission.state(source)
        if previous.get("sha256") == digest and previous.get("status") == "ready":
            return "[Транскрипт голосового]: " + previous["transcript"]
        key = f"{signature}:{mode}:{enabled}:{owner_dm}:{settings.get('long_audio') is True}"
        if mode == 'codex':
            key += ':' + str(settings.get('codex_enabled') is True)
        if (previous.get("sha256") == digest and previous.get("signature") == key
                and previous.get("notice") and not previous.get("retry_requested")):
            return previous["notice"]
        provider = "whisper"

        def reserve(engine):
            # Atomic single-use admission belongs to the original recording,
            # independent of retry, a later configuration or a new process.
            claim = path_for(source, digest + '-' + engine)
            claim.parent.mkdir(parents=True, exist_ok=True)
            with claim.open('xb') as file:
                file.write(b'started\n')
                file.flush()
                os.fsync(file.fileno())

        def decode(path):
            nonlocal provider
            if mode == 'codex':
                if not enabled or settings.get('codex_enabled') is not True or not codex:
                    raise RuntimeError('recognition_disabled')
                import base64
                import video_read
                # Dictation consent covers up to ten minutes. The separate
                # long_audio switch applies only to Astra's chat-completions leg.
                part = video_read.short_audio(path, allow_long=True)
                wav = base64.b64decode(part['input_audio']['data'], validate=True)
                with path.open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                        raise RuntimeError('attachment_changed')
                provider = 'codex'
                text = codex(wav, lambda: reserve('codex')).strip()
                if not text or text == '[inaudible]':
                    raise RuntimeError('transcription_failed')
                return text
            if allowed:
                try:
                    import video_read
                    part = video_read.short_audio(path, allow_long=settings.get("long_audio") is True)
                    reserve('astra')
                    text = video_read._ask([part], speech=True)
                    provider = "astra"
                    return text
                except Exception as exc:
                    log.info("Speech fallback (%s)", type(exc).__name__)
            if enabled:
                return local(path)
            raise RuntimeError("recognition_disabled")

        try:
            result = voice_admission.resolve(source, decode, signature=key)
        except voice_admission.VoicePending:
            notice = unavailable(enabled)
            voice_admission._write(source, dict(status="error", sha256=digest, signature=key,
                                               notice=notice, error=notice))
            return notice
        row = voice_admission.state(source)
        if row.get("sha256") != digest:
            raise voice_admission.VoicePending("attachment_changed")
        voice_admission._write(source, dict(row, provider=provider))
        return result
