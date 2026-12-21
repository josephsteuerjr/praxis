"""Explicit attachment intervals and short speech via the edition's loopback relay."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import io
import os
from pathlib import Path
from urllib.parse import urlsplit
import wave

MODEL = "gpt-6.3-astra"


MAX_SECONDS = 600
MAX_PCM_BYTES = MAX_SECONDS * 16000 * 2
MAX_REQUEST_BYTES = 32 * 1024**2


def _check_size(request):
    if len(request.content) > MAX_REQUEST_BYTES:
        raise ValueError("media_request_exceeds_32_mib")


def _open(source, *, video=False):
    import av
    head = source.read(12)
    source.seek(0)
    fmt = {b"OggS": "ogg", b"RIFF": "wav", b"fLaC": "flac", b"\x1a\x45\xdf\xa3": "matroska"}.get(head[:4])
    if head[4:8] == b"ftyp":
        fmt = "mov"
    elif head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 255 and head[1] & 224 == 224):
        fmt = "mp3"
    if not fmt or (video and fmt not in ("mov", "matroska")):
        raise ValueError("unsupported_media")
    # Only the supplied file handle. Disable external movie references and sidecars.
    def deny(*args):
        raise ValueError("external_media")
    return av.open(source, format=fmt, io_open=deny, options={
        "protocol_whitelist": "pipe", "enable_drefs": "0", "use_absolute_path": "0"})


def _video_stream(container):
    # FFmpeg AV_DISPOSITION_ATTACHED_PIC, TIMED_THUMBNAILS and STILL_IMAGE.
    # A cover in a music container must not turn audio into a video request.
    for stream in container.streams.video:
        if not int(stream.disposition) & (0x400 | 0x800 | 0x100000):
            return stream
    raise ValueError("no_video_track")


def _pcm(container, *, interval=None):
    import av
    stream = container.streams.audio[0]
    stream.thread_count = 1
    converter = av.AudioResampler(format="s16", layout="mono", rate=16000)
    length = 2 * (interval[1] - interval[0]) if interval else 0
    if interval and not 0 < length <= MAX_PCM_BYTES:
        raise ValueError("invalid_audio_range")
    # The clip has a shared audio/video origin. Leave missing samples silent,
    # including leading/trailing gaps and windows entirely before audio starts.
    data = bytearray(length)
    for packet in container.demux(stream):
        for frame in packet.decode():
            if frame.is_corrupt:
                raise ValueError("damaged_audio")
            for sample in converter.resample(frame):
                if _append(data, sample, interval):
                    return bytes(data)
    for sample in converter.resample(None):
        if _append(data, sample, interval):
            break
    return bytes(data)


def _append(out, frame, interval):
    start, end = 0, frame.samples
    if interval:
        if frame.pts is None:
            raise ValueError("missing_timestamp")
        now = round(frame.pts * frame.time_base * 16000)
        start = max(start, interval[0] - now)
        end = min(end, interval[1] - now)
    if start < end:
        pcm = memoryview(frame.planes[0]).cast("B")[start * 2:end * 2]
        if interval:
            offset = (now + start - interval[0]) * 2
            out[offset:offset + len(pcm)] = pcm
        else:
            out.extend(pcm)
    if len(out) > MAX_PCM_BYTES:
        raise ValueError("audio_too_long")
    return bool(interval and end < frame.samples)


def short_audio(path, *, allow_long=True):
    with Path(path).open("rb") as src:
        if not 0 < os.fstat(src.fileno()).st_size <= 64 * 1024**2:
            raise ValueError("audio_size")
        with _open(src) as clip:
            if clip.streams.video or not clip.streams.audio:
                raise ValueError("not_short_speech")
            samples = _pcm(clip)
            if not allow_long and len(samples) > 30 * 32000:
                raise ValueError("long_audio_not_enabled")
            return _sound(samples)


def _sound(samples):
    if not samples or len(samples) > MAX_PCM_BYTES or len(samples) % 2:
        raise ValueError("bad_pcm")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        w.writeframes(samples)
    return {"type": "input_audio", "input_audio": {"format": "wav", "data": base64.b64encode(buf.getvalue()).decode("ascii")}}


def prepare(path, question, *, start=0, seconds=12, frames=6, mute=False):
    if (type(start) not in (int, float) or not 0 <= start <= 86400
            or type(seconds) not in (int, float) or not .25 <= seconds <= MAX_SECONDS
            or type(frames) is not int or not 1 <= frames <= 12 or type(mute) is not bool
            or not isinstance(question, str) or not 0 < len(question.strip()) <= 4000):
        raise ValueError("invalid_clip_options")
    with Path(path).open("rb") as src:
        if not 0 < os.fstat(src.fileno()).st_size <= 1024**3:
            raise ValueError("clip_size")
        with _open(src, video=True) as clip:
            stream = _video_stream(clip)
            stream.thread_count = 2
            if (not 0 < stream.width <= 8192 or not 0 < stream.height <= 8192
                    or stream.width * stream.height > 34000000):
                raise ValueError("clip_dimensions")
            offset = (clip.start_time or 0) / 1e6
            duration = (clip.duration or 0) / 1e6
            if duration + .04 < start + seconds and seconds != 12:
                raise ValueError("clip_interval_unavailable")
            end = min(start + seconds, duration)
            if end - start < .04:
                raise ValueError("clip_out_of_range")
            if start:
                clip.seek(int((offset + start) * 1e6))
            parts = [{"type": "text", "text": f"Clip {start:.3f}–{end:.3f} s."}]
            n = size = 0
            for frame in clip.decode(stream):
                if frame.time is None:
                    raise ValueError("missing_timestamp")
                at = frame.time - offset
                if at >= end or n >= frames:
                    break
                if at < start + n * (end - start) / frames:
                    continue
                scale = min(1., 640 / max(frame.width, frame.height))
                image = frame.reformat(width=max(1, int(frame.width * scale)),
                                       height=max(1, int(frame.height * scale)), format="rgb24")
                buf = io.BytesIO()
                image.to_image().save(buf, format="JPEG", quality=83)
                size += buf.tell()
                if size > 6 * 1024**2:
                    raise ValueError("clip_payload")
                url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                parts.extend([{"type": "text", "text": f"{at:.3f} s"},
                              {"type": "image_url", "image_url": {"url": url}}])
                n += 1
            if not n:
                raise ValueError("clip_empty")
            if not mute and clip.streams.audio:
                clip.seek(int((offset + start) * 1e6))
                times = (round((offset + start) * 16000), round((offset + end) * 16000))
                parts.append(_sound(_pcm(clip, interval=times)))
    parts.append({"type": "text", "text": question.strip()})
    return parts


@contextmanager
def _local_client():
    import httpx
    import llm
    from openai import OpenAI
    cfg = llm._config().get("image_channel", {})
    address = urlsplit(cfg.get("base_url", ""))
    if (address.scheme != "http" or address.hostname != "127.0.0.1" or not address.port
            or address.username or address.password or address.path not in ("", "/")
            or address.query or address.fragment or not cfg.get("api_key")):
        raise RuntimeError("local_relay_unavailable")
    timeout = 180
    with httpx.Client(event_hooks={"request": [_check_size]}, trust_env=False, follow_redirects=False, timeout=timeout) as transport:
        client = OpenAI(base_url=f"http://127.0.0.1:{address.port}/v1", api_key=cfg["api_key"],
                        max_retries=0, timeout=timeout, http_client=transport)
        yield client


def _ask(parts, *, speech=False):
    import llm
    import frame_language
    messages = [{"role": "system", "content": frame_language.text("media.asr" if speech else "media.clip")},
                {"role": "user", "content": parts}]
    with _local_client() as client:
        with client.chat.completions.create(model=MODEL, messages=messages, stream=True,
                                            stream_options={"include_usage": True}) as stream:
            response = llm._openai_from_stream(stream, MODEL)
    llm._usage_add("evaluator", response.usage, model=MODEL, vision=not speech)
    text = response.text.strip()
    if response.stop_reason != "end_turn" or not text or text == "[inaudible]":
        raise RuntimeError("media_incomplete")
    return text


def read(path, question, *, start=0, seconds=12, frames=None, mute=False, adaptive=False):
    import llm
    base = Path(llm.BASE).resolve()
    file = (base / path).resolve(strict=True)
    rel = file.relative_to(base).parts
    if not (rel[:2] in (("memory", "telegram-media"), ("media", "artifacts"))
            or (len(rel) >= 6 and rel[:2] == ("memory", "runs") and rel[4] in ("files", "artifacts"))):
        raise ValueError("attachment_required")
    prefs = llm._config().get("clip_settings", {})
    if type(mute) is not bool or type(adaptive) is not bool:
        raise ValueError("invalid_clip_options")
    if adaptive:
        import video_adaptive
        if (not video_adaptive._number(start) or not 0 <= start <= 86400
                or not video_adaptive._number(seconds) or not .25 <= seconds <= MAX_SECONDS
                or frames is not None or not isinstance(question, str) or not 0 < len(question.strip()) <= 4000):
            raise ValueError("invalid_clip_options")
        with file.open("rb") as src:
            if not 0 < os.fstat(src.fileno()).st_size <= 1024**3:
                raise ValueError("clip_size")
            with _open(src, video=True) as clip, _local_client() as client:
                result = video_adaptive.analyze(client, clip, question, model=MODEL,
                        start=start, seconds=seconds, audio=not mute and prefs.get("audio", True) is True)
                return result["answer"]
    parts = prepare(file, question, start=start, seconds=seconds,
                    frames=prefs.get("frames", 6) if frames is None else frames,
                    mute=mute or prefs.get("audio", True) is not True)
    return _ask(parts)
