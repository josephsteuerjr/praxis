"""Local frame sampler for video_read. Times refer to the container clock, in seconds."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile

OVERVIEW = 4
MAX_DETAIL = 16
FORMATS = "mov,matroska,webm,avi,mpeg,mpegts,gif,ogg,flv"
_PTS = re.compile(rb"^\[Parsed_showinfo_\d+ @ [^]]+\]\s+n:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:", re.M)


def _decoder(name, *args, cwd=None):
    # Local single-file demuxers only. Decoder diagnostics can include private paths or tags.
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP", "TMPDIR", "LANG")
           if k in os.environ}
    try:
        return subprocess.run(
            [name, "-hide_banner", "-protocol_whitelist", "file", "-format_whitelist", FORMATS,
             *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, cwd=cwd,
            timeout=60, check=True)
    except FileNotFoundError:
        raise ValueError("Для видео нужны ffmpeg и ffprobe в PATH") from None
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        raise ValueError("Не удалось прочитать видеодорожку за 60 с") from None


def _rate(text):
    try:
        value = float(Fraction(text))
        if value > 0 and math.isfinite(value):
            return value
    except (ValueError, TypeError, OverflowError, ZeroDivisionError):
        pass
    return None


def _number(value):
    return type(value) in (float, int) and -86401 <= value <= 86401


def _ticks(value, rate):
    # Keep decimal boundaries on the intended sample even at an exact tick
    # (1.0000625 * 16000 is 16001.000000000002 as a binary float).
    return Decimal(str(value)) * rate


def valid_window(w, start, end):
    """Use integer microseconds for the span, fractional seconds for the sample count."""
    a, b, fps, width = w["start_seconds"], w["end_seconds"], w["fps"], w["width"]
    return (w["video_id"] == "clip" and _number(a) and _number(b) and start <= a < b <= end
            and 0 < round(b * 1e6) - round(a * 1e6) <= 120_000_000
            and _number(fps) and .01 <= fps <= 120 and type(width) is int and 64 <= width <= 1280
            and (b - a) * fps <= MAX_DETAIL + 1e-8)


@dataclass(frozen=True)
class Clip:
    path: Path
    duration: float
    size: tuple[int, int]
    average: float | None
    nominal: float | None
    container: str = ""

    @classmethod
    def open(cls, path):
        path = Path(path).resolve(strict=True)
        if not path.is_file() or not 0 < path.stat().st_size <= 1024**3:
            raise ValueError("Нужен локальный файл до 1 ГиБ")
        args = ("-v", "error", "-select_streams", "V:0", "-of", "json")
        probe = json.loads(_decoder("ffprobe", *args, "-show_entries",
                           "stream=width,height,avg_frame_rate,r_frame_rate,duration:"
                           "stream_disposition=attached_pic:format=duration,format_name", path).stdout)
        stream = next(iter(probe.get("streams", [])), {})
        width, height = stream.get("width", 0), stream.get("height", 0)
        duration = _rate(probe.get("format", {}).get("duration")) or _rate(stream.get("duration"))
        if (not duration or duration > 86400 or min(width, height) <= 0
                or width * height > 40_000_000 or stream.get("disposition", {}).get("attached_pic")):
            raise ValueError("Нужна видеодорожка до 24 часов и 40 Мп без обложки вместо видео")
        avg = _rate(stream.get("avg_frame_rate"))
        if avg is None:
            frames = json.loads(_decoder("ffprobe", *args, "-read_intervals", "%+#32",
                                "-show_entries", "frame=best_effort_timestamp", path).stdout)
            if len({f["best_effort_timestamp"] for f in frames.get("frames", [])
                    if isinstance(f.get("best_effort_timestamp"), int)}) < 2:
                raise ValueError("Нет видеодорожки с разными временными метками")
        return cls(path, duration, (width, height), avg, _rate(stream.get("r_frame_rate")),
                   probe.get("format", {}).get("format_name", ""))

    def bounds(self, start, seconds):
        if (not _number(start) or not 0 <= start < self.duration
                or seconds is not None and (not _number(seconds) or not 0 < seconds <= 86400)):
            raise ValueError("Задай начало внутри ролика и положительную длительность до 24 часов")
        end = self.duration if seconds is None else min(
            self.duration, float(Decimal(str(start)) + Decimal(str(seconds))))
        if round(end * 1e6) <= round(start * 1e6):
            raise ValueError("Слишком короткий фрагмент")
        return start, end

    def pcm(self, start, end):
        # Preserve the offset of a late audio stream. Do not use samples outside the clip.
        first = math.ceil(_ticks(start, 16000))
        count = math.floor(_ticks(end, 16000)) - first
        if not 0 < count <= 600 * 16000 or end - start > 600 + 1e-9:
            raise ValueError("Со звуком выбери до 600 с с помощью --start и --seconds")
        audio = _decoder("ffmpeg", "-nostdin", "-v", "error", "-threads", "2",
                         "-ss", f"{start:.9f}", "-t", f"{end-start:.9f}",
                         "-copyts", "-start_at_zero", "-i", self.path, "-map", "0:a:0", "-vn",
                         "-af", f"aresample=16000:first_pts={first}:min_comp=0:min_hard_comp=0,"
                                f"atrim=end_sample={count}",
                         "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1").stdout
        if not audio or len(audio) > count * 2:
            raise ValueError("Звук недоступен. Попробуй без --audio.")
        return audio

    def overview(self, start, end):
        # Interpolate before rounding to the first eligible PTS. Float arithmetic
        # can push an exact target like 2.4 one microsecond past its frame.
        start_us = _ticks(start, 1_000_000)
        end_us = _ticks(end, 1_000_000)
        step_us = (end_us - start_us) / OVERVIEW
        frames = []
        for i in range(OVERVIEW):
            target_us = math.ceil(start_us + i * step_us)
            if target_us >= end_us:
                break
            sample = self._sample(target_us / 1_000_000, end, 1, 384, overview=True)
            if sample and (not frames or frames[-1][0] < sample[0][0]):
                frames.extend(sample)
        if not frames:
            raise ValueError("В этом фрагменте нет кадров")
        return frames

    def detail(self, window):
        a, b = window["start_seconds"], window["end_seconds"]
        fps, width = window["fps"], window["width"]
        native = any(rate and fps >= rate * (1 - 1e-5) for rate in (self.average, self.nominal))
        frames = self._sample(a, b, fps, width, native=native)
        if len(frames) <= MAX_DETAIL:
            return frames
        # Recompute the occupied slots on the original input clock. Rounded PTS
        # cannot decide which side of a boundary a native frame fell on.
        grid = dict(self._sample(a, b, fps, width))
        for pts, image in frames:
            if len(grid) == MAX_DETAIL:
                break
            grid.setdefault(pts, image)
        return sorted(grid.items())

    def _sample(self, a, b, fps, width, *, overview=False, native=False):
        # A gap skips slots without moving the next deadline. On coarse time
        # bases retain adjacent native frames even if their timestamps round down.
        def slot(t):
            return f"floor(({t}-{a:.9f}+1e-9)*{fps})"

        select = f"gt({slot('t')},{slot('prev_selected_t')})"
        if native:
            select += f"+gte(pts-prev_selected_pts,max(1,floor(1/(TB*{fps})+1e-7)))"
        count = 1 if overview else MAX_DETAIL + int(native)
        # Compare the same integer microseconds that are reported to the caller.
        first = math.ceil(_ticks(a, 1_000_000))
        stop = math.ceil(_ticks(b, 1_000_000))
        vf = (f"select='gte(round(t*1e6),{first})*lt(round(t*1e6),{stop})*"
              f"(isnan(prev_selected_t)+{select})',settb=AVTB,"
              f"scale=w='min(iw,{width})':h='min(ih,1280)':force_original_aspect_ratio=decrease,"
              "format=yuvj420p|yuvj422p|yuvj444p,showinfo")
        # MPEG program/transport streams may seek to a packet between keyframes.
        # Decode a lead-in locally. The filter above still owns both boundaries.
        seek = max(0., a - 10) if self.container in ("mpegts", "mpeg") else a
        with tempfile.TemporaryDirectory(prefix="praxis-pts-") as tmp:
            run = _decoder("ffmpeg", "-nostdin", "-nostats", "-loglevel", "info",
                           "-filter_threads", "1", "-threads", "2",
                           "-ss", f"{seek:.9f}", "-t", f"{b-seek+.5:.9f}", "-copyts",
                           "-start_at_zero", "-i", self.path, "-map", "0:V:0", "-an",
                           "-vf", vf, "-fps_mode", "passthrough", "-frames:v", str(count),
                           "-threads", "1", "-q:v", "3", "%03d.jpg", cwd=tmp)
            # showinfo may log one more frame than the muxer actually writes.
            times = _PTS.findall(run.stderr)
            files = sorted(Path(tmp).glob("*.jpg"))
            if len(files) > count or min(count, len(times)) != len(files):
                raise ValueError("Не удалось сопоставить кадры и их метки")
            result = []
            for index, file in enumerate(files):
                n, pts = times[index]
                t = int(pts) / 1e6
                jpg = file.read_bytes()
                if (int(n) != index or t < a or t >= b or result and result[-1][0] >= t
                        or not jpg.startswith(b"\xff\xd8") or not jpg.endswith(b"\xff\xd9")):
                    raise ValueError("Некорректные данные кадра или временная метка")
                result.append((t, base64.b64encode(jpg).decode("ascii")))
            return result
