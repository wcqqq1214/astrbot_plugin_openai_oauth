"""Let Codex sample real event attachments, without granting path or URL access."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import wave
from contextlib import suppress
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from astrbot.api import logger
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.message.components import File, Reply, Video

from . import oauth

TOOL_NAME = "codex_video_view"
current_video: ContextVar[VideoView | None] = ContextVar("codex_video", default=None)
_VIDEO_FILES = {".mp4", ".webm", ".mov", ".mkv", ".m4v", ".avi"}
_AUDIO_FILES = {".wav", ".mp3", ".m4a", ".ogg", ".opus", ".flac", ".aac"}
_INPUT = (
    "-v",
    "error",
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi",
)
_MAX_FRAMES = 12
_MAX_AUDIO = 60


def available(provider, model=None) -> bool:
    """Require multimedia and tool use on the active provider."""
    config = provider.provider_config
    modes = config.get("modalities")
    if modes and not {"image", "tool_use"}.issubset(modes):
        return False
    return oauth.supports_audio(provider._effective_model({"model": model}), config)


def attachments(event, request, resolved_videos) -> tuple[list[Path], dict[str, str]]:
    """Intersect verified local sources with attachment notices retained by the request.

    A notice only selects a source. Neither a prompt nor a notice supplies a path.
    """
    notices = request.extra_user_content_parts
    get_messages = getattr(event, "get_messages", None)
    if not notices or not callable(get_messages):
        return [], {}
    components = get_messages()
    if not isinstance(components, (tuple, list)):
        return [], {}
    sources = {}
    for component in components:
        quoted = isinstance(component, Reply)
        suffix = " in quoted message" if quoted else ""
        for part in (component.chain or []) if quoted else [component]:
            if isinstance(part, Video):
                source, path = resolved_videos.get(id(part), (None, None))
                if source is part and path:
                    sources[
                        f"[Video Attachment{suffix}: name {Path(path).name}, path {path}]"
                    ] = (path, False)
            elif isinstance(part, File) and part.file_:
                # get_file() has already populated the local file field. Never
                # resolve another URL or try to recover a deleted attachment.
                path = part.file
                if not path:
                    continue
                name = part.name or Path(path).name
                ext = Path(name).suffix.lower()
                if ext in _VIDEO_FILES or ext in _AUDIO_FILES:
                    sources[f"[File Attachment{suffix}: name {name}, path {path}]"] = (
                        path,
                        ext in _AUDIO_FILES,
                    )
    videos = []
    audio = {}
    for notice in notices:
        if isinstance(notice, dict):
            label = notice.get("text") if notice.get("type") == "text" else None
        else:
            label = getattr(notice, "text", None)
        if not isinstance(label, str) or label not in sources:
            continue
        path, is_audio = sources.pop(label)
        if not is_audio:
            videos.append(Path(path))
        elif path not in (request.audio_urls or []):
            audio[label] = path
    return videos, audio


async def _run(*args: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
    if proc.returncode:
        raise ValueError("Media decoder failed")
    return output


def _data(mime: str, data: bytes) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


async def _frames(
    path: str, start: float, stop: float, fps: float | None, edge: int
) -> list[dict]:
    # Seek per sample so a sparse overview need not decode an entire long recording.
    rate = fps or min(2, _MAX_FRAMES / (stop - start))
    count = min(_MAX_FRAMES, max(1, math.ceil((stop - start) * rate)))
    scale = (
        f"scale='min({edge},iw)':'min({edge},ih)':force_original_aspect_ratio=decrease"
    )
    parts = []
    for i in range(count):
        when = start + i / rate
        if when >= stop:
            break
        frame = await _run(
            "ffmpeg",
            *_INPUT,
            "-threads",
            "1",
            "-ss",
            f"{when:.6f}",
            "-i",
            path,
            "-t",
            f"{stop - when:.6f}",
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            scale,
            "-q:v",
            "4",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        )
        if frame:
            parts.append({"type": "input_text", "text": f"Frame near {when:.3f}s"})
            parts.append(
                {
                    "type": "input_image",
                    "image_url": _data("image/jpeg", frame),
                    "detail": "auto",
                }
            )
    if parts and start + count / rate < stop - 0.001:
        parts.append(
            {
                "type": "input_text",
                "text": f"Frame limit reached. Continue from {start + count / rate:.3f}s.",
            }
        )
    return parts


async def _soundtrack(path: str, start: float, stop: float) -> list[dict]:
    length = min(stop - start, _MAX_AUDIO)
    pcm = await _run(
        "ffmpeg",
        *_INPUT,
        "-threads",
        "1",
        "-ss",
        f"{start:.6f}",
        "-i",
        path,
        "-t",
        f"{length:.6f}",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "s16le",
        "pipe:1",
    )
    if not pcm:
        return [{"type": "input_text", "text": "No audio samples in this window."}]
    buf = BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "NONE"))
        out.writeframes(pcm)
    return [
        {
            "type": "input_text",
            "text": f"Audio {start:.3f}-{start + len(pcm) / 32000:.3f}s",
        },
        {"type": "input_audio", "audio_url": _data("audio/wav", buf.getvalue())},
    ]


class VideoView(FunctionTool):
    """A short-lived tool bound to one runner's attachments and output references."""

    def __init__(self, videos):
        super().__init__(
            name=TOOL_NAME,
            description=(
                f"Inspect the current {len(videos)} attached video(s) in attachment order. "
                "Use this for video questions instead of opening a file path. "
                "Call with defaults for a sparse overview, then narrow start/end for detail. "
                "Returns timestamped images and up to 60 seconds of audio per call. "
                "For longer recordings request later audio windows. Up to 12 frames per call. "
                "Never infer unseen action or unheard speech."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "video": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": len(videos),
                        "description": "One-based attachment number, default 1.",
                    },
                    "start": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Start in seconds, default 0.",
                    },
                    "end": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": "Exclusive end in seconds, default video duration.",
                    },
                    "fps": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 12,
                        "description": "Frames per second. Omit for overview.",
                    },
                    "max_edge": {
                        "type": "integer",
                        "minimum": 128,
                        "maximum": 1280,
                        "description": "Longest edge in pixels, default 768.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["both", "frames", "audio", "metadata"],
                        "description": "Default both.",
                    },
                },
                "additionalProperties": False,
            },
        )
        self.videos = tuple(videos)
        self.sources: dict[int, tuple[str, float, bool, str]] = {}
        self.results: dict[str, list[dict[str, str]]] = {}
        self.lock = asyncio.Lock()
        self.remaining = 24 * 1024 * 1024

    async def _source(self, index):
        if index not in self.sources:
            path = self.videos[index - 1].resolve(strict=True)
            if not path.is_file():
                raise ValueError("Invalid attachment")
            probe = await _run(
                "ffprobe",
                *_INPUT,
                "-show_entries",
                "format=duration:stream=codec_type,width,height,avg_frame_rate",
                "-of",
                "json",
                "-i",
                str(path),
            )
            info = json.loads(probe)
            duration = float(info["format"]["duration"])
            stream = next(
                (s for s in info["streams"] if s["codec_type"] == "video"), None
            )
            if (
                not stream
                or not math.isfinite(duration)
                or duration <= 0
                or stream["width"] * stream["height"] > 33554432
            ):
                raise ValueError("Invalid video")
            sound = any(s["codec_type"] == "audio" for s in info["streams"])
            summary = f"Video {index}: {duration:.3f}s, {stream['width']}x{stream['height']}, fps {stream.get('avg_frame_rate', 'unknown')}, audio {'present' if sound else 'absent'}."
            self.sources[index] = str(path), duration, sound, summary
        return self.sources[index]

    async def call(
        self,
        context,
        *,
        video=1,
        start=0,
        end=None,
        fps=None,
        max_edge=768,
        mode="both",
    ) -> str:
        """Sample a bounded window and return a text receipt for AstrBot's history."""
        if (
            type(video) is not int
            or not 1 <= video <= len(self.videos)
            or type(max_edge) is not int
            or not 128 <= max_edge <= 1280
            or mode not in ("frames", "audio", "both", "metadata")
            or any(
                type(x) not in (float, int) or not 0 <= x <= 1e9
                for x in (
                    start,
                    end if end is not None else 0,
                    fps if fps is not None else 0,
                )
            )
            or (fps is not None and not 0 < fps <= 12)
        ):
            return "Invalid video number, time range, mode, resolution or frame rate."
        try:
            async with self.lock, asyncio.timeout(25):
                path, duration, sound, summary = await self._source(video)
                if mode == "metadata" or (mode == "audio" and not sound):
                    return summary
                stop = min(end, duration) if end is not None else duration
                if stop <= start:
                    return summary + " Choose a non-empty window within the video."
                if len(self.results) >= 8 or self.remaining <= 0:
                    return "Video sampling budget exhausted. Answer from the available evidence."
                parts = [{"type": "input_text", "text": summary}]
                if mode != "audio":
                    parts.extend(await _frames(path, start, stop, fps, max_edge))
                if mode != "frames" and sound:
                    parts.extend(await _soundtrack(path, start, stop))
                if not any(p["type"] in {"input_image", "input_audio"} for p in parts):
                    return summary + " No samples available at this time."
                size = sum(
                    len(p.get("image_url", "")) + len(p.get("audio_url", ""))
                    for p in parts
                )
                if size > self.remaining:
                    return (
                        "Video sampling budget exceeded. Use fewer or smaller frames."
                    )
                self.remaining -= size
                # The runner persists text results. Keep binary blocks in memory and
                # expand this unguessable receipt only on this runner's Codex requests.
                receipt = f"{summary} Sample {uuid4().hex} (media available during this turn only)."
                self.results[receipt] = parts
                return receipt
        except FileNotFoundError:
            return "Video attachment or FFmpeg/ffprobe unavailable."
        except Exception as exc:  # noqa: BLE001 - adapter failures can contain private paths
            logger.warning("Codex video read failed (%s)", type(exc).__name__)
            return "Video unavailable or decoding failed. Try a shorter interval or another file."
