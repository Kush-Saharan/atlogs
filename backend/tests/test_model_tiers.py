"""M-D11: the retired fast model is gone. Chat triage, operational extraction and log
extraction make no model call; RCA, compliance and PDF extraction use get_chat_model()
and read JSON from the answer or the reasoning trace. All models are mocked (no DB)."""
from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage

from app.engine import log_extract
from app.services import doc_extract, llm, logs
from app.services.documents import DocChunk, ParsedDocument
from app.workflows import chat, compliance, extract_ops, rca


def _boom(*_a, **_k):
    raise AssertionError("no model call expected")


class _Model:
    def __init__(self, content: str = "", reasoning: str = "", fail: bool = False):
        self.msg = AIMessage(content=content, additional_kwargs={"reasoning_content": reasoning})
        self.fail = fail
        self.calls = 0

    def bind(self, **_kwargs):
        return self

    async def ainvoke(self, _messages):
        self.calls += 1
        if self.fail:
            raise RuntimeError("410 Gone")
        return self.msg


def test_fast_model_and_config_are_gone():
    assert not hasattr(llm, "get_fast_chat_model") and not hasattr(llm, "get_extract_model")


@pytest.mark.parametrize("msg,intent", [
    ("what is your favourite colour", "ask"),
    ("what do we know about the feed pump", "ask"),
    ("why did pump P-101 fail", "rca"),
])
def test_triage_makes_no_model_call(monkeypatch, msg, intent):
    monkeypatch.setattr(chat, "get_chat_model", _boom)
    tri = asyncio.run(chat._triage(msg))
    assert tri == {"scope": "in_scope", "intent": intent, "clarify": ""}


@pytest.mark.parametrize("content,reasoning", [
    ('{"summary": "s", "hypotheses": [], "contradictions": [], "unresolved": []}', ""),
    ("", 'thinking... {"summary": "s", "hypotheses": [], "contradictions": [], "unresolved": []}'),
])
def test_rca_uses_chat_model_once_and_reads_content_or_reasoning(monkeypatch, content, reasoning):
    m = _Model(content, reasoning)
    monkeypatch.setattr(rca, "get_chat_model", lambda: m)
    monkeypatch.setattr(rca, "resilient", lambda x: x)
    out = asyncio.run(rca._default_reason("why", {"observed_failures": []}))
    assert out["summary"] == "s" and m.calls == 1


def test_rca_model_failure_falls_back_to_listed_failures(monkeypatch):
    monkeypatch.setattr(rca, "get_chat_model", lambda: _Model(fail=True))
    monkeypatch.setattr(rca, "resilient", lambda x: x)
    out = asyncio.run(rca._default_reason("", {"observed_failures": [
        {"citation": "wo:1", "detail": "bearing hot"}]}))
    assert out["hypotheses"] == [] and out["unresolved"] == ["[wo:1] bearing hot"]


@pytest.mark.parametrize("content,reasoning", [
    ('{"summary": "ok", "posture": "at_risk"}', ""),
    ("no json here", '{"summary": "ok", "posture": "at_risk"}'),
])
def test_compliance_uses_chat_model_once(monkeypatch, content, reasoning):
    m = _Model(content, reasoning)
    monkeypatch.setattr(compliance, "get_chat_model", lambda: m)
    monkeypatch.setattr(compliance, "resilient", lambda x: x)
    out = asyncio.run(compliance._default_reason("q", {"at_risk": ["asset:1"]}))
    assert (out["summary"], out["posture"], m.calls) == ("ok", "at_risk", 1)


def test_compliance_model_failure_falls_back(monkeypatch):
    monkeypatch.setattr(compliance, "get_chat_model", lambda: _Model(fail=True))
    monkeypatch.setattr(compliance, "resilient", lambda x: x)
    out = asyncio.run(compliance._default_reason("q", {"at_risk": ["asset:1"]}))
    assert out["posture"] == "at_risk" and "unavailable" in out["summary"]


@pytest.mark.parametrize("content,reasoning", [
    ('{"mentions": [{"asset": "feed pump", "identifiers": ["P-104"], "kind": "failure",'
     ' "detail": "Pump tripped on vibration", "is_anomaly": true}]}', ""),
    ("", '{"mentions": [{"asset": "feed pump", "identifiers": ["P-104"], "kind": "failure",'
     ' "detail": "Pump tripped on vibration", "is_anomaly": true}]}'),
])
def test_doc_extract_uses_chat_model(monkeypatch, content, reasoning):
    m = _Model(content, reasoning)
    monkeypatch.setattr(doc_extract, "get_chat_model", lambda: m)
    monkeypatch.setattr(doc_extract, "resilient", lambda x: x)
    chunk = DocChunk(index=0, page=1, section="", text="Feed pump P-104 tripped on high "
                     "bearing vibration; the drive-end bearing was replaced.")
    parsed = ParsedDocument(filename="f.pdf", sha256="x", parser="test", page_count=1,
                            title="t", markdown="", sections=[], chunks=[chunk])
    recs = asyncio.run(doc_extract.extract_document_records(parsed))
    assert [r["name"] for r in recs] == ["feed pump"] and recs[0]["_event_kind"] == "failure"
    assert m.calls == 1


class _Conn:
    def __init__(self):
        self.saved = None

    async def fetchval(self, *_a):
        return None

    async def execute(self, _sql, *args):
        self.saved = args


def test_operational_extraction_is_rule_based(monkeypatch):
    monkeypatch.setattr(llm, "get_chat_model", _boom)
    conn = _Conn()
    out = asyncio.run(extract_ops._load_or_extract(
        conn, "wo:1", "Pump P-1 bearing failure, alarm raised",
        {"component": "bearing", "status": "open", "sensors": "vib-1, temp-2"}))
    assert out["is_anomaly"] is True and out["component"] == "bearing"
    assert out["sensors"] == ["vib-1", "temp-2"] and out["status"] == "open"
    assert conn.saved and conn.saved[0] == "wo:1"


def test_log_extract_makes_no_model_call_even_with_a_key(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    monkeypatch.setattr(llm, "get_chat_model", _boom)

    class _TermConn:
        async def fetch(self, *_a):
            return []

    out = asyncio.run(logs.extract(_TermConn(), "Routine walk-round done"))
    assert out == log_extract.extract("Routine walk-round done", {})
