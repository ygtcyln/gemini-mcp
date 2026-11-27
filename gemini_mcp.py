"""
gemini-mcp: a Model Context Protocol server for the Google Gemini API
======================================================================

Exposes Gemini's text, image, video, speech, music, transcription, embedding,
decision, Deep Research and Antigravity agent capabilities as MCP tools, so any
MCP client (Claude Desktop, Claude Code, Cursor, ...) can use them.

Highlights
- One tool per capability, plus `api_call`: a raw Interactions API gateway, so new
  models/features work the day they ship without a code change.
- Long jobs run in the background; tools wait up to ~45 s, then return a `job_id`
  that `check_job` resolves.
- Duplicate-generation guard: the same paid request within 10 minutes is not
  re-run (pass `force_new=true` to override).
- Compact responses (paths, not blobs) to keep client token usage low.
- Usage log + `usage_report`.
- Self-maintenance: `check_updates` scans the official changelog for new and
  deprecated models, probes access for free, and checks for a newer server
  release; `set_default_model` switches defaults without code edits (models.json).
- Antigravity managed agent with a mandatory token budget.

Environment variables
- GEMINI_API_KEY        (required)
- GEMINI_OUTPUT_DIR     where generated files go (default ~/Documents/gemini-mcp/outputs)
- GEMINI_MCP_HOME       where models.json and data/ live (default: this folder when run
                        from a source checkout, else ~/.gemini-mcp)
- GEMINI_AGENT_MAX_TOKENS  hard ceiling for agent budgets (default 300000)
- GEMINI_AUTO_CHECK=0   disable the once-a-day background update check
- GEMINI_DEBUG=1        include stack traces in errors
- GEMINI_*_MODEL        override a default model (TEXT, IMAGE, VIDEO, TTS, MUSIC, TRANSCRIBE,
                        EMBEDDING, AGENT)
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import functools
import hashlib
import json
import math
import os
import re
import threading
import time
import traceback
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from google import genai

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

__version__ = "6.0.0"
VERSION = __version__
REPO = os.environ.get("GEMINI_MCP_REPO", "ygtcyln/gemini-mcp")

# ====================================================================== paths


def _home() -> Path:
    env = os.environ.get("GEMINI_MCP_HOME")
    if env:
        return Path(env).expanduser()
    here = Path(__file__).resolve().parent
    if (here / "server.py").exists() or (here / "pyproject.toml").exists():
        return here  # running from a source checkout
    return Path.home() / ".gemini-mcp"


HOME = _home()
DATA_DIR = HOME / "data"
OVERRIDE_FILE = HOME / "models.json"
UPDATE_REPORT = DATA_DIR / "update_report.json"
USAGE_LOG = DATA_DIR / "usage.jsonl"


def _migrate_legacy() -> None:
    """v5 used Turkish folder/file names; move them once, silently."""
    try:
        old = HOME / "veri"
        if old.is_dir() and not DATA_DIR.exists():
            old.rename(DATA_DIR)
        for a, b in (("kullanim.jsonl", USAGE_LOG), ("guncelleme_raporu.json", UPDATE_REPORT)):
            p = DATA_DIR / a
            if p.exists() and not b.exists():
                p.rename(b)
    except OSError:
        pass


_migrate_legacy()


def _default_output() -> Path:
    base = Path.home() / "Documents" / "gemini-mcp"
    legacy = base / "ciktilar"
    return legacy if legacy.is_dir() else base / "outputs"


OUTPUT_DIR = Path(os.environ.get("GEMINI_OUTPUT_DIR") or _default_output()).expanduser()

# ====================================================================== models

MODELS: dict[str, Any] = {
    "text": os.environ.get("GEMINI_TEXT_MODEL", "gemini-4-hydrogen"),
    "image": os.environ.get("GEMINI_IMAGE_MODEL", "gemini-nano-banana-2.1"),
    "video": os.environ.get("GEMINI_VIDEO_MODEL", "gemini-omni-1.2-flash"),
    "tts": os.environ.get("GEMINI_TTS_MODEL", "gemini-3.8-flash-tts"),
    "music": os.environ.get("GEMINI_MUSIC_MODEL", "lyria-3-clip-preview"),
    "transcribe": os.environ.get("GEMINI_TRANSCRIBE_MODEL", "gemini-3.5-transcribe"),
    "embedding": os.environ.get("GEMINI_EMBEDDING_MODEL", "gemini-embedding-2"),
    "decision": "gemini-decision-1",
    "research": "deep-research-preview-04-2026",
    "research_max": "deep-research-max-preview-04-2026",
    "agent": os.environ.get("GEMINI_AGENT", "antigravity-preview-09-2026"),
}

MODEL_NOTES: dict[str, Any] = {
    "text": {
        "gemini-4-carbon": "Most intelligent; long-horizon agentic work ($2/$10 per 1M)",
        "gemini-4-neon": "Frontier-level, fast task completion ($3/$15)",
        "gemini-4-argon": "Deep, precise problem solving ($2/$10)",
        "gemini-4-hydrogen": "Efficient, fast, multimodal ($1.5/$7.5)",
        "gemini-3.8-flash": "Smartest Flash ($0.75/$3.75)",
        "gemini-3.5-flash-lite": "Fastest and cheapest ($0.30/$2.50)",
    },
    "image": {
        "gemini-nano-banana-2.1": "Nano Banana 2.1: fast, high fidelity, multi-turn consistency",
        "gemini-3-pro-image": "Nano Banana Pro: best quality and text rendering",
        "gemini-3.1-flash-lite-image": "Nano Banana 2 Lite: fastest, cheapest",
    },
    "video": {"gemini-omni-1.2-flash": "Video with native audio: generate, edit, extend, first/last frame"},
    "tts": {
        "gemini-3.8-flash-tts": "Expressive, multi-speaker, voice design, 130+ languages",
        "gemini-3.8-flash-lite-tts": "Fast and economical",
    },
    "music": {
        "lyria-3-clip-preview": "30 s clip (MP3)",
        "lyria-3.5": "Full-length song (minutes, MP3/WAV, lyrics and structure)",
    },
    "agent": {
        "antigravity-preview-09-2026": "Autonomous agent in a Google-hosted Linux sandbox (code, files, web)",
    },
    "tts_voices_examples": ["Kore", "Puck", "Charon", "Fenrir", "Aoede", "Leda", "Orus", "Zephyr"],
    "video_resolutions": ["360p", "720p (default)", "1080p (upscaled)", "4k (upscaled)"],
}

MUSIC_FALLBACKS = ["lyria-3.5", "lyria-3-clip-preview"]
WATCHLIST = ["gemini-4-neon", "gemini-4-carbon", "gemini-3.8-flash", "lyria-3.5",
             "gemini-omni-1.2-flash", "gemini-nano-banana-2.1"]


def _load_overrides() -> dict:
    """models.json overrides default models and notes without code changes."""
    try:
        data = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    for k, v in (data.get("models") or {}).items():
        if k in MODELS and isinstance(v, str) and v:
            MODELS[k] = v
    for kind, notes in (data.get("notes") or {}).items():
        if isinstance(notes, dict):
            MODEL_NOTES.setdefault(kind, {}).update(notes)
    return data


_load_overrides()

# Values accepted by the API (verified against google-genai SDK types)
IMAGE_RATIOS = {"1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1"}
IMAGE_SIZES = {"512", "1K", "2K", "4K"}
VIDEO_RATIOS = {"16:9", "9:16"}
VIDEO_RESOLUTIONS = {"360p", "720p", "1080p", "4k"}
VIDEO_TASKS = {"text_to_video", "image_to_video", "reference_to_video", "edit", "extend", "upscale"}
THINKING_LEVELS = {"minimal", "low", "medium", "high", "xhigh"}

FILE_TYPES = {
    ".jpg": ("image", "image/jpeg"), ".jpeg": ("image", "image/jpeg"), ".png": ("image", "image/png"),
    ".webp": ("image", "image/webp"), ".heic": ("image", "image/heic"), ".heif": ("image", "image/heif"),
    ".gif": ("image", "image/gif"), ".bmp": ("image", "image/bmp"), ".tif": ("image", "image/tiff"),
    ".tiff": ("image", "image/tiff"),
    ".wav": ("audio", "audio/wav"), ".mp3": ("audio", "audio/mp3"), ".aiff": ("audio", "audio/aiff"),
    ".aif": ("audio", "audio/aiff"), ".aac": ("audio", "audio/aac"), ".ogg": ("audio", "audio/ogg"),
    ".oga": ("audio", "audio/ogg"), ".flac": ("audio", "audio/flac"), ".m4a": ("audio", "audio/m4a"),
    ".opus": ("audio", "audio/opus"), ".weba": ("audio", "audio/webm"),
    ".mp4": ("video", "video/mp4"), ".m4v": ("video", "video/mp4"), ".mpeg": ("video", "video/mpeg"),
    ".mpg": ("video", "video/mpg"), ".mov": ("video", "video/mov"), ".avi": ("video", "video/avi"),
    ".flv": ("video", "video/x-flv"), ".webm": ("video", "video/webm"), ".wmv": ("video", "video/wmv"),
    ".3gp": ("video", "video/3gpp"),
    ".pdf": ("document", "application/pdf"), ".csv": ("document", "text/csv"),
    ".docx": ("document", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".doc": ("document", "application/msword"),
    ".xlsx": ("document", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".xls": ("document", "application/vnd.ms-excel"),
    ".pptx": ("document", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    ".ppt": ("document", "application/vnd.ms-powerpoint"),
    ".odt": ("document", "application/vnd.oasis.opendocument.text"),
    ".ods": ("document", "application/vnd.oasis.opendocument.spreadsheet"),
    ".odp": ("document", "application/vnd.oasis.opendocument.presentation"),
}
TEXT_EXTS = {".txt", ".md", ".json", ".html", ".htm", ".xml", ".yaml", ".yml", ".py", ".js", ".ts", ".css", ".log"}

OUT_EXT = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "video/mp4": ".mp4", "video/webm": ".webm",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mp3": ".mp3", "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg", "audio/ogg_opus": ".ogg", "audio/l16": ".pcm",
}

INLINE_LIMIT = 15 * 1024 * 1024
AGENT_INLINE_LIMIT = 10 * 1024 * 1024
JOB_WAIT = 45
DEDUP_WINDOW = 600
TEXT_INLINE_MAX = 6000  # longer agent/research output is saved to a file instead
TERMINAL = {"completed", "failed", "cancelled", "incomplete", "budget_exceeded", "requires_action",
            "requires_continuation", "idle"}

DOCS_MCP_URL = os.environ.get("GEMINI_DOCS_MCP_URL", "https://gemini-api-docs-mcp.dev")
DEBUG = os.environ.get("GEMINI_DEBUG") == "1"


def _agent_cap() -> int:
    try:
        return int(os.environ.get("GEMINI_AGENT_MAX_TOKENS", "300000"))
    except ValueError:
        return 300000


def _guide() -> str:
    m = MODELS
    return f"""GEMINI-MCP v{VERSION} - QUICK GUIDE
Defaults (see list_capabilities): text {m['text']}, image {m['image']}, video {m['video']},
tts {m['tts']}, music {m['music']} (fallback lyria-3.5), transcribe {m['transcribe']}, agent {m['agent']}.
SDK: google-genai, client.interactions.create(...). gemini-2.x / 1.5 are legacy.
RULES
1. For new API features use docs_search then docs_read; for model news use check_updates.
2. Image, video, music, speech, Deep Research and agents cost money: confirm before batches,
   prototype with cheaper models.
3. Long jobs return job_id -> check_job. The same request within {DEDUP_WINDOW // 60} min is NOT re-run
   (force_new=true overrides).
4. Generations return interaction_id: pass it as previous_interaction_id to edit/extend.
5. For images with exact text use gemini-3-pro-image and verify with decide.
6. Agents need an explicit max_total_tokens budget; poll with agent_status, fetch files with agent_files.
7. Outputs go under OUTPUT_DIR: images/ videos/ audio/ music/ transcripts/ vectors/ agent/.
8. Errors return {{"ok": false, "error": ...}}; tell the user plainly. Usage: usage_report.
"""


mcp = FastMCP("gemini-mcp", instructions=_guide())
_clients: dict[str, genai.Client] = {}
_jobs: dict[str, dict] = {}
_recent: dict[str, tuple[str, float]] = {}
_jobs_lock = threading.Lock()

# ====================================================================== helpers


def client(beta: bool = False) -> genai.Client:
    key = "beta" if beta else "default"
    if key not in _clients:
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY is not set. Add it to the MCP server's env configuration.")
        _clients[key] = genai.Client(http_options={"api_version": "v1beta"}) if beta else genai.Client()
    return _clients[key]


def _safe_name(name: str) -> str:
    name = re.sub(r"[^\w\-]+", "_", name, flags=re.UNICODE).strip("_")
    return name[:80] or "output"


def _save_bytes(data: bytes, mime: str | None, kind: str, filename: str | None, default_ext: str) -> str:
    folder = OUTPUT_DIR / kind
    folder.mkdir(parents=True, exist_ok=True)
    base = _safe_name(filename) if filename else f"{kind}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    ext = OUT_EXT.get((mime or "").lower(), default_ext)
    out = folder / f"{base}{ext}"
    n = 2
    while out.exists():
        out = folder / f"{base}-{n}{ext}"
        n += 1
    out.write_bytes(data)
    return str(out)


def _wait_uri_active(uri: str, timeout: int = 600) -> None:
    """Wait until a URI-delivered output is ACTIVE in the Files API."""
    m = re.search(r"files/([A-Za-z0-9_\-]+)", uri or "")
    if not m:
        return
    name = f"files/{m.group(1)}"
    start = time.time()
    while True:
        try:
            st = str(getattr(client().files.get(name=name), "state", "")).upper()
        except Exception:  # noqa: BLE001 - if state is unreadable, try the download directly
            return
        if "ACTIVE" in st:
            return
        if "FAILED" in st:
            raise RuntimeError(f"Google failed to process the output: {name}")
        if time.time() - start > timeout:
            raise TimeoutError(f"Output never became ready: {name}")
        time.sleep(4)


def _save_media(media, kind: str, filename: str | None, default_mime: str, default_ext: str) -> str:
    data = getattr(media, "data", None)
    mime = getattr(media, "mime_type", None) or default_mime
    if data:
        raw = base64.b64decode(data) if isinstance(data, str) else bytes(data)
    else:
        uri = getattr(media, "uri", None)
        if not uri:
            raise RuntimeError("Model output has neither inline data nor a download URI.")
        _wait_uri_active(uri)
        raw = client().files.download(file=uri)
        if raw is None:
            raise RuntimeError(f"Could not download output: {uri}")
    return _save_bytes(raw, mime, kind, filename, default_ext)


def _resolve(path_str: str) -> Path:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    return path


def _wait_active(f, timeout: int = 600):
    start = time.time()
    while "PROCESSING" in str(getattr(f, "state", "")).upper():
        if time.time() - start > timeout:
            raise TimeoutError(f"File processing timed out: {f.name}")
        time.sleep(3)
        f = client().files.get(name=f.name)
    if "FAILED" in str(getattr(f, "state", "")).upper():
        raise RuntimeError(f"Google failed to process the file: {f.name}")
    return f


def _file_part(path_str: str) -> dict:
    """Turn a local file into a Gemini input part (inline for small images, Files API otherwise)."""
    path = _resolve(path_str)
    ext = path.suffix.lower()
    if ext in TEXT_EXTS:
        text = path.read_text(encoding="utf-8", errors="replace")
        return {"type": "text", "text": f"--- File: {path.name} ---\n{text}"}
    if ext not in FILE_TYPES:
        raise ValueError(f"Unsupported file type: {ext}. Supported: "
                         + ", ".join(sorted(set(FILE_TYPES) | TEXT_EXTS)))
    ctype, mime = FILE_TYPES[ext]
    if ctype == "image" and path.stat().st_size <= INLINE_LIMIT:
        return {"type": "image", "data": base64.b64encode(path.read_bytes()).decode("ascii"), "mime_type": mime}
    uploaded = _wait_active(client().files.upload(file=str(path), config={"mime_type": mime}))
    return {"type": ctype, "uri": uploaded.uri, "mime_type": mime}


def _build_input(prompt: str | None, files: list[str] | None):
    if not files:
        return prompt
    parts: list[dict] = [{"type": "text", "text": prompt}] if prompt else []
    parts.extend(_file_part(p) for p in files)
    return parts


def _check(value: str, allowed: set[str], name: str):
    if value not in allowed:
        raise ValueError(f"Invalid {name}: {value}. Options: {sorted(allowed)}")


def _is_not_found(e: Exception) -> bool:
    s = str(e).lower()
    return "404" in s or "not_found" in s or "not found" in s


def _usage(it) -> dict | None:
    u = getattr(it, "usage", None)
    if not u:
        return None
    out = {}
    for short, attr in (("in", "total_input_tokens"), ("out", "total_output_tokens"),
                        ("thought", "total_thought_tokens"), ("total", "total_tokens")):
        v = getattr(u, attr, None)
        if v:
            out[short] = v
    return out or None


def _status(it) -> str:
    s = getattr(it, "status", None)
    s = getattr(s, "value", s)
    return str(s or "").lower().replace("status.", "")


def _error(e: Exception) -> dict:
    out = {"ok": False, "error_type": type(e).__name__, "error": str(e)[:800]}
    if DEBUG:
        out["trace"] = traceback.format_exc()[-1200:]
    return out


def safe(fn):
    """Return errors as data instead of raising, so the client can explain them."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001
            return _error(e)

    return wrapper


def _log(kind: str, result: dict | None, seconds: float | None = None) -> None:
    """Append to the usage log. Never breaks the calling tool."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        r = result or {}
        row = {"ts": datetime.now().isoformat(timespec="seconds"), "kind": kind, "model": r.get("model"),
               "ok": bool(r.get("ok")), "seconds": round(seconds, 1) if seconds is not None else None,
               "usage": r.get("usage"), "path": r.get("path")}
        with USAGE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _sig(files: list[str] | None) -> list:
    out = []
    for p in files or []:
        try:
            out.append((p, Path(p).expanduser().stat().st_mtime))
        except OSError:
            out.append((p, None))
    return out


def _dedupe_key(tool: str, files: list[str] | None = None, **params) -> str:
    raw = json.dumps({"t": tool, "p": params, "f": _sig(files)}, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _run_job(kind: str, work: Callable[[], dict], wait: int = JOB_WAIT,
             key: str | None = None, force_new: bool = False) -> dict:
    """Run `work` in a background thread; return its result if done within `wait` s, else a job_id.
    A repeated identical request inside DEDUP_WINDOW returns the earlier job (no double billing)."""
    now = time.time()
    if key and not force_new:
        with _jobs_lock:
            prev = _recent.get(key)
        if prev and now - prev[1] < DEDUP_WINDOW and prev[0] in _jobs:
            pj = _jobs[prev[0]]
            if pj["status"] == "running" or (pj["result"] or {}).get("ok"):
                resp = _job_response(prev[0], wait)
                resp["dedup"] = True
                resp["note"] = ("Identical request was started moments ago; NOT generating again. "
                                "Pass force_new=true to regenerate.")
                return resp
    job_id = f"{kind}-{uuid.uuid4().hex[:8]}"
    job = {"status": "running", "kind": kind, "started": now, "result": None}
    with _jobs_lock:
        _jobs[job_id] = job
        if key:
            _recent[key] = (job_id, now)

    def runner():
        try:
            job["result"] = work()
        except Exception as e:  # noqa: BLE001
            job["result"] = _error(e)
        job["status"] = "done"
        _log(kind, job["result"], time.time() - job["started"])

    threading.Thread(target=runner, daemon=True).start()
    return _job_response(job_id, wait)


def _job_response(job_id: str, wait: int) -> dict:
    job = _jobs.get(job_id)
    if job is None:
        return {"ok": False, "error": f"Unknown job: {job_id} (jobs are lost when the server restarts)."}
    deadline = time.time() + max(0, min(wait, 55))
    while job["status"] != "done" and time.time() < deadline:
        time.sleep(1)
    if job["status"] == "done":
        return {"job_id": job_id, "status": "done", **(job["result"] or {})}
    return {"job_id": job_id, "status": "running", "elapsed_seconds": int(time.time() - job["started"]),
            "note": "Still generating. Call check_job(job_id) to get the result."}


def _poll(interaction_id: str, wait_seconds: int):
    deadline = time.time() + max(0, min(int(wait_seconds), 55))
    while True:
        it = client(beta=True).interactions.get(interaction_id)
        status = _status(it)
        if status in TERMINAL or time.time() >= deadline:
            return it, status
        time.sleep(5)


def _text_result(out: dict, text: str | None, name: str) -> None:
    """Inline short text; save long text to a file and return a preview (token saving)."""
    text = text or ""
    if len(text) <= TEXT_INLINE_MAX:
        out["text"] = text
    else:
        out["path"] = _save_bytes(text.encode("utf-8"), None, "agent", name, ".txt")
        out["preview"] = text[:1500]
        out["chars"] = len(text)


def _docs_call(tool: str, args: dict, timeout: int = 60) -> dict:
    """Call a tool on the official Gemini docs MCP server."""
    try:
        from mcp import Client
    except ImportError as e:  # mcp 1.x
        raise RuntimeError("Docs tools require mcp >= 2.") from e

    async def go():
        async with Client(DOCS_MCP_URL) as c:
            return await c.call_tool(tool, {k: v for k, v in args.items() if v is not None})

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        res = ex.submit(asyncio.run, go()).result(timeout=timeout)
    text = "\n".join(getattr(p, "text", "") for p in (res.content or []) if getattr(p, "text", None))
    if getattr(res, "is_error", False):
        return {"ok": False, "error": text or "Docs server returned an error."}
    return {"ok": True, "result": text}


# ====================================================================== text


@mcp.tool()
@safe
def gemini_chat(
    prompt: str,
    model: str | None = None,
    files: list[str] | None = None,
    system_instruction: str | None = None,
    google_search: bool = False,
    url_context: bool = False,
    code_execution: bool = False,
    google_maps: bool = False,
    json_schema: dict | None = None,
    previous_interaction_id: str | None = None,
    thinking_level: str | None = None,
    max_output_tokens: int | None = None,
    tools: list[dict] | None = None,
) -> dict:
    """Generate text with Gemini or analyze files (images, audio, video, PDF, Office, CSV, text).

    model: default in list_capabilities; e.g. gemini-4-carbon (smartest), gemini-4-neon, gemini-4-argon,
      gemini-4-hydrogen, gemini-3.8-flash, gemini-3.5-flash-lite (cheapest).
    files: absolute paths of files to analyze.
    google_search / url_context / code_execution / google_maps: built-in tools.
    json_schema: return structured JSON matching this schema.
    previous_interaction_id: continue a conversation from an earlier interaction_id.
    thinking_level: minimal, low, medium, high or xhigh (depth = cost/latency).
    max_output_tokens: output cap. tools: raw tool definitions appended to the built-ins.
    """
    model = model or MODELS["text"]
    started = time.time()
    kwargs: dict[str, Any] = {"model": model, "input": _build_input(prompt, files)}
    tl = [{"type": t} for t, on in (("google_search", google_search), ("url_context", url_context),
                                    ("code_execution", code_execution), ("google_maps", google_maps)) if on]
    tl += tools or []
    if tl:
        kwargs["tools"] = tl
    if system_instruction:
        kwargs["system_instruction"] = system_instruction
    if json_schema:
        kwargs["response_format"] = {"type": "text", "mime_type": "application/json", "schema": json_schema}
    if previous_interaction_id:
        kwargs["previous_interaction_id"] = previous_interaction_id
    gc: dict[str, Any] = {}
    if thinking_level:
        _check(thinking_level, THINKING_LEVELS, "thinking_level")
        gc["thinking_level"] = thinking_level
    if max_output_tokens:
        gc["max_output_tokens"] = int(max_output_tokens)
    if gc:
        kwargs["generation_config"] = gc
    it = client().interactions.create(**kwargs)
    res = {"ok": True, "text": it.output_text, "interaction_id": it.id, "model": model, "usage": _usage(it)}
    _log("text", res, time.time() - started)
    return res


# ====================================================================== image


@mcp.tool()
@safe
def generate_image(
    prompt: str,
    aspect_ratio: str = "4:5",
    image_size: str = "2K",
    model: str | None = None,
    reference_images: list[str] | None = None,
    previous_interaction_id: str | None = None,
    google_search: bool = False,
    filename: str | None = None,
    force_new: bool = False,
) -> dict:
    """Generate an image with Nano Banana, or edit/combine reference images. Saves a JPEG.

    prompt: detailed description (English works best); put any in-image text in quotes.
    aspect_ratio: 4:5 (default), 1:1, 9:16, 16:9, 3:4, 4:3, 2:3, 3:2, 5:4, 21:9, 1:4, 4:1, 1:8, 8:1.
    image_size: 512, 1K, 2K (default) or 4K.
    model: gemini-nano-banana-2.1 (default), gemini-3-pro-image (best text), gemini-3.1-flash-lite-image.
    reference_images: up to 14 local images to edit or take style/subjects from.
    previous_interaction_id: edit the image from an earlier call ("same scene, warmer light") - the most
      reliable way to keep a character/product consistent.
    google_search: ground the image in current facts.
    force_new: regenerate even if the identical request ran recently (billed again).
    """
    model = model or MODELS["image"]
    _check(aspect_ratio, IMAGE_RATIOS, "aspect_ratio")
    _check(image_size, IMAGE_SIZES, "image_size")
    if reference_images and len(reference_images) > 14:
        raise ValueError("At most 14 reference images.")
    model_input = _build_input(prompt, reference_images)
    key = _dedupe_key("image", reference_images, prompt=prompt, ar=aspect_ratio, size=image_size, model=model,
                      prev=previous_interaction_id, gs=google_search)

    def work():
        kw: dict[str, Any] = {"model": model, "input": model_input,
                              "response_format": {"type": "image", "mime_type": "image/jpeg",
                                                  "aspect_ratio": aspect_ratio, "image_size": image_size}}
        if previous_interaction_id:
            kw["previous_interaction_id"] = previous_interaction_id
        if google_search:
            kw["tools"] = [{"type": "google_search"}]
        it = client().interactions.create(**kw)
        if it.output_image is None:
            return {"ok": False, "message": "Model returned no image.", "model_text": it.output_text}
        path = _save_media(it.output_image, "images", filename, "image/jpeg", ".jpg")
        return {"ok": True, "path": path, "model": model, "aspect_ratio": aspect_ratio,
                "image_size": image_size, "interaction_id": it.id, "usage": _usage(it)}

    return _run_job("image", work, key=key, force_new=force_new)


# ====================================================================== video


@mcp.tool()
@safe
def generate_video(
    prompt: str,
    aspect_ratio: str | None = None,
    duration_seconds: int | None = None,
    resolution: str | None = None,
    model: str | None = None,
    reference_images: list[str] | None = None,
    video_files: list[str] | None = None,
    previous_interaction_id: str | None = None,
    task: str | None = None,
    delivery: str | None = None,
    filename: str | None = None,
    force_new: bool = False,
) -> dict:
    """Generate, edit or extend a video with native audio (Gemini Omni Flash). Runs in the background.

    prompt: scene, camera, light, mood, dialogue/sound. For edits/extensions describe only the change.
    aspect_ratio: 9:16 (default when generating) or 16:9.
    duration_seconds: 3-15 when generating (default 8); 3-10 added seconds when extending.
    resolution: 360p, 720p (default), 1080p or 4k (both upscaled).
    reference_images: up to 6 reference/first-frame images (2 + task=image_to_video for first+last frame).
    video_files: one local video (<=15 s) to edit/extend (not available in EEA/CH/UK).
    previous_interaction_id: interaction_id of a video made here; edit/extend without re-uploading.
      Extensions are appended to the end, total <= 30 s.
    task: only if natural language is ambiguous: text_to_video, image_to_video, reference_to_video,
      edit, extend, upscale.
    delivery: inline or uri (auto uri for 1080p/4k).
    force_new: regenerate even if the identical request ran recently (billed again).
    """
    model = model or MODELS["video"]
    editing = bool(previous_interaction_id or video_files)
    ar = aspect_ratio or (None if editing else "9:16")
    res = resolution or (None if editing else "720p")
    dur = duration_seconds if duration_seconds is not None else (None if editing else 8)
    if ar:
        _check(ar, VIDEO_RATIOS, "aspect_ratio")
    if res:
        _check(res, VIDEO_RESOLUTIONS, "resolution")
    if dur is not None and not 3 <= int(dur) <= 15:
        raise ValueError("duration_seconds must be between 3 and 15.")
    if task:
        _check(task, VIDEO_TASKS, "task")
    if delivery:
        _check(delivery, {"inline", "uri"}, "delivery")
    if reference_images and len(reference_images) > 6:
        raise ValueError("At most 6 reference images.")
    if video_files and len(video_files) > 1:
        raise ValueError("At most 1 input video per call.")
    model_input = _build_input(prompt, (video_files or []) + (reference_images or []))
    delivery = delivery or ("uri" if res in {"1080p", "4k"} else None)
    key = _dedupe_key("video", (reference_images or []) + (video_files or []), prompt=prompt, ar=ar, dur=dur,
                      res=res, model=model, prev=previous_interaction_id, task=task)

    def work():
        rf: dict[str, Any] = {"type": "video"}
        if ar:
            rf["aspect_ratio"] = ar
        if dur is not None:
            rf["duration"] = f"{int(dur)}s"
        if res:
            rf["resolution"] = res
        if delivery:
            rf["delivery"] = delivery
        kw: dict[str, Any] = {"model": model, "input": model_input, "response_format": rf}
        if previous_interaction_id:
            kw["previous_interaction_id"] = previous_interaction_id
        if task:
            kw["generation_config"] = {"video_config": {"task": task}}
        it = client(beta=True).interactions.create(**kw)
        if it.output_video is None:
            return {"ok": False, "message": "Model returned no video.", "model_text": it.output_text}
        path = _save_media(it.output_video, "videos", filename, "video/mp4", ".mp4")
        return {"ok": True, "path": path, "model": model, "duration_seconds": dur, "resolution": res,
                "interaction_id": it.id, "usage": _usage(it)}

    return _run_job("video", work, key=key, force_new=force_new)


# ====================================================================== speech


@mcp.tool()
@safe
def text_to_speech(
    text: str,
    voice: str = "Kore",
    style: str | None = None,
    model: str | None = None,
    language: str | None = None,
    speakers: list[dict] | None = None,
    filename: str | None = None,
    force_new: bool = False,
) -> dict:
    """Read text aloud and save a WAV (130+ languages).

    text: exact text. For multi-speaker, each line is "Name: text".
    voice: prebuilt voice (Kore, Puck, Charon, Fenrir, Aoede, Leda, Orus, Zephyr...; see list_voices)
      or a custom voice id (voice_...).
    style: delivery direction, e.g. "warm, reassuring, unhurried".
    language: BCP-47 code (e.g. en-US, tr-TR); auto-detected if empty.
    speakers: [{"speaker": "Ana", "voice": "Kore"}, {"speaker": "Ben", "voice": "Puck"}].
    """
    model = model or MODELS["tts"]
    block: dict[str, Any] = {"type": "text", "text": text}
    if style:
        block["annotations"] = [{"type": "speech_metadata", "style": style}]
    if speakers:
        speech_config: Any = {"speakers": [dict(s) for s in speakers]}
        if language:
            for s in speech_config["speakers"]:
                s.setdefault("language", language)
    else:
        one = {"voice": voice}
        if language:
            one["language"] = language
        speech_config = [one]
    key = _dedupe_key("tts", None, text=text, voice=voice, style=style, model=model, lang=language, sp=speakers)

    def work():
        it = client(beta=True).interactions.create(
            model=model,
            input=[{"type": "user_input", "content": [block]}],
            response_format={"type": "audio", "mime_type": "audio/wav"},
            generation_config={"speech_config": speech_config},
        )
        if it.output_audio is None:
            return {"ok": False, "message": "Model returned no audio.", "model_text": it.output_text}
        path = _save_media(it.output_audio, "audio", filename, "audio/wav", ".wav")
        return {"ok": True, "path": path, "voice": "multi-speaker" if speakers else voice, "model": model,
                "interaction_id": it.id, "usage": _usage(it)}

    return _run_job("tts", work, key=key, force_new=force_new)


@mcp.tool()
@safe
def list_voices(search: str | None = None, gender: str | None = None,
                language_code: str | None = None, limit: int = 25) -> dict:
    """List TTS voices (your custom voices first, then prebuilt). Free.

    search: name/description query. gender: female, male, neutral. language_code: BCP-47 (e.g. tr-TR).
    """
    kw: dict[str, Any] = {"page_size": max(1, min(int(limit), 100))}
    if search:
        kw["search"] = search
    if gender:
        kw["gender"] = [gender]
    if language_code:
        kw["language_code"] = [language_code]
    res = client(beta=True).voices.list(**kw)
    out = []
    for v in res.voices or []:
        out.append({k: val for k, val in {
            "name": v.display_name, "id": v.id or v.key, "gender": v.gender, "language": v.language_code,
            "accent": v.accent, "persona": v.persona, "description": (v.description or "")[:70] or None,
        }.items() if val})
    return {"ok": True, "count": len(out), "voices": out, "more": bool(res.next_page_token)}


@mcp.tool()
@safe
def design_voice(description: str, display_name: str, base_voice: str | None = None,
                 gender: str | None = None, language_code: str | None = None) -> dict:
    """Create a PERSISTENT custom voice from a text description; use the returned id as `voice`.
    Your account has a custom-voice quota; this may be billed.

    description: e.g. "woman in her 40s, warm and trustworthy, slow pace".
    display_name: voice name. base_voice: prebuilt voice to start from. language_code: e.g. en-US.
    """
    voice: dict[str, Any] = {"display_name": display_name, "description": description,
                             "prompted": {"base_voice": base_voice} if base_voice else {}}
    if gender:
        voice["gender"] = gender
    if language_code:
        voice["language_code"] = language_code
    out = client(beta=True).voices.create(voice=voice, store=True)
    return {"ok": True, "id": out.id, "name": out.display_name, "expire_time": str(out.expire_time or "")}


@mcp.tool()
@safe
def transcribe_audio(
    path: str,
    model: str | None = None,
    word_timestamps: bool = False,
    diarization: bool = False,
    language_codes: list[str] | None = None,
    custom_vocabulary: list[str] | None = None,
    verbatim: bool = False,
    save: bool = False,
) -> dict:
    """Transcribe speech in an audio file (language auto-detected).

    path: audio file (mp3, wav, m4a, aac, ogg, flac, opus). For video use gemini_chat.
    word_timestamps: word-level timings (for subtitles). diarization: separate up to 8 speakers.
    language_codes: hints, e.g. ["en-US"]. custom_vocabulary: brand/proper names (<=1000 terms).
    verbatim: keep filler words. save: write the transcript to a .txt and return only its path.
    """
    model = model or MODELS["transcribe"]
    started = time.time()
    p = _resolve(path)
    if FILE_TYPES.get(p.suffix.lower(), ("",))[0] != "audio":
        raise ValueError("transcribe_audio only accepts audio files. Use gemini_chat for video.")
    tc: dict[str, Any] = {}
    if word_timestamps or diarization or verbatim:
        mode: dict[str, Any] = {"type": "verbatim"}
        if diarization:
            mode["diarization_mode"] = "speaker"
        if word_timestamps:
            mode["timestamp_granularities"] = ["word"]
        tc["mode"] = mode
    if language_codes:
        tc["language_codes"] = language_codes
    if custom_vocabulary:
        tc["custom_vocabulary"] = custom_vocabulary
    kw: dict[str, Any] = {"model": model, "input": [_file_part(str(p))]}
    if tc:
        kw["generation_config"] = {"transcription_config": tc}
    it = client(beta=True).interactions.create(**kw)
    text = it.output_text or ""
    res: dict[str, Any] = {"ok": True, "model": model, "usage": _usage(it)}
    if save:
        res["path"] = _save_bytes(text.encode("utf-8"), None, "transcripts", p.stem + "_transcript", ".txt")
        res["chars"] = len(text)
    else:
        res["text"] = text
    _log("transcribe", res, time.time() - started)
    return res


# ====================================================================== music


@mcp.tool()
@safe
def generate_music(
    prompt: str,
    reference_images: list[str] | None = None,
    model: str | None = None,
    duration_seconds: int | None = None,
    wav: bool = False,
    filename: str | None = None,
    force_new: bool = False,
) -> dict:
    """Generate music with Lyria (background tracks, jingles, full songs). Lyrics follow the prompt language.

    prompt: genre, tempo, instruments, mood; say "instrumental" for no vocals. lyria-3.5 accepts
      [verse]/[chorus] tags and timestamps for custom lyrics and structure.
    model: lyria-3-clip-preview (30 s) or lyria-3.5 (full song). If unavailable (404) the next fallback is
      tried automatically; the model used is reported.
    duration_seconds: target length (lyria-3.5 only). wav: WAV instead of MP3 (lyria-3.5 only).
    reference_images: up to 10 images to inspire the music.
    """
    model = model or MODELS["music"]
    if reference_images and len(reference_images) > 10:
        raise ValueError("At most 10 reference images.")
    key = _dedupe_key("music", reference_images, prompt=prompt, model=model, dur=duration_seconds, wav=wav)

    def work():
        tried: list[str] = []
        last: Exception | None = None
        for m in dict.fromkeys([model] + MUSIC_FALLBACKS):
            text = prompt
            if duration_seconds and m.startswith("lyria-3.5"):
                text = f"{prompt}\nTarget length: about {int(duration_seconds)} seconds."
            kw: dict[str, Any] = {"model": m, "input": _build_input(text, reference_images)}
            if wav and m.startswith("lyria-3.5"):
                kw["response_format"] = {"type": "audio", "mime_type": "audio/wav"}
            try:
                it = client().interactions.create(**kw)
            except Exception as e:  # noqa: BLE001
                if _is_not_found(e):
                    tried.append(m)
                    last = e
                    continue
                raise
            if it.output_audio is None:
                return {"ok": False, "message": "Model returned no music.", "model_text": it.output_text}
            path = _save_media(it.output_audio, "music", filename, "audio/mp3", ".mp3")
            out = {"ok": True, "path": path, "model": m, "interaction_id": it.id,
                   "lyrics_and_structure": (it.output_text or "")[:1500], "usage": _usage(it)}
            if tried:
                out["fallback_from"] = tried
            return out
        raise RuntimeError(f"No music model available ({', '.join(tried)}): {last}")

    return _run_job("music", work, key=key, force_new=force_new)


@mcp.tool()
@safe
def check_job(job_id: str, wait_seconds: int = 45) -> dict:
    """Get the result of a background job (image, video, music, speech, api_call).

    wait_seconds: how long to wait in this call (0-55).
    """
    return _job_response(job_id, wait_seconds)


# ====================================================================== raw gateway


@mcp.tool()
@safe
def api_call(
    model: str | None = None,
    input: Any = None,
    agent: str | None = None,
    files: list[str] | None = None,
    response_format: dict | None = None,
    generation_config: dict | None = None,
    tools: list[dict] | None = None,
    system_instruction: str | None = None,
    previous_interaction_id: str | None = None,
    environment: dict | str | None = None,
    agent_config: dict | None = None,
    beta: bool = True,
    background: bool = False,
    filename: str | None = None,
    force_new: bool = False,
) -> dict:
    """Raw Interactions API gateway: send ANY request the SDK supports; media outputs are saved.
    Use it for brand-new models/features before a dedicated tool exists (see docs_search for schemas).

    model or agent: one is required. input: text or a content list ([{"type":"text","text":"..."}]).
    files: local files appended to the input. response_format / generation_config / tools /
    environment / agent_config: passed through as-is. beta: use the v1beta client (default).
    """
    if not model and not agent:
        raise ValueError("Either model or agent is required.")
    inp = input
    if files:
        if isinstance(input, list):
            inp = list(input) + [_file_part(p) for p in files]
        else:
            inp = _build_input(input if isinstance(input, str) else None, files)
    kw: dict[str, Any] = {"input": inp}
    kw["agent" if agent else "model"] = agent or model
    for name, val in (("response_format", response_format), ("generation_config", generation_config),
                      ("tools", tools), ("system_instruction", system_instruction),
                      ("previous_interaction_id", previous_interaction_id), ("environment", environment),
                      ("agent_config", agent_config)):
        if val:
            kw[name] = val
    if background:
        kw["background"] = True
    key = _dedupe_key("api", files, kw=json.loads(json.dumps(kw, default=str)))

    def work():
        it = client(beta=beta).interactions.create(**kw)
        out: dict[str, Any] = {"ok": True, "model": agent or model, "interaction_id": it.id,
                               "status": _status(it), "usage": _usage(it)}
        if it.output_text:
            out["text"] = it.output_text
        for attr, kind, mime, ext in (("output_image", "images", "image/jpeg", ".jpg"),
                                      ("output_video", "videos", "video/mp4", ".mp4"),
                                      ("output_audio", "audio", "audio/wav", ".wav")):
            media = getattr(it, attr, None)
            if media is not None:
                out[attr.replace("output_", "") + "_path"] = _save_media(media, kind, filename, mime, ext)
        return out

    return _run_job("api", work, key=key, force_new=force_new)


# ====================================================================== agents


def _agent_sources(files: list[str] | None, repository: str | None,
                   sources: list[dict] | None) -> list[dict]:
    out: list[dict] = list(sources or [])
    total = 0
    for f in files or []:
        p = _resolve(f)
        data = p.read_bytes()
        total += len(data)
        if total > AGENT_INLINE_LIMIT:
            raise ValueError("Inline agent files exceed 10 MB; use a GCS or repository source instead.")
        out.append({"type": "inline", "content": base64.b64encode(data).decode("ascii"),
                    "encoding": "base64", "target": p.name})
    if repository:
        out.append({"type": "repository", "source": repository})
    return out


@mcp.tool()
@safe
def agent_run(
    task: str,
    max_total_tokens: int,
    model: str | None = None,
    files: list[str] | None = None,
    repository: str | None = None,
    sources: list[dict] | None = None,
    network: str | None = None,
    environment_id: str | None = None,
    previous_interaction_id: str | None = None,
    agent: str | None = None,
) -> dict:
    """Start the Antigravity managed agent: an autonomous agent in a Google-hosted Linux sandbox that can
    write and run code, edit files and browse. Runs in the background; BILLED per token, and the agent may
    itself call other Gemini APIs with your key - always confirm the budget with the user first.

    task: what to do and what to deliver (e.g. "analyze sales.csv, write report.txt and chart.png").
    max_total_tokens: REQUIRED hard budget for the run (capped by GEMINI_AGENT_MAX_TOKENS, default 300000).
      If the budget runs out the status is "incomplete"; resume with previous_interaction_id + environment_id.
    model: reasoning model for the agent (e.g. gemini-3.8-flash, gemini-4-hydrogen); default is the agent's.
    files: local files uploaded into the sandbox (<=10 MB total).
    repository: a repository source to mount, e.g. "github.com/owner/repo".
    sources: raw source objects ({"type": "gcs"|"inline"|"repository", "source", "target", ...}).
    network: "disabled" to cut off internet access.
    environment_id / previous_interaction_id: continue in an existing sandbox / conversation.
    Then: agent_status(interaction_id) for progress, agent_files(environment_id) for outputs.
    """
    budget = int(max_total_tokens)
    cap = _agent_cap()
    if budget < 1000:
        raise ValueError("max_total_tokens must be at least 1000.")
    if budget > cap:
        raise ValueError(f"max_total_tokens {budget} exceeds the ceiling {cap} (raise GEMINI_AGENT_MAX_TOKENS).")
    agent_id = agent or MODELS["agent"]
    cfg: dict[str, Any] = {"type": "antigravity", "max_total_tokens": budget}
    if model:
        cfg["model"] = model
    env: dict[str, Any] = {"type": "remote"}
    srcs = _agent_sources(files, repository, sources)
    if srcs:
        env["sources"] = srcs
    if network:
        env["network"] = network
    if environment_id:
        env["environment_id"] = environment_id
    kw: dict[str, Any] = {"agent": agent_id, "input": task, "agent_config": cfg, "environment": env,
                          "background": True}
    if previous_interaction_id:
        kw["previous_interaction_id"] = previous_interaction_id
    it = client(beta=True).interactions.create(**kw)
    res = {"ok": True, "interaction_id": it.id, "environment_id": getattr(it, "environment_id", None),
           "status": _status(it), "agent": agent_id, "model": agent_id, "budget": budget}
    _log("agent", res)
    return res


@mcp.tool()
@safe
def agent_status(interaction_id: str, wait_seconds: int = 45) -> dict:
    """Check an agent run (agent_run) - returns status, final answer when done, usage and environment_id.
    Long answers are saved to a file. wait_seconds: max wait in this call (0-55)."""
    it, status = _poll(interaction_id, wait_seconds)
    out: dict[str, Any] = {"ok": status not in {"failed", "cancelled"}, "interaction_id": interaction_id,
                           "status": status, "environment_id": getattr(it, "environment_id", None),
                           "usage": _usage(it)}
    if status in TERMINAL:
        _text_result(out, it.output_text, f"agent_{interaction_id[-12:]}")
        if status == "incomplete":
            out["note"] = ("Budget reached. Resume with agent_run(previous_interaction_id=..., "
                           "environment_id=..., max_total_tokens=...).")
        if status in {"failed", "cancelled"}:
            out["error"] = str(getattr(it, "error", "") or status)
    else:
        out["note"] = "Still running; check again shortly."
    return out


@mcp.tool()
@safe
def agent_cancel(interaction_id: str) -> dict:
    """Stop a running agent or Deep Research task (stops further billing)."""
    it = client(beta=True).interactions.cancel(id=interaction_id)
    return {"ok": True, "interaction_id": interaction_id, "status": _status(it)}


@mcp.tool()
@safe
def agent_files(environment_id: str, path: str = "", recursive: bool = False,
                download: bool = False, max_files: int = 50) -> dict:
    """List files in an agent sandbox and optionally download them to OUTPUT_DIR/agent/<environment_id>/.

    path: folder or file inside the workspace ("" = root). recursive: include subfolders.
    download: save the listed files locally (at most max_files, <=200).
    """
    env = client(beta=True).environments
    res = env.files.list(environment=environment_id, path=path, recursive=recursive or None)
    files = []
    for f in getattr(res, "files", None) or []:
        ftype = str(getattr(getattr(f, "type", None), "value", getattr(f, "type", "")) or "").lower()
        files.append({k: v for k, v in {"path": f.path or f.name, "type": ftype or None,
                                        "size": getattr(f, "size_bytes", None)}.items() if v is not None})
    out: dict[str, Any] = {"ok": True, "environment_id": environment_id, "count": len(files), "files": files}
    if download:
        saved = []
        folder = OUTPUT_DIR / "agent" / _safe_name(environment_id)
        for f in [x for x in files if "dir" not in (x.get("type") or "")][:max(1, min(int(max_files), 200))]:
            rel = str(f["path"]).lstrip("/")
            data = env.files.download(path=rel, environment=environment_id)
            target = (folder / rel).resolve()
            if folder.resolve() not in target.parents:  # path traversal guard
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            saved.append(str(target))
        out["downloaded"] = saved
        out["folder"] = str(folder)
    return out


# ====================================================================== research, decide, embed


@mcp.tool()
@safe
def deep_research_start(query: str, maximum: bool = False) -> dict:
    """Start the Deep Research agent in the background (multi-source web research; minutes; billed).

    query: research question and desired report format. maximum: most thorough (slower, pricier).
    Poll with deep_research_result(interaction_id).
    """
    agent = MODELS["research_max"] if maximum else MODELS["research"]
    it = client(beta=True).interactions.create(agent=agent, input=query, background=True)
    res = {"ok": True, "interaction_id": it.id, "status": _status(it), "agent": agent, "model": agent}
    _log("research", res)
    return res


@mcp.tool()
@safe
def deep_research_result(interaction_id: str, wait_seconds: int = 45, save: bool = False) -> dict:
    """Check a Deep Research task; returns the report when complete.

    wait_seconds: max wait in this call (0-55). save: always write the report to a file (long reports
    are saved automatically and a preview is returned).
    """
    it, status = _poll(interaction_id, wait_seconds)
    result: dict[str, Any] = {"ok": True, "interaction_id": interaction_id, "status": status}
    if status == "completed":
        text = it.output_text or ""
        if save:
            result["path"] = _save_bytes(text.encode("utf-8"), None, "research", f"report_{interaction_id[-10:]}",
                                         ".txt")
            result["preview"] = text[:1500]
        else:
            _text_result(result, text, f"report_{interaction_id[-10:]}")
    elif status in TERMINAL:
        result["ok"] = False
        result["error"] = str(getattr(it, "error", "") or status)
    else:
        result["note"] = "Still running; check again shortly."
    return result


@mcp.tool()
@safe
def decide(content: str, questions: list[str], files: list[str] | None = None, model: str | None = None) -> dict:
    """Decisions API: calibrated probability of "yes" for each yes/no question. Cheap and fast.
    Great as a QA gate, e.g. "Is the in-image text spelled correctly?" or, with a reference and a generated
    image, "Is it the same product in both images?" (hallucination/consistency check).

    content: text or instructions to evaluate. questions: list of yes/no questions.
    files: optional files to include. model: default gemini-decision-1.
    """
    if not questions:
        raise ValueError("At least one question is required.")
    qs = {f"q{i + 1}": {"type": "noul", "instructions": q} for i, q in enumerate(questions)}
    res = client(beta=True).decisions.create(model=model or MODELS["decision"], input=_build_input(content, files),
                                             questions=qs)
    out = {}
    for i, q in enumerate(questions):
        a = res.answers[f"q{i + 1}"]
        out[q] = {"p_yes": round(float(a.noul), 3), "confidence": round(float(a.confidence), 3)}
    return {"ok": True, "answers": out}


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@mcp.tool()
@safe
def embed_texts(texts: list[str], model: str | None = None, return_vectors: bool = False,
                save_vectors: bool = False) -> dict:
    """Embed texts. Compact by default: dimensions + a similarity matrix (up to 12 texts).

    return_vectors: include raw vectors (large). save_vectors: write vectors to a JSON file.
    """
    model = model or MODELS["embedding"]
    res = client().models.embed_content(model=model, contents=texts)
    vecs = [list(e.values) for e in res.embeddings]
    out: dict[str, Any] = {"ok": True, "model": model, "count": len(vecs), "dimensions": len(vecs[0]) if vecs else 0}
    if 1 < len(vecs) <= 12:
        out["similarity"] = [[round(_cosine(a, b), 3) for b in vecs] for a in vecs]
    if save_vectors:
        out["path"] = _save_bytes(json.dumps({"texts": texts, "vectors": vecs}).encode("utf-8"), None,
                                  "vectors", None, ".json")
    if return_vectors:
        out["vectors"] = vecs
    return out


# ====================================================================== usage & self-maintenance


@mcp.tool()
@safe
def usage_report(days: int = 7) -> dict:
    """Summarize recent usage per tool and model (requests, successes, seconds, tokens).
    No money amounts: your Google Cloud billing is the source of truth."""
    since = datetime.now() - timedelta(days=max(1, int(days)))
    agg: dict[str, dict] = {}
    try:
        lines = USAGE_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"ok": True, "note": "No usage recorded yet.", "days": days}
    for line in lines:
        try:
            r = json.loads(line)
            if datetime.fromisoformat(r["ts"]) < since:
                continue
        except (ValueError, KeyError):
            continue
        k = f"{r.get('kind')} | {r.get('model') or '-'}"
        a = agg.setdefault(k, {"requests": 0, "ok": 0, "seconds": 0.0, "tokens": 0})
        a["requests"] += 1
        a["ok"] += 1 if r.get("ok") else 0
        a["seconds"] = round(a["seconds"] + (r.get("seconds") or 0), 1)
        a["tokens"] += int((r.get("usage") or {}).get("total", 0))
    return {"ok": True, "days": days, "summary": agg, "log": str(USAGE_LOG)}


_MODEL_ID = re.compile(r"\b((?:gemini|lyria|veo|imagen|gemma|genie|deep-research|antigravity)[a-z0-9.\-]*[a-z0-9])\b",
                       re.I)
_CL_ID = re.compile(r"id(\d{2})-(\d{2})-(\d{4})")


def _known_models() -> set[str]:
    known = {v for v in MODELS.values() if isinstance(v, str)}
    for notes in MODEL_NOTES.values():
        if isinstance(notes, dict):
            known |= set(notes)
    return {k.lower() for k in known}


def _fetch_changelog(days: int) -> list[dict]:
    """Collect changelog entries (date, text) from the official docs server."""
    cutoff = datetime.now() - timedelta(days=days)
    months, d = [], datetime.now()
    while d >= cutoff - timedelta(days=31):
        months.append(d.strftime("%B %Y"))
        d = d.replace(day=1) - timedelta(days=1)
    ids: dict[str, datetime] = {}
    for mo in dict.fromkeys(months):
        r = _docs_call("gemini_search_docs", {"query": f"release notes {mo}", "scope": "guide", "limit": 12})
        if not r.get("ok"):
            continue
        try:
            hits = json.loads(r["result"]).get("hits", [])
        except ValueError:
            continue
        for h in hits:
            cid = h.get("chunk_id", "")
            m = _CL_ID.search(cid)
            if "changelog.md" in cid and m:
                dt = datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)))
                if dt >= cutoff:
                    ids[cid] = dt
    entries = []
    for cid, dt in sorted(ids.items(), key=lambda kv: kv[1], reverse=True):
        r = _docs_call("gemini_get_doc", {"chunk_id": cid, "context": 0})
        if r.get("ok"):
            entries.append({"date": dt.date().isoformat(), "text": r["result"]})
    return entries


def _probe(model_id: str) -> str:
    """Free metadata call: is this model visible to the API key?"""
    try:
        client().models.get(model=model_id)
        return "available"
    except Exception as e:  # noqa: BLE001
        return "not_found" if _is_not_found(e) else f"unknown ({type(e).__name__})"


def _ver_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


def _server_update() -> dict:
    """Compare this server with the latest GitHub release of REPO (no auth; private repos report unknown)."""
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                                   "User-Agent": f"gemini-mcp/{VERSION}"})
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - fixed https URL
            data = json.loads(r.read().decode("utf-8"))
        latest = str(data.get("tag_name") or "").lstrip("v")
    except Exception as e:  # noqa: BLE001
        return {"current": VERSION, "latest": None, "note": f"could not check ({type(e).__name__})"}
    newer = bool(latest) and _ver_tuple(latest) > _ver_tuple(VERSION)
    out = {"current": VERSION, "latest": latest or None, "update_available": newer}
    if newer:
        out["how"] = "git pull (or pip install -U) in the server folder, then restart your MCP client."
        out["url"] = data.get("html_url")
    return out


def _run_update_check(days: int, probe: bool) -> dict:
    entries = _fetch_changelog(days)
    known = _known_models()
    in_use = {v.lower() for v in MODELS.values() if isinstance(v, str)}
    new: dict[str, dict] = {}
    deprecations = []
    for e in entries:
        text = e["text"]
        found = {m.lower() for m in _MODEL_ID.findall(text)}
        low = text.lower()
        if "deprecat" in low or "shut down" in low or "shutdown" in low:
            hit = sorted(found & in_use)
            if hit:
                snippet = next((s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", text)
                                if re.search("deprecat|shut", s, re.I) and any(h in s.lower() for h in hit)), "")
                deprecations.append({"date": e["date"], "models": hit, "note": snippet[:220]})
        for mid in sorted(found - known):
            if mid.count("-") >= 1 and not mid.endswith("-") and len(mid) <= 48:
                new.setdefault(mid, {"id": mid, "first_seen": e["date"],
                                     "summary": re.sub(r"\s+", " ", text)[:180]})
    probes: dict[str, str] = {}
    if probe:
        for mid in list(dict.fromkeys(list(new)[:12] + WATCHLIST))[:18]:
            probes[mid] = _probe(mid)
    report = {
        "ok": True, "checked_at": datetime.now().isoformat(timespec="seconds"), "days_scanned": days,
        "changelog_entries": len(entries), "new_models": list(new.values()),
        "deprecations_affecting_defaults": deprecations, "access_probe": probes,
        "server": _server_update(),
        "advice": ("Evaluate new/available models; adopt with set_default_model(kind, model). "
                   "If a default is being deprecated, switch it."),
        "caveat": ("The probe uses the models.get catalog; Interactions-only models (video/music/agents) may "
                   "show not_found even when usable. Confirm with a cheap test call."),
    }
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        UPDATE_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return report


@mcp.tool()
@safe
def check_updates(days: int = 45, probe: bool = True) -> dict:
    """Scan the official changelog for new models and deprecations affecting your defaults, probe model
    access (free models.get calls) and check for a newer gemini-mcp release. Changes nothing; the report
    is saved to data/update_report.json. Use set_default_model to adopt a model.

    days: how far back to scan. probe: probe model availability for this API key.
    """
    return _run_update_check(max(7, min(int(days), 365)), probe)


@mcp.tool()
@safe
def set_default_model(kind: str, model: str, force: bool = False) -> dict:
    """Persistently change a default model (models.json; no restart needed).

    kind: text, image, video, tts, music, transcribe, embedding, decision, research, research_max, agent.
    model: new model id. If the free probe says not_found, pass force=true.
    """
    if kind not in MODELS:
        raise ValueError(f"Invalid kind: {kind}. Options: {sorted(MODELS)}")
    status = "skipped (agent)" if kind.startswith("research") or kind == "agent" else _probe(model)
    if status == "not_found" and not force:
        return {"ok": False, "error": f"{model} was not found for this API key. Pass force=true to set it anyway.",
                "probe": status}
    old = MODELS[kind]
    try:
        data = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("models", {})[kind] = model
    OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
    OVERRIDE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    MODELS[kind] = model
    return {"ok": True, "kind": kind, "old": old, "new": model, "probe": status}


def _update_summary() -> dict | None:
    try:
        r = json.loads(UPDATE_REPORT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if "checked_at" not in r:  # legacy v5 report
        return {"checked_at": r.get("kontrol_zamani"), "note": "legacy report; run check_updates"}
    return {"checked_at": r.get("checked_at"),
            "new_models": len(r.get("new_models", [])),
            "deprecation_warnings": len(r.get("deprecations_affecting_defaults", [])),
            "available": [k for k, v in (r.get("access_probe") or {}).items() if v == "available"],
            "server": r.get("server")}


@mcp.tool()
@safe
def list_capabilities() -> dict:
    """Default models, options, output folder and the last update-check summary."""
    return {"ok": True, "version": VERSION, "defaults": MODELS, "options": MODEL_NOTES,
            "output_dir": str(OUTPUT_DIR), "agent_token_ceiling": _agent_cap(),
            "last_update_check": _update_summary()}


# ====================================================================== docs


@mcp.tool()
@safe
def docs_search(query: str, language: str | None = None, scope: str | None = None,
                api: str | None = None, limit: int = 8) -> dict:
    """Search the official Gemini API docs (guides, API reference, SDK sources).

    language: python, javascript, go, java or dotnet (python saves tokens).
    scope: guide, sdk, api-reference, type-reference, migration or deprecated.
    api: interactions (new) or generate-content (classic). limit: 1-50.
    Read a hit in full with docs_read(chunk_id).
    """
    return _docs_call("gemini_search_docs", {"query": query, "language": language, "scope": scope,
                                             "api": api, "limit": max(1, min(int(limit), 50))})


@mcp.tool()
@safe
def docs_read(chunk_id: str, context: int = 0) -> dict:
    """Read a docs section by chunk_id from docs_search. context: neighbouring sections to add (0-5)."""
    return _docs_call("gemini_get_doc", {"chunk_id": chunk_id, "context": max(0, min(int(context), 5))})


@mcp.tool()
@safe
def gemini_guide() -> dict:
    """Current Gemini models, SDK notes and this server's usage rules."""
    return {"ok": True, "guide": _guide(), "docs_server": DOCS_MCP_URL}


# ====================================================================== entry point


def _auto_check() -> None:
    """At most once a day, quietly run the (free) update check in the background."""
    if os.environ.get("GEMINI_AUTO_CHECK", "1") == "0" or not os.environ.get("GEMINI_API_KEY"):
        return
    try:
        if UPDATE_REPORT.exists() and time.time() - UPDATE_REPORT.stat().st_mtime < 86400:
            try:
                if "checked_at" in json.loads(UPDATE_REPORT.read_text(encoding="utf-8")):
                    return
            except ValueError:
                pass
        time.sleep(15)
        _run_update_check(45, True)
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    threading.Thread(target=_auto_check, daemon=True).start()
    mcp.run()


if __name__ == "__main__":
    main()
