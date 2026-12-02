"""handover のスキーマ（v25）とマイグレーションのテスト（W1）。

- 新規 DB と v24 の既存 DB の両方で 9 テーブルができ、既存の行は変わらない
- 2 回適用しても壊れない
- DSN なしで走る PostgreSQL 向けの静的な検査（TABLE_DDL_PG に SQLite 固有の構文が
  残らない、Discord の ID の列が TEXT、キーとインデックスが guild_id 先頭、
  INDEX_DDL の列が実在、自動採番の主キーが _PK_COLUMNS にある、手動用の SQL と一致）
- データ削除の対象に入り、ダッシュボードのホワイトリストには入らない
- PostgreSQL のライブテスト（CLUB_TEST_PG_DSN がテスト専用 DB を指すときだけ）
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())

import pytest

from utils.db import (
    _PK_COLUMNS,
    HANDOVER_TABLES,
    INDEX_DDL,
    SCHEMA_VERSION,
    TABLE_DDL,
    TABLE_DDL_PG,
    Database,
)

BOT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
G1 = 100000000000000001
G2 = 200000000000000002
BIG = 3000000000000000001  # 2^31 を超える作り物の Snowflake

# guild_id 以外で Discord の ID を持つ列（TEXT でなければならない）
DISCORD_ID_COLUMNS = {
    "handover_forums": ["channel_id"],
    "handover_tag_map": ["channel_id", "tag_id"],
    "handover_threads": ["thread_id", "channel_id", "owner_id"],
    "handover_messages": ["message_id", "thread_id", "author_id"],
    "handover_message_revisions": ["message_id"],
    "handover_assets": ["asset_id", "message_id"],
    "handover_docs": ["created_by"],
    "handover_doc_sources": ["message_id"],
    "handover_chatter_terms": ["decided_by"],
}

PRIMARY_KEYS = {
    "handover_forums": ("guild_id", "channel_id"),
    "handover_tag_map": ("guild_id", "channel_id", "tag_id"),
    "handover_threads": ("guild_id", "thread_id"),
    "handover_messages": ("guild_id", "message_id"),
    "handover_message_revisions": ("guild_id", "message_id", "rev"),
    "handover_assets": ("guild_id", "asset_id"),
    "handover_docs": ("guild_id", "doc_id"),
    "handover_doc_sources": ("guild_id", "doc_id", "source_id"),
    "handover_chatter_terms": ("guild_id", "term"),
}


def run(coro):
    return asyncio.run(coro)


async def _sqlite_tables(db: Database) -> set[str]:
    rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r["name"] for r in rows}


# ---------------------------------------------------------------------
# 静的な検査（DB 不要）
# ---------------------------------------------------------------------
def test_schema_version_is_25_or_later():
    assert SCHEMA_VERSION >= 25


def test_the_nine_tables_are_declared_for_both_drivers():
    assert len(HANDOVER_TABLES) == 9 == len(set(HANDOVER_TABLES))
    assert set(HANDOVER_TABLES) == set(PRIMARY_KEYS)
    for name in HANDOVER_TABLES:
        assert name in TABLE_DDL and name in TABLE_DDL_PG
        assert f"CREATE TABLE IF NOT EXISTS {name} " in TABLE_DDL[name]


def test_pg_ddl_has_no_sqlite_only_syntax():
    for name in HANDOVER_TABLES:
        ddl = TABLE_DDL_PG[name]
        assert "AUTOINCREMENT" not in ddl, name
        assert "datetime(" not in ddl, name
        assert re.search(r"\bguild_id\s+BIGINT NOT NULL", ddl), name
        assert not re.search(r"\bREAL\b", ddl), f"{name}: REAL は DOUBLE PRECISION にする"


def test_discord_id_columns_are_text():
    """int4 の溢れを避ける（PostgreSQL の INTEGER は 32bit）。"""
    for table, columns in DISCORD_ID_COLUMNS.items():
        for ddl in (TABLE_DDL[table], TABLE_DDL_PG[table]):
            for col in columns:
                m = re.search(rf"^\s*{col}\s+(\w+)", ddl, re.MULTILINE)
                assert m, f"{table}.{col} が無い"
                assert m.group(1) == "TEXT", f"{table}.{col} が {m.group(1)}"


def test_no_column_other_than_guild_id_is_an_integer_id():
    """*_id の列で整数型なのは guild_id だけ（新しい列の入れ忘れも拾う）。"""
    for table in HANDOVER_TABLES:
        for col, typ in re.findall(r"^\s*(\w+_id)\s+(\w+)", TABLE_DDL_PG[table], re.MULTILINE):
            if col == "guild_id":
                assert typ == "BIGINT", table
            else:
                assert typ == "TEXT", f"{table}.{col} が {typ}"


def test_byte_size_is_bigint():
    assert re.search(r"^\s*size\s+BIGINT\b", TABLE_DDL_PG["handover_assets"], re.MULTILINE)


def test_primary_keys_start_with_guild_id():
    for table, pk in PRIMARY_KEYS.items():
        m = re.search(r"PRIMARY KEY \(([^)]*)\)", TABLE_DDL[table])
        assert m, table
        assert tuple(c.strip() for c in m.group(1).split(",")) == pk, table


def test_handover_indexes_start_with_guild_id_and_name_real_columns():
    pattern = re.compile(r"CREATE INDEX IF NOT EXISTS (\w+)\s+ON\s+(\w+)\s*\(([^)]*)\)")
    found = 0
    for _name, table, columns in pattern.findall(INDEX_DDL):
        if table not in HANDOVER_TABLES:
            continue
        found += 1
        cols = [c.strip() for c in columns.split(",")]
        assert cols[0] == "guild_id", table
        for col in cols:
            assert re.search(rf"^\s*{col}\b", TABLE_DDL[table], re.MULTILINE), f"{table}.{col}"
    assert found >= 3


def test_autoincrement_keys_are_registered_in_pk_columns():
    """自動採番の主キーを持つ表は _PK_COLUMNS に載っていること（PG の RETURNING に要る）。

    handover の 9 テーブルは自然キーだけで、自動採番を持たない。自動採番を足したら
    _PK_COLUMNS への登録を求める（既存の表の登録漏れはこの work-item の範囲外）。
    """
    for table in HANDOVER_TABLES:
        m = re.search(r"^\s*(\w+)\s+INTEGER PRIMARY KEY AUTOINCREMENT", TABLE_DDL[table],
                      re.MULTILINE)
        if m:
            assert _PK_COLUMNS.get(table) == m.group(1), table
    for table in HANDOVER_TABLES:
        assert "AUTOINCREMENT" not in TABLE_DDL[table], table
        assert table not in _PK_COLUMNS, table


def _normalize_sql(text: str) -> str:
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("--")]
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def test_manual_migration_file_matches_the_pg_ddl():
    path = os.path.join(BOT_ROOT, "migrations", "024_handover.sql")
    with open(path, encoding="utf-8") as f:
        sql = f.read()
    body = _normalize_sql(sql)
    for table in HANDOVER_TABLES:
        assert _normalize_sql(TABLE_DDL_PG[table]) in body, f"{table} の定義が db.py とずれている"
    for line in INDEX_DDL.splitlines():
        if "handover_" in line:
            assert _normalize_sql(line) in body, line
    assert "VALUES (1, 25)" in sql
    # ロールバックの手順（コメント）が 9 テーブルぶんある
    for table in HANDOVER_TABLES:
        assert f"-- DROP TABLE IF EXISTS {table};" in sql


def test_handover_tables_are_purged_with_the_guild():
    from repositories.guild_repository import purge_target_tables

    assert set(HANDOVER_TABLES) <= set(purge_target_tables())


def test_handover_tables_are_not_exposed_on_the_dashboard():
    """ADR 0016: 外へ出す表はホワイトリスト。handover の表は出さない。"""
    from repositories.table_repository import TABLES

    exposed = {spec.table for spec in TABLES.values()}
    assert not (exposed & set(HANDOVER_TABLES))


# ---------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------
def test_new_db_has_the_nine_tables(tmp_path):
    async def _main():
        db = Database(str(tmp_path / "new.db"))
        await db.connect()
        try:
            assert set(HANDOVER_TABLES) <= await _sqlite_tables(db)
            assert (await db.fetchone("PRAGMA user_version"))[0] == SCHEMA_VERSION
            idx = await db.fetchall("SELECT name FROM sqlite_master WHERE type = 'index'")
            assert "idx_handover_messages_thread" in {r["name"] for r in idx}
        finally:
            await db.close()

    run(_main())


def _make_v24_db(path: str) -> None:
    """v24 の DB を作る（今のスキーマから handover の表を除いたもの + 既存の行）。"""
    conn = sqlite3.connect(path)
    try:
        for name, ddl in TABLE_DDL.items():
            if name in HANDOVER_TABLES:
                continue
            conn.executescript(ddl)
        conn.execute(
            "INSERT INTO members (guild_id, user_id, display_name, joined_at)"
            " VALUES (?, 'u1', 'たろう', '2026-01-01')",
            (G1,),
        )
        conn.execute(
            "INSERT INTO settings (guild_id, setting_key, setting_value) VALUES (?, 'K', 'V')",
            (G1,),
        )
        conn.execute("PRAGMA user_version = 24")
        conn.commit()
    finally:
        conn.close()


def test_v24_db_migrates_without_touching_existing_rows(tmp_path):
    async def _main():
        path = str(tmp_path / "v24.db")
        _make_v24_db(path)
        before_tables = set()
        conn = sqlite3.connect(path)
        try:
            before_tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            members_before = conn.execute("SELECT * FROM members").fetchall()
        finally:
            conn.close()
        assert not (before_tables & set(HANDOVER_TABLES))

        db = Database(path)
        await db.connect()
        try:
            assert (await db.fetchone("PRAGMA user_version"))[0] == SCHEMA_VERSION
            assert set(HANDOVER_TABLES) <= await _sqlite_tables(db)
            for table in HANDOVER_TABLES:
                assert await db.fetchall(f"SELECT * FROM {table}") == []
            members = await db.fetchall("SELECT * FROM members")
            assert [tuple(r) for r in members] == [tuple(r) for r in members_before]
            setting = await db.fetchone("SELECT setting_value FROM settings WHERE guild_id = ?",
                                        (G1,))
            assert setting["setting_value"] == "V"
        finally:
            await db.close()

    run(_main())


def test_v25_step_creates_the_tables_on_its_own_and_is_idempotent(tmp_path):
    """init_schema に頼らず、v25 の段だけで表ができる。2 回流しても行は残る。"""

    async def _main():
        from cogs.handover.repo import HandoverRepo

        path = str(tmp_path / "step.db")
        db = Database(path)
        await db.connect()
        try:
            for table in HANDOVER_TABLES:
                await db.execute(f"DROP TABLE {table}")
            assert not (set(HANDOVER_TABLES) & await _sqlite_tables(db))
            await db._migrate_v25_handover()
            assert set(HANDOVER_TABLES) <= await _sqlite_tables(db)

            repo = HandoverRepo(db, G1)
            await repo.upsert_forum("1600000000000000001")
            await db._migrate_v25_handover()  # 2 回目
            assert [f["channel_id"] for f in await repo.list_forums()] == ["1600000000000000001"]
        finally:
            await db.close()

        # 版を 24 に戻して再接続（起動時の再適用）
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA user_version = 24")
            conn.commit()
        finally:
            conn.close()
        db = Database(path)
        await db.connect()
        try:
            assert (await db.fetchone("PRAGMA user_version"))[0] == SCHEMA_VERSION
            repo = HandoverRepo(db, G1)
            assert [f["channel_id"] for f in await repo.list_forums()] == ["1600000000000000001"]
        finally:
            await db.close()

    run(_main())


# ---------------------------------------------------------------------
# PostgreSQL ライブテスト（CLUB_TEST_PG_DSN がテスト専用 DB を指す場合のみ）
# ---------------------------------------------------------------------
async def _current_db_name(dsn: str) -> str:
    import asyncpg

    con = await asyncpg.connect(dsn)
    try:
        return await con.fetchval("SELECT current_database()")
    finally:
        await con.close()


def _guarded_dsn() -> str:
    """tests/test_db_postgres.py と同じ安全確認（DB 名に test を含むときだけ）。"""
    dsn = os.getenv("CLUB_TEST_PG_DSN")
    if not dsn:
        pytest.skip("CLUB_TEST_PG_DSN 未設定（テスト専用 DB の DSN を指定してください）")
    db_name = run(_current_db_name(dsn))
    if "test" not in db_name.lower():
        pytest.skip(f"安全のためライブテストはテスト専用 DB でのみ実行します（接続先: {db_name}）")
    return dsn


async def _pg_cleanup(db: Database) -> None:
    for table in HANDOVER_TABLES:
        await db.execute(f"DELETE FROM {table} WHERE guild_id IN (?, ?, ?)", (G1, G2, BIG))


def test_pg_live_v24_db_migrates_to_v25():
    dsn = _guarded_dsn()

    async def _main():
        db = Database("./unused.db", database_url=dsn)
        await db.connect()
        try:
            await db.execute(
                "INSERT INTO settings (guild_id, setting_key, setting_value) VALUES (?, ?, ?)"
                " ON CONFLICT (guild_id, setting_key) DO UPDATE"
                " SET setting_value = excluded.setting_value",
                (BIG, "HANDOVER_MIGRATION_PROBE", "残る"),
            )
            # v24 の状態を作る: handover の表を落とし、版を 24 に戻す
            for table in reversed(HANDOVER_TABLES):
                await db.execute(f"DROP TABLE IF EXISTS {table}")
            await db.execute("UPDATE schema_meta SET version = 24 WHERE id = 1")
        finally:
            await db.close()

        # _connect_pg は TABLE_DDL_PG を先に流すので、v25 の段そのものも別に確かめる
        db = Database("./unused.db", database_url=dsn)
        await db.connect()
        try:
            row = await db.fetchone("SELECT version FROM schema_meta WHERE id = 1")
            assert row["version"] == SCHEMA_VERSION
            for table in reversed(HANDOVER_TABLES):
                await db.execute(f"DROP TABLE IF EXISTS {table}")
            await db._migrate_v25_handover()
            await db._migrate_v25_handover()  # 冪等
            await db._executescript(INDEX_DDL)
            rows = await db.fetchall(
                "SELECT table_name FROM information_schema.tables WHERE table_name LIKE ?",
                ("handover_%",),
            )
            assert set(HANDOVER_TABLES) <= {r["table_name"] for r in rows}
            cols = await db.fetchall(
                "SELECT table_name, column_name, data_type FROM information_schema.columns"
                " WHERE table_name LIKE ? AND column_name LIKE ?",
                ("handover_%", "%_id"),
            )
            for r in cols:
                expected = "bigint" if r["column_name"] == "guild_id" else "text"
                assert r["data_type"] == expected, (r["table_name"], r["column_name"])
            kept = await db.fetchone(
                "SELECT setting_value FROM settings WHERE guild_id = ? AND setting_key = ?",
                (BIG, "HANDOVER_MIGRATION_PROBE"),
            )
            assert kept["setting_value"] == "残る"
        finally:
            await db.execute(
                "DELETE FROM settings WHERE guild_id = ? AND setting_key = ?",
                (BIG, "HANDOVER_MIGRATION_PROBE"),
            )
            await db.close()

    run(_main())


def test_pg_live_repo_crud_with_big_snowflakes():
    dsn = _guarded_dsn()

    async def _main():
        from cogs.handover.models import AssetRow, MessageSnap, ThreadSnap
        from cogs.handover.repo import HandoverRepo, monthly_cost_usd

        db = Database("./unused.db", database_url=dsn)
        await db.connect()
        try:
            await _pg_cleanup(db)
            repo, other = HandoverRepo(db, BIG), HandoverRepo(db, G2)
            forum, tag = str(BIG + 1), str(BIG + 2)
            thread, mid = str(BIG + 3), str(BIG + 4)
            await repo.upsert_forum(forum)
            await repo.upsert_forum(forum, enabled=True)
            await repo.set_tag_map(forum, {tag: "テスト翼班"})
            assert await repo.get_tag_map(forum) == {tag: "テスト翼班"}
            assert await repo.team_names() == ["テスト翼班"]
            await repo.mark_forum_synced(forum, "2026-11-01T00:00:00+00:00")

            await repo.upsert_thread(ThreadSnap(
                thread_id=thread, channel_id=forum, title="積層", owner_id=str(BIG + 5),
                tag_ids=(tag,), created_at="2026-05-01T03:00:00+00:00", archived=True,
                last_synced_at=None, deleted_at=None))
            assert (await repo.get_thread(thread)).tag_ids == (tag,)
            assert await repo.list_untagged_threads() == []

            snap = MessageSnap(
                message_id=mid, thread_id=thread, author_id=str(BIG + 5), author_name="太郎",
                content="最初", created_at="2026-05-01T03:00:00+00:00", edited_at=None,
                deleted_at=None, is_starter=True, excluded_reason=None, llm_class=None,
                sticker_count=0)
            assert await repo.upsert_message(snap) == "new"
            await repo.set_llm_class([mid], "chatter")
            await repo.set_excluded_reason(mid, "llm_chatter")
            assert await repo.upsert_message(snap) == "unchanged"
            assert (await repo.get_message(mid)).excluded_reason == "llm_chatter"
            edited = dataclasses.replace(snap, content="直した")
            assert await repo.upsert_message(edited) == "edited"
            got = await repo.get_message(mid)
            assert got.llm_class is None and got.excluded_reason is None
            assert [r["content"] for r in await repo.list_revisions(mid)] == ["最初"]
            await repo.mark_message_deleted(mid, "2026-06-01T00:00:00+00:00")
            assert (await repo.get_message(mid)).content == "直した"

            await repo.upsert_asset(AssetRow(
                asset_id=str(BIG + 6), message_id=mid, source="attachment", filename="a.png",
                content_type="image/png", size=3_000_000_000, sha256="ab" * 32,
                storage_path="x", is_spoiler=False, status="missing", source_url=None,
                missing_reason="download_failed"))
            scoped = await repo.list_image_assets_in_scope(
                [thread], "2026-05-02T00:00:00+09:00", "2026-05-03T00:00:00+09:00")
            assert [a.size for a in scoped] == [3_000_000_000]  # スターターは期間外でも入る
            assert len(await repo.list_missing_assets()) == 1

            doc = await repo.create_doc(team_name="テスト翼班", mode="summary", period_from=None,
                                        period_to=None, created_by=str(BIG + 5),
                                        created_at="2026-11-01T00:00:00+00:00")
            await repo.update_doc(doc, status="delivered", cost_usd=0.25, input_tokens=10)
            await repo.replace_doc_sources(doc, [("S-001", mid)])
            assert await repo.get_doc_source(doc, "S-001") == mid
            assert (await repo.get_doc(doc))["cost_usd"] == 0.25
            assert [d["doc_id"] for d in await repo.list_docs(limit=5)] == [doc]
            assert await monthly_cost_usd(db, 2026, 11) >= 0.25

            await repo.upsert_candidate("おつかれ", 2)
            await repo.decide_term("おつかれ", "active", str(BIG + 5))
            await repo.upsert_candidate("おつかれ", 3)
            assert [t["status"] for t in await repo.list_terms()] == ["active"]
            counts = await repo.status_counts()
            assert counts["messages_deleted"] == 1

            # 別ギルドからは見えない
            assert await other.get_message(mid) is None
            assert await other.get_doc(doc) is None
        finally:
            await _pg_cleanup(db)
            await db.close()

    run(_main())
