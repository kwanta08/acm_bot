"""フォーラムの収集（F1・F2）。イベントの受信、全件スイープ、添付のダウンロード。

- ``sync_forum``: 1 つのフォーラムのアクティブとアーカイブ済みの全投稿を読み、
  スターターと全返信を古い順に DB へ入れ、添付の実体をストレージへ保存する。
  夜間スイープと build の「収集」の段（P20）が呼ぶ
- ``handle_thread_create`` / ``handle_message`` / ``handle_raw_message_edit``:
  イベントでの即時保存。登録していないフォーラム、DM、別ギルドのものは、DB にも
  ファイルにも何も書かずに捨てる

**削除の判定は、読み切れたときだけ**（plan 4.11）。メッセージに ``deleted_at`` を
立てるのは、そのスレッドの履歴を例外なく最後まで読み、DB にあるのに今回見えなかった
ものだけ。スレッドに立てるのは、フォーラムのアーカイブ済みの一覧を例外なく取り切り、
DB にあるのに今回見えなかったものだけ。Intent 無効の疑い（P18）で止めた同期では
何も書かない。

discord のオブジェクトからは plan 4.11 に挙げた属性だけを読む（テストの疑似
オブジェクトがそれだけを持つため）。``AssetStore`` の同期 I/O は
``asyncio.to_thread`` で呼ぶ（イベントループを止めない）。ログには本文を出さない。

標準ライブラリと discord.py と軽いモジュールだけを import する（aiohttp は
既定の ``fetch_url`` の中で読む）。
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import discord

from cogs.handover import chatter
from cogs.handover.models import AssetRow, MessageSnap, ThreadSnap
from cogs.handover.repo import HandoverRepo
from cogs.handover.settings import KEY_CHATTER_MAX_LEN, HandoverSettings
from cogs.handover.storage import AssetStore

log = logging.getLogger(__name__)

#: 添付の読み込みを試す回数（仕様 6 章「最大 3 回」。2 回目からは fetch_message で取り直す）
MAX_ATTACHMENT_ATTEMPTS = 3
#: 埋め込み画像の取得を試す回数
MAX_EMBED_ATTEMPTS = 3

#: Intent 無効の疑い（P18）：添付・埋め込み・スタンプが無いのに本文が空のメッセージが
#: この件数以上あり、かつ全体に占める割合がこれを超える
INTENT_SUSPECT_MIN_EMPTY = 20
INTENT_SUSPECT_RATIO = 0.5

#: 埋め込み画像を取りに行ってよいホスト（P16。Discord の画像プロキシと CDN だけ）
ALLOWED_EMBED_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
_IMAGES_EXT_HOST = re.compile(r"images-ext-[0-9a-z]+\.discordapp\.net")

_EXT_RE = re.compile(r"[a-z0-9]{1,10}")
_FILENAME_MAX = 200

#: スイープで読むメッセージの種類（システムメッセージは読まない）
_CONTENT_TYPES = frozenset({discord.MessageType.default, discord.MessageType.reply})

DEFAULT_MAX_ASSET_BYTES = HandoverSettings().max_asset_bytes

#: 削除の判定の境目を同期の開始からさかのぼらせる幅（VPS と Discord の時計のずれの
#: 余裕）。境目の直前に作られた行の削除の検出は、次の同期に回るだけ
DELETE_CUTOFF_MARGIN = timedelta(minutes=10)

FetchUrl = Callable[[str], Awaitable[bytes]]


class AssetTooLarge(Exception):
    """取得したデータが上限（``HANDOVER_MAX_ASSET_BYTES``）を超えた。"""


class FetchRejected(Exception):
    """P16 の条件に合わない URL（ホスト・スキーム）。取りに行かない。"""


# ---------------------------------------------------------------------------
# 結果
# ---------------------------------------------------------------------------


@dataclass
class SyncReport:
    forum_id: str
    threads_synced: int = 0
    messages_seen: int = 0
    #: {'thread_id', 'title', 'reason'}。アーカイブ済みの一覧が取れなかったときは
    #: thread_id にフォーラムの ID を入れた 1 行を足す（取れなかった投稿を特定できないため）
    failed_threads: list[dict] = field(default_factory=list)
    missing_assets: int = 0
    intent_suspect: bool = False


@dataclass
class _Stage1:
    terms: set[str]
    max_len: int | None


@dataclass
class _ThreadRead:
    thread: Any
    messages: list[Any]
    complete: bool
    reason: str | None = None


# ---------------------------------------------------------------------------
# 小物
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    """UTC の ISO 8601（repo の期間の比較がこの形を前提にしている）。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _deletable(created_at: str | None, cutoff: datetime) -> bool:
    """この同期で削除扱いにしてよい行か（Discord で作られたのが境目より前）。

    同期の開始より後に作られた行は、一覧や履歴を読んだ後に入ったかもしれないので、
    その同期では決して削除扱いにしない（次の同期が判定する）。作られた日時が
    読めない行も削除扱いにしない。
    """
    created = _parse_iso(created_at)
    return created is not None and created < cutoff


def _newer(stored_edited_at: str | None, copy_edited_at: str | None) -> bool:
    """DB の行の編集が、同期の写しの編集より新しいか。"""
    stored = _parse_iso(stored_edited_at)
    if stored is None:
        return False
    copy = _parse_iso(copy_edited_at)
    return copy is None or stored > copy


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, discord.Forbidden):
        return "forbidden"
    if isinstance(exc, discord.NotFound):
        return "not_found"
    if isinstance(exc, discord.HTTPException):
        return "http_error"
    return "error"


def is_allowed_embed_url(url: str | None) -> bool:
    """P16：https で、ホストが Discord の画像プロキシ / CDN のときだけ True。"""
    if not url:
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower()
    return host in ALLOWED_EMBED_HOSTS or bool(_IMAGES_EXT_HOST.fullmatch(host))


def _clean_filename(name: str | None, fallback: str) -> str:
    text = (name or "").replace("\\", "/").split("/")[-1]
    text = "".join(ch for ch in text if ch.isprintable()).strip()
    if not text or text in (".", ".."):
        text = fallback
    return text[:_FILENAME_MAX]


def _ext_of(filename: str, content_type: str | None) -> str:
    suffix = PurePosixPath(filename).suffix.lower().lstrip(".")
    if _EXT_RE.fullmatch(suffix):
        return suffix
    if content_type:
        guessed = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if guessed:
            ext = guessed.lower().lstrip(".")
            if _EXT_RE.fullmatch(ext):
                return ext
    return "bin"


def _embed_media(embed: Any) -> Any | None:
    """埋め込みの画像。``image`` を優先し、無いときだけ ``thumbnail``（plan 9 節）。"""
    for name in ("image", "thumbnail"):
        media = getattr(embed, name, None)
        if media is None:
            continue
        if getattr(media, "proxy_url", None) or getattr(media, "url", None):
            return media
    return None


def _embed_filename(media: Any, index: int) -> str:
    raw = getattr(media, "url", None) or getattr(media, "proxy_url", None) or ""
    try:
        path = unquote(urlsplit(raw).path)
    except ValueError:
        path = ""
    return _clean_filename(PurePosixPath(path).name, f"embed_{index}")


def _is_blank(message: Any) -> bool:
    """本文が空で、添付・埋め込み・スタンプも無い（P18 で数えるもの）。"""
    return (
        not (message.content or "")
        and not list(message.attachments or [])
        and not list(message.embeds or [])
        and not list(message.stickers or [])
    )


def _is_content_message(message: Any) -> bool:
    kind = getattr(message, "type", None)
    return kind is None or kind in _CONTENT_TYPES


def _thread_snap(thread: Any, *, synced_at: str | None) -> ThreadSnap:
    created = getattr(thread, "created_at", None) or discord.utils.snowflake_time(int(thread.id))
    return ThreadSnap(
        thread_id=str(thread.id),
        channel_id=str(thread.parent_id),
        title=str(thread.name or ""),
        owner_id=str(thread.owner_id or ""),
        tag_ids=tuple(str(t.id) for t in (thread.applied_tags or [])),
        created_at=_iso(created) or "",
        archived=bool(thread.archived),
        last_synced_at=synced_at,
        deleted_at=None,
    )


async def fetch_proxy_image(url: str, *, max_bytes: int = DEFAULT_MAX_ASSET_BYTES,
                            timeout_seconds: float = 30.0) -> bytes:
    """既定の ``fetch_url``（P16）。aiohttp で Discord の画像プロキシから読む。

    https 以外のスキームと、許可したホスト以外を拒否する。リダイレクトは追わない
    （3xx は失敗）。``max_bytes`` を超えたら読み込みを打ち切って ``AssetTooLarge``。
    """
    if not is_allowed_embed_url(url):
        raise FetchRejected("url is not a Discord image proxy url")
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.get(url, allow_redirects=False) as resp,
    ):
        if resp.status != 200:
            raise FetchRejected(f"unexpected status {resp.status}")
        if resp.content_length is not None and resp.content_length > max_bytes:
            raise AssetTooLarge("content-length over the limit")
        buf = bytearray()
        async for chunk in resp.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise AssetTooLarge("body over the limit")
        return bytes(buf)


async def registered_guild_ids(db: Any) -> list[int]:
    """有効なフォーラムを 1 つ以上登録しているギルド（夜間スイープの対象）。"""
    rows = await db.fetchall(
        "SELECT DISTINCT guild_id FROM handover_forums WHERE enabled = 1 ORDER BY guild_id"
    )
    return [int(r["guild_id"]) for r in rows]


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


class Collector:
    def __init__(
        self,
        db: Any,
        store: AssetStore,
        *,
        fetch_url: FetchUrl | None = None,
        now: Callable[[], datetime] | None = None,
        max_asset_bytes: int = DEFAULT_MAX_ASSET_BYTES,
    ) -> None:
        self.db = db
        self.store = store
        self.max_asset_bytes = int(max_asset_bytes)
        self._now = now or _utc_now
        if fetch_url is None:
            limit = self.max_asset_bytes

            async def _default_fetch(url: str) -> bytes:
                return await fetch_proxy_image(url, max_bytes=limit)

            fetch_url = _default_fetch
        self.fetch_url = fetch_url
        #: メッセージごとの書き込みの直列化（イベントと同期が同じメッセージを同時に書かない）
        self._locks: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    # -- 共通 -------------------------------------------------------------

    def _stamp(self) -> str:
        return _iso(self._now()) or ""

    def _lock(self, guild_id: int, message_id: str) -> asyncio.Lock:
        key = (guild_id, message_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _repo(self, guild_id: int) -> HandoverRepo:
        return HandoverRepo(self.db, int(guild_id), now=self._now)

    async def _enabled_forum_ids(self, repo: HandoverRepo) -> set[str]:
        return {str(f["channel_id"]) for f in await repo.list_forums(enabled_only=True)}

    async def _stage1(self, repo: HandoverRepo) -> _Stage1:
        from repositories.settings_repository import SettingsRepository

        terms = {str(t["term"]) for t in await repo.list_terms(status="active")}
        max_len = await SettingsRepository(self.db).get_int(repo.guild_id, KEY_CHATTER_MAX_LEN)
        if max_len is not None and max_len <= 0:
            max_len = None
        return _Stage1(terms=terms, max_len=max_len)

    # -- フォーラムの同期 ---------------------------------------------------

    async def sync_forum(self, guild: Any, forum: Any) -> SyncReport:
        guild_id = int(guild.id)
        report = SyncReport(forum_id=str(forum.id))
        forum_guild = getattr(forum, "guild", None)
        if forum_guild is not None and int(forum_guild.id) != guild_id:
            raise ValueError("forum does not belong to the guild")
        repo = self._repo(guild_id)
        if str(forum.id) not in await self._enabled_forum_ids(repo):
            log.info("登録していないフォーラムは同期しない (guild=%s, forum=%s)", guild_id, forum.id)
            return report
        # 削除の判定の境目。これより前に Discord で作られた行だけを、この同期で削除扱いに
        # できる（下の _deletable）。一覧と履歴はこの後で読むので、境目より前に作られて
        # 今も残っているものは必ず見える
        cutoff = self._now() - DELETE_CUTOFF_MARGIN
        return await self._sync(repo, forum, report, cutoff)

    async def _sync(self, repo: HandoverRepo, forum: Any, report: SyncReport,
                    cutoff: datetime) -> SyncReport:
        guild_id = repo.guild_id
        # 1. 投稿の一覧（アクティブ + アーカイブ済み）
        threads: dict[int, Any] = {}
        for thread in list(forum.threads or []):
            if int(thread.parent_id) == int(forum.id):
                threads.setdefault(int(thread.id), thread)
        listing_complete = True
        try:
            async for thread in forum.archived_threads(limit=None):
                if int(thread.parent_id) == int(forum.id):
                    threads.setdefault(int(thread.id), thread)
        except Exception as e:  # noqa: BLE001  一覧が取れなくても、取れた分は進める
            listing_complete = False
            reason = _failure_reason(e)
            report.failed_threads.append(
                {"thread_id": str(forum.id), "title": "アーカイブ済みの投稿の一覧",
                 "reason": reason}
            )
            log.warning("アーカイブ済みの投稿の一覧を取れなかった (guild=%s, forum=%s): %s",
                        guild_id, forum.id, type(e).__name__)

        # 2. 各投稿の履歴を読む（書き込みは P18 の判定の後）
        reads: list[_ThreadRead] = []
        for thread in sorted(threads.values(), key=lambda t: int(t.id)):
            reads.append(await self._read_history(guild_id, thread))

        all_msgs = [m for r in reads for m in r.messages]
        report.messages_seen = len(all_msgs)
        blank = sum(1 for m in all_msgs if _is_blank(m))
        if blank >= INTENT_SUSPECT_MIN_EMPTY and blank / max(1, len(all_msgs)) > INTENT_SUSPECT_RATIO:
            report.intent_suspect = True
            log.warning(
                "本文が空のメッセージが多い。Message Content Intent が無効の疑いがあるので"
                " 収集を止めた (guild=%s, forum=%s, 空=%d/%d)",
                guild_id, forum.id, blank, len(all_msgs),
            )
            prev = next((f for f in await repo.list_forums(enabled_only=False)
                         if str(f["channel_id"]) == str(forum.id)), None)
            await repo.mark_forum_synced(
                str(forum.id), prev["last_synced_at"] if prev else None, intent_suspect=True
            )
            for r in reads:
                if not r.complete:
                    report.failed_threads.append(self._failed(r.thread, r.reason))
            return report

        # 3. 書き込み
        stage1 = await self._stage1(repo)
        for r in reads:
            ok = await self._write_thread(repo, r, stage1, report, cutoff)
            if ok and r.complete:
                report.threads_synced += 1
            if not r.complete:
                report.failed_threads.append(self._failed(r.thread, r.reason))
            elif not ok:
                report.failed_threads.append(self._failed(r.thread, "store_failed"))

        # 4. 見えなくなった投稿（一覧を取り切れたときだけ。同期の開始より後に作られた
        #    投稿は、一覧に無くても消さない）
        if listing_complete:
            seen = {str(t) for t in threads}
            stamp = self._stamp()
            for snap in await repo.list_threads(include_deleted=False):
                if (snap.channel_id == str(forum.id) and snap.thread_id not in seen
                        and _deletable(snap.created_at, cutoff)):
                    await repo.mark_thread_deleted(snap.thread_id, stamp)

        await repo.mark_forum_synced(str(forum.id), self._stamp(), intent_suspect=False)
        return report

    @staticmethod
    def _failed(thread: Any, reason: str | None) -> dict:
        return {"thread_id": str(thread.id), "title": str(getattr(thread, "name", "") or ""),
                "reason": reason or "error"}

    async def _read_history(self, guild_id: int, thread: Any) -> _ThreadRead:
        messages: list[Any] = []
        try:
            async for msg in thread.history(limit=None, oldest_first=True):
                msg_guild = getattr(msg, "guild", None)
                if msg_guild is not None and int(msg_guild.id) != guild_id:
                    continue
                if not _is_content_message(msg):
                    continue
                messages.append(msg)
        except Exception as e:  # noqa: BLE001  1 スレッドの失敗を他へ波及させない
            log.warning("投稿の履歴を読み切れなかった (guild=%s, thread=%s): %s",
                        guild_id, thread.id, type(e).__name__)
            return _ThreadRead(thread, messages, complete=False, reason=_failure_reason(e))
        return _ThreadRead(thread, messages, complete=True)

    async def _write_thread(self, repo: HandoverRepo, r: _ThreadRead, stage1: _Stage1,
                            report: SyncReport, cutoff: datetime) -> bool:
        """1 つの投稿を書く。メッセージの保存に失敗したものがあれば False。"""
        thread = r.thread
        try:
            await repo.upsert_thread(
                _thread_snap(thread, synced_at=self._stamp() if r.complete else None)
            )
        except Exception as e:  # noqa: BLE001
            log.warning("投稿の保存に失敗 (guild=%s, thread=%s): %s",
                        repo.guild_id, thread.id, type(e).__name__)
            return False

        all_ok = True
        seen: set[str] = set()
        for msg in r.messages:
            seen.add(str(msg.id))
            try:
                missing = await self._store_message(repo, thread, msg, stage1, from_sync=True)
                report.missing_assets += missing
            except Exception as e:  # noqa: BLE001  1 メッセージの失敗を他へ波及させない
                all_ok = False
                log.warning("メッセージの保存に失敗 (guild=%s, thread=%s, message=%s): %s",
                            repo.guild_id, thread.id, msg.id, type(e).__name__)

        if r.complete:
            stamp = self._stamp()
            for snap in await repo.list_messages(str(thread.id)):
                # 同期の開始より後に作られたメッセージは、読んだ写しに無くても消さない
                if (snap.deleted_at is None and snap.message_id not in seen
                        and _deletable(snap.created_at, cutoff)):
                    await repo.mark_message_deleted(snap.message_id, stamp)
        return all_ok

    # -- メッセージと添付 -----------------------------------------------------

    async def _store_message(self, repo: HandoverRepo, thread: Any, msg: Any,
                             stage1: _Stage1, *, from_sync: bool = False) -> int:
        """メッセージを入れて添付を保存する。欠落になった添付の数を返す。

        ``from_sync`` は同期の履歴の写しから書くとき。DB の行のほうが新しい編集
        （``edited_at`` が後）なら、写しが古いので書かない。判定と書き込みはメッセージ
        ごとのロックの中で行い、同じメッセージへのイベントが間に割り込まない。
        """
        message_id = str(msg.id)
        async with self._lock(repo.guild_id, message_id):
            if from_sync:
                stored = await repo.get_message(message_id)
                if stored is not None and _newer(stored.edited_at,
                                                 _iso(getattr(msg, "edited_at", None))):
                    return 0
            missing = await self._write_message(repo, thread, msg, stage1)
            return missing or 0

    async def _write_message(self, repo: HandoverRepo, thread: Any, msg: Any,
                             stage1: _Stage1) -> int | None:
        """書かなかったら None。"""
        message_id = str(msg.id)
        if _is_blank(msg) and await repo.get_message(message_id) is not None:
            # 中身の無い見え方（Intent 無効など）で、保存済みの本文を空に上書きしない
            return None
        author = msg.author
        snap = MessageSnap(
            message_id=message_id,
            thread_id=str(thread.id),
            author_id=str(getattr(author, "id", "") or ""),
            author_name=str(getattr(author, "display_name", None)
                            or getattr(author, "name", "") or ""),
            content=msg.content or "",
            created_at=_iso(msg.created_at) or "",
            edited_at=_iso(getattr(msg, "edited_at", None)),
            deleted_at=None,
            is_starter=int(msg.id) == int(thread.id),
            excluded_reason=None,
            llm_class=None,
            sticker_count=len(list(msg.stickers or [])),
        )
        reason = chatter.stage1_reason(snap, stage1.terms, stage1.max_len)
        state = await repo.upsert_message(replace(snap, excluded_reason=reason))
        if state == "edited":
            await repo.set_excluded_reason(message_id, reason)
        return await self._store_assets(repo, thread, msg)

    async def _store_assets(self, repo: HandoverRepo, thread: Any, msg: Any) -> int:
        message_id = str(msg.id)
        existing = {a.asset_id: a for a in await repo.list_assets([message_id])}
        current: set[str] = set()
        missing = 0
        for att in list(msg.attachments or []):
            current.add(str(att.id))
            row = await self._store_attachment(repo, thread, msg, att, existing.get(str(att.id)))
            if row is not None and row.status == "missing":
                missing += 1
        for index, embed in enumerate(list(msg.embeds or [])):
            media = _embed_media(embed)
            if media is None:
                continue
            asset_id = f"{message_id}-embed-{index}"
            current.add(asset_id)
            row = await self._store_embed(repo, msg, embed, media, index, asset_id,
                                          existing.get(asset_id))
            if row is not None and row.status == "missing":
                missing += 1
        # 今のメッセージに無い asset は編集で外れたもの。行を残すと外した画像が資料に
        # 入り続け、missing の行なら配信が止まり続ける。実体のファイルは消さない
        # （同じ内容を別の行が指しうる。ギルドの削除でまとめて消える）
        if set(existing) - current:
            await repo.delete_assets_not_in(message_id, current)
        return missing

    async def _have_file(self, row: AssetRow | None) -> bool:
        if row is None or row.status != "ok" or not row.storage_path:
            return False
        try:
            return await asyncio.to_thread(self.store.exists, row.storage_path)
        except ValueError:
            return False

    async def _save(self, guild_id: int, data: bytes, ext: str) -> tuple[str, str]:
        return await asyncio.to_thread(self.store.save, guild_id, data, ext)

    async def _store_attachment(self, repo: HandoverRepo, thread: Any, msg: Any, att: Any,
                                prev: AssetRow | None) -> AssetRow | None:
        if await self._have_file(prev):
            return prev
        filename = _clean_filename(att.filename, f"attachment_{att.id}")
        base = {
            "asset_id": str(att.id), "message_id": str(msg.id), "source": "attachment",
            "filename": filename, "content_type": att.content_type,
            "size": int(att.size or 0), "is_spoiler": bool(att.is_spoiler()),
            "source_url": None,
        }
        if int(att.size or 0) > self.max_asset_bytes:
            return await self._put_missing(repo, base, "too_large")

        data: bytes | None = None
        reason = "download_failed"
        current = att
        for attempt in range(MAX_ATTACHMENT_ATTEMPTS):
            try:
                data = await current.read()
                break
            except Exception as e:  # noqa: BLE001
                reason = "not_found" if isinstance(e, discord.NotFound) else "download_failed"
                log.info("添付の読み込みに失敗 (guild=%s, message=%s, 試行=%d): %s",
                         repo.guild_id, msg.id, attempt + 1, type(e).__name__)
            if attempt + 1 >= MAX_ATTACHMENT_ATTEMPTS:
                break
            # URL の失効に備えて、メッセージを取り直して新しい添付を得る
            try:
                fresh = await self._refetch(thread, msg)
            except discord.NotFound:
                reason = "not_found"
                break
            except Exception as e:  # noqa: BLE001
                log.info("メッセージの取り直しに失敗 (guild=%s, message=%s): %s",
                         repo.guild_id, msg.id, type(e).__name__)
                continue
            match = next((a for a in (fresh.attachments or []) if int(a.id) == int(att.id)), None)
            if match is None:
                reason = "not_found"
                break
            current = match

        if data is None:
            return await self._put_missing(repo, base, reason)
        if len(data) > self.max_asset_bytes:
            return await self._put_missing(repo, base, "too_large")
        return await self._put_ok(repo, base, data, _ext_of(filename, att.content_type))

    async def _refetch(self, thread: Any, msg: Any) -> Any:
        channel = getattr(msg, "channel", None) or thread
        fetch = getattr(channel, "fetch_message", None) or thread.fetch_message
        return await fetch(int(msg.id))

    async def _store_embed(self, repo: HandoverRepo, msg: Any, embed: Any, media: Any,
                           index: int, asset_id: str, prev: AssetRow | None) -> AssetRow | None:
        filename = _embed_filename(media, index)
        source_url = getattr(embed, "url", None) or getattr(media, "url", None)
        if (await self._have_file(prev) and prev is not None
                and prev.filename == filename and prev.source_url == source_url):
            return prev
        content_type = mimetypes.guess_type(filename)[0]
        base = {
            "asset_id": asset_id, "message_id": str(msg.id), "source": "embed",
            "filename": filename, "content_type": content_type, "size": 0,
            "is_spoiler": False, "source_url": source_url,
        }
        proxy_url = getattr(media, "proxy_url", None)
        if not proxy_url:
            return await self._put_missing(repo, base, "no_proxy_url")
        if not is_allowed_embed_url(proxy_url):
            return await self._put_missing(repo, base, "host_not_allowed")

        data: bytes | None = None
        reason = "download_failed"
        for attempt in range(MAX_EMBED_ATTEMPTS):
            try:
                data = await self.fetch_url(proxy_url)
                break
            except AssetTooLarge:
                reason = "too_large"
                break
            except FetchRejected:
                reason = "host_not_allowed"
                break
            except Exception as e:  # noqa: BLE001
                log.info("埋め込み画像の取得に失敗 (guild=%s, message=%s, 試行=%d): %s",
                         repo.guild_id, msg.id, attempt + 1, type(e).__name__)
        if data is None:
            return await self._put_missing(repo, base, reason)
        if len(data) > self.max_asset_bytes:
            return await self._put_missing(repo, base, "too_large")
        base["size"] = len(data)
        return await self._put_ok(repo, base, data, _ext_of(filename, content_type))

    async def _put_ok(self, repo: HandoverRepo, base: dict, data: bytes, ext: str) -> AssetRow:
        try:
            sha, rel = await self._save(repo.guild_id, data, ext)
        except Exception as e:  # noqa: BLE001
            log.warning("添付の保存に失敗 (guild=%s, asset=%s): %s",
                        repo.guild_id, base["asset_id"], type(e).__name__)
            return await self._put_missing(repo, base, "store_failed")
        row = AssetRow(**base, sha256=sha, storage_path=rel, status="ok", missing_reason=None)
        await repo.upsert_asset(row)
        return row

    async def _put_missing(self, repo: HandoverRepo, base: dict, reason: str) -> AssetRow:
        row = AssetRow(**base, sha256=None, storage_path=None, status="missing",
                       missing_reason=reason)
        await repo.upsert_asset(row)
        return row

    # -- イベント ---------------------------------------------------------

    async def _registered_thread(self, thread: Any) -> HandoverRepo | None:
        """登録したフォーラムの投稿なら、そのギルドの repo を返す。"""
        guild = getattr(thread, "guild", None)
        parent_id = getattr(thread, "parent_id", None)
        if guild is None or parent_id is None:
            return None
        repo = self._repo(int(guild.id))
        if str(parent_id) not in await self._enabled_forum_ids(repo):
            return None
        return repo

    async def handle_thread_create(self, thread: Any) -> None:
        repo = await self._registered_thread(thread)
        if repo is None:
            return
        await repo.upsert_thread(_thread_snap(thread, synced_at=None))

    async def handle_message(self, message: Any) -> None:
        guild = getattr(message, "guild", None)
        thread = getattr(message, "channel", None)
        if guild is None or thread is None or not _is_content_message(message):
            return
        thread_guild = getattr(thread, "guild", None)
        if thread_guild is None or int(thread_guild.id) != int(guild.id):
            return
        repo = await self._registered_thread(thread)
        if repo is None:
            return
        await self._store_event_message(repo, thread, message)

    async def handle_raw_message_edit(
        self, payload: Any, *, fetch_message: Callable[[int], Awaitable[Any]]
    ) -> None:
        guild_id = getattr(payload, "guild_id", None)
        if guild_id is None:
            return
        repo = self._repo(int(guild_id))
        forums = await self._enabled_forum_ids(repo)
        if not forums:
            return
        known = await repo.get_thread(str(payload.channel_id))
        # discord.py 2.5 からは payload.message がある。2.4 には無いので（requirements は
        # 2.4 を許す）、その場合は取り直して、下で親のフォーラムを確かめる
        if (known is None or known.channel_id not in forums) and hasattr(payload, "message"):
            parent_id = getattr(getattr(payload.message, "channel", None), "parent_id", None)
            if parent_id is None or str(parent_id) not in forums:
                return
        try:
            message = await fetch_message(int(payload.message_id))
        except discord.NotFound:
            return  # 削除は夜間スイープで扱う
        thread = getattr(message, "channel", None)
        msg_guild = getattr(message, "guild", None)
        if (thread is None or msg_guild is None or int(msg_guild.id) != int(guild_id)
                or int(thread.id) != int(payload.channel_id)
                or str(getattr(thread, "parent_id", None)) not in forums):
            return
        if not _is_content_message(message):
            return
        await self._store_event_message(repo, thread, message)

    async def _store_event_message(self, repo: HandoverRepo, thread: Any, message: Any) -> None:
        known = await repo.get_thread(str(thread.id))
        if known is None or known.deleted_at is not None:
            await repo.upsert_thread(_thread_snap(thread, synced_at=None))
        stage1 = await self._stage1(repo)
        await self._store_message(repo, thread, message, stage1)
