"""Chat answers are grounded even when the answer model writes nothing (mocked LLM),
natural questions find maintenance logs of any status, and the overview reports log
facts. Rows are seeded in a transaction and rolled back; skips if Postgres is down."""
from __future__ import annotations

import asyncio
import os

import asyncpg
import pytest
from dotenv import load_dotenv
from langchain_core.messages import AIMessageChunk

from app.workflows import chat
from app.workflows.chat import _log_overview, build_chat_graph

load_dotenv()
DSN = os.environ.get("DATABASE_URL", "")


class _Model:
    def __init__(self, fail: bool):
        self.fail = fail

    async def astream(self, _messages):
        if self.fail:
            raise RuntimeError("410 Gone")
        yield AIMessageChunk(content="", additional_kwargs={"reasoning_content": "thinking..."})


def _run(scenario):
    try:
        asyncio.run(scenario())
    except AssertionError:
        raise
    except (OSError, asyncpg.PostgresConnectionError) as e:
        pytest.skip(f"Postgres not reachable: {e}")


def test_log_overview_text():
    text = _log_overview({"received": 1, "extracted": 2, "reviewed": 3, "error": 0}, {"P1": 2, "P3": 1}, 1)
    assert "6 maintenance logs" in text and "2 extracted and waiting for review" in text
    assert "2 P1, 1 P3" in text and "1 pending recommendation could not be scheduled" in text
    assert _log_overview({"received": 0, "extracted": 0, "reviewed": 0, "error": 0}, {}, 0) == (
        "No maintenance logs have been submitted yet.")


@pytest.mark.parametrize("fail", [False, True])
def test_ask_finds_unreviewed_log_and_falls_back_when_model_is_empty(offline, monkeypatch, fail):
    monkeypatch.setattr(chat, "get_chat_model", lambda: _Model(fail))
    monkeypatch.setattr(chat, "resilient", lambda m: m)

    async def scenario():
        conn = await asyncpg.connect(dsn=DSN, timeout=5)
        tr = conn.transaction()
        await tr.start()
        try:
            new = await conn.fetchval(
                "insert into maintenance_logs (sha256, original_text, status) values ('t',"
                " 'Fan ZQ-901 excessive vibration on the drive bearing', 'received') returning id")
            extracted = await conn.fetchval(
                "insert into maintenance_logs (sha256, original_text, status) values ('t',"
                " 'ZQ-902 shaking badly', 'extracted') returning id")
            await conn.execute(
                "insert into maintenance_records (log_id, extracted) values ($1,"
                " '{\"fields\": {\"symptom\": {\"value\": \"excessive vibration\"}}}')", extracted)
            state = await build_chat_graph().ainvoke({
                "conn": conn, "intent": "ask", "stages": [],
                "message": "Which logs mention excessive vibration on the ZQ fans?"})
            result = state["result"]
            ids = {c["id"] for c in result["citations"]}
            assert {f"log:{new}", f"log:{extracted}"} <= ids  # extracted field is searchable too
            assert f"[log:{new}]" in result["answer"] and "ZQ-901" in result["answer"]
            log_cites = [c for c in result["citations"] if c["id"].startswith("log:")]
            assert all(c["link"] == f"/logs/{c['id'][4:]}" for c in log_cites)
            found = await conn.fetchval("select count(*) from maintenance_logs where id = any($1::bigint[])",
                                        [int(c["id"][4:]) for c in log_cites])
            assert found == len(log_cites)  # every log citation resolves to a real row
            assert result["confidence"] > 0  # from retrieval coverage, not the model
        finally:
            await tr.rollback()
            await conn.close()

    _run(scenario)


def test_overview_reports_log_status_counts(offline):
    async def scenario():
        conn = await asyncpg.connect(dsn=DSN, timeout=5)
        tr = conn.transaction()
        await tr.start()
        try:
            before = await conn.fetchval("select count(*) from maintenance_logs where status = 'extracted'")
            await conn.execute(
                "insert into maintenance_logs (sha256, original_text, status) values ('t', 'x', 'extracted')")
            state = await build_chat_graph().ainvoke({
                "conn": conn, "stages": [], "message": "How many maintenance logs are pending review?"})
            result = state["result"]
            assert state["stages"] == ["route", "overview"]  # deterministic, no LLM
            assert result["counts"]["logs"]["extracted"] == before + 1
            assert result["answer"].startswith("There ")
            assert f"{before + 1} extracted and waiting for review" in result["answer"]
        finally:
            await tr.rollback()
            await conn.close()

    _run(scenario)
