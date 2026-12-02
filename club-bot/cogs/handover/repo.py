"""handover の DB アクセス（plan 4.2）。

``HandoverRepo(db, guild_id)`` は guild_id をコンストラクタでだけ受け取り、
すべての SQL に ``guild_id = ?`` を付ける（メソッドは guild_id を引数に取らない。P2）。
別ギルドの行は返さず、書き換えない。ギルドをまたぐのはモジュール関数
``monthly_cost_usd`` だけ（ホスト側の API キーの月の上限。P11）。

SQL は SQLite と PostgreSQL の両方で動く書き方にする（ADR 0006。プレースホルダは ``?``）。
``Database.execute`` は SQLite では呼び出しごとに commit する。複数の文をまとめる
トランザクションは無いので、置き換え（削除してから入れる）の途中で落ちると
半端な状態が残りうる。置き換えは同じ入力で呼び直せば元に戻る形にしてある。
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from cogs.handover.models import AssetRow, MessageSnap, ThreadSnap

# 月の区切りは JST（P11）
_JST = ZoneInfo("Asia/Tokyo")

EXCLUDED_REASONS = frozenset({"emoji_only", "term", "llm_chatter"})
LLM_CLASSES = frozenset({"info", "chatter"})
ASSET_SOURCES = frozenset({"attachment", "embed"})
ASSET_STATUSES = frozenset({"ok", "missing"})
DOC_MODES = frozenset({"summary", "raw"})
DOC_STATUSES = frozenset({"building", "delivered", "verify_failed", "upload_failed", "failed"})
TERM_STATUSES = frozenset({"candidate", "active", "rejected"})

# update_doc で書き換えてよい列（doc_id・guild_id・作成時の情報は変えない）
_DOC_UPDATABLE = frozenset(
    {
        "drive_file_id",
        "drive_link",
        "file_path",
        "status",
        "image_count",
        "source_count",
        "thread_count",
        "input_tokens",
        "output_tokens",
        "cost_usd",
        "failure_detail",
    }
)

_DOC_COLUMNS = (
    "doc_id, team_name, mode, period_from, period_to, created_by, created_at,"
    " drive_file_id, drive_link, file_path, status, image_count, source_count,"
    " thread_count, input_tokens, output_tokens, cost_usd, failure_detail"
)
_THREAD_COLUMNS = (
    "thread_id, channel_id, title, owner_id, tag_ids, created_at, archived,"
    " last_synced_at, deleted_at"
)
_MESSAGE_COLUMNS = (
    "message_id, thread_id, author_id, author_name, content, created_at, edited_at,"
    " deleted_at, is_starter, excluded_reason, llm_class, sticker_count"
)
_ASSET_COLUMNS = (
    "asset_id, message_id, source, filename, content_type, size, sha256, storage_path,"
    " is_spoiler, status, source_url, missing_reason"
)

# IN 句 1 回に渡す値の数（SQLite の古い版の上限 999 より十分小さく）
_IN_CHUNK = 400
# 複数行 INSERT 1 回の行数（4 列 × 200 行 = 800 個のプレースホルダ）
_INSERT_CHUNK = 200


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _row_dict(row: Any) -> dict[str, Any]:
    """aiosqlite.Row / asyncpg.Record を dict にする。"""
    # どちらも keys() と [] を持つので dict() で写せる
    return dict(row)


def _chunks(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _unique_str(values: Iterable[Any]) -> list[str]:
    seen: dict[str, None] = {}
    for v in values:
        seen.setdefault(str(v), None)
    return list(seen)


def _to_utc_iso(value: str | None) -> str | None:
    """期間の境界を、collector が書く created_at（UTC の ISO 8601）と比べられる形にする。"""
    if value is None:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_JST)
    return dt.astimezone(timezone.utc).isoformat()


def _dump_tags(tag_ids: Iterable[Any]) -> str:
    return json.dumps([str(t) for t in tag_ids])


def _load_tags(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        data = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(data, list):
        return ()
    return tuple(str(t) for t in data)


def _thread_from_row(row: Any) -> ThreadSnap:
    return ThreadSnap(
        thread_id=row["thread_id"],
        channel_id=row["channel_id"],
        title=row["title"],
        owner_id=row["owner_id"],
        tag_ids=_load_tags(row["tag_ids"]),
        created_at=row["created_at"],
        archived=bool(row["archived"]),
        last_synced_at=row["last_synced_at"],
        deleted_at=row["deleted_at"],
    )


def _message_from_row(row: Any) -> MessageSnap:
    return MessageSnap(
        message_id=row["message_id"],
        thread_id=row["thread_id"],
        author_id=row["author_id"],
        author_name=row["author_name"],
        content=row["content"],
        created_at=row["created_at"],
        edited_at=row["edited_at"],
        deleted_at=row["deleted_at"],
        is_starter=bool(row["is_starter"]),
        excluded_reason=row["excluded_reason"],
        llm_class=row["llm_class"],
        sticker_count=int(row["sticker_count"] or 0),
    )


def _asset_from_row(row: Any) -> AssetRow:
    return AssetRow(
        asset_id=row["asset_id"],
        message_id=row["message_id"],
        source=row["source"],
        filename=row["filename"],
        content_type=row["content_type"],
        size=int(row["size"] or 0),
        sha256=row["sha256"],
        storage_path=row["storage_path"],
        is_spoiler=bool(row["is_spoiler"]),
        status=row["status"],
        source_url=row["source_url"],
        missing_reason=row["missing_reason"],
    )


def _doc_from_row(row: Any) -> dict[str, Any]:
    doc = _row_dict(row)
    doc["cost_usd"] = float(doc.get("cost_usd") or 0.0)
    return doc


def new_doc_id() -> str:
    """資料 ID（``HD-`` + 16 進 8 桁の乱数。P6）。"""
    return "HD-" + secrets.token_hex(4)


def teams_for_thread(tag_ids: Iterable[str], tag_map: dict[str, str]) -> list[str]:
    """投稿のタグから班名を引く（A4）。

    対応の無いタグは無視し、同じ班は 1 回だけ、順序は tag_ids の順。
    """
    teams: dict[str, None] = {}
    for tag in tag_ids:
        team = tag_map.get(str(tag))
        if team:
            teams.setdefault(team, None)
    return list(teams)


async def monthly_cost_usd(db: Any, year: int, month: int) -> float:
    """その月（JST）に作った資料の概算額の合計。**全ギルドの合計**（P11）。

    失敗した build の行も入る（そこまでに使ったトークンの額を残しているため）。
    created_at にタイムゾーンが無ければ JST と見なす。
    """
    rows = await db.fetchall("SELECT created_at, cost_usd FROM handover_docs WHERE cost_usd > 0")
    total = 0.0
    for row in rows:
        try:
            dt = datetime.fromisoformat(row["created_at"])
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_JST)
        local = dt.astimezone(_JST)
        if local.year == year and local.month == month:
            total += float(row["cost_usd"] or 0.0)
    return total


class HandoverRepo:
    """1 つのギルドに固定した handover の DB アクセス。"""

    def __init__(
        self, db: Any, guild_id: int, *, now: Callable[[], datetime] | None = None
    ) -> None:
        if isinstance(guild_id, bool) or not isinstance(guild_id, int) or guild_id < 0:
            raise ValueError("guild_id は 0 以上の整数")
        self._db = db
        self._guild_id = guild_id
        self._now = now or _utc_now

    @property
    def guild_id(self) -> int:
        return self._guild_id

    def _stamp(self) -> str:
        return self._now().isoformat()

    # ------------------------------------------------------------------
    # フォーラムとタグ
    # ------------------------------------------------------------------
    async def upsert_forum(self, channel_id: str, enabled: bool = True) -> None:
        stamp = self._stamp()
        await self._db.execute(
            "INSERT INTO handover_forums (guild_id, channel_id, enabled, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (guild_id, channel_id) DO UPDATE SET"
            " enabled = excluded.enabled, updated_at = excluded.updated_at",
            (self._guild_id, str(channel_id), 1 if enabled else 0, stamp, stamp),
        )

    async def mark_forum_synced(
        self, channel_id: str, at: str, *, intent_suspect: bool = False
    ) -> None:
        """同期の終わりを記録する（最終同期日時と Intent 無効の疑い。P18）。"""
        await self._db.execute(
            "UPDATE handover_forums SET last_synced_at = ?, intent_suspect = ?, updated_at = ?"
            " WHERE guild_id = ? AND channel_id = ?",
            (at, 1 if intent_suspect else 0, self._stamp(), self._guild_id, str(channel_id)),
        )

    async def list_forums(self, enabled_only: bool = True) -> list[dict]:
        sql = (
            "SELECT channel_id, enabled, intent_suspect, last_synced_at, created_at, updated_at"
            " FROM handover_forums WHERE guild_id = ?"
        )
        if enabled_only:
            sql += " AND enabled = 1"
        sql += " ORDER BY created_at, channel_id"
        rows = await self._db.fetchall(sql, (self._guild_id,))
        out = []
        for row in rows:
            d = _row_dict(row)
            d["enabled"] = bool(d["enabled"])
            d["intent_suspect"] = bool(d["intent_suspect"])
            out.append(d)
        return out

    async def _forum_exists(self, channel_id: str) -> bool:
        row = await self._db.fetchone(
            "SELECT 1 AS x FROM handover_forums WHERE guild_id = ? AND channel_id = ?",
            (self._guild_id, str(channel_id)),
        )
        return row is not None

    async def set_tag_map(self, channel_id: str, mapping: dict[str, str]) -> None:
        """そのフォーラムのタグ対応を ``mapping`` で置き換える。

        このギルドに登録していないフォーラムには書かない（``LookupError``）。
        """
        channel_id = str(channel_id)
        cleaned: dict[str, str] = {}
        for tag_id, team in mapping.items():
            name = str(team).strip()
            if not name:
                raise ValueError("班名が空")
            cleaned[str(tag_id)] = name
        if not await self._forum_exists(channel_id):
            raise LookupError("このサーバーに登録されていないフォーラム")
        await self._db.execute(
            "DELETE FROM handover_tag_map WHERE guild_id = ? AND channel_id = ?",
            (self._guild_id, channel_id),
        )
        for tag_id, team in cleaned.items():
            await self._db.execute(
                "INSERT INTO handover_tag_map (guild_id, channel_id, tag_id, team_name)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT (guild_id, channel_id, tag_id) DO UPDATE SET"
                " team_name = excluded.team_name",
                (self._guild_id, channel_id, tag_id, team),
            )

    async def _tag_maps_by_channel(self) -> dict[str, dict[str, str]]:
        rows = await self._db.fetchall(
            "SELECT channel_id, tag_id, team_name FROM handover_tag_map WHERE guild_id = ?"
            " ORDER BY channel_id, tag_id",
            (self._guild_id,),
        )
        out: dict[str, dict[str, str]] = {}
        for row in rows:
            out.setdefault(row["channel_id"], {})[row["tag_id"]] = row["team_name"]
        return out

    async def get_tag_map(self, channel_id: str | None = None) -> dict[str, str]:
        """tag_id → 班名。channel_id を省くとこのギルドの全フォーラムの合算。"""
        if channel_id is None:
            rows = await self._db.fetchall(
                "SELECT tag_id, team_name FROM handover_tag_map WHERE guild_id = ?"
                " ORDER BY channel_id, tag_id",
                (self._guild_id,),
            )
        else:
            rows = await self._db.fetchall(
                "SELECT tag_id, team_name FROM handover_tag_map"
                " WHERE guild_id = ? AND channel_id = ? ORDER BY tag_id",
                (self._guild_id, str(channel_id)),
            )
        return {row["tag_id"]: row["team_name"] for row in rows}

    async def team_names(self) -> list[str]:
        rows = await self._db.fetchall(
            "SELECT DISTINCT team_name FROM handover_tag_map WHERE guild_id = ?"
            " ORDER BY team_name",
            (self._guild_id,),
        )
        return [row["team_name"] for row in rows]

    # ------------------------------------------------------------------
    # スレッド
    # ------------------------------------------------------------------
    async def upsert_thread(self, snap: ThreadSnap) -> None:
        """投稿を入れる / 更新する。再び見えた投稿は deleted_at を NULL に戻す。

        last_synced_at が None なら、既存の値を残す。
        """
        await self._db.execute(
            f"INSERT INTO handover_threads (guild_id, {_THREAD_COLUMNS})"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (guild_id, thread_id) DO UPDATE SET"
            " channel_id = excluded.channel_id, title = excluded.title,"
            " owner_id = excluded.owner_id, tag_ids = excluded.tag_ids,"
            " created_at = excluded.created_at, archived = excluded.archived,"
            " last_synced_at = COALESCE(excluded.last_synced_at,"
            " handover_threads.last_synced_at),"
            " deleted_at = excluded.deleted_at",
            (
                self._guild_id,
                str(snap.thread_id),
                str(snap.channel_id),
                snap.title,
                str(snap.owner_id),
                _dump_tags(snap.tag_ids),
                snap.created_at,
                1 if snap.archived else 0,
                snap.last_synced_at,
                snap.deleted_at,
            ),
        )

    async def get_thread(self, thread_id: str) -> ThreadSnap | None:
        row = await self._db.fetchone(
            f"SELECT {_THREAD_COLUMNS} FROM handover_threads WHERE guild_id = ? AND thread_id = ?",
            (self._guild_id, str(thread_id)),
        )
        return _thread_from_row(row) if row is not None else None

    async def list_threads(self, include_deleted: bool = True) -> list[ThreadSnap]:
        sql = f"SELECT {_THREAD_COLUMNS} FROM handover_threads WHERE guild_id = ?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += " ORDER BY created_at, thread_id"
        rows = await self._db.fetchall(sql, (self._guild_id,))
        return [_thread_from_row(r) for r in rows]

    async def mark_thread_deleted(self, thread_id: str, at: str) -> None:
        """削除扱いにする（最初に見えなくなった日時を残す）。行と本文は消さない。"""
        await self._db.execute(
            "UPDATE handover_threads SET deleted_at = ?"
            " WHERE guild_id = ? AND thread_id = ? AND deleted_at IS NULL",
            (at, self._guild_id, str(thread_id)),
        )

    async def list_untagged_threads(self) -> list[ThreadSnap]:
        """有効なフォーラムの、削除されていない投稿のうち、どの班にも当たらないもの。

        班の判定はその投稿のフォーラムのタグ対応表で行う（タグはフォーラムごと）。
        """
        enabled = {f["channel_id"] for f in await self.list_forums(enabled_only=True)}
        maps = await self._tag_maps_by_channel()
        out = []
        for thread in await self.list_threads(include_deleted=False):
            if thread.channel_id not in enabled:
                continue
            if not teams_for_thread(thread.tag_ids, maps.get(thread.channel_id, {})):
                out.append(thread)
        return out

    # ------------------------------------------------------------------
    # メッセージ
    # ------------------------------------------------------------------
    async def upsert_message(self, snap: MessageSnap) -> str:
        """メッセージを入れる / 更新する。``'new' | 'edited' | 'unchanged'`` を返す。

        - 新規: 渡された値をそのまま入れる（excluded_reason / llm_class もここでだけ使う）
        - 本文が変わった: 変わる前の本文を revisions に追記してから更新し、
          llm_class と excluded_reason を NULL に戻す（1 段目の当て直しは呼び出し側が
          ``set_excluded_reason`` で行う）
        - 本文が同じ: excluded_reason と llm_class に触れない
        - どちらの更新でも、再び見えたメッセージは deleted_at を NULL に戻す
        """
        _check_reason(snap.excluded_reason)
        _check_llm_class(snap.llm_class)
        message_id = str(snap.message_id)
        cur = await self._db.execute(
            f"INSERT INTO handover_messages (guild_id, {_MESSAGE_COLUMNS})"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (guild_id, message_id) DO NOTHING",
            (
                self._guild_id,
                message_id,
                str(snap.thread_id),
                str(snap.author_id),
                snap.author_name,
                snap.content or "",
                snap.created_at,
                snap.edited_at,
                snap.deleted_at,
                1 if snap.is_starter else 0,
                snap.excluded_reason,
                snap.llm_class,
                int(snap.sticker_count or 0),
            ),
        )
        if getattr(cur, "rowcount", 0) == 1:
            return "new"

        new_content = snap.content or ""
        # 本文の書き換えは「読んだ本文のままなら」の条件付き UPDATE で行い、書き換えた
        # 呼び出しの版だけを残す。同じメッセージへの upsert が重なっても（イベントと
        # スイープ）、同じ編集前の本文が版に 2 回入らず、中間の本文も落ちない。
        # 負けた側は自分の版を消して読み直し、同じ本文なら unchanged、違えばもう一度
        # 編集として扱う。
        for _ in range(8):
            row = await self._db.fetchone(
                "SELECT content FROM handover_messages WHERE guild_id = ? AND message_id = ?",
                (self._guild_id, message_id),
            )
            if row is None:  # 直前に消された（データ削除と重なった）。次の同期で入る
                return "unchanged"
            old_content = row["content"]
            if old_content == new_content:
                break
            # 先に版を追記する（更新の後に落ちても編集前の本文を失わない。plan 4.2）
            rev = await self._append_revision(message_id, old_content)
            cur = await self._db.execute(
                "UPDATE handover_messages SET content = ?, author_name = ?, edited_at = ?,"
                " sticker_count = ?, deleted_at = NULL, excluded_reason = NULL,"
                " llm_class = NULL"
                " WHERE guild_id = ? AND message_id = ? AND content = ?",
                (new_content, snap.author_name, snap.edited_at, int(snap.sticker_count or 0),
                 self._guild_id, message_id, old_content),
            )
            if getattr(cur, "rowcount", 0) == 1:
                return "edited"
            # 他の更新に先を越された。この呼び出しで足した版を取り消して読み直す
            await self._db.execute(
                "DELETE FROM handover_message_revisions"
                " WHERE guild_id = ? AND message_id = ? AND rev = ?",
                (self._guild_id, message_id, rev),
            )
        else:
            raise RuntimeError("メッセージの更新が他の更新と重なり続けた")

        await self._db.execute(
            "UPDATE handover_messages SET author_name = ?, edited_at = ?, sticker_count = ?,"
            " deleted_at = NULL"
            " WHERE guild_id = ? AND message_id = ?",
            (snap.author_name, snap.edited_at, int(snap.sticker_count or 0),
             self._guild_id, message_id),
        )
        return "unchanged"

    async def _append_revision(self, message_id: str, content: str) -> int:
        """編集前の本文を次の版番号で残し、その番号を返す（番号が重なったら取り直す）。"""
        for _ in range(5):
            row = await self._db.fetchone(
                "SELECT MAX(rev) AS n FROM handover_message_revisions"
                " WHERE guild_id = ? AND message_id = ?",
                (self._guild_id, message_id),
            )
            rev = int(row["n"] or 0) + 1 if row is not None else 1
            cur = await self._db.execute(
                "INSERT INTO handover_message_revisions"
                " (guild_id, message_id, rev, content, captured_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (guild_id, message_id, rev) DO NOTHING",
                (self._guild_id, message_id, rev, content, self._stamp()),
            )
            if getattr(cur, "rowcount", 0) == 1:
                return rev
        raise RuntimeError("編集履歴の版番号の採番に失敗した")

    async def get_message(self, message_id: str) -> MessageSnap | None:
        row = await self._db.fetchone(
            f"SELECT {_MESSAGE_COLUMNS} FROM handover_messages"
            " WHERE guild_id = ? AND message_id = ?",
            (self._guild_id, str(message_id)),
        )
        return _message_from_row(row) if row is not None else None

    async def list_messages(self, thread_id: str) -> list[MessageSnap]:
        """その投稿のメッセージ（削除済みを含む）を古い順に。"""
        rows = await self._db.fetchall(
            f"SELECT {_MESSAGE_COLUMNS} FROM handover_messages"
            " WHERE guild_id = ? AND thread_id = ? ORDER BY created_at, message_id",
            (self._guild_id, str(thread_id)),
        )
        return [_message_from_row(r) for r in rows]

    async def mark_message_deleted(self, message_id: str, at: str) -> None:
        """削除扱いにする（deleted_at だけ。本文は残す）。"""
        await self._db.execute(
            "UPDATE handover_messages SET deleted_at = ?"
            " WHERE guild_id = ? AND message_id = ? AND deleted_at IS NULL",
            (at, self._guild_id, str(message_id)),
        )

    async def set_excluded_reason(self, message_id: str, reason: str | None) -> None:
        _check_reason(reason)
        await self._db.execute(
            "UPDATE handover_messages SET excluded_reason = ? WHERE guild_id = ? AND message_id = ?",
            (reason, self._guild_id, str(message_id)),
        )

    async def set_llm_class(self, message_ids: Iterable[str], cls: str | None) -> None:
        _check_llm_class(cls)
        ids = _unique_str(message_ids)
        for chunk in _chunks(ids, _IN_CHUNK):
            marks = ", ".join("?" for _ in chunk)
            await self._db.execute(
                "UPDATE handover_messages SET llm_class = ?"
                f" WHERE guild_id = ? AND message_id IN ({marks})",
                (cls, self._guild_id, *chunk),
            )

    async def list_revisions(self, message_id: str) -> list[dict]:
        rows = await self._db.fetchall(
            "SELECT rev, content, captured_at FROM handover_message_revisions"
            " WHERE guild_id = ? AND message_id = ? ORDER BY rev",
            (self._guild_id, str(message_id)),
        )
        return [_row_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 添付
    # ------------------------------------------------------------------
    async def upsert_asset(self, row: AssetRow) -> None:
        if row.source not in ASSET_SOURCES:
            raise ValueError(f"不明な source: {row.source!r}")
        if row.status not in ASSET_STATUSES:
            raise ValueError(f"不明な status: {row.status!r}")
        await self._db.execute(
            f"INSERT INTO handover_assets (guild_id, {_ASSET_COLUMNS})"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (guild_id, asset_id) DO UPDATE SET"
            " message_id = excluded.message_id, source = excluded.source,"
            " filename = excluded.filename, content_type = excluded.content_type,"
            " size = excluded.size, sha256 = excluded.sha256,"
            " storage_path = excluded.storage_path, is_spoiler = excluded.is_spoiler,"
            " status = excluded.status, source_url = excluded.source_url,"
            " missing_reason = excluded.missing_reason",
            (
                self._guild_id,
                str(row.asset_id),
                str(row.message_id),
                row.source,
                row.filename,
                row.content_type,
                int(row.size or 0),
                row.sha256,
                row.storage_path,
                1 if row.is_spoiler else 0,
                row.status,
                row.source_url,
                row.missing_reason,
            ),
        )

    async def list_assets(self, message_ids: Iterable[str]) -> list[AssetRow]:
        ids = _unique_str(message_ids)
        out: list[AssetRow] = []
        for chunk in _chunks(ids, _IN_CHUNK):
            marks = ", ".join("?" for _ in chunk)
            rows = await self._db.fetchall(
                f"SELECT {_ASSET_COLUMNS} FROM handover_assets"
                f" WHERE guild_id = ? AND message_id IN ({marks})"
                " ORDER BY message_id, asset_id",
                (self._guild_id, *chunk),
            )
            out.extend(_asset_from_row(r) for r in rows)
        return out

    async def list_missing_assets(self) -> list[AssetRow]:
        rows = await self._db.fetchall(
            f"SELECT {_ASSET_COLUMNS} FROM handover_assets"
            " WHERE guild_id = ? AND status = 'missing' ORDER BY message_id, asset_id",
            (self._guild_id,),
        )
        return [_asset_from_row(r) for r in rows]

    async def delete_assets_not_in(self, message_id: str, keep_asset_ids: Iterable[str]) -> int:
        """そのメッセージの添付の行のうち、``keep_asset_ids`` に無いものを消す。消した行数を返す。

        編集で外れた添付・埋め込みの行を消すため（collector がメッセージ全体を見たときに
        呼ぶ）。実体のファイルには触れない。このギルドのそのメッセージの行だけが対象。
        """
        keep = set(_unique_str(keep_asset_ids))
        rows = await self._db.fetchall(
            "SELECT asset_id FROM handover_assets WHERE guild_id = ? AND message_id = ?",
            (self._guild_id, str(message_id)),
        )
        stale = sorted({row["asset_id"] for row in rows} - keep)
        deleted = 0
        for chunk in _chunks(stale, _IN_CHUNK):
            marks = ", ".join("?" for _ in chunk)
            cur = await self._db.execute(
                "DELETE FROM handover_assets"
                f" WHERE guild_id = ? AND message_id = ? AND asset_id IN ({marks})",
                (self._guild_id, str(message_id), *chunk),
            )
            deleted += max(0, int(getattr(cur, "rowcount", 0) or 0))
        return deleted

    async def list_image_assets_in_scope(
        self, thread_ids: Iterable[str], since_iso: str | None, until_iso: str | None
    ) -> list[AssetRow]:
        """その投稿群の画像の全行（verifier の期待値。plan 4.9）。

        対象のメッセージは「期間内のもの」と「スターター」（期間外でも載せる。P12）。
        status が missing の行、除外したメッセージ・削除済みのメッセージの行も含む。
        pipeline の選別を通さず、1 本の SQL で引く。

        期間は ``since_iso <= created_at < until_iso``（until は含まない。JST の日付の
        両端を含めるには、呼び出し側が終わりの日の翌日 0 時を渡す）。どちらも None なら
        その側を絞らない。タイムゾーンの無い値は JST と見なし、UTC に直して比べる。
        """
        ids = _unique_str(thread_ids)
        if not ids:
            return []
        since = _to_utc_iso(since_iso)
        until = _to_utc_iso(until_iso)
        marks = ", ".join("?" for _ in ids)
        params: list[Any] = [self._guild_id, *ids]
        period = ""
        if since is not None:
            period += " AND m.created_at >= ?"
            params.append(since)
        if until is not None:
            period += " AND m.created_at < ?"
            params.append(until)
        scope = f" AND (m.is_starter = 1 OR (1 = 1{period}))" if period else ""
        cols = ", ".join(f"a.{c.strip()}" for c in _ASSET_COLUMNS.split(","))
        rows = await self._db.fetchall(
            f"SELECT {cols} FROM handover_assets a"
            " JOIN handover_messages m"
            "   ON m.guild_id = a.guild_id AND m.message_id = a.message_id"
            f" WHERE a.guild_id = ? AND m.thread_id IN ({marks})"
            "   AND (a.source = 'embed' OR LOWER(COALESCE(a.content_type, '')) LIKE 'image/%')"
            f"{scope}"
            " ORDER BY m.thread_id, m.created_at, m.message_id, a.asset_id",
            tuple(params),
        )
        return [_asset_from_row(r) for r in rows]

    # ------------------------------------------------------------------
    # 資料
    # ------------------------------------------------------------------
    async def create_doc(
        self,
        *,
        team_name: str,
        mode: str,
        period_from: str | None,
        period_to: str | None,
        created_by: str,
        created_at: str,
    ) -> str:
        """``status = 'building'`` の行を作り、資料 ID を返す。"""
        if mode not in DOC_MODES:
            raise ValueError(f"不明な mode: {mode!r}")
        for _ in range(8):
            doc_id = new_doc_id()
            cur = await self._db.execute(
                "INSERT INTO handover_docs (guild_id, doc_id, team_name, mode, period_from,"
                " period_to, created_by, created_at, status)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'building')"
                " ON CONFLICT (guild_id, doc_id) DO NOTHING",
                (self._guild_id, doc_id, team_name, mode, period_from, period_to,
                 str(created_by), created_at),
            )
            if getattr(cur, "rowcount", 0) == 1:
                return doc_id
        raise RuntimeError("資料 ID の採番に失敗した")

    async def update_doc(self, doc_id: str, **fields: Any) -> None:
        if not fields:
            return
        unknown = set(fields) - _DOC_UPDATABLE
        if unknown:
            raise ValueError(f"更新できない列: {sorted(unknown)}")
        if "status" in fields and fields["status"] not in DOC_STATUSES:
            raise ValueError(f"不明な status: {fields['status']!r}")
        names = sorted(fields)
        sets = ", ".join(f"{name} = ?" for name in names)
        await self._db.execute(
            f"UPDATE handover_docs SET {sets} WHERE guild_id = ? AND doc_id = ?",
            (*(fields[n] for n in names), self._guild_id, str(doc_id)),
        )

    async def get_doc(self, doc_id: str) -> dict | None:
        row = await self._db.fetchone(
            f"SELECT {_DOC_COLUMNS} FROM handover_docs WHERE guild_id = ? AND doc_id = ?",
            (self._guild_id, str(doc_id)),
        )
        return _doc_from_row(row) if row is not None else None

    async def list_docs(self, team_name: str | None = None, limit: int = 25) -> list[dict]:
        sql = f"SELECT {_DOC_COLUMNS} FROM handover_docs WHERE guild_id = ?"
        params: list[Any] = [self._guild_id]
        if team_name is not None:
            sql += " AND team_name = ?"
            params.append(team_name)
        sql += " ORDER BY created_at DESC, doc_id LIMIT ?"
        params.append(max(0, int(limit)))
        rows = await self._db.fetchall(sql, tuple(params))
        return [_doc_from_row(r) for r in rows]

    async def replace_doc_sources(self, doc_id: str, pairs: list[tuple[str, str]]) -> None:
        """資料の出典 ID → メッセージの対応を置き換える。

        このギルドに無い資料には書かない（``LookupError``）。
        """
        doc_id = str(doc_id)
        if await self.get_doc(doc_id) is None:
            raise LookupError("このサーバーに無い資料")
        await self._db.execute(
            "DELETE FROM handover_doc_sources WHERE guild_id = ? AND doc_id = ?",
            (self._guild_id, doc_id),
        )
        unique: dict[str, str] = {}
        for source_id, message_id in pairs:
            unique[str(source_id)] = str(message_id)
        items = list(unique.items())
        for i in range(0, len(items), _INSERT_CHUNK):
            chunk = items[i : i + _INSERT_CHUNK]
            values = ", ".join("(?, ?, ?, ?)" for _ in chunk)
            params: list[Any] = []
            for source_id, message_id in chunk:
                params += [self._guild_id, doc_id, source_id, message_id]
            await self._db.execute(
                "INSERT INTO handover_doc_sources (guild_id, doc_id, source_id, message_id)"
                f" VALUES {values}",
                tuple(params),
            )

    async def get_doc_source(self, doc_id: str, source_id: str) -> str | None:
        row = await self._db.fetchone(
            "SELECT message_id FROM handover_doc_sources"
            " WHERE guild_id = ? AND doc_id = ? AND source_id = ?",
            (self._guild_id, str(doc_id), str(source_id)),
        )
        return row["message_id"] if row is not None else None

    # ------------------------------------------------------------------
    # 定型語
    # ------------------------------------------------------------------
    async def list_terms(self, status: str | None = None) -> list[dict]:
        sql = (
            "SELECT term, status, hit_count, decided_by, decided_at"
            " FROM handover_chatter_terms WHERE guild_id = ?"
        )
        params: list[Any] = [self._guild_id]
        if status is not None:
            if status not in TERM_STATUSES:
                raise ValueError(f"不明な status: {status!r}")
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY hit_count DESC, term"
        rows = await self._db.fetchall(sql, tuple(params))
        return [_row_dict(r) for r in rows]

    async def upsert_candidate(self, term: str, hit_count: int) -> None:
        """候補を入れる / 出現回数を更新する。rejected と active の行は状態を変えない。"""
        term = _check_term(term)
        await self._db.execute(
            "INSERT INTO handover_chatter_terms (guild_id, term, status, hit_count)"
            " VALUES (?, ?, 'candidate', ?)"
            " ON CONFLICT (guild_id, term) DO UPDATE SET hit_count = excluded.hit_count",
            (self._guild_id, term, int(hit_count)),
        )

    async def decide_term(self, term: str, status: str, decided_by: str) -> None:
        """語の状態を決める（候補に無い語は新しく入れる）。"""
        term = _check_term(term)
        if status not in TERM_STATUSES:
            raise ValueError(f"不明な status: {status!r}")
        stamp = self._stamp()
        await self._db.execute(
            "INSERT INTO handover_chatter_terms"
            " (guild_id, term, status, hit_count, decided_by, decided_at)"
            " VALUES (?, ?, ?, 0, ?, ?)"
            " ON CONFLICT (guild_id, term) DO UPDATE SET status = excluded.status,"
            " decided_by = excluded.decided_by, decided_at = excluded.decided_at",
            (self._guild_id, term, status, str(decided_by), stamp),
        )

    async def remove_term(self, term: str) -> None:
        await self._db.execute(
            "DELETE FROM handover_chatter_terms WHERE guild_id = ? AND term = ?",
            (self._guild_id, str(term)),
        )

    # ------------------------------------------------------------------
    # 集計
    # ------------------------------------------------------------------
    async def status_counts(self) -> dict:
        """/handover status 用の件数（このギルドだけ）。"""
        g = (self._guild_id,)

        async def scalar(sql: str) -> Any:
            row = await self._db.fetchone(sql, g)
            return row["n"] if row is not None else None

        excluded_rows = await self._db.fetchall(
            "SELECT excluded_reason, COUNT(*) AS n FROM handover_messages"
            " WHERE guild_id = ? AND excluded_reason IS NOT NULL AND deleted_at IS NULL"
            " GROUP BY excluded_reason",
            g,
        )
        last_forum = await scalar(
            "SELECT MAX(last_synced_at) AS n FROM handover_forums WHERE guild_id = ?"
        )
        return {
            "forums": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_forums WHERE guild_id = ? AND enabled = 1"
            ) or 0),
            "threads": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_threads"
                " WHERE guild_id = ? AND deleted_at IS NULL"
            ) or 0),
            "threads_deleted": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_threads"
                " WHERE guild_id = ? AND deleted_at IS NOT NULL"
            ) or 0),
            "messages": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_messages"
                " WHERE guild_id = ? AND deleted_at IS NULL"
            ) or 0),
            "messages_deleted": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_messages"
                " WHERE guild_id = ? AND deleted_at IS NOT NULL"
            ) or 0),
            "excluded": {r["excluded_reason"]: int(r["n"]) for r in excluded_rows},
            "assets": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_assets WHERE guild_id = ?"
            ) or 0),
            "missing_assets": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_assets"
                " WHERE guild_id = ? AND status = 'missing'"
            ) or 0),
            "untagged_threads": len(await self.list_untagged_threads()),
            "docs": int(await scalar(
                "SELECT COUNT(*) AS n FROM handover_docs WHERE guild_id = ?"
            ) or 0),
            "last_synced_at": last_forum,
        }


def _check_reason(reason: str | None) -> None:
    if reason is not None and reason not in EXCLUDED_REASONS:
        raise ValueError(f"不明な excluded_reason: {reason!r}")


def _check_llm_class(cls: str | None) -> None:
    if cls is not None and cls not in LLM_CLASSES:
        raise ValueError(f"不明な llm_class: {cls!r}")


def _check_term(term: str) -> str:
    text = str(term).strip()
    if not text:
        raise ValueError("定型語が空")
    return text
