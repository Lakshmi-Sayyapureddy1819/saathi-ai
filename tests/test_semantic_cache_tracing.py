"""Langfuse observability for the semantic cache: one `semantic_cache_lookup` child span per Coach turn.

Uses the REAL Langfuse SDK with an in-memory exporter (no network, no keys). The LLM is a fake. This proves the span
tree and attributes as the SDK exports them. It does NOT prove that a live Langfuse project shows them."""
import json
import uuid

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import app.observability.tracer as tr
from app.grounding import semantic_cache as sc
from app.grounding.semantic_cache import SemanticCache
from app.workflow import graph as graph_mod
from app.workflow.graph import PROMPT_VERSION, WorkflowGraph
from app.workflow.model_client import LLMResult
from app.workflow.state import GroundingMode, MemberProfile, UserSessionState

QUERY = "Tell me about Kapalbhati"
ANSWER = "Kapalbhati is a breathing practice [PROG_Y_001]."


class FakeClient:
    def __init__(self, text=ANSWER):
        self.text, self.prompts = text, []

    def generate(self, prompt, trace_id=None):
        self.prompts.append(prompt)
        return LLMResult(text=self.text, model="fake", mock=False)


@pytest.fixture(autouse=True)
def _restore_tracer(monkeypatch):
    saved = (tr._langfuse, tr._lf_errors, tr._lf_last_error, tr._lf_init_note, tr._lf_auth_verified)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # jaccard path: no network in tests
    yield
    tr._langfuse, tr._lf_errors, tr._lf_last_error, tr._lf_init_note, tr._lf_auth_verified = saved


@pytest.fixture
def fresh_cache(monkeypatch):
    c = SemanticCache(threshold=0.88, ttl_seconds=3600, namespace=f"{PROMPT_VERSION}:test")
    monkeypatch.setattr(graph_mod, "wellness_cache", c)
    return c


@pytest.fixture
def exporter():
    from langfuse import Langfuse
    exp = InMemorySpanExporter()
    client = Langfuse(public_key=f"pk-lf-{uuid.uuid4().hex[:8]}", secret_key="sk-lf-test",
                      host="http://127.0.0.1:9", span_exporter=exp, flush_at=1, tracing_enabled=True)
    tr.init_langfuse(client)
    yield exp
    client.shutdown()


def _session(trace_id, mode="mode_a_rag", channel="web"):
    m = MemberProfile(member_id="MEM_CACHE_T", name="Asha", age=41)
    return UserSessionState(channel=channel, member=m, active_node="start", trace_id=trace_id,
                            session_id="sess-cache-1", grounding_mode=GroundingMode(mode=mode))


def _turn(graph, text, session, tid):
    """One Coach turn under a root span, the way execute_turn wraps it."""
    with tr.span("turn", tid, kind="root", session_id=session.session_id, member_id=session.member.member_id,
                 channel=session.channel, prompt_version=PROMPT_VERSION, input=text):
        return graph.run_node("node_program_coach", text, session)


def _lookups(tid):
    out = []
    with open(tr.TRACE_FILE, encoding="utf-8") as f:
        for line in f:
            if tid in line:
                rec = json.loads(line)
                if rec.get("name") == "semantic_cache_lookup":
                    out.append(rec)
    return out


def _exported(exp, name):
    tr.flush()
    return [s for s in exp.get_finished_spans() if s.name == name]


def _attr(span, key):
    for k, v in span.attributes.items():
        if k == key or k.endswith("." + key):
            return v
    return None


# ---------------------------------------------------------------- outcomes: miss, hit, LLM skipped
def test_miss_then_hit_records_both_outcomes_and_hit_skips_llm(fresh_cache, exporter):
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()

    _turn(g, QUERY, _session(tid), tid)
    assert len(g.model_client.prompts) == 1                      # miss: the Coach LLM ran

    _turn(g, QUERY, _session(tid), tid)
    assert len(g.model_client.prompts) == 1                      # hit: the Coach LLM did NOT run again

    recs = _lookups(tid)
    assert [r["metadata"]["cache_status"] for r in recs] == ["miss", "hit"]
    miss, hit = recs[0]["metadata"], recs[1]["metadata"]
    assert miss["llm_skipped"] is False and hit["llm_skipped"] is True
    assert hit["similarity_score"] == 1.0 and hit["similarity_threshold"] == 0.88
    assert hit["cache_backend"] == "memory" and hit["embedding_model"] == sc.EMBED_MODEL
    assert hit["lookup_latency_ms"] >= 0
    assert "latency_saved_ms" not in hit                          # not measurable: omitted, not guessed


def test_exported_lookup_span_has_status_and_threshold(fresh_cache, exporter):
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    _turn(g, QUERY, _session(tid), tid)
    _turn(g, QUERY, _session(tid), tid)
    statuses = [_attr(s, "cache_status") for s in _exported(exporter, "semantic_cache_lookup")]
    assert statuses == ["miss", "hit"]
    hit = _exported(exporter, "semantic_cache_lookup")[1]
    assert float(_attr(hit, "similarity_threshold")) == 0.88     # SDK exports numbers as strings
    assert _attr(hit, "llm_skipped") is True


# ---------------------------------------------------------------- bypass reasons
@pytest.mark.parametrize("text,reason", [
    ("Show my booking history", "member_or_booking_term"),
    ("Tell me about LP_01 package", "digits_or_package_code"),
    ("Tell me about 2 breathing exercises", "digits_or_package_code"),
])
def test_bypass_reason_is_recorded_for_member_and_booking_queries(fresh_cache, exporter, text, reason):
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    _turn(g, text, _session(tid), tid)
    recs = _lookups(tid)
    assert recs and recs[-1]["metadata"]["cache_status"] == "bypass"
    assert recs[-1]["metadata"]["bypass_reason"] == reason
    assert recs[-1]["metadata"]["llm_skipped"] is False


def test_mode_b_and_disabled_cache_are_recorded_as_bypass_without_lookup(fresh_cache, exporter):
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    _turn(g, QUERY, _session(tid, mode="mode_b_facts"), tid)
    g.use_cache = False
    _turn(g, QUERY, _session(tid), tid)
    reasons = [r["metadata"]["bypass_reason"] for r in _lookups(tid)]
    assert reasons == ["mode_b_facts", "cache_disabled"]
    assert fresh_cache.lookups == 0                              # no lookup was attempted at all


# ---------------------------------------------------------------- error path
def test_cache_exception_is_recorded_and_coach_runs_normally(fresh_cache, exporter, monkeypatch):
    def boom(query, info=None):
        raise RuntimeError("cache backend exploded")
    monkeypatch.setattr(fresh_cache, "get", boom)
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    out, _ = _turn(g, QUERY, _session(tid), tid)
    assert len(g.model_client.prompts) == 1                      # fell back to the normal Coach call
    assert out and "exploded" not in out
    rec = _lookups(tid)[-1]["metadata"]
    assert rec["cache_status"] == "error" and rec["error_type"] == "RuntimeError"
    assert rec["llm_skipped"] is False


def test_embedding_failure_is_recorded_and_falls_back_to_jaccard(fresh_cache, exporter, monkeypatch):
    fresh_cache.set("What is yoga?", "Yoga is a discipline.", sync=True)  # a non-empty cache, so an embedding is needed
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")             # key present, so a failed call is an error
    monkeypatch.setattr(sc, "_embed", lambda text: None)
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    _turn(g, QUERY, _session(tid), tid)
    assert len(g.model_client.prompts) == 1
    rec = _lookups(tid)[-1]["metadata"]
    assert rec["cache_status"] == "error" and rec["error_type"] == "embedding_failed"


def test_telemetry_failure_does_not_break_the_coach_reply(fresh_cache, exporter, monkeypatch):
    def broken_span(*a, **k):
        raise RuntimeError("tracer down")
    monkeypatch.setattr(graph_mod, "span", broken_span)
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    out, _ = g.node_program_coach(QUERY, _session(tr.new_trace_id()))
    assert out and len(g.model_client.prompts) == 1


# ---------------------------------------------------------------- hierarchy and metadata
def test_lookup_span_is_child_of_coach_node_and_inherits_session_and_user(fresh_cache, exporter):
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    _turn(g, QUERY, _session(tid), tid)
    tr.flush()
    spans = exporter.get_finished_spans()
    lookup = next(s for s in spans if s.name == "semantic_cache_lookup")
    node = next(s for s in spans if s.name == "node_program_coach")
    turn = next(s for s in spans if s.name == "turn")
    assert lookup.parent.span_id == node.context.span_id          # lookup sits under the Coach node
    assert node.parent.span_id == turn.context.span_id            # which sits under the turn root
    assert {format(s.context.trace_id, "032x") for s in (lookup, node, turn)} == {tid}
    assert _attr(lookup, "session.id") == "sess-cache-1"
    assert _attr(lookup, "user.id") == "MEM_CACHE_T"
    local = _lookups(tid)[-1]["metadata"]
    assert local["session_id"] == "sess-cache-1" and local["member_id"] == "MEM_CACHE_T"
    assert local["channel"] == "web" and local["prompt_version"] == PROMPT_VERSION


# ---------------------------------------------------------------- privacy
def test_no_query_text_or_answer_in_lookup_telemetry(fresh_cache, exporter):
    g = WorkflowGraph()
    g.planner = None
    g.model_client = FakeClient()
    tid = tr.new_trace_id()
    _turn(g, QUERY, _session(tid), tid)
    _turn(g, QUERY, _session(tid), tid)                           # a hit, so the answer text was read from cache
    tr.flush()
    local_blob = json.dumps(_lookups(tid))
    exported_blob = json.dumps([{k: str(v) for k, v in s.attributes.items()}
                                for s in exporter.get_finished_spans() if s.name == "semantic_cache_lookup"])
    for blob in (local_blob, exported_blob):
        assert "Kapalbhati" not in blob and "breathing practice" not in blob
