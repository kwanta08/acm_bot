"""A3（単体）: 出典 ID の検証。

- ``validate_statements``: 出典が空、入力に無い出典 ID を含む記述を捨てる。
  関連リンクは URL が出典の本文に実在するものだけ通す（P17）
- ``format_message_line``: LLM への入力行。メッセージ ID を入れない
- ``summarize_thread`` / ``summarize_team``: FakeLLM で、不正な記述があれば 1 回だけ
  再生成し、残れば捨てる。スターターは雑談にしない
"""

from __future__ import annotations

import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from handover_fakes import FakeLLM

THREAD_ID = "1400000000000000001"


def run(coro):
    return asyncio.run(coro)


def _snap(message_id: str, content: str, *, starter: bool = False, day: int = 14,
          author: str = "テスト太郎"):
    from cogs.handover.models import MessageSnap

    return MessageSnap(
        message_id=message_id, thread_id=THREAD_ID, author_id="1400000000000000099",
        author_name=author, content=content,
        created_at=f"2026-05-{day:02d}T03:00:00+00:00", edited_at=None, deleted_at=None,
        is_starter=starter, excluded_reason=None, llm_class=None, sticker_count=0,
    )


# ---------------------------------------------------------------------------
# validate_statements
# ---------------------------------------------------------------------------


def test_validate_statements_keeps_only_statements_with_known_sources():
    # 2 つのサブモジュールを並べるので `from cogs.handover import` の形（handover_fakes の注）
    from cogs.handover import models, summarizer

    Statement = models.Statement
    validate_statements = summarizer.validate_statements

    allowed = {"S-001", "S-002", "S-003"}
    texts = {"S-001": "a", "S-002": "b", "S-003": "c"}
    items = [
        {"text": "正しい記述", "sources": ["S-001"]},
        {"text": "出典なし", "sources": []},
        {"text": "存在しない出典", "sources": ["S-999"]},
        {"text": "一部が存在しない", "sources": ["S-002", "S-404"]},
        {"text": "複数の正しい出典", "sources": ["S-002", "S-003"]},
    ]
    kept, dropped = validate_statements(items, allowed, texts)

    assert kept == [
        Statement(text="正しい記述", sources=("S-001",)),
        Statement(text="複数の正しい出典", sources=("S-002", "S-003")),
    ]
    assert all(isinstance(s.sources, tuple) for s in kept)
    assert [d.get("text") for d in dropped] == ["出典なし", "存在しない出典", "一部が存在しない"]


def test_validate_statements_requires_link_url_to_be_in_the_source_text():
    from cogs.handover.summarizer import validate_statements

    allowed = {"S-001", "S-002"}
    texts = {"S-001": "参考 https://example.com/real を見た", "S-002": "URL の無い本文"}
    items = [
        {"text": "実在するリンク", "url": "https://example.com/real", "sources": ["S-001"]},
        {"text": "作られたリンク", "url": "https://example.com/invented", "sources": ["S-001"]},
        {"text": "本文に URL が無い", "url": "https://example.com/real", "sources": ["S-002"]},
    ]
    kept, dropped = validate_statements(items, allowed, texts, require_url_in_source=True)

    assert [(s.text, s.url, s.sources) for s in kept] == [
        ("実在するリンク", "https://example.com/real", ("S-001",))
    ]
    assert [d.get("text") for d in dropped] == ["作られたリンク", "本文に URL が無い"]


def test_validate_statements_with_nothing_valid_returns_empty():
    from cogs.handover.summarizer import validate_statements

    kept, dropped = validate_statements([{"text": "x", "sources": ["S-100"]}], set(), {})
    assert kept == []
    assert len(dropped) == 1


# ---------------------------------------------------------------------------
# format_message_line
# ---------------------------------------------------------------------------


def test_format_message_line_has_source_id_date_name_and_no_message_id():
    from cogs.handover.summarizer import format_message_line

    msg = _snap("1400000000000000042", "治具を 60 度で温める")
    line = format_message_line("S-012", msg)
    assert line.startswith("[S-012] 2026-05-14 テスト太郎: ")
    assert "治具を 60 度で温める" in line
    assert "1400000000000000042" not in line
    assert THREAD_ID not in line


# ---------------------------------------------------------------------------
# summarize_thread
# ---------------------------------------------------------------------------


def _lines():
    return [
        ("S-001", _snap("1400000000000000010", "投稿の説明。おつかれさまです", starter=True)),
        ("S-002", _snap("1400000000000000011", "離型剤を塗る手順", day=15)),
        ("S-003", _snap("1400000000000000012", "おつかれさまでした〜", day=15)),
        ("S-004", _snap("1400000000000000013", "参考 https://example.com/jig を見た", day=16)),
        ("S-005", _snap("1400000000000000014", "硬化時間を記録する", day=17)),
    ]


def _all_statements(summary):
    from cogs.handover.models import SECTION_KEYS

    assert set(summary.sections) <= set(SECTION_KEYS)
    return [s for k in SECTION_KEYS for s in summary.sections.get(k, [])]


def test_summarize_thread_sends_source_ids_and_keeps_valid_statements():
    from cogs.handover.summarizer import THREAD_SCHEMA, summarize_thread

    llm = FakeLLM()
    lines = _lines()
    summary = run(summarize_thread(llm, thread_title="テスト投稿", lines=lines))

    assert len(llm.calls) == 1
    call = llm.calls[0]
    assert call.schema is THREAD_SCHEMA
    for sid, msg in lines:
        assert re.search(rf"^\[{sid}\] ", call.user, re.MULTILINE), sid
        assert msg.message_id not in call.user, "メッセージ ID を LLM に送っている"

    stmts = _all_statements(summary)
    assert stmts
    allowed = {sid for sid, _ in lines}
    assert all(s.sources and set(s.sources) <= allowed for s in stmts)
    assert sum(len(s.sources) for s in stmts) == llm.expected_statement_sources()
    assert [s.url for s in summary.sections.get("links", [])] == ["https://example.com/jig"]

    # 雑談: FakeLLM はスターターも雑談として返すが、スターターは雑談にしない
    assert summary.chatter_message_ids == ["1400000000000000012"]
    assert summary.unsummarized_message_ids == []
    assert summary.input_tokens == llm.total_input_tokens
    assert summary.output_tokens == llm.total_output_tokens


def test_summarize_thread_regenerates_once_then_drops_invalid_statements():
    from cogs.handover.summarizer import summarize_thread

    llm = FakeLLM("bad_sources")
    lines = _lines()
    summary = run(summarize_thread(llm, thread_title="テスト投稿", lines=lines))

    assert len(llm.calls) == 2, "再生成は 1 回だけ"
    assert llm.calls[1].user.startswith(llm.calls[0].user)
    assert len(llm.calls[1].user) > len(llm.calls[0].user)
    assert llm.calls[1].schema is llm.calls[0].schema

    stmts = _all_statements(summary)
    texts = [s.text for s in stmts]
    assert FakeLLM.BAD_TEXT_UNKNOWN not in texts
    assert FakeLLM.BAD_TEXT_EMPTY not in texts
    allowed = {sid for sid, _ in lines}
    assert all(s.sources and set(s.sources) <= allowed for s in stmts)
    assert sum(len(s.sources) for s in stmts) == llm.expected_statement_sources() > 0

    # 捨てた記述の元メッセージ（FakeLLM の target）は raw で載せる側に回る
    by_sid = {sid: m.message_id for sid, m in lines}
    assert summary.unsummarized_message_ids == [by_sid[s] for s in llm.bad_target_ids]
    assert summary.input_tokens == llm.total_input_tokens == 2 * llm.input_tokens


# ---------------------------------------------------------------------------
# summarize_team
# ---------------------------------------------------------------------------


def _thread_summary(thread_id: str, sources: list[str]):
    from cogs.handover.models import Statement, ThreadSummary

    return ThreadSummary(
        thread_id=thread_id,
        sections={"overview": [Statement("概要", tuple(sources[:1]))],
                  "howto": [Statement("手順", tuple(sources[1:]))],
                  "cautions": [], "open_issues": [], "links": []},
        chatter_message_ids=[], unsummarized_message_ids=[],
        input_tokens=0, output_tokens=0,
    )


def test_summarize_team_only_allows_ids_from_thread_summaries():
    from cogs.handover.summarizer import TEAM_SCHEMA, summarize_team

    llm = FakeLLM(bad_team=True)
    summaries = [
        ("テスト投稿A", _thread_summary("1400000000000000100", ["S-001", "S-002"])),
        ("テスト投稿B", _thread_summary("1400000000000000200", ["S-005", "S-006"])),
    ]
    team = run(summarize_team(llm, team_name="テスト設計班", thread_summaries=summaries))

    assert llm.calls and all(c.schema is TEAM_SCHEMA for c in llm.calls)
    user = llm.calls[0].user
    assert re.search(r"^## テスト投稿A$", user, re.MULTILINE)
    assert re.search(r"^- 概要 \[S-001\]$", user, re.MULTILINE)
    assert re.search(r"^## テスト投稿B$", user, re.MULTILINE)
    assert re.search(r"^- 手順 \[S-006\]$", user, re.MULTILINE)

    allowed = {"S-001", "S-002", "S-005", "S-006"}
    stmts = team.summary + team.open_issues
    assert stmts
    assert all(s.sources and set(s.sources) <= allowed for s in stmts)
    assert FakeLLM.BAD_TEXT_TEAM not in [s.text for s in stmts]
    assert sum(len(s.sources) for s in stmts) == llm.final_calls()[-1].valid_source_count
    assert team.input_tokens == llm.total_input_tokens
