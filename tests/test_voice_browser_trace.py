"""Browser voice telemetry: recognition timings (sent with the turn) and playback timings (sent after the reply plays)
land as `voice:stt` / `voice:tts` spans on the SAME trace as the turn. Hermetic: no keys, no network, no audio."""
import json
import uuid

import pytest
from fastapi.testclient import TestClient

import app.observability.tracer as tr
from app import api
from app.tools.lab_tools import LabTools


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv("COORDINATOR_TOKEN", raising=False)
    api._GRAPH.lab_tools = LabTools(failure_rate=0.0)
    api._records.clear()
    api._create_log.clear()
    with TestClient(api.app) as c:
        yield c
    api._records.clear()
    api._create_log.clear()
    api._GRAPH.lab_tools = LabTools(failure_rate=0.0)


def _local_records(trace_id):
    out = []
    with open(tr.TRACE_FILE, encoding="utf-8") as f:
        for line in f:
            if trace_id in line:
                out.append(json.loads(line))
    return out


def _voice_turn(c, text="book thyroid test", timing=None):
    r = c.post("/api/sessions", json={"member_id": "MEM_1002"})
    assert r.status_code == 201, r.text
    sid, hdr = r.json()["session"]["session_id"], {"Authorization": f"Bearer {r.json()['session_token']}"}
    body = {"text": text, "channel": "voice"}
    if timing is not None:
        body["voice"] = timing
    sent = c.post(f"/api/sessions/{sid}/messages", json=body, headers=hdr)
    assert sent.status_code == 200, sent.text
    trace_id = sent.json()["messages"][-1]["trace_id"]
    assert trace_id and len(trace_id) == 32
    return sid, hdr, trace_id


TIMING = {"endpoint_wait_ms": 812.0, "stt_confidence": 0.91, "transcript_chars": 18}


def test_browser_stt_timings_are_recorded_on_the_turn_trace_without_the_transcript(client):
    sid, hdr, tid = _voice_turn(client, timing=TIMING)
    stt = [r for r in _local_records(tid) if r["name"] == "voice:stt"]
    assert len(stt) == 1
    meta = stt[0]["metadata"]
    assert meta["endpoint_wait_ms"] == 812.0 and meta["stt_confidence"] == 0.91 and meta["transcript_chars"] == 18
    assert meta["client_reported"] is True and meta["channel"] == "voice"
    assert "book thyroid test" not in json.dumps(stt[0])          # numbers only: the words never reach the trace
    assert any(r["name"] == "turn" for r in _local_records(tid))  # same trace as the turn


def test_missing_engine_confidence_is_recorded_as_null_not_a_made_up_number(client):
    timing = {**TIMING, "stt_confidence": None}
    _, _, tid = _voice_turn(client, timing=timing)
    stt = next(r for r in _local_records(tid) if r["name"] == "voice:stt")
    assert stt["metadata"]["stt_confidence"] is None


def test_turn_without_browser_timings_records_no_stt_span(client):
    _, _, tid = _voice_turn(client, timing=None)
    assert not [r for r in _local_records(tid) if r["name"] == "voice:stt"]


def test_playback_timings_are_recorded_as_tts_span_on_the_reply_trace(client):
    sid, hdr, tid = _voice_turn(client, timing=TIMING)
    report = {"trace_id": tid, "tts_first_audio_ms": 240, "tts_ms": 3100, "barged_in": False}
    r = client.post(f"/api/sessions/{sid}/voice-playback", json=report, headers=hdr)
    assert r.status_code == 204, r.text
    tts = [x for x in _local_records(tid) if x["name"] == "voice:tts"]
    assert len(tts) == 1
    assert tts[0]["metadata"]["tts_first_audio_ms"] == 240
    assert tts[0]["metadata"]["tts_ms"] == 3100
    assert tts[0]["metadata"]["barged_in"] is False


def test_barge_in_with_no_audio_is_recorded_with_null_first_audio(client):
    sid, hdr, tid = _voice_turn(client, timing=TIMING)
    report = {"trace_id": tid, "tts_first_audio_ms": None, "tts_ms": 40, "barged_in": True}
    assert client.post(f"/api/sessions/{sid}/voice-playback", json=report, headers=hdr).status_code == 204
    meta = next(x for x in _local_records(tid) if x["name"] == "voice:tts")["metadata"]
    assert meta["tts_first_audio_ms"] is None and meta["barged_in"] is True


def test_playback_for_a_turn_that_is_not_in_this_session_is_rejected(client):
    sid, hdr, _ = _voice_turn(client, timing=TIMING)
    other = uuid.uuid4().hex
    report = {"trace_id": other, "tts_first_audio_ms": 1, "tts_ms": 2, "barged_in": False}
    assert client.post(f"/api/sessions/{sid}/voice-playback", json=report, headers=hdr).status_code == 404
    assert not _local_records(other)


def test_playback_requires_the_session_token(client):
    sid, _, tid = _voice_turn(client, timing=TIMING)
    report = {"trace_id": tid, "tts_first_audio_ms": 1, "tts_ms": 2, "barged_in": False}
    assert client.post(f"/api/sessions/{sid}/voice-playback", json=report).status_code == 401


def test_voice_timings_are_refused_on_a_web_turn(client):
    r = client.post("/api/sessions", json={"member_id": "MEM_1002"})
    sid, hdr = r.json()["session"]["session_id"], {"Authorization": f"Bearer {r.json()['session_token']}"}
    body = {"text": "hello", "channel": "web", "voice": TIMING}
    assert client.post(f"/api/sessions/{sid}/messages", json=body, headers=hdr).status_code == 422


@pytest.mark.parametrize("bad", [
    {**TIMING, "stt_confidence": 1.5},   # confidence is 0..1
    {**TIMING, "endpoint_wait_ms": -1},  # negative time
    {**TIMING, "transcript_chars": 0},   # an empty transcript is never dispatched
])
def test_out_of_range_timings_are_refused(client, bad):
    r = client.post("/api/sessions", json={"member_id": "MEM_1002"})
    sid, hdr = r.json()["session"]["session_id"], {"Authorization": f"Bearer {r.json()['session_token']}"}
    resp = client.post(f"/api/sessions/{sid}/messages", json={"text": "book thyroid test", "channel": "voice", "voice": bad},
                       headers=hdr)
    assert resp.status_code == 422


def test_a_transcript_smuggled_into_the_timing_object_is_dropped_before_the_trace(client):
    r = client.post("/api/sessions", json={"member_id": "MEM_1002"})
    sid, hdr = r.json()["session"]["session_id"], {"Authorization": f"Bearer {r.json()['session_token']}"}
    sneaky = {**TIMING, "transcript": "book thyroid"}   # not a field of the schema: ignored, never stored
    resp = client.post(f"/api/sessions/{sid}/messages", json={"text": "book thyroid test", "channel": "voice", "voice": sneaky},
                       headers=hdr)
    assert resp.status_code == 200
    tid = resp.json()["messages"][-1]["trace_id"]
    stt = next(x for x in _local_records(tid) if x["name"] == "voice:stt")
    assert "transcript" not in stt["metadata"] and "book thyroid" not in json.dumps(stt)


def test_playback_rejects_a_trace_id_that_is_not_a_trace(client):
    sid, hdr, _ = _voice_turn(client, timing=TIMING)
    report = {"trace_id": "not-a-trace", "tts_first_audio_ms": 1, "tts_ms": 2, "barged_in": False}
    assert client.post(f"/api/sessions/{sid}/voice-playback", json=report, headers=hdr).status_code == 422


def _real_client():
    from langfuse import Langfuse
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    client = Langfuse(public_key=f"pk-lf-{uuid.uuid4().hex[:8]}", secret_key="sk-lf-test",
                      host="http://127.0.0.1:9", span_exporter=exp, flush_at=1, tracing_enabled=True)
    return client, exp


def test_attached_span_observation_carries_session_and_user_with_the_real_sdk():
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    with tr.span("turn", tid, kind="root", member_id="MEM_1002", session_id="S-9", channel="voice"):
        pass
    with tr.attached_span("voice:tts", tid, session_id="S-9", member_id="MEM_1002", channel="voice", tts_ms=12):
        pass
    tr.flush()
    spans = {s.name: s for s in exp.get_finished_spans()}
    tts = spans["voice:tts"].attributes
    assert tts["session.id"] == "S-9" and tts["user.id"] == "MEM_1002"   # the STT/TTS observation is no longer orphaned
    assert tts["langfuse.observation.type"] == "tool"
    assert format(spans["voice:tts"].context.trace_id, "032x") == tid     # same trace as the turn
    assert tts.get("langfuse.trace.name") != "voice:tts"   # the attached span never renames the turn
    client.shutdown()
    tr.init_langfuse(None)
