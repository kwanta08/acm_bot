"""handover の repo（cogs/handover/repo.py）の単体テスト（W1）。

- upsert_message: 版の追記、編集で llm_class / excluded_reason が NULL に戻る、
  本文が同じなら 2 つに触れない、再び見えた行の deleted_at が戻る
- 削除は deleted_at だけで本文が残る
- すべてのメソッドが別ギルドの行に触れない
- list_image_assets_in_scope が missing の行と除外したメッセージの行を含む
- 資料・出典・定型語・月の費用（JST）

DB は SQLite の一時ファイル。ID は 2^31 を超える作り物の Snowflake。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())

import pytest

from cogs.handover.models import AssetRow, MessageSnap, ThreadSnap
from cogs.handover.repo import HandoverRepo, monthly_cost_usd
from utils.db import HANDOVER_TABLES, Database

G1 = 100000000000000001
G2 = 200000000000000002
FORUM = "1600000000000000001"
THREAD = "1600000000000000010"
THREAD2 = "1600000000000000020"


def run(coro):
    return asyncio.run(coro)


def _msg(message_id: str, content: str = "本文", *, thread_id: str = THREAD,
         created_at: str = "2026-05-10T03:00:00+00:00", starter: bool = False,
         excluded_reason: str | None = None, llm_class: str | None = None,
         edited_at: str | None = None, deleted_at: str | None = None) -> MessageSnap:
    return MessageSnap(
        message_id=message_id, thread_id=thread_id, author_id="1600000000000000099",
        author_name="テスト太郎", content=content, created_at=created_at,
        edited_at=edited_at, deleted_at=deleted_at, is_starter=starter,
        excluded_reason=excluded_reason, llm_class=llm_class, sticker_count=0,
    )


def _thread(thread_id: str = THREAD, *, tags: tuple[str, ...] = (),
            last_synced_at: str | None = None) -> ThreadSnap:
    return ThreadSnap(
        thread_id=thread_id, channel_id=FORUM, title="積層の手順",
        owner_id="1600000000000000099", tag_ids=tags,
        created_at="2026-05-01T03:00:00+00:00", archived=False,
        last_synced_at=last_synced_at, deleted_at=None,
    )


def _asset(asset_id: str, message_id: str, *, source: str = "attachment",
           content_type: str | None = "image/png", status: str = "ok") -> AssetRow:
    return AssetRow(
        asset_id=asset_id, message_id=message_id, source=source,
        filename=f"{asset_id}.png", content_type=content_type, size=10,
        sha256=None if status == "missing" else "ab" * 32,
        storage_path=None if status == "missing" else f"{G1}/ab/{'ab' * 32}.png",
        is_spoiler=False, status=status, source_url=None,
        missing_reason="download_failed" if status == "missing" else None,
    )


def _with_db(tmp_path, body):
    async def scenario():
        db = Database(str(tmp_path / "repo.db"))
        await db.connect()
        try:
            await body(db)
        finally:
            await db.close()

    run(scenario())


# ---------------------------------------------------------------------
# メッセージ
# ---------------------------------------------------------------------
def test_upsert_message_new_unchanged_edited_and_revisions(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        mid = "1600000000000000101"
        assert await repo.upsert_message(_msg(mid, "最初の本文")) == "new"
        assert await repo.upsert_message(_msg(mid, "最初の本文")) == "unchanged"
        assert await repo.list_revisions(mid) == []

        await repo.set_excluded_reason(mid, "term")
        await repo.set_llm_class([mid], "info")
        res = await repo.upsert_message(
            _msg(mid, "直した本文", edited_at="2026-05-11T00:00:00+00:00"))
        assert res == "edited"
        got = await repo.get_message(mid)
        assert got.content == "直した本文"
        assert got.edited_at == "2026-05-11T00:00:00+00:00"
        assert got.llm_class is None and got.excluded_reason is None
        assert got.created_at == "2026-05-10T03:00:00+00:00"

        assert await repo.upsert_message(_msg(mid, "もう一度直した")) == "edited"
        revs = await repo.list_revisions(mid)
        assert [r["rev"] for r in revs] == [1, 2]
        assert [r["content"] for r in revs] == ["最初の本文", "直した本文"]
        assert all(r["captured_at"] for r in revs)

    _with_db(tmp_path, body)


def test_unchanged_message_keeps_excluded_reason_and_llm_class(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        mid = "1600000000000000102"
        await repo.upsert_message(_msg(mid, "おつかれさまでした"))
        await repo.set_llm_class([mid], "chatter")
        await repo.set_excluded_reason(mid, "llm_chatter")
        # 再同期で同じ本文が来る。渡す snap の 2 つの値（None）で上書きしない
        assert await repo.upsert_message(_msg(mid, "おつかれさまでした")) == "unchanged"
        got = await repo.get_message(mid)
        assert got.excluded_reason == "llm_chatter"
        assert got.llm_class == "chatter"
        # 渡した snap に別の値があっても、既存の行では使わない
        assert await repo.upsert_message(
            _msg(mid, "おつかれさまでした", excluded_reason="emoji_only", llm_class="info")
        ) == "unchanged"
        got = await repo.get_message(mid)
        assert (got.excluded_reason, got.llm_class) == ("llm_chatter", "chatter")

    _with_db(tmp_path, body)


def test_new_message_uses_the_given_classification(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        mid = "1600000000000000103"
        await repo.upsert_message(_msg(mid, "👍", excluded_reason="emoji_only"))
        assert (await repo.get_message(mid)).excluded_reason == "emoji_only"

    _with_db(tmp_path, body)


def test_delete_keeps_content_and_reappearing_rows_are_restored(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        mid = "1600000000000000104"
        await repo.upsert_thread(_thread())
        await repo.upsert_message(_msg(mid, "治具は 60 度で温める"))
        await repo.mark_message_deleted(mid, "2026-06-01T00:00:00+00:00")
        await repo.mark_message_deleted(mid, "2026-06-02T00:00:00+00:00")  # 最初の日時を残す
        got = await repo.get_message(mid)
        assert got.deleted_at == "2026-06-01T00:00:00+00:00"
        assert got.content == "治具は 60 度で温める"
        assert [m.message_id for m in await repo.list_messages(THREAD)] == [mid]

        assert await repo.upsert_message(_msg(mid, "治具は 60 度で温める")) == "unchanged"
        assert (await repo.get_message(mid)).deleted_at is None

        await repo.mark_message_deleted(mid, "2026-06-03T00:00:00+00:00")
        assert await repo.upsert_message(_msg(mid, "治具は 70 度")) == "edited"
        assert (await repo.get_message(mid)).deleted_at is None

        await repo.mark_thread_deleted(THREAD, "2026-06-01T00:00:00+00:00")
        th = await repo.get_thread(THREAD)
        assert th.deleted_at == "2026-06-01T00:00:00+00:00" and th.title == "積層の手順"
        assert [t.thread_id for t in await repo.list_threads(include_deleted=False)] == []
        assert [t.thread_id for t in await repo.list_threads()] == [THREAD]
        await repo.upsert_thread(_thread())
        assert (await repo.get_thread(THREAD)).deleted_at is None

    _with_db(tmp_path, body)


def test_list_messages_is_oldest_first(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        await repo.upsert_message(_msg("1600000000000000203", created_at="2026-05-12T00:00:00+00:00"))
        await repo.upsert_message(_msg("1600000000000000201", created_at="2026-05-10T00:00:00+00:00",
                                       starter=True))
        await repo.upsert_message(_msg("1600000000000000202", created_at="2026-05-11T00:00:00+00:00"))
        got = await repo.list_messages(THREAD)
        assert [m.message_id for m in got] == [
            "1600000000000000201", "1600000000000000202", "1600000000000000203"]
        assert got[0].is_starter is True and got[1].is_starter is False

    _with_db(tmp_path, body)


def test_thread_roundtrip_keeps_tags_and_last_synced_at(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        await repo.upsert_thread(_thread(tags=("1600000000000000031", "1600000000000000030"),
                                         last_synced_at="2026-05-02T00:00:00+00:00"))
        await repo.upsert_thread(_thread(tags=("1600000000000000031",)))
        got = await repo.get_thread(THREAD)
        assert got.tag_ids == ("1600000000000000031",)
        assert got.last_synced_at == "2026-05-02T00:00:00+00:00", "None で上書きしない"
        assert got.archived is False

    _with_db(tmp_path, body)


def test_invalid_values_are_rejected(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        mid = "1600000000000000105"
        await repo.upsert_message(_msg(mid))
        with pytest.raises(ValueError):
            await repo.set_excluded_reason(mid, "spam")
        with pytest.raises(ValueError):
            await repo.set_llm_class([mid], "maybe")
        with pytest.raises(ValueError):
            await repo.upsert_message(_msg("1600000000000000106", excluded_reason="x"))
        with pytest.raises(ValueError):
            await repo.upsert_asset(_asset("a1", mid, status="gone"))
        with pytest.raises(ValueError):
            await repo.decide_term("語", "maybe", "u")
        with pytest.raises(ValueError):
            await repo.upsert_candidate("   ", 2)
        with pytest.raises(ValueError):
            HandoverRepo(db, -1)
        with pytest.raises(LookupError):
            await repo.set_tag_map("1600000000000009999", {"t": "班"})  # 未登録のフォーラム

    _with_db(tmp_path, body)


# ---------------------------------------------------------------------
# 添付
# ---------------------------------------------------------------------
def test_image_assets_in_scope_include_missing_and_excluded_rows(tmp_path):
    async def body(db):
        repo, other = HandoverRepo(db, G1), HandoverRepo(db, G2)
        starter = "1600000000000000301"   # 期間外のスターター → 含む
        inside = "1600000000000000302"    # 期間内
        excluded = "1600000000000000303"  # 期間内・除外したメッセージ → 含む
        outside = "1600000000000000304"   # 期間外の返信 → 含まない
        late = "1600000000000000305"      # 期間の後
        elsewhere = "1600000000000000306"  # 対象外の投稿
        await repo.upsert_message(_msg(starter, created_at="2026-04-01T03:00:00+00:00",
                                       starter=True))
        await repo.upsert_message(_msg(inside, created_at="2026-05-10T03:00:00+00:00"))
        await repo.upsert_message(_msg(excluded, "おつかれ", created_at="2026-05-11T03:00:00+00:00",
                                       excluded_reason="llm_chatter", llm_class="chatter"))
        await repo.upsert_message(_msg(outside, created_at="2026-04-02T03:00:00+00:00"))
        await repo.upsert_message(_msg(late, created_at="2026-06-01T03:00:00+00:00"))
        await repo.upsert_message(_msg(elsewhere, thread_id=THREAD2,
                                       created_at="2026-05-10T03:00:00+00:00"))
        await repo.upsert_asset(_asset("a-starter", starter))
        await repo.upsert_asset(_asset("a-inside", inside))
        await repo.upsert_asset(_asset("a-missing", inside, status="missing"))
        await repo.upsert_asset(_asset("a-embed", inside, source="embed", content_type=None))
        await repo.upsert_asset(_asset("a-pdf", inside, content_type="application/pdf"))
        await repo.upsert_asset(_asset("a-upper", inside, content_type="IMAGE/JPEG"))
        await repo.upsert_asset(_asset("a-excluded", excluded))
        await repo.upsert_asset(_asset("a-outside", outside))
        await repo.upsert_asset(_asset("a-late", late))
        await repo.upsert_asset(_asset("a-elsewhere", elsewhere))
        # 別ギルドに同じ message_id の行（混ざってはいけない）
        await other.upsert_message(_msg(inside, created_at="2026-05-10T03:00:00+00:00"))
        await other.upsert_asset(_asset("b-inside", inside))

        # JST の 5/1〜5/31（両端を含む）= [5/1 0:00 JST, 6/1 0:00 JST)
        got = await repo.list_image_assets_in_scope(
            [THREAD], "2026-05-01T00:00:00+09:00", "2026-06-01T00:00:00+09:00")
        ids = {a.asset_id for a in got}
        assert ids == {"a-starter", "a-inside", "a-missing", "a-embed", "a-upper", "a-excluded"}
        missing = [a for a in got if a.asset_id == "a-missing"]
        assert missing[0].status == "missing" and missing[0].storage_path is None

        everything = await repo.list_image_assets_in_scope([THREAD, THREAD2], None, None)
        assert {a.asset_id for a in everything} == ids | {"a-outside", "a-late", "a-elsewhere"}

        # until だけ / since だけ
        only_until = await repo.list_image_assets_in_scope(
            [THREAD], None, "2026-05-01T00:00:00+09:00")
        assert {a.asset_id for a in only_until} == {"a-starter", "a-outside"}
        assert await repo.list_image_assets_in_scope([], None, None) == []
        assert {a.asset_id for a in await other.list_image_assets_in_scope([THREAD], None, None)} \
            == {"b-inside"}

        # list_assets / list_missing_assets
        rows = await repo.list_assets([inside])
        assert {a.asset_id for a in rows} == {"a-inside", "a-missing", "a-embed", "a-pdf",
                                              "a-upper"}
        assert [a.asset_id for a in await repo.list_missing_assets()] == ["a-missing"]
        assert next(a for a in rows if a.asset_id == "a-pdf").is_image is False
        assert next(a for a in rows if a.asset_id == "a-embed").is_image is True
        assert await repo.list_assets([]) == []

        # upsert で取り直しの結果に置き換わる
        await repo.upsert_asset(_asset("a-missing", inside, status="ok"))
        assert await repo.list_missing_assets() == []

    _with_db(tmp_path, body)


# ---------------------------------------------------------------------
# 資料
# ---------------------------------------------------------------------
def test_docs_and_sources(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        d1 = await repo.create_doc(team_name="テスト翼班", mode="summary", period_from=None,
                                   period_to=None, created_by="1600000000000000099",
                                   created_at="2026-11-01T00:00:00+00:00")
        d2 = await repo.create_doc(team_name="テスト桁班", mode="raw", period_from="2026-05-01",
                                   period_to="2026-05-31", created_by="1600000000000000099",
                                   created_at="2026-11-02T00:00:00+00:00")
        assert re.fullmatch(r"HD-[0-9a-f]{8}", d1) and d1 != d2
        doc = await repo.get_doc(d1)
        assert doc["status"] == "building" and doc["team_name"] == "テスト翼班"
        assert doc["input_tokens"] == 0 and doc["cost_usd"] == 0.0

        await repo.update_doc(d1, status="delivered", input_tokens=1200, output_tokens=300,
                              cost_usd=0.0054, image_count=3, source_count=7, thread_count=2,
                              drive_file_id="fake-file", drive_link="https://example.com/d",
                              file_path="x.docx", failure_detail=None)
        doc = await repo.get_doc(d1)
        assert (doc["status"], doc["input_tokens"], doc["image_count"]) == ("delivered", 1200, 3)
        assert abs(doc["cost_usd"] - 0.0054) < 1e-12
        with pytest.raises(ValueError):
            await repo.update_doc(d1, guild_id=G2)
        with pytest.raises(ValueError):
            await repo.update_doc(d1, status="done")
        with pytest.raises(ValueError):
            await repo.create_doc(team_name="x", mode="pdf", period_from=None, period_to=None,
                                  created_by="u", created_at="2026-11-01T00:00:00+00:00")

        assert [d["doc_id"] for d in await repo.list_docs()] == [d2, d1]  # 新しい順
        assert [d["doc_id"] for d in await repo.list_docs(team_name="テスト翼班")] == [d1]
        assert len(await repo.list_docs(limit=1)) == 1

        await repo.replace_doc_sources(d1, [("S-001", "1600000000000000101"),
                                            ("S-002", "1600000000000000102")])
        assert await repo.get_doc_source(d1, "S-002") == "1600000000000000102"
        await repo.replace_doc_sources(d1, [("S-001", "1600000000000000103")])
        assert await repo.get_doc_source(d1, "S-001") == "1600000000000000103"
        assert await repo.get_doc_source(d1, "S-002") is None
        assert await repo.get_doc_source(d2, "S-001") is None

        # 多数の出典（複数行 INSERT の区切りをまたぐ）
        pairs = [(f"S-{i:03d}", str(1600000000000100000 + i)) for i in range(1, 1201)]
        await repo.replace_doc_sources(d2, pairs)
        assert await repo.get_doc_source(d2, "S-1200") == str(1600000000000100000 + 1200)
        n = await db.fetchone("SELECT COUNT(*) AS n FROM handover_doc_sources WHERE doc_id = ?",
                              (d2,))
        assert n["n"] == 1200

    _with_db(tmp_path, body)


def test_monthly_cost_is_summed_over_all_guilds_by_jst_month(tmp_path):
    async def body(db):
        r1, r2 = HandoverRepo(db, G1), HandoverRepo(db, G2)

        async def doc(repo, created_at, cost, status="delivered"):
            d = await repo.create_doc(team_name="班", mode="summary", period_from=None,
                                      period_to=None, created_by="u", created_at=created_at)
            await repo.update_doc(d, cost_usd=cost, status=status)

        await doc(r1, "2026-11-10T00:00:00+00:00", 1.25)
        await doc(r2, "2026-11-20T00:00:00+00:00", 2.5)
        await doc(r1, "2026-11-21T00:00:00+00:00", 0.5, status="failed")  # 失敗も入る
        await doc(r1, "2026-10-31T15:30:00+00:00", 4.0)   # JST では 11/1
        await doc(r2, "2026-11-30T15:30:00+00:00", 8.0)   # JST では 12/1
        await doc(r1, "2026-11-05T12:00:00", 16.0)        # タイムゾーン無し = JST
        assert abs(await monthly_cost_usd(db, 2026, 11) - (1.25 + 2.5 + 0.5 + 4.0 + 16.0)) < 1e-9
        assert abs(await monthly_cost_usd(db, 2026, 12) - 8.0) < 1e-9
        assert await monthly_cost_usd(db, 2026, 9) == 0

    _with_db(tmp_path, body)


# ---------------------------------------------------------------------
# 定型語
# ---------------------------------------------------------------------
def test_terms_candidates_do_not_override_decisions(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        await repo.upsert_candidate("おつかれさまです", 2)
        await repo.upsert_candidate("了解です", 5)
        await repo.upsert_candidate("ありがとう", 3)
        await repo.decide_term("了解です", "active", "1600000000000000099")
        await repo.decide_term("ありがとう", "rejected", "1600000000000000099")
        await repo.upsert_candidate("了解です", 9)
        await repo.upsert_candidate("ありがとう", 4)
        await repo.upsert_candidate("おつかれさまです", 3)
        terms = {t["term"]: t for t in await repo.list_terms()}
        assert terms["了解です"]["status"] == "active"
        assert terms["ありがとう"]["status"] == "rejected"
        assert terms["おつかれさまです"]["status"] == "candidate"
        assert terms["おつかれさまです"]["hit_count"] == 3
        assert terms["了解です"]["decided_by"] == "1600000000000000099"
        assert terms["了解です"]["decided_at"]
        assert [t["term"] for t in await repo.list_terms("active")] == ["了解です"]

        await repo.decide_term("よろしくです", "active", "1600000000000000099")  # 候補に無い語
        assert {t["term"] for t in await repo.list_terms("active")} == {"了解です", "よろしくです"}
        await repo.remove_term("了解です")
        assert {t["term"] for t in await repo.list_terms("active")} == {"よろしくです"}

    _with_db(tmp_path, body)


def test_status_counts(tmp_path):
    async def body(db):
        repo = HandoverRepo(db, G1)
        await repo.upsert_forum(FORUM)
        await repo.set_tag_map(FORUM, {"1600000000000000030": "テスト翼班"})
        await repo.upsert_thread(_thread(tags=("1600000000000000030",)))
        await repo.upsert_thread(_thread(THREAD2))  # 未分類
        await repo.upsert_message(_msg("1600000000000000401"))
        await repo.upsert_message(_msg("1600000000000000402", "👍", excluded_reason="emoji_only"))
        await repo.upsert_asset(_asset("a1", "1600000000000000401", status="missing"))
        await repo.mark_forum_synced(FORUM, "2026-11-01T19:00:00+00:00", intent_suspect=True)
        await HandoverRepo(db, G2).upsert_message(_msg("1600000000000000403"))

        counts = await repo.status_counts()
        assert counts["forums"] == 1 and counts["threads"] == 2
        assert counts["messages"] == 2 and counts["excluded"] == {"emoji_only": 1}
        assert counts["assets"] == 1 and counts["missing_assets"] == 1
        assert counts["untagged_threads"] == 1
        assert counts["last_synced_at"] == "2026-11-01T19:00:00+00:00"
        forum = (await repo.list_forums())[0]
        assert forum["intent_suspect"] is True and forum["enabled"] is True

    _with_db(tmp_path, body)


# ---------------------------------------------------------------------
# テナント分離
# ---------------------------------------------------------------------
async def _snapshot(db: Database, guild_id: int) -> dict[str, list[tuple]]:
    out = {}
    for table in HANDOVER_TABLES:
        rows = await db.fetchall(f"SELECT * FROM {table} WHERE guild_id = ?", (guild_id,))
        out[table] = sorted(tuple(r) for r in rows)
    return out


def test_every_method_stays_inside_its_guild(tmp_path):
    """guild B の行を guild A の repo から読めず、どのメソッドでも書き換えられない。"""

    async def body(db):
        ra, rb = HandoverRepo(db, G1), HandoverRepo(db, G2)
        mid = "1600000000000000501"
        # B の行を一通り作る
        await rb.upsert_forum(FORUM)
        await rb.set_tag_map(FORUM, {"1600000000000000030": "テスト翼班"})
        await rb.upsert_thread(_thread(tags=("1600000000000000030",)))
        await rb.upsert_message(_msg(mid, "B の本文", starter=True))
        await rb.upsert_message(_msg(mid, "B の本文（直した）"))
        await rb.upsert_asset(_asset("a-b", mid))
        doc_b = await rb.create_doc(team_name="テスト翼班", mode="summary", period_from=None,
                                    period_to=None, created_by="u",
                                    created_at="2026-11-01T00:00:00+00:00")
        await rb.replace_doc_sources(doc_b, [("S-001", mid)])
        await rb.upsert_candidate("おつかれ", 2)
        before = await _snapshot(db, G2)

        # 読めない
        assert await ra.list_forums(enabled_only=False) == []
        assert await ra.get_tag_map() == {} and await ra.get_tag_map(FORUM) == {}
        assert await ra.team_names() == []
        assert await ra.get_thread(THREAD) is None
        assert await ra.list_threads() == []
        assert await ra.list_untagged_threads() == []
        assert await ra.get_message(mid) is None
        assert await ra.list_messages(THREAD) == []
        assert await ra.list_revisions(mid) == []
        assert await ra.list_assets([mid]) == []
        assert await ra.list_missing_assets() == []
        assert await ra.list_image_assets_in_scope([THREAD], None, None) == []
        assert await ra.get_doc(doc_b) is None
        assert await ra.list_docs() == []
        assert await ra.get_doc_source(doc_b, "S-001") is None
        assert await ra.list_terms() == []
        counts = await ra.status_counts()
        assert counts["threads"] == counts["messages"] == counts["assets"] == counts["docs"] == 0

        # 書き換えられない（別ギルドの行を拒むか、自分のギルドの行として扱うだけ）
        attempts = [
            ra.upsert_forum(FORUM, enabled=False),
            ra.mark_forum_synced(FORUM, "2026-11-02T00:00:00+00:00", intent_suspect=True),
            ra.set_tag_map(FORUM, {"1600000000000000030": "別の班"}),
            ra.mark_thread_deleted(THREAD, "2026-11-02T00:00:00+00:00"),
            ra.mark_message_deleted(mid, "2026-11-02T00:00:00+00:00"),
            ra.set_excluded_reason(mid, "term"),
            ra.set_llm_class([mid], "chatter"),
            ra.update_doc(doc_b, status="failed", cost_usd=99.0),
            ra.replace_doc_sources(doc_b, [("S-001", "1600000000000000999")]),
            ra.decide_term("おつかれ", "active", "u"),
            ra.upsert_candidate("おつかれ", 50),
            ra.remove_term("おつかれ"),
            ra.upsert_thread(_thread(tags=())),
            ra.upsert_message(_msg(mid, "A が書いた別の本文")),
            ra.upsert_asset(_asset("a-b", mid, status="missing")),
        ]
        for coro in attempts:
            try:
                await coro
            except (LookupError, ValueError, PermissionError):
                pass
        assert await _snapshot(db, G2) == before

        # A 側で同じ ID を使っても、A の行として別に入っている
        assert (await ra.get_message(mid)).content == "A が書いた別の本文"
        assert (await rb.get_message(mid)).content == "B の本文（直した）"
        assert await ra.list_revisions(mid) == []

    _with_db(tmp_path, body)


def test_same_ids_in_another_guild_are_never_read_or_written(tmp_path):
    """両ギルドが同じ message_id・doc_id を持つ場面で、各 SQL の guild_id 条件を守る。

    test_every_method_stays_inside_its_guild は A 側に行が無い場面が中心で、
    A が自分の行を更新する経路（編集・変更なし・版の採番・出典の置き換え・JOIN・集計）を
    通らない。ここでは A にも同じ ID の行を置き、その経路で B の行が変わらないこと、
    B の行を読まないことを確かめる（どれも guild_id の条件を落とすと赤になる）。
    """

    async def body(db):
        ra, rb = HandoverRepo(db, G1), HandoverRepo(db, G2)
        mid = "1600000000000000601"
        # --- B を先に入れる（条件が落ちた SELECT が B の行を先に拾う並びにする）
        await rb.upsert_forum(FORUM)
        await rb.mark_forum_synced(FORUM, "2026-11-03T00:00:00+00:00", intent_suspect=True)
        await rb.upsert_thread(_thread())
        await rb.upsert_thread(_thread(THREAD2))
        await rb.mark_thread_deleted(THREAD2, "2026-11-03T00:00:00+00:00")
        await rb.upsert_message(_msg(mid, "b0", starter=True))
        for text in ("b1", "b2", "b3"):  # B の版は 1〜3
            await rb.upsert_message(_msg(mid, text))
        await rb.set_excluded_reason(mid, "llm_chatter")
        await rb.set_llm_class([mid], "chatter")
        await rb.mark_message_deleted(mid, "2026-11-03T00:00:00+00:00")
        await rb.upsert_message(_msg("1600000000000000602", "👍", excluded_reason="emoji_only"))
        await rb.upsert_asset(_asset("b-asset", mid))
        await rb.upsert_asset(_asset("b-missing", mid, status="missing"))
        # B にだけあるメッセージ。A の添付の行がここにぶら下がっても結合しない
        only_b = "1600000000000000603"
        await rb.upsert_message(_msg(only_b, "B だけ"))
        before = await _snapshot(db, G2)

        # --- forum: B にだけ登録されたフォーラムへ A はタグ対応を書けない
        with pytest.raises(LookupError):
            await ra.set_tag_map(FORUM, {"1600000000000000030": "別の班"})

        # --- message: A の同じ ID の行を、新規 → 編集 → 変更なし → 編集と通す
        assert await ra.upsert_message(_msg(mid, "b3")) == "new"  # B の最新と同じ本文
        assert await ra.upsert_message(_msg(mid, "a1")) == "edited"
        assert [(r["rev"], r["content"]) for r in await ra.list_revisions(mid)] == [(1, "b3")]
        await ra.mark_message_deleted(mid, "2026-11-04T00:00:00+00:00")
        assert await ra.upsert_message(_msg(mid, "a1")) == "unchanged"
        assert (await ra.get_message(mid)).deleted_at is None
        # A の本文を B の最新と同じに戻しても、A の行と比べて「編集」と判定する
        assert await ra.upsert_message(_msg(mid, "b3")) == "edited"
        assert [r["content"] for r in await ra.list_revisions(mid)] == ["b3", "a1"]

        # --- assets: A の添付は A のメッセージにだけ結び付く
        await ra.upsert_asset(_asset("a-asset", mid))
        await ra.upsert_asset(_asset("a-orphan", only_b))  # A にこのメッセージは無い
        scoped = await ra.list_image_assets_in_scope([THREAD], None, None)
        assert [a.asset_id for a in scoped] == ["a-asset"], "重複も B のメッセージとの結合も無い"
        assert await ra.list_missing_assets() == []
        assert await _snapshot(db, G2) == before

        # --- docs: A と B が同じ doc_id を持つ（乱数の衝突を手で作る）
        doc_a = await ra.create_doc(team_name="班", mode="summary", period_from=None,
                                    period_to=None, created_by="u",
                                    created_at="2026-11-01T00:00:00+00:00")
        await db.execute(
            "INSERT INTO handover_docs (guild_id, doc_id, team_name, mode, created_by,"
            " created_at) VALUES (?, ?, '班', 'summary', 'u', '2026-11-01T00:00:00+00:00')",
            (G2, doc_a),
        )
        await db.execute(
            "INSERT INTO handover_doc_sources (guild_id, doc_id, source_id, message_id)"
            " VALUES (?, ?, 'S-001', ?), (?, ?, 'S-002', ?)",
            (G2, doc_a, mid, G2, doc_a, mid),
        )
        before = await _snapshot(db, G2)
        await ra.replace_doc_sources(doc_a, [("S-001", "1600000000000000699")])
        assert await ra.get_doc_source(doc_a, "S-001") == "1600000000000000699"
        assert await ra.get_doc_source(doc_a, "S-002") is None
        await ra.update_doc(doc_a, status="failed")
        assert await _snapshot(db, G2) == before
        assert await rb.get_doc_source(doc_a, "S-002") == mid

        # --- status_counts: 行の無いギルドでは、B（と A）の行を 1 件も数えない
        fresh = HandoverRepo(db, 300000000000000003)
        assert await fresh.status_counts() == {
            "forums": 0, "threads": 0, "threads_deleted": 0, "messages": 0,
            "messages_deleted": 0, "excluded": {}, "assets": 0, "missing_assets": 0,
            "untagged_threads": 0, "docs": 0, "last_synced_at": None,
        }

    _with_db(tmp_path, body)


def test_delete_assets_not_in_keeps_the_same_ids_in_another_guild(tmp_path):
    """外れた添付の削除は、このギルドのそのメッセージの行だけ。別ギルドの同じ ID は残る。"""

    async def body(db):
        ra, rb = HandoverRepo(db, G1), HandoverRepo(db, G2)
        mid = "1600000000000000801"
        other = "1600000000000000802"
        # --- B を先に入れる（A と同じ message_id・asset_id）
        for asset_id in ("keep", "gone-ok", "gone-missing"):
            await rb.upsert_asset(_asset(asset_id, mid))
        await rb.upsert_asset(_asset("gone-missing2", mid, status="missing"))
        before = await _snapshot(db, G2)

        for asset_id in ("keep", "gone-ok"):
            await ra.upsert_asset(_asset(asset_id, mid))
        await ra.upsert_asset(_asset("gone-missing", mid, status="missing"))
        await ra.upsert_asset(_asset("other-msg", other))  # 別のメッセージの行

        assert await ra.delete_assets_not_in(mid, ["keep"]) == 2
        assert [a.asset_id for a in await ra.list_assets([mid])] == ["keep"]
        assert [a.asset_id for a in await ra.list_assets([other])] == ["other-msg"]
        assert await ra.list_missing_assets() == []
        # 消すものが無ければ 0。空の keep はそのメッセージの行をすべて消す
        assert await ra.delete_assets_not_in(mid, ["keep"]) == 0
        assert await ra.delete_assets_not_in(mid, []) == 1
        assert await ra.list_assets([mid]) == []
        # A にその message_id の行が無くても、B の行には触れない
        assert await ra.delete_assets_not_in(mid, []) == 0
        assert await _snapshot(db, G2) == before
        assert sorted(a.asset_id for a in await rb.list_assets([mid])) == [
            "gone-missing", "gone-missing2", "gone-ok", "keep"]

    _with_db(tmp_path, body)


def test_concurrent_edits_of_one_message_keep_one_revision_each(tmp_path):
    """イベントとスイープが同じメッセージを同時に upsert しても、版は重複も欠落もしない。"""

    async def body(db):
        repo = HandoverRepo(db, G1)
        mid = "1600000000000000701"
        await repo.upsert_message(_msg(mid, "v1"))
        results = await asyncio.gather(repo.upsert_message(_msg(mid, "v2")),
                                       repo.upsert_message(_msg(mid, "v2")))
        assert sorted(results) == ["edited", "unchanged"]
        assert [r["content"] for r in await repo.list_revisions(mid)] == ["v1"]
        assert (await repo.get_message(mid)).content == "v2"

        # 違う本文の編集が重なる: どちらが勝っても、途中の本文が版に残る
        results = await asyncio.gather(repo.upsert_message(_msg(mid, "v3")),
                                       repo.upsert_message(_msg(mid, "v4")))
        assert results == ["edited", "edited"]
        final = (await repo.get_message(mid)).content
        assert final in ("v3", "v4")
        middle = "v4" if final == "v3" else "v3"
        assert [r["content"] for r in await repo.list_revisions(mid)] == ["v1", "v2", middle]

    _with_db(tmp_path, body)
