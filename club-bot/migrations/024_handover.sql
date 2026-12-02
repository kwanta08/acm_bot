-- =====================================================================
-- 024_handover.sql
--
-- 引き継ぎ資料（handover）の 9 テーブルを追加する（スキーマバージョン 25）。
--
-- 背景:
--   フォーラムの投稿（本文・添付画像）を集めて Word の引き継ぎ資料を作る機能
--   （docs/handover-spec.md）。収集したメッセージのスナップショット・編集履歴・
--   添付の所在・生成した資料の履歴・出典 ID の逆引き・雑談の定型語を DB に持つ。
--
-- 設計:
--   - 9 テーブルすべてに guild_id を持たせ、主キーとインデックスは guild_id 先頭
--     （仕様の表で guild_id の無い handover_message_revisions /
--     handover_doc_sources にも足した。ADR 0010）。データ削除（purge_guild）は
--     TABLE_DDL から対象を導出するので、自動で対象に入る
--   - guild_id 以外の Discord の ID は TEXT（PostgreSQL の INTEGER は int4）
--   - 自動採番の主キーは無い（どれも自然キー）
--   - RLS・acm スキーマは作らない（既存のテナント分離の方式に乗せる）
--
-- 後方互換:
--   **追加されるのは空のテーブル 9 つとそのインデックスだけで、既存のテーブルと
--   行には一切触れない。** 機能フラグ HANDOVER_ENABLED が無効でも作る。
--
-- 適用方法:
--   通常は bot / dashboard 起動時に utils/db.py の _migrate_v25_handover() が
--   自動適用する（SQLite / PostgreSQL 共通）。本ファイルは PostgreSQL で手動適用
--   する場合・レビュー用の参照定義（内容は utils/db.py の TABLE_DDL_PG と同じ。
--   tests/test_handover_migration.py が一致を検査する）。
--
--   psql "$DATABASE_URL" -f migrations/024_handover.sql
--
-- 注意:
--   - 適用前に pg_dump -Fc を取ること（docs/OPERATION.md §6）
--   - 手動適用後は bot を再起動して接続プールを作り直すこと（migrations/005 と同じ注意点）
--
-- 冪等性:
--   CREATE TABLE / CREATE INDEX IF NOT EXISTS のため繰り返し実行しても安全。
-- =====================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS handover_forums (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    channel_id     TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    intent_suspect INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS handover_tag_map (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    channel_id TEXT NOT NULL,
    tag_id     TEXT NOT NULL,
    team_name  TEXT NOT NULL,
    PRIMARY KEY (guild_id, channel_id, tag_id)
);

CREATE TABLE IF NOT EXISTS handover_threads (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    thread_id      TEXT NOT NULL,
    channel_id     TEXT NOT NULL,
    title          TEXT NOT NULL,
    owner_id       TEXT NOT NULL,
    tag_ids        TEXT NOT NULL DEFAULT '[]',
    created_at     TEXT NOT NULL,
    archived       INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT,
    deleted_at     TEXT,
    PRIMARY KEY (guild_id, thread_id)
);

CREATE TABLE IF NOT EXISTS handover_messages (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    message_id      TEXT NOT NULL,
    thread_id       TEXT NOT NULL,
    author_id       TEXT NOT NULL,
    author_name     TEXT NOT NULL,
    content         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    edited_at       TEXT,
    deleted_at      TEXT,
    is_starter      INTEGER NOT NULL DEFAULT 0,
    excluded_reason TEXT,
    llm_class       TEXT,
    sticker_count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, message_id)
);

CREATE TABLE IF NOT EXISTS handover_message_revisions (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    message_id  TEXT NOT NULL,
    rev         INTEGER NOT NULL,
    content     TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, message_id, rev)
);

CREATE TABLE IF NOT EXISTS handover_assets (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    asset_id       TEXT NOT NULL,
    message_id     TEXT NOT NULL,
    source         TEXT NOT NULL,
    filename       TEXT NOT NULL,
    content_type   TEXT,
    size           BIGINT NOT NULL DEFAULT 0,
    sha256         TEXT,
    storage_path   TEXT,
    is_spoiler     INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'ok',
    source_url     TEXT,
    missing_reason TEXT,
    PRIMARY KEY (guild_id, asset_id)
);

CREATE TABLE IF NOT EXISTS handover_docs (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    doc_id         TEXT NOT NULL,
    team_name      TEXT NOT NULL,
    mode           TEXT NOT NULL,
    period_from    TEXT,
    period_to      TEXT,
    created_by     TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    drive_file_id  TEXT,
    drive_link     TEXT,
    file_path      TEXT,
    status         TEXT NOT NULL DEFAULT 'building',
    image_count    INTEGER NOT NULL DEFAULT 0,
    source_count   INTEGER NOT NULL DEFAULT 0,
    thread_count   INTEGER NOT NULL DEFAULT 0,
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_usd       DOUBLE PRECISION NOT NULL DEFAULT 0,
    failure_detail TEXT,
    PRIMARY KEY (guild_id, doc_id)
);

CREATE TABLE IF NOT EXISTS handover_doc_sources (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    doc_id     TEXT NOT NULL,
    source_id  TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (guild_id, doc_id, source_id)
);

CREATE TABLE IF NOT EXISTS handover_chatter_terms (
    guild_id BIGINT NOT NULL CHECK (guild_id >= 0),
    term       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'candidate',
    hit_count  INTEGER NOT NULL DEFAULT 0,
    decided_by TEXT,
    decided_at TEXT,
    PRIMARY KEY (guild_id, term)
);

CREATE INDEX IF NOT EXISTS idx_handover_threads_channel ON handover_threads(guild_id, channel_id);
CREATE INDEX IF NOT EXISTS idx_handover_messages_thread ON handover_messages(guild_id, thread_id, created_at);
CREATE INDEX IF NOT EXISTS idx_handover_assets_message ON handover_assets(guild_id, message_id);
CREATE INDEX IF NOT EXISTS idx_handover_docs_team ON handover_docs(guild_id, team_name, created_at);

-- スキーマバージョンを 25 へ
INSERT INTO schema_meta (id, version) VALUES (1, 25)
    ON CONFLICT (id) DO UPDATE SET version = EXCLUDED.version;

COMMIT;

-- =====================================================================
-- 適用後の確認
-- =====================================================================
-- SELECT table_name FROM information_schema.tables
--  WHERE table_name LIKE 'handover\_%' ORDER BY table_name;   -- 9 行
-- SELECT version FROM schema_meta WHERE id = 1;                -- 25

-- =====================================================================
-- ロールバック（手動。既存のデータには影響しない。handover のデータは消える）
-- =====================================================================
-- BEGIN;
-- DROP TABLE IF EXISTS handover_chatter_terms;
-- DROP TABLE IF EXISTS handover_doc_sources;
-- DROP TABLE IF EXISTS handover_docs;
-- DROP TABLE IF EXISTS handover_assets;
-- DROP TABLE IF EXISTS handover_message_revisions;
-- DROP TABLE IF EXISTS handover_messages;
-- DROP TABLE IF EXISTS handover_threads;
-- DROP TABLE IF EXISTS handover_tag_map;
-- DROP TABLE IF EXISTS handover_forums;
-- UPDATE schema_meta SET version = 24 WHERE id = 1;
-- COMMIT;
--   保存した添付の実体（HANDOVER_STORAGE_DIR の下）は DB とは別に残るので、
--   不要なら手で消す。SQLite では DROP の後に PRAGMA user_version = 24
