"""Telemetry field correctness: provider usage extraction (Gemini, OpenAI, Ollama), cached tokens, unknown-vs-zero,
cost (incl. unknown model), root/child metadata, parent-child links, service name, and input/output redaction.

Provider calls are MOCKED at the HTTP / SDK boundary (no network, no keys). The Langfuse assertions use the real SDK
with an in-memory exporter. A live Langfuse trace is NOT proven by this file: see the verification notes in the report."""
import datetime as dt
import json
import logging
import time
import uuid
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import app.observability.tracer as tr
from app.workflow import model_client as mc
from app.workflow.model_client import LLMResult, ModelClient, PricingEntry, PRICING, _cost, _gemini_usage, _ollama_usage, _openai_usage, _price


# ---------------------------------------------------------------- helpers
def _real_client():
    from langfuse import Langfuse
    exp = InMemorySpanExporter()
    client = Langfuse(public_key=f"pk-lf-{uuid.uuid4().hex[:8]}", secret_key="sk-lf-test",
                      host="http://127.0.0.1:9", span_exporter=exp, flush_at=1, tracing_enabled=True)
    return client, exp


def _local_records(trace_id):
    out = []
    with open(tr.TRACE_FILE, encoding="utf-8") as f:
        for line in f:
            if trace_id in line:
                out.append(json.loads(line))
    return out


@pytest.fixture(autouse=True)
def _restore_tracer():
    saved = (tr._langfuse, tr._lf_errors, tr._lf_last_error, tr._lf_init_note, tr._lf_auth_verified)
    yield
    tr._langfuse, tr._lf_errors, tr._lf_last_error, tr._lf_init_note, tr._lf_auth_verified = saved


class _FakeHTTP:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


# ---------------------------------------------------------------- 1. usage extraction from provider shapes
def test_gemini_usage_extracts_cached_and_counts_thinking_as_output():
    u = _gemini_usage(SimpleNamespace(prompt_token_count=1000, candidates_token_count=200, thoughts_token_count=50,
                                      cached_content_token_count=400, total_token_count=1250))
    assert (u.prompt_tokens, u.completion_tokens, u.cached_input_tokens, u.provider_total_tokens) == (1000, 250, 400, 1250)
    assert u.usage_reported is True


def test_gemini_absent_usage_block_is_unknown_not_zero():
    u = _gemini_usage(None)
    assert u.prompt_tokens is None and u.completion_tokens is None and u.cached_input_tokens is None
    assert u.usage_reported is False


def test_gemini_omitted_zero_counts_inside_a_present_block_are_zero():
    # protobuf omits zero-valued fields: an absent cache count in a present block means "no cache hits"
    u = _gemini_usage(SimpleNamespace(prompt_token_count=10, candidates_token_count=5))
    assert (u.prompt_tokens, u.completion_tokens, u.cached_input_tokens) == (10, 5, 0)


def test_openai_usage_extracts_cached_tokens_from_prompt_tokens_details():
    u = _openai_usage({"usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200,
                                 "prompt_tokens_details": {"cached_tokens": 400}}})
    assert (u.prompt_tokens, u.completion_tokens, u.cached_input_tokens, u.provider_total_tokens) == (1000, 200, 400, 1200)


def test_openai_missing_usage_and_missing_details_are_unknown():
    assert _openai_usage({"choices": []}).usage_reported is False
    u = _openai_usage({"usage": {"prompt_tokens": 7, "completion_tokens": 3}})  # no details block
    assert u.prompt_tokens == 7 and u.cached_input_tokens is None


def test_ollama_omitted_prompt_count_stays_unknown():
    # Ollama omits prompt_eval_count when it reused a cached prompt: that must not become 0
    u = _ollama_usage({"response": "x", "eval_count": 30})
    assert u.prompt_tokens is None and u.completion_tokens == 30 and u.usage_reported is True
    assert _ollama_usage({"response": "x"}).usage_reported is False


# ---------------------------------------------------------------- 2. full provider-call paths, mocked at the boundary
def test_gemini_call_path_attaches_usage_and_cache_via_real_invoke(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-not-a-real-key")
    import google.adk.models.google_llm as gl

    class FakeGemini:
        def __init__(self, model):
            self.model = model

        async def generate_content_async(self, req):
            usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=200, thoughts_token_count=0,
                                    cached_content_token_count=400, total_token_count=1200)
            yield SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(text="OK")]), usage_metadata=usage)

    monkeypatch.setattr(gl, "Gemini", FakeGemini)
    r = ModelClient()._invoke("gemini-3.5-flash-lite", "hi")
    assert (r.prompt_tokens, r.completion_tokens, r.cached_input_tokens) == (1000, 200, 400)
    assert r.provider_total_tokens == 1200 and r.usage_reported is True
    expected = (600 * 0.30 + 400 * 0.03 + 200 * 2.50) / 1_000_000
    assert r.cost_usd == pytest.approx(expected) and r.cost_status == "ok"


def test_openai_call_path_attaches_usage_and_cache_via_real_invoke(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_HOST", raising=False)
    data = {"choices": [{"message": {"content": "OK"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200,
                      "prompt_tokens_details": {"cached_tokens": 400}}}
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _FakeHTTP(data))
    r = ModelClient()._invoke("gpt-4o-mini", "hi")
    assert (r.prompt_tokens, r.completion_tokens, r.cached_input_tokens) == (1000, 200, 400)
    assert r.cost_usd == pytest.approx((600 * 0.15 + 400 * 0.075 + 200 * 0.60) / 1_000_000)


def test_ollama_call_path_keeps_missing_prompt_count_unknown(monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_HOST", raising=False)
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _FakeHTTP({"response": "OK", "eval_count": 12}))
    r = ModelClient()._invoke("llama3.2", "hi")
    assert r.prompt_tokens is None and r.completion_tokens == 12
    assert r.cost_usd is None and r.cost_status == "unknown_tokens"   # unknown tokens: no invented cost


# ---------------------------------------------------------------- 3. cost calculation and unknown handling
def test_cached_input_is_charged_at_the_cached_price():
    got = _cost("gpt-4o-mini", 1_000_000, 1_000_000, today=dt.date(2026, 11, 28), cached_tokens=500_000)
    assert got == pytest.approx(0.5 * 0.15 + 0.5 * 0.075 + 0.60)


def test_gemini_3_8_flash_cost_changes_on_2027_01_01_including_cache():
    assert _cost("gemini-3.8-flash", 1_000_000, 1_000_000, today=dt.date(2026, 12, 31), cached_tokens=1_000_000) \
        == pytest.approx(0.075 + 3.75)
    assert _cost("gemini-3.8-flash", 1_000_000, 1_000_000, today=dt.date(2027, 1, 1), cached_tokens=1_000_000) \
        == pytest.approx(0.15 + 7.50)


def test_gemini_2_5_pro_prompt_tier_is_applied_by_size():
    small, _ = _price("gemini-2.5-pro", 100_000, 0, today=dt.date(2026, 11, 28))
    large, _ = _price("gemini-2.5-pro", 300_000, 0, today=dt.date(2026, 11, 28))
    assert small == pytest.approx(100_000 * 1.25 / 1e6)
    assert large == pytest.approx(300_000 * 2.50 / 1e6)


def test_unknown_model_cost_is_null_with_status_and_one_diagnostic(caplog):
    mc._UNPRICED_LOGGED.discard("gpt-9-unknown:unknown_model")
    with caplog.at_level(logging.WARNING):
        assert _cost("gpt-9-unknown", 10, 10) is None
        assert _cost("gpt-9-unknown", 10, 10) is None          # second call: still null, no second log line
    assert _price("gpt-9-unknown", 10, 10)[1] == "unknown_model"
    msgs = [r.getMessage() for r in caplog.records if "gpt-9-unknown" in r.getMessage()]
    assert len(msgs) == 1 and "not $0" in msgs[0]


def test_unknown_token_counts_are_not_priced_and_not_warned(caplog):
    with caplog.at_level(logging.WARNING):
        assert _price("gpt-4o-mini", None, 5) == (None, "unknown_tokens")
    assert not [r for r in caplog.records if "gpt-4o-mini" in r.getMessage()]


def test_cached_tokens_without_a_cached_price_are_not_guessed(monkeypatch):
    monkeypatch.setitem(PRICING, "x-no-cache", [PricingEntry(input_per_mtok=1.0, output_per_mtok=1.0)])
    assert _price("x-no-cache", 1000, 10, cached_tokens=500) == (None, "no_cache_price")


def test_every_price_entry_names_its_source_and_verification_date():
    for model, entries in PRICING.items():
        for e in entries:
            assert e.source, f"{model} has no source"
            assert e.verified_on is not None, f"{model} has no verified_on date"


# ---------------------------------------------------------------- 4. Langfuse observation fields (real SDK)
def test_generation_carries_usage_and_cost_on_the_llm_observation_itself(monkeypatch):
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    fake = _FakeHTTP({"choices": [{"message": {"content": "OK"}}],
                      "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200,
                                "prompt_tokens_details": {"cached_tokens": 400}}})
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_HOST", raising=False)
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: fake)
    with tr.span("turn", tid, kind="root", session_id="S-1", member_id="MEM_1", channel="chat", prompt_version="v4"):
        ModelClient(node="mix_openai_mini").generate("hi", trace_id=tid)
    tr.flush()
    gen = next(s for s in exp.get_finished_spans() if s.name == "llm:gpt-4o-mini")
    a = gen.attributes
    assert a["langfuse.observation.type"] == "generation"
    assert json.loads(a["langfuse.observation.usage_details"]) == {"input": 600, "input_cached_tokens": 400, "output": 200}
    assert json.loads(a["langfuse.observation.cost_details"])["total"] == pytest.approx(
        (600 * 0.15 + 400 * 0.075 + 200 * 0.60) / 1e6)
    local = next(r for r in _local_records(tid) if r["name"] == "llm:gpt-4o-mini")
    assert local["metadata"]["usage_reported"] is True and local["metadata"]["cost_status"] == "ok"
    client.shutdown()
    tr.init_langfuse(None)


def test_unknown_usage_gives_no_usage_details_and_marks_the_turn_incomplete(monkeypatch):
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _FakeHTTP({"response": "OK"}))  # no counts at all
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_HOST", raising=False)
    with tr.span("turn", tid, kind="root", session_id="S-2", member_id="MEM_2", channel="chat"):
        ModelClient(node="mix_ollama").generate("hi", trace_id=tid)
    tr.flush()
    gen = next(s for s in exp.get_finished_spans() if s.name == "llm:llama3.2")
    assert "langfuse.observation.usage_details" not in gen.attributes   # absent, not {"input": 0}
    root_local = next(r for r in _local_records(tid) if r["name"] == "turn")
    assert root_local["metadata"]["totals_complete"] is False and root_local["metadata"]["unknown_usage_calls"] == 1
    client.shutdown()
    tr.init_langfuse(None)


# ---------------------------------------------------------------- 5. root metadata, child propagation, parent-child, service name
def test_root_metadata_reaches_root_and_children_and_links_the_tree(monkeypatch):
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_HOST", raising=False)
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _FakeHTTP(
        {"choices": [{"message": {"content": "OK"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}))
    with tr.span("turn", tid, kind="root", member_id="MEM_3", session_id="S-3", channel="voice", prompt_version="v4"):
        with tr.span("node_x", tid, kind="node", member_id="MEM_3", session_id="S-3", channel="voice"):
            ModelClient(node="mix_openai_mini").generate("hi", trace_id=tid)
    tr.flush()
    spans = {s.name: s for s in exp.get_finished_spans()}
    root, node, llm = spans["turn"], spans["node_x"], spans["llm:gpt-4o-mini"]
    assert root.attributes["session.id"] == "S-3" and root.attributes["user.id"] == "MEM_3"
    assert root.attributes["langfuse.version"] == "v4"
    assert "channel:voice" in root.attributes["langfuse.trace.tags"]
    # children inherit the trace-level attributes
    for child in (node, llm):
        assert child.attributes.get("user.id") == "MEM_3", child.name
        assert child.attributes.get("langfuse.version") == "v4", child.name
    # parent-child: root -> node -> llm
    assert node.parent.span_id == root.context.span_id
    assert llm.parent.span_id == node.context.span_id
    assert {format(s.context.trace_id, "032x") for s in (root, node, llm)} == {tid}
    client.shutdown()
    tr.init_langfuse(None)


def test_service_name_is_saathi_care_ai_not_unknown_service():
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    with tr.span("turn", tid, kind="root", channel="chat"):
        pass
    tr.flush()
    span = exp.get_finished_spans()[-1]
    assert span.resource.attributes.get("service.name") == "saathi-care-ai"
    client.shutdown()
    tr.init_langfuse(None)


def test_attached_voice_observations_inherit_the_same_session_and_version():
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    with tr.span("turn", tid, kind="root", member_id="MEM_4", session_id="S-4", channel="voice", prompt_version="v4"):
        pass
    with tr.attached_span("voice:stt", tid, session_id="S-4", member_id="MEM_4", channel="voice", stt_ms=1):
        pass
    tr.flush()
    stt = next(s for s in exp.get_finished_spans() if s.name == "voice:stt")
    assert stt.attributes["session.id"] == "S-4" and stt.attributes["user.id"] == "MEM_4"
    client.shutdown()
    tr.init_langfuse(None)


# ---------------------------------------------------------------- 6. input / output: present where safe, redacted where not
def test_input_guard_has_redacted_input_and_structured_output():
    from app.workflow.graph import WorkflowGraph
    from app.workflow.state import MemberProfile, UserSessionState
    g = WorkflowGraph()
    session = UserSessionState(channel="chat", member=MemberProfile(member_id="MEM_5", name="Asha", age=41), active_node="start")
    session.trace_id = tr.new_trace_id()
    g._input_guard("I have chest pain and my name is Asha", session)
    rec = next(r for r in _local_records(session.trace_id) if r["name"] == "input_guard")
    assert "<redacted" in rec["input"]                            # intentionally redacted, visibly so
    assert "Asha" not in json.dumps(rec) and "chest pain" not in json.dumps(rec)
    assert rec["output"] == {"blocked": False, "rule": "none"}     # structured verdict, not free text


def test_cancel_booking_records_input_and_status_output_without_member_data():
    from app.tools.lab_tools import LabTools
    tid = tr.new_trace_id()
    LabTools(failure_rate=0.0).cancel_booking("BOK_NOPE", "MEM_6", trace_id=tid)
    rec = next(r for r in _local_records(tid) if r["name"] == "tool:cancel_booking")
    assert rec["input"] == {"booking_id": "BOK_NOPE"}
    assert rec["output"] == {"status": "not_found"}


def test_prices_source_is_recorded_for_the_three_provider_families():
    assert PRICING["gpt-4o"][0].source.startswith("https://developers.openai.com")
    assert PRICING["gemini-3.5-flash-lite"][0].source.startswith("https://aistudio.google.com")
    assert PRICING["llama3.2"][0].source.startswith("self-hosted")
    assert PRICING["gpt-4o"][0].verified_on == dt.date(2026, 11, 28)


def test_failed_provider_attempt_is_an_error_level_generation(monkeypatch):
    client, exp = _real_client()
    tr.init_langfuse(client)
    tid = tr.new_trace_id()
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-real-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("VLLM_HOST", raising=False)
    monkeypatch.setattr(mc, "RETRY_DELAY_S", 0.0)
    monkeypatch.setattr(mc.requests, "post", lambda *a, **k: _FakeHTTP({}, status=500))
    with pytest.raises(RuntimeError):   # the mix route has no fallback, so the turn ends with "all models failed"
        with tr.span("turn", tid, kind="root", channel="chat"):
            ModelClient(node="mix_openai_mini").generate("hi", trace_id=tid)
    tr.flush()
    gen = next(s for s in exp.get_finished_spans() if s.name == "llm:gpt-4o-mini")
    assert gen.attributes.get("langfuse.observation.level") == "ERROR"
    assert "500" in gen.attributes.get("langfuse.observation.status_message", "")
    client.shutdown()
    tr.init_langfuse(None)
