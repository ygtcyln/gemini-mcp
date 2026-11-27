"""Offline tests: the Gemini client and docs server are replaced by fakes, so no API key or network is used."""

import asyncio
import base64
import importlib
import json
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class NS(types.SimpleNamespace):
    def __getattr__(self, k):
        return None


B64 = base64.b64encode(b"DATA").decode()


def _interaction(**extra):
    base = dict(id="int_1", status="completed", output_text="txt", environment_id="env_1",
                output_image=NS(data=B64, mime_type="image/jpeg"),
                output_video=NS(data=B64, mime_type="video/mp4"),
                output_audio=NS(data=B64, mime_type="audio/mp3"),
                usage=NS(total_input_tokens=5, total_output_tokens=7, total_tokens=12))
    base.update(extra)
    return NS(**base)


@pytest.fixture()
def s(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy")
    monkeypatch.setenv("GEMINI_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("GEMINI_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GEMINI_AUTO_CHECK", "0")
    monkeypatch.setenv("GEMINI_AGENT_MAX_TOKENS", "50000")
    for k in [k for k in os.environ if k.endswith("_MODEL")]:
        monkeypatch.delenv(k, raising=False)
    sys.modules.pop("gemini_mcp", None)
    mod = importlib.import_module("gemini_mcp")
    calls: list = []

    class Inter:
        long_text = None

        def create(self, **kw):
            calls.append(kw)
            if str(kw.get("model", "")).startswith("lyria-3-clip"):
                raise Exception("404 NOT_FOUND model")
            return _interaction()

        def get(self, iid):
            return _interaction(status="completed", output_text=Inter.long_text or "final answer")

        def cancel(self, id):
            calls.append(("cancel", id))
            return _interaction(status="cancelled")

    class Voices:
        def list(self, **kw):
            calls.append(("voices", kw))
            return NS(voices=[NS(display_name="Kore", id="Kore", gender="female", language_code="tr-TR",
                                 persona="x", description="d")], next_page_token=None)

        def create(self, **kw):
            calls.append(("vcreate", kw))
            return NS(id="voice_1", display_name="n")

    class Models:
        def get(self, model):
            if model in ("gemini-4-argon", "lyria-3.5"):
                return NS(name=model)
            raise Exception("404 NOT_FOUND")

        def embed_content(self, model, contents):
            return NS(embeddings=[NS(values=[1.0, 0.0]), NS(values=[0.0, 1.0]), NS(values=[1.0, 1.0])])

    class EnvFiles:
        def list(self, **kw):
            calls.append(("envlist", kw))
            return NS(files=[NS(path="report.txt", type="file", size_bytes=4),
                             NS(path="sub", type="directory"),
                             NS(path="../evil.txt", type="file")])

        def download(self, path, environment):
            return b"FILE"

    fake = NS(interactions=Inter(), voices=Voices(), models=Models(),
              environments=NS(files=EnvFiles()),
              files=NS(upload=lambda file, config: NS(name="files/1", uri="u", state="ACTIVE"),
                       get=lambda name: NS(name=name, state="ACTIVE")))
    mod.client = lambda beta=False: fake
    mod._server_update = lambda: {"current": mod.VERSION, "latest": None}
    mod._calls = calls
    mod._Inter = Inter
    return mod


def done(s, r):
    while r.get("status") == "running":
        r = s.check_job(r["job_id"], 5)
    return r


def test_image_and_dedupe(s):
    calls = s._calls
    r1 = done(s, s.generate_image("a red bicycle"))
    assert r1["ok"] and r1["interaction_id"] == "int_1" and r1["usage"]["total"] == 12
    assert "/images/" in r1["path"].replace("\\", "/")
    n = len(calls)
    assert s.generate_image("a red bicycle").get("dedup") and len(calls) == n
    done(s, s.generate_image("a red bicycle", force_new=True))
    assert len(calls) == n + 1
    done(s, s.generate_image("a red bicycle", previous_interaction_id="x", google_search=True))
    assert calls[-1]["previous_interaction_id"] == "x" and calls[-1]["tools"] == [{"type": "google_search"}]
    assert s.generate_image("x", aspect_ratio="7:3")["ok"] is False


def test_video_modes(s):
    calls = s._calls
    done(s, s.generate_video("scene"))
    assert calls[-1]["response_format"] == {"type": "video", "aspect_ratio": "9:16", "duration": "8s",
                                            "resolution": "720p"}
    done(s, s.generate_video("make it warm", previous_interaction_id="int_1"))
    assert calls[-1]["response_format"] == {"type": "video"}
    done(s, s.generate_video("hi", resolution="1080p"))
    assert calls[-1]["response_format"]["delivery"] == "uri"
    done(s, s.generate_video("x", task="extend", previous_interaction_id="a", duration_seconds=5))
    assert calls[-1]["generation_config"] == {"video_config": {"task": "extend"}}
    assert s.generate_video("x", task="bad")["ok"] is False
    assert s.generate_video("x", duration_seconds=99)["ok"] is False


def test_music_fallback(s):
    r = done(s, s.generate_music("calm piano"))
    assert r["ok"] and r["model"] == "lyria-3.5" and r["fallback_from"] == ["lyria-3-clip-preview"]
    done(s, s.generate_music("song", model="lyria-3.5", duration_seconds=20, wav=True))
    k = s._calls[-1]
    assert k["response_format"]["mime_type"] == "audio/wav" and "20 seconds" in k["input"]


def test_speech_voices_transcribe(s, tmp_path):
    calls = s._calls
    done(s, s.text_to_speech("A: a\nB: b", speakers=[{"speaker": "A", "voice": "Puck"},
                                                      {"speaker": "B", "voice": "Kore"}], language="tr-TR"))
    assert calls[-1]["generation_config"]["speech_config"]["speakers"][0]["language"] == "tr-TR"
    done(s, s.text_to_speech("hello", style="warm"))
    assert calls[-1]["generation_config"]["speech_config"] == [{"voice": "Kore"}]
    assert s.list_voices(search="kore")["voices"][0]["name"] == "Kore"
    assert s.design_voice("warm voice", "Desk")["id"] == "voice_1"
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    t = s.transcribe_audio(str(wav), word_timestamps=True, diarization=True, custom_vocabulary=["Acme"], save=True)
    mode = calls[-1]["generation_config"]["transcription_config"]["mode"]
    assert mode == {"type": "verbatim", "diarization_mode": "speaker", "timestamp_granularities": ["word"]}
    assert t["path"].endswith(".txt") and "text" not in t


def test_chat_and_api_call(s):
    calls = s._calls
    s.gemini_chat("hi", google_maps=True, thinking_level="low", tools=[{"type": "file_search"}])
    assert calls[-1]["tools"] == [{"type": "google_maps"}, {"type": "file_search"}]
    assert calls[-1]["generation_config"] == {"thinking_level": "low"}
    assert s.gemini_chat("hi", thinking_level="bogus")["ok"] is False
    a = done(s, s.api_call(model="gemini-x", input="hello", environment={"type": "remote"},
                           agent_config={"type": "antigravity", "max_total_tokens": 2000}))
    assert a["ok"] and a["image_path"] and a["video_path"] and a["audio_path"]
    assert calls[-1]["environment"] == {"type": "remote"} and calls[-1]["agent_config"]["max_total_tokens"] == 2000
    assert s.api_call()["ok"] is False


def test_agent_tools(s, tmp_path):
    calls = s._calls
    data = tmp_path / "sales.csv"
    data.write_text("a,b\n1,2\n")
    assert s.agent_run("x", max_total_tokens=999999)["ok"] is False  # above ceiling
    assert s.agent_run("x", max_total_tokens=10)["ok"] is False  # below floor
    r = s.agent_run("analyze", max_total_tokens=20000, model="gemini-3.8-flash", files=[str(data)],
                    repository="github.com/o/r", network="disabled")
    assert r["ok"] and r["environment_id"] == "env_1" and r["budget"] == 20000
    k = calls[-1]
    assert k["agent"] == "antigravity-preview-09-2026" and k["background"] is True
    assert k["agent_config"] == {"type": "antigravity", "max_total_tokens": 20000, "model": "gemini-3.8-flash"}
    srcs = k["environment"]["sources"]
    assert srcs[0]["type"] == "inline" and srcs[0]["target"] == "sales.csv" and srcs[0]["encoding"] == "base64"
    assert srcs[1] == {"type": "repository", "source": "github.com/o/r"}
    assert k["environment"]["network"] == "disabled"
    st = s.agent_status("int_1", 0)
    assert st["status"] == "completed" and st["text"] == "final answer"
    s._Inter.long_text = "x" * 10000
    st = s.agent_status("int_1", 0)
    assert st["path"].endswith(".txt") and len(st["preview"]) == 1500 and "text" not in st
    s._Inter.long_text = None
    assert s.agent_cancel("int_1")["status"] == "cancelled"
    f = s.agent_files("env_1", download=True)
    assert f["count"] == 3 and len(f["downloaded"]) == 1  # dir skipped, traversal blocked
    assert Path(f["downloaded"][0]).read_bytes() == b"FILE"


def test_research_decide_embed(s):
    r = s.deep_research_result("int_1", 0)
    assert r["status"] == "completed" and r["text"] == "final answer"
    e = s.embed_texts(["a", "b", "c"])
    assert "vectors" not in e and e["similarity"][0][1] == 0.0 and e["dimensions"] == 2


def test_defaults_usage_updates(s):
    assert s.set_default_model("text", "gemini-4-argon")["ok"] and s.MODELS["text"] == "gemini-4-argon"
    assert json.loads(s.OVERRIDE_FILE.read_text())["models"]["text"] == "gemini-4-argon"
    assert s.set_default_model("text", "gemini-zzz")["ok"] is False
    assert s.set_default_model("nope", "x")["ok"] is False
    assert s.set_default_model("agent", "antigravity-x")["ok"]
    done(s, s.generate_image("log me"))
    assert s.usage_report(1)["summary"]

    def fake_docs(tool, args, timeout=60):
        if tool == "gemini_search_docs":
            return {"ok": True, "result": json.dumps({"hits": [
                {"chunk_id": "gemini-api-guides/changelog.md#release-notes/november-20-2026-id11-20-2026"},
                {"chunk_id": "gemini-api-guides/changelog.md#release-notes/november-02-2026-id11-02-2026"}]})}
        if "11-20" in args["chunk_id"]:
            return {"ok": True, "result": "* Gemini 4 Helium (`gemini-4-helium`) GA. Also lyria-3.5-pro."}
        return {"ok": True, "result": "* `gemini-4-argon` is deprecated and will be shut down on Jan 5."}

    s._docs_call = fake_docs

    class D(s.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 28, 12, 0, 0)

    s.datetime = D
    rep = s.check_updates(days=45)
    ids = [m["id"] for m in rep["new_models"]]
    assert "gemini-4-helium" in ids and "lyria-3.5-pro" in ids
    assert rep["deprecations_affecting_defaults"][0]["models"] == ["gemini-4-argon"]
    assert rep["access_probe"]["lyria-3.5"] == "available" and rep["access_probe"]["gemini-4-neon"] == "not_found"
    cap = s.list_capabilities()
    assert cap["last_update_check"]["new_models"] >= 2 and cap["version"] == s.VERSION


def test_legacy_migration(tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / "veri").mkdir(parents=True)
    (home / "veri" / "kullanim.jsonl").write_text("{}\n")
    monkeypatch.setenv("GEMINI_MCP_HOME", str(home))
    monkeypatch.setenv("GEMINI_AUTO_CHECK", "0")
    sys.modules.pop("gemini_mcp", None)
    mod = importlib.import_module("gemini_mcp")
    assert mod.USAGE_LOG.exists() and not (home / "veri").exists()


def test_tools_registered(s):
    res = asyncio.run(s.mcp.list_tools())
    names = {t.name for t in (res.tools if hasattr(res, "tools") else res)}
    expected = {"gemini_chat", "generate_image", "generate_video", "text_to_speech", "list_voices",
                "design_voice", "transcribe_audio", "generate_music", "check_job", "api_call", "agent_run",
                "agent_status", "agent_cancel", "agent_files", "deep_research_start", "deep_research_result",
                "decide", "embed_texts", "usage_report", "check_updates", "set_default_model",
                "list_capabilities", "docs_search", "docs_read", "gemini_guide"}
    assert expected <= names, expected - names
