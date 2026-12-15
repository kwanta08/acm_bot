"""handover の Cog（イベントリスナー・夜間スイープ・``/handover`` コマンド群）。

``HANDOVER_ENABLED`` が有効のときだけ bot.py が読み込む（P1）。

- リスナー（``on_thread_create`` / ``on_message`` / ``on_raw_message_edit``）は
  collector に渡すだけ。登録していないフォーラム・DM・別ギルドのものは collector が
  何も書かずに捨てる。例外は握り、1 つのイベントの失敗を他へ波及させない
- 毎日 04:00（JST）に、``handover_forums`` に登録のあるギルドだけを全件スイープする。
  ギルドごと・フォーラムごとに例外を握る。終わりにストレージの使用率が 80% を超えていたら
  管理者（Bot のアプリケーション所有者）に DM する（P11）
- ``/handover`` のコマンド（仕様 9 章）。権限は P7：setup は「サーバー管理」権限、
  sync・build・status・terms は班長（L2）以上、trace・history は全メンバー（L1）。
  すべて DM を拒否し、``interaction.guild.id`` でスコープする
- ログに本文を出さない（出すのは ID と例外の型名だけ）。フォーラム由来の文字列を
  Discord に返すときはメンションが飛ばないようにする（``allowed_mentions`` を none）

依存（db・store・settings・collector・llm・drive・pipeline の入口・now）はコンストラクタで
渡せる。テストはモジュール変数に ``mock.patch`` を当てずにインスタンスを組み立てる。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.handover import chatter, pipeline, verifier
from cogs.handover.collector import Collector, FetchUrl, SyncReport, registered_guild_ids
from cogs.handover.drive import DriveClient, DriveConfigError, GoogleDriveClient
from cogs.handover.llm import AnthropicLLM, LLMClient
from cogs.handover.repo import HandoverRepo, monthly_cost_usd
from cogs.handover.settings import (
    KEY_CHATTER_MAX_LEN,
    KEY_DRIVE_ID,
    KEY_DRIVE_PARENT,
    HandoverSettings,
)
from cogs.handover.storage import AssetStore
from repositories.member_repository import MemberRepository
from repositories.settings_repository import SettingsRepository
from utils.embeds import error_embed, info_embed, success_embed
from utils.permissions import (
    Level,
    ensure_guild,
    is_self_or_level,
    require,
    require_manage_guild_or,
)
from utils.views import ConfirmView, TimeoutAwareView

log = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")
#: 夜間スイープの時刻（仕様 10 章「毎日 4:00（JST）」）
SWEEP_TIME = time(hour=4, minute=0, tzinfo=JST)

#: ストレージ使用率の警告のしきい値（仕様 10 章「80% を超えたら」）
STORAGE_WARN_RATIO = 0.8
#: /handover status に並べる未分類の投稿の数（先頭 N 件と残りの件数）
UNTAGGED_SHOWN = 20
#: セレクトメニューの選択肢の上限（Discord の制限）
SELECT_MAX = 25
#: /handover history で読む資料の数（新しい順。25 件ずつページを送る）
HISTORY_LIMIT = 100
#: 班のセレクトメニュー 1 ページの班の数（残りの 1 つは「対応を外す」）
TEAMS_PER_PAGE = SELECT_MAX - 1
#: 定型語の基準値（短文の文字数）の上限
MAX_CHATTER_LEN = 1000
#: trace で返す原文の上限（Embed の description は 4096）
TRACE_CONTENT_LIMIT = 3500
#: build の結果に並べる一覧の上限（文字数）
RESULT_LIST_LIMIT = 3000
#: View の待ち時間
VIEW_TIMEOUT = 600.0
#: raw への切り替えの確認を待つ時間
RAW_CONFIRM_TIMEOUT = 300.0

#: フォーラム由来の文字列を返すときに使う（メンションを飛ばさない）
NO_MENTIONS = discord.AllowedMentions.none()

_DRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{5,100}")
#: discord.utils.escape_mentions と同じ対象（@everyone・@here・ユーザーとロールの ID）
_MENTION_RE = re.compile(r"@(everyone|here|[!&]?[0-9]{17,20})")
#: 1 行の中で効く Markdown の記号（改行は空白にしてから使う。リンクの [] も含める）
_MD_RE = re.compile(r"([\\*_~`|\[\]])")
_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
#: 控えを Drive に上げ直せる資料の状態（保存に失敗した資料と、Drive 側で消えた配信済みの資料）
REUPLOADABLE_STATUSES = frozenset({"upload_failed", "delivered"})

MODE_LABELS = {"summary": "summary（要約）", "raw": "raw（原文）"}
STATUS_LABELS = {
    "building": "作成中",
    "delivered": "配信済み",
    "verify_failed": "検証で停止",
    "upload_failed": "Drive への保存に失敗",
    "failed": "失敗",
}
EXCLUDED_LABELS = {
    chatter.REASON_EMOJI_ONLY: "絵文字・スタンプだけ",
    chatter.REASON_TERM: "定型語",
    chatter.REASON_LLM_CHATTER: "雑談（LLM の判定）",
}

LevelCheck = Callable[[discord.Interaction, Level], Awaitable[bool]]
_DEFAULT: Any = object()


# ---------------------------------------------------------------------------
# 小物（Discord の上限と、Discord API の呼び出しの包み）
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def clip(text: Any, limit: int) -> str:
    """``limit`` 文字に収める（超えたら末尾を「…」にする）。"""
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def safe_text(text: Any, limit: int = 100) -> str:
    """フォーラム由来の文字列を表示用にする（Markdown とメンションを無効化して切り詰める）。"""
    s = _MD_RE.sub(r"\\\1", str(text or "").replace("\n", " "))
    return clip(_MENTION_RE.sub("@\u200b\\1", s), limit)


def bounded_lines(lines: list[str], limit: int, *, total: int | None = None) -> str:
    """行を ``limit`` 文字まで並べ、入らなかった分は「ほか N 件」と書く。"""
    total = len(lines) if total is None else total
    out: list[str] = []
    used = 0
    for line in lines:
        rest = total - len(out) - 1
        tail = len(f"\n…ほか {rest} 件") if rest > 0 else 0
        add = len(line) + (1 if out else 0)
        if used + add + tail > limit:
            break
        out.append(line)
        used += add
    hidden = total - len(out)
    if hidden > 0:
        out.append(f"…ほか {hidden} 件")
    return "\n".join(out)


def parse_date(text: str | None) -> date | None:
    """``YYYY-MM-DD`` / ``YYYY/MM/DD``。空なら None。読めなければ ValueError。"""
    raw = (text or "").strip()
    if not raw:
        return None
    m = _DATE_RE.fullmatch(raw)
    if m is None:
        raise ValueError(raw)
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def normalize_source_id(text: str) -> str:
    """``S-012`` / ``s-12`` / ``12`` → ``S-012``。"""
    raw = str(text or "").strip()
    m = re.fullmatch(r"(?:[Ss]-?)?(\d+)", raw)
    if m is None:
        return raw
    return f"S-{int(m.group(1)):03d}"


def normalize_doc_id(text: str) -> str:
    raw = str(text or "").strip()
    if raw[:3].upper() == "HD-":
        return "HD-" + raw[3:].lower()
    return raw


def _fmt_jst(value: str | None) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def thread_url(guild_id: int, thread_id: str) -> str:
    """投稿へのジャンプ URL（スターターの ID はスレッドの ID と同じ。仕様 2 章）。"""
    return verifier.jump_url(int(guild_id), str(thread_id), str(thread_id))


async def _defer(interaction: discord.Interaction, *, ephemeral: bool) -> bool:
    try:
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        return True
    except discord.HTTPException as e:
        log.warning("handover: defer に失敗 (guild=%s): %s",
                    getattr(interaction.guild, "id", None), type(e).__name__)
        return False


async def _send(interaction: discord.Interaction, *, ephemeral: bool = True, **kwargs: Any) -> Any:
    """応答（済んでいれば followup）を送る。失敗は握って None。"""
    kwargs.setdefault("allowed_mentions", NO_MENTIONS)
    try:
        if interaction.response.is_done():
            return await interaction.followup.send(ephemeral=ephemeral, wait=True, **kwargs)
        await interaction.response.send_message(ephemeral=ephemeral, **kwargs)
        return None
    except discord.HTTPException as e:
        log.warning("handover: 応答の送信に失敗 (guild=%s): %s",
                    getattr(interaction.guild, "id", None), type(e).__name__)
        return None


async def _edit(edit: Callable[..., Awaitable[Any]], **kwargs: Any) -> Any:
    """メッセージの編集。失敗は握って None。"""
    kwargs.setdefault("allowed_mentions", NO_MENTIONS)
    try:
        return await edit(**kwargs)
    except discord.HTTPException as e:
        log.warning("handover: メッセージの編集に失敗: %s", type(e).__name__)
        return None


async def _edit_component(interaction: discord.Interaction, **kwargs: Any) -> None:
    """コンポーネントの interaction で、そのメッセージを書き換える。"""
    kwargs.setdefault("allowed_mentions", NO_MENTIONS)
    try:
        if interaction.response.is_done():
            await interaction.edit_original_response(**kwargs)
        else:
            await interaction.response.edit_message(**kwargs)
    except discord.HTTPException as e:
        log.warning("handover: メッセージの更新に失敗: %s", type(e).__name__)


class Reply:
    """長い処理（build・sync）の返事の行き先。

    ふだんは interaction のトークン（``primary``。元の応答の編集や followup）で返す。
    トークンの期限（15 分）が切れた後や、トークンでの送信が失敗した後は、
    進捗の更新はやめ、最後の結果（``final``）だけを同じチャンネルへの通常のメッセージで
    返す（実行者へのメンションを付ける。メンションが飛ぶのはその 1 人だけ）。
    チャンネルにも送れなければログに残すだけで、例外は漏らさない（結果は
    ``handover_docs`` と ``/handover history``・``/handover status`` から追える）。
    """

    def __init__(self, interaction: discord.Interaction,
                 primary: Callable[..., Awaitable[Any]] | None = None):
        self.interaction = interaction
        self.primary = primary or interaction.edit_original_response
        self.user_id = int(interaction.user.id)
        self.channel = getattr(interaction, "channel", None)
        self.token_ok = True
        self.via_channel = False

    def _expired(self) -> bool:
        check = getattr(self.interaction, "is_expired", None)
        if check is None:
            return False
        try:
            return bool(check())
        except Exception:  # noqa: BLE001  判定できなければ期限内として扱い、送信の失敗で切り替える
            return False

    async def _via_token(self, **kwargs: Any) -> tuple[bool, Any]:
        if not self.token_ok or self._expired():
            self.token_ok = False
            return False, None
        kwargs.setdefault("allowed_mentions", NO_MENTIONS)
        try:
            return True, await self.primary(**kwargs)
        except discord.HTTPException as e:
            log.warning("handover: interaction での返事に失敗（以後はチャンネルへ）: %s",
                        type(e).__name__)
            self.token_ok = False
            return False, None

    async def progress(self, **kwargs: Any) -> None:
        """進捗の更新。トークンが使えなければ何もしない（チャンネルに進捗を流さない）。"""
        await self._via_token(**kwargs)

    async def final(self, **kwargs: Any) -> Any:
        """最後の結果。送れたメッセージ（送れなければ None）を返す。"""
        ok, message = await self._via_token(**kwargs)
        if ok:
            return message
        return await self._to_channel(**kwargs)

    async def _to_channel(self, **kwargs: Any) -> Any:
        kwargs.pop("content", None)
        kwargs["allowed_mentions"] = discord.AllowedMentions(
            everyone=False, roles=False, users=[discord.Object(id=self.user_id)], replied_user=False,
        )
        send = getattr(self.channel, "send", None)
        if send is None:
            log.warning("handover: 結果を送るチャンネルが無い (user=%s)", self.user_id)
            return None
        try:
            message = await send(content=f"<@{self.user_id}>", **kwargs)
        except discord.HTTPException as e:
            log.warning("handover: チャンネルへの結果の送信に失敗: %s", type(e).__name__)
            return None
        self.via_channel = True
        return message


async def _deny_non_owner(interaction: discord.Interaction, owner_id: int) -> bool:
    """実行者以外の操作を断る。断ったら True。"""
    if interaction.user.id == owner_id:
        return False
    await _send(interaction, embed=error_embed("この操作はコマンドの実行者のみ行えます。"))
    return True


# ---------------------------------------------------------------------------
# 管理者への DM（P11）
# ---------------------------------------------------------------------------


async def notify_admins(bot: Any, text: str) -> int:
    """Bot のアプリケーション所有者（チームなら全員）に DM する。送れた人数を返す。

    DM の失敗（``discord.HTTPException``）は握ってログに残すだけ。呼び出し側
    （build・夜間スイープ）を失敗させない。
    """
    try:
        info = await bot.application_info()
    except discord.HTTPException as e:
        log.warning("handover: アプリケーション情報を取得できない: %s", type(e).__name__)
        return 0
    team = getattr(info, "team", None)
    if team is not None:
        invited = getattr(discord.TeamMembershipState, "invited", None)
        ids = [m.id for m in getattr(team, "members", []) or []
               if getattr(m, "membership_state", None) != invited]
    else:
        owner = getattr(info, "owner", None)
        ids = [owner.id] if owner is not None else []
    sent = 0
    for uid in dict.fromkeys(ids):
        try:
            user = bot.get_user(uid) or await bot.fetch_user(uid)
            await user.send(clip(text, 2000), allowed_mentions=NO_MENTIONS)
            sent += 1
        except discord.HTTPException as e:
            log.warning("handover: 管理者への DM に失敗 (user=%s): %s", uid, type(e).__name__)
    return sent


# ---------------------------------------------------------------------------
# 1 段目の当て直し（定型語・基準値を変えたとき。plan P15）
# ---------------------------------------------------------------------------


stage1_rules = pipeline.stage1_rules


async def reapply_stage1(db: Any, guild_id: int) -> int:
    """そのギルドの全メッセージに 1 段目を今の規則で当て直す。変えた件数を返す。

    当て直しの規則は ``pipeline.reapply_stage1`` の 1 か所にある（build と同じ規則）。
    """
    repo = HandoverRepo(db, guild_id)
    terms, max_len = await pipeline.stage1_rules(db, guild_id)
    changed = 0
    for t in await repo.list_threads(include_deleted=True):
        _, n = await pipeline.reapply_stage1(repo, await repo.list_messages(t.thread_id),
                                             terms, max_len)
        changed += n
    return changed


async def length_distributions(db: Any, guild_id: int) -> dict[str, dict]:
    """2 段目の判定ごとの、正規化後の文字数の分布（``info`` / ``chatter``）。"""
    repo = HandoverRepo(db, guild_id)
    lengths: dict[str, list[int]] = {"info": [], "chatter": []}
    for t in await repo.list_threads(include_deleted=True):
        for m in await repo.list_messages(t.thread_id):
            if m.llm_class in lengths:
                lengths[m.llm_class].append(len(chatter.normalize(m.content)))
    return {k: chatter.length_distribution(v) for k, v in lengths.items()}


def format_distribution(dist: dict) -> str:
    if not dist.get("count"):
        return "まだありません"
    head = (f"{dist['count']} 件 / 最小 {dist['min']} / 中央 {dist['median']}"
            f" / 最大 {dist['max']}")
    buckets = " ".join(f"{k}:{v}" for k, v in (dist.get("buckets") or {}).items())
    return f"{head}\n{buckets}"


# ---------------------------------------------------------------------------
# 埋め込みの組み立て
# ---------------------------------------------------------------------------


def progress_embed(team: str, mode: str, stage: str | None) -> discord.Embed:
    stages = [pipeline.STAGE_COLLECT, pipeline.STAGE_SUMMARIZE, pipeline.STAGE_GENERATE,
              pipeline.STAGE_VERIFY, pipeline.STAGE_DELIVER]
    if mode == "raw":
        stages.remove(pipeline.STAGE_SUMMARIZE)
    current = stages.index(stage) if stage in stages else -1
    lines = []
    for i, name in enumerate(stages):
        mark = "済" if i < current else ("実行中" if i == current else "待ち")
        lines.append(f"[{mark}] {name}")
    desc = f"班: {safe_text(team)} / モード: {MODE_LABELS.get(mode, mode)}\n\n" + "\n".join(lines)
    return info_embed("引き継ぎ資料を作成中", desc)


def _failed_thread_lines(guild_id: int, failed: list[dict]) -> list[str]:
    out = []
    for f in failed:
        title = safe_text(f.get("title") or "(無題)", 60)
        reason = safe_text(f.get("reason") or "", 40)
        tid = str(f.get("thread_id") or "")
        url = thread_url(guild_id, tid) if tid.isdigit() else ""
        out.append(f"- {title}（{reason}） {url}".rstrip())
    return out


def _missing_image_lines(missing: list[dict]) -> list[str]:
    out = []
    for m in missing:
        name = safe_text(m.get("filename") or "(名前なし)", 80)
        url = str(m.get("jump_url") or "")
        out.append(f"- {name} {url}".rstrip())
    return out


def result_embed(guild_id: int, result: Any, *, team: str, mode: str) -> discord.Embed:
    """BuildResult の status ごとの返事（仕様 10 章「エラー時の挙動」）。"""
    head = f"班: {safe_text(team)} / モード: {MODE_LABELS.get(mode, mode)}"
    if result.doc_id:
        head += f"\n資料 ID: `{result.doc_id}`"
    status = result.status
    if status == "delivered":
        return success_embed(
            "引き継ぎ資料を作りました",
            f"{head}\n\nGoogle Drive: {result.drive_link}\n"
            "（Discord には添付しません。リンクから開いてください）",
        )
    message = safe_text(result.message, 500) if result.message else ""
    if status == "upload_failed":
        return error_embed(
            f"{head}\n\n{message}\n`/handover history` でこの資料を選ぶと、"
            "班長以上は再アップロードできます。"
        )
    if status == "verify_failed":
        body = f"{head}\n\n{message}"
        if result.missing_images:
            body += ("\n\n**欠落している画像**（ファイル名と元メッセージ）\n"
                     + bounded_lines(_missing_image_lines(result.missing_images),
                                     RESULT_LIST_LIMIT))
        elif result.report is not None:
            r = result.report
            problems = []
            if r.image_count != r.expected_image_count:
                problems.append(f"画像 {r.image_count} / {r.expected_image_count} 枚")
            if r.source_link_count != r.expected_source_link_count:
                problems.append(
                    f"出典リンク {r.source_link_count} / {r.expected_source_link_count} 本")
            if r.unknown_source_ids:
                problems.append(f"出典一覧に無い出典 ID {len(r.unknown_source_ids)} 件")
            if r.dangling_anchors:
                problems.append(f"行き先の無い内部リンク {len(r.dangling_anchors)} 件")
            if r.bad_jump_urls:
                problems.append(f"形式の違うジャンプ URL {len(r.bad_jump_urls)} 件")
            if problems:
                body += "\n\n" + "\n".join(f"- {p}" for p in problems)
        return error_embed(clip(body, 4000))
    if status == "collect_failed":
        body = f"{head}\n\n{message}"
        if result.failed_threads:
            body += ("\n\n**取得できなかった投稿**\n"
                     + bounded_lines(_failed_thread_lines(guild_id, result.failed_threads),
                                     RESULT_LIST_LIMIT))
        body += "\n\n資料は作っていません。権限を直してから、もう一度実行してください。"
        return error_embed(clip(body, 4000))
    if status == "llm_unavailable":
        return error_embed(f"{head}\n\n{message}")
    if status == "budget_blocked":
        return error_embed(f"{head}\n\n{message}\n`mode: raw` を指定すると作れます。")
    if status == "not_configured":
        return error_embed(f"{head}\n\n{message}")
    if status == "no_content":
        return info_embed("対象の投稿がありません", f"{head}\n\n{message}")
    return error_embed(f"{head}\n\n{message or '資料を作れませんでした。'}")


# ---------------------------------------------------------------------------
# View と Modal
# ---------------------------------------------------------------------------


class DriveSettingsModal(discord.ui.Modal, title="Google Drive の設定"):
    """保存先フォルダの ID と親フォルダの ID（P10）。"""

    drive_input = discord.ui.TextInput(
        label="保存先フォルダの ID", placeholder="フォルダの URL の末尾の英数字",
        required=True, max_length=100,
    )
    parent_input = discord.ui.TextInput(
        label="親フォルダの ID（省略すると保存先フォルダの直下）",
        required=False, max_length=100,
    )

    def __init__(self, cog: HandoverCog, guild_id: int, owner_id: int,
                 current: tuple[str | None, str | None] = (None, None)):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        if current[0]:
            self.drive_input.default = current[0]
        if current[1]:
            self.parent_input.default = current[1]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        error = await self.cog.save_drive_settings(
            self.guild_id, self.drive_input.value, self.parent_input.value
        )
        if error:
            await _send(interaction, embed=error_embed(error))
            return
        await _send(interaction, embed=success_embed(
            "Google Drive の設定を保存しました",
            "資料は保存先フォルダの班ごとのフォルダに保存されます。",
        ))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.warning("handover: Drive 設定の保存に失敗 (guild=%s): %s",
                    self.guild_id, type(error).__name__)
        await _send(interaction, embed=error_embed("保存に失敗しました。時間をおいて再試行してください。"))


class _TimeoutGuard:
    """実行中の操作がある View で、タイムアウトの表示に書き換えない（TimeoutAwareView 用）。

    discord.py はボタンのコールバックの実行中もタイムアウトの期限を見ていて、期限が来ると
    コールバックと並行して ``on_timeout`` を起動する。その時点で処理が走っている
    （``busy`` が正、または確認ボタンが押された後 ``confirmed``）なら、メッセージは
    書き換えず、ボタンを押せなくするだけにする。表示はその処理の結果が上書きする。
    utils/views.py の共通の動作は変えない。
    """

    busy: int = 0

    def _in_progress(self) -> bool:
        return bool(self.busy) or bool(getattr(self, "confirmed", False))

    async def on_timeout(self) -> None:
        if self._in_progress():
            for item in self.children:  # type: ignore[attr-defined]
                if hasattr(item, "disabled"):
                    item.disabled = True
            return
        await super().on_timeout()  # type: ignore[misc]

    def live(self) -> Any:
        """メッセージに付け直す View（タイムアウトで止まった後は外す）。"""
        return None if self.is_finished() else self  # type: ignore[attr-defined]


class _TagSelect(discord.ui.Select):
    def __init__(self, view: SetupView):
        options = [
            discord.SelectOption(label=clip(name, 100) or "(名前なし)", value=tag_id)
            for tag_id, name in view.tags[:SELECT_MAX]
        ]
        super().__init__(placeholder="タグを選ぶ", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose_tag(interaction, self.values[0])  # type: ignore[union-attr]


class _TeamSelect(discord.ui.Select):
    def __init__(self, view: SetupView):
        options = [discord.SelectOption(label="（対応を外す）", value="-")]
        for i, name in view.team_page():
            options.append(discord.SelectOption(label=clip(name, 100), value=str(i)))
        super().__init__(placeholder="班を選ぶ", options=options, row=1)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose_team(interaction, self.values[0])  # type: ignore[union-attr]


class SetupView(_TimeoutGuard, TimeoutAwareView):
    """フォーラムのタグ → 班の対応（セレクトメニュー）と、Drive の設定（Modal）。

    タグを選んでから班を選ぶと、そのタグの対応が決まる（保存ボタンで DB に書く）。
    班が 24 を超えるときはページを送る（「対応を外す」と合わせて 25 個に収める）。
    タグは Discord の上限（1 フォーラム 20 個）の範囲なので 25 個で切る。
    """

    def __init__(self, cog: HandoverCog, guild_id: int, owner_id: int, forum_id: str,
                 tags: list[tuple[str, str]], teams: list[str], mapping: dict[str, str]):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.forum_id = str(forum_id)
        self.tags = tags
        self.teams = teams
        self.mapping = dict(mapping)
        self.selected_tag: str | None = None
        self.page = 0
        self.saved = False
        self._rebuild()

    # -- 表示 ----------------------------------------------------------------

    def team_page(self) -> list[tuple[int, str]]:
        start = self.page * TEAMS_PER_PAGE
        return list(enumerate(self.teams))[start : start + TEAMS_PER_PAGE]

    @property
    def page_count(self) -> int:
        return max(1, -(-len(self.teams) // TEAMS_PER_PAGE))

    def _rebuild(self) -> None:
        self.clear_items()
        if self.tags:
            self.add_item(_TagSelect(self))
        if self.tags and self.teams:
            self.add_item(_TeamSelect(self))
        if self.page_count > 1:
            self.add_item(self.prev_page)
            self.add_item(self.next_page)
        if self.tags and self.teams:
            self.add_item(self.save)
        self.add_item(self.drive)

    def embed(self, notice: str | None = None) -> discord.Embed:
        lines = []
        names = dict(self.tags)
        for tag_id, name in self.tags[:SELECT_MAX]:
            mark = "→ " if tag_id == self.selected_tag else ""
            team = self.mapping.get(tag_id)
            lines.append(f"{mark}{safe_text(name, 50)}: {safe_text(team, 50) if team else '（未設定）'}")
        stale = [t for t in self.mapping if t not in names]
        if stale:
            lines.append(f"（フォーラムから消えたタグの対応 {len(stale)} 件は、保存すると外れます）")
        if not self.tags:
            lines.append("このフォーラムにタグがありません。フォーラムに班のタグを作ってから、"
                         "もう一度 `/handover setup` を実行してください。")
        elif not self.teams:
            lines.append("班が登録されていません。先に `/team-add` で班を登録してください。")
        if len(self.tags) > SELECT_MAX:
            lines.append(f"タグが多いため、先頭の {SELECT_MAX} 個だけを表示しています。")
        if self.page_count > 1:
            lines.append(f"班の一覧: {self.page + 1} / {self.page_count} ページ")
        desc = "\n".join(lines)
        if notice:
            desc = f"{notice}\n\n{desc}"
        return info_embed("タグと班の対応", clip(desc, 4000))

    async def _refresh(self, interaction: discord.Interaction, notice: str | None = None) -> None:
        self._rebuild()
        await _edit_component(interaction, embed=self.embed(notice), view=self.live())

    # -- 操作 ----------------------------------------------------------------

    async def choose_tag(self, interaction: discord.Interaction, tag_id: str) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        if tag_id in dict(self.tags):
            self.selected_tag = tag_id
        await self._refresh(interaction)

    async def choose_team(self, interaction: discord.Interaction, value: str) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        if self.selected_tag is None:
            await self._refresh(interaction, "先にタグを選んでください。")
            return
        if value == "-":
            self.mapping.pop(self.selected_tag, None)
        elif value.isdigit() and int(value) < len(self.teams):
            self.mapping[self.selected_tag] = self.teams[int(value)]
        await self._refresh(interaction)

    async def turn_page(self, interaction: discord.Interaction, delta: int) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        self.page = (self.page + delta) % self.page_count
        await self._refresh(interaction)

    async def save_mapping(self, interaction: discord.Interaction) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        names = dict(self.tags)
        mapping = {t: team for t, team in self.mapping.items() if t in names}
        self.busy += 1
        try:
            await HandoverRepo(self.cog.db, self.guild_id).set_tag_map(self.forum_id, mapping)
        finally:
            self.busy -= 1
        self.mapping = mapping
        self.saved = True
        log.info("handover: タグの対応を保存 (guild=%s, forum=%s, 件数=%d)",
                 self.guild_id, self.forum_id, len(mapping))
        await self._refresh(interaction, f"保存しました（{len(mapping)} 件）。")

    async def open_drive(self, interaction: discord.Interaction) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        settings = SettingsRepository(self.cog.db)
        current = (await settings.get(self.guild_id, KEY_DRIVE_ID),
                   await settings.get(self.guild_id, KEY_DRIVE_PARENT))
        try:
            await interaction.response.send_modal(
                DriveSettingsModal(self.cog, self.guild_id, self.owner_id, current)
            )
        except discord.HTTPException as e:
            log.warning("handover: Modal を開けない (guild=%s): %s", self.guild_id,
                        type(e).__name__)

    @discord.ui.button(label="前の班", style=discord.ButtonStyle.secondary, row=2)
    async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_page(interaction, -1)

    @discord.ui.button(label="次の班", style=discord.ButtonStyle.secondary, row=2)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_page(interaction, 1)

    @discord.ui.button(label="対応を保存", style=discord.ButtonStyle.success, row=3)
    async def save(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.save_mapping(interaction)

    @discord.ui.button(label="Google Drive の設定", style=discord.ButtonStyle.primary, row=3)
    async def drive(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.open_drive(interaction)


class ChatterLenModal(discord.ui.Modal, title="短文の基準（文字数）"):
    length_input = discord.ui.TextInput(
        label="文字数（空欄にすると文字数による除外をやめる）",
        required=False, max_length=4,
    )

    def __init__(self, view: TermsView, current: int | None):
        super().__init__()
        self.terms_view = view
        if current is not None:
            self.length_input.default = str(current)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.terms_view.set_max_len(interaction, self.length_input.value)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.warning("handover: 基準値の保存に失敗 (guild=%s): %s",
                    self.terms_view.guild_id, type(error).__name__)
        await _send(interaction, embed=error_embed("保存に失敗しました。時間をおいて再試行してください。"))


class _TermSelect(discord.ui.Select):
    def __init__(self, view: TermsView):
        options = []
        for i, t in view.page_choices():
            status = {"active": "採用済み", "candidate": "候補"}.get(t["status"], t["status"])
            options.append(discord.SelectOption(
                label=clip(t["term"], 100) or "(空)", value=str(i),
                description=clip(f"{status} / 出現 {t.get('hit_count') or 0} 回", 100),
                default=view.selected == i,
            ))
        super().__init__(placeholder="語を選ぶ", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose(interaction, self.values[0])  # type: ignore[union-attr]


class TermsView(_TimeoutGuard, TimeoutAwareView):
    """定型語の採用・却下・削除と、短文の基準値の設定（仕様 4 章「雑談の除外」）。

    語や基準値を変えたら、そのギルドの全メッセージに 1 段目を当て直す（P15）。
    セレクトに並べるのは候補 → 採用済みの順で、25 個を超える分はページを送って選ぶ
    （採用済みが増えても候補を選べるように）。
    """

    def __init__(self, cog: HandoverCog, guild_id: int, owner_id: int):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.choices: list[dict] = []
        self.selected: int | None = None
        self.page = 0

    @property
    def page_count(self) -> int:
        return max(1, -(-len(self.choices) // SELECT_MAX))

    def page_choices(self) -> list[tuple[int, dict]]:
        start = self.page * SELECT_MAX
        return list(enumerate(self.choices))[start : start + SELECT_MAX]

    async def load(self) -> discord.Embed:
        repo = HandoverRepo(self.cog.db, self.guild_id)
        active = await repo.list_terms(status="active")
        candidates = await repo.list_terms(status="candidate")
        self.choices = candidates + active
        if self.selected is not None and self.selected >= len(self.choices):
            self.selected = None
        self.page = min(self.page, self.page_count - 1)
        dists = await length_distributions(self.cog.db, self.guild_id)
        max_len = await SettingsRepository(self.cog.db).get_int(self.guild_id, KEY_CHATTER_MAX_LEN)
        self._rebuild()
        embed = terms_embed(active, candidates, dists, max_len)
        if self.page_count > 1:
            embed.description = clip(
                f"{embed.description}\n語の一覧: {self.page + 1} / {self.page_count} ページ"
                "（「前の語」「次の語」で切り替え）", 4000)
        return embed

    def _rebuild(self) -> None:
        self.clear_items()
        if self.choices:
            self.add_item(_TermSelect(self))
            self.add_item(self.adopt)
            self.add_item(self.reject)
            self.add_item(self.remove)
        self.add_item(self.set_length)
        if self.page_count > 1:
            self.add_item(self.prev_terms)
            self.add_item(self.next_terms)

    async def _refresh(self, interaction: discord.Interaction, notice: str | None = None) -> None:
        embed = await self.load()
        if notice:
            embed.description = clip(f"{notice}\n\n{embed.description or ''}", 4000)
        await _edit_component(interaction, embed=embed, view=self.live())

    def _term(self) -> str | None:
        if self.selected is None or self.selected >= len(self.choices):
            return None
        return str(self.choices[self.selected]["term"])

    async def choose(self, interaction: discord.Interaction, value: str) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        self.selected = int(value) if value.isdigit() and int(value) < len(self.choices) else None
        await self._refresh(interaction)

    async def turn_page(self, interaction: discord.Interaction, delta: int) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        self.page = (self.page + delta) % self.page_count
        self.selected = None  # 見えていない語を「削除」などで消さない
        await self._refresh(interaction)

    async def decide(self, interaction: discord.Interaction, action: str) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        term = self._term()
        if term is None:
            await self._refresh(interaction, "先に語を選んでください。")
            return
        repo = HandoverRepo(self.cog.db, self.guild_id)
        self.busy += 1
        try:
            if action == "remove":
                await repo.remove_term(term)
            else:
                await repo.decide_term(term, action, str(interaction.user.id))
            changed = await reapply_stage1(self.cog.db, self.guild_id)
        finally:
            self.busy -= 1
        self.selected = None
        label = {"active": "採用", "rejected": "却下", "remove": "削除"}[action]
        log.info("handover: 定型語を%s (guild=%s, 当て直し=%d)", label, self.guild_id, changed)
        await self._refresh(
            interaction, f"「{safe_text(term, 50)}」を{label}しました（1 段目を当て直した件数: {changed}）。"
        )

    async def set_max_len(self, interaction: discord.Interaction, raw: str) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        text = (raw or "").strip()
        settings = SettingsRepository(self.cog.db)
        if not text:
            await settings.delete(self.guild_id, KEY_CHATTER_MAX_LEN)
            notice = "短文の基準を解除しました（文字数による除外をしません）。"
        else:
            if not text.isdigit() or not 1 <= int(text) <= MAX_CHATTER_LEN:
                await _send(interaction, embed=error_embed(
                    f"1〜{MAX_CHATTER_LEN} の整数を入力してください。"))
                return
            await settings.set(self.guild_id, KEY_CHATTER_MAX_LEN, str(int(text)))
            notice = f"短文の基準を {int(text)} 文字にしました。"
        self.busy += 1
        try:
            changed = await reapply_stage1(self.cog.db, self.guild_id)
        finally:
            self.busy -= 1
        await self._refresh(interaction, f"{notice}（1 段目を当て直した件数: {changed}）")

    async def open_length(self, interaction: discord.Interaction) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        current = await SettingsRepository(self.cog.db).get_int(self.guild_id, KEY_CHATTER_MAX_LEN)
        try:
            await interaction.response.send_modal(ChatterLenModal(self, current))
        except discord.HTTPException as e:
            log.warning("handover: Modal を開けない (guild=%s): %s", self.guild_id,
                        type(e).__name__)

    @discord.ui.button(label="採用", style=discord.ButtonStyle.success, row=1)
    async def adopt(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.decide(interaction, "active")

    @discord.ui.button(label="却下", style=discord.ButtonStyle.secondary, row=1)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.decide(interaction, "rejected")

    @discord.ui.button(label="削除", style=discord.ButtonStyle.danger, row=1)
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.decide(interaction, "remove")

    @discord.ui.button(label="短文の基準を設定", style=discord.ButtonStyle.primary, row=2)
    async def set_length(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.open_length(interaction)

    @discord.ui.button(label="前の語", style=discord.ButtonStyle.secondary, row=2)
    async def prev_terms(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_page(interaction, -1)

    @discord.ui.button(label="次の語", style=discord.ButtonStyle.secondary, row=2)
    async def next_terms(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_page(interaction, 1)


def terms_embed(active: list[dict], candidates: list[dict], dists: dict[str, dict],
                max_len: int | None) -> discord.Embed:
    def term_lines(rows: list[dict]) -> str:
        lines = [f"- {safe_text(r['term'], 40)}（{r.get('hit_count') or 0} 回）" for r in rows]
        return bounded_lines(lines, 1000) if lines else "なし"

    basis = f"{max_len} 文字" if max_len else "未設定（定型語に完全一致する文だけを除外）"
    desc = (
        f"短文の基準: {basis}\n"
        "候補は、2 段目（LLM）で雑談と判定された同じ本文が 2 回以上現れたものです。"
        "採用した語だけが 1 段目の除外に使われます。却下した語は候補に再び出ません。"
    )
    embed = info_embed("定型語（雑談の除外）", desc)
    embed.add_field(name=f"候補（{len(candidates)} 件）", value=term_lines(candidates), inline=False)
    embed.add_field(name=f"採用済み（{len(active)} 件）", value=term_lines(active), inline=False)
    embed.add_field(name="文字数の分布: 雑談",
                    value=format_distribution(dists.get("chatter") or {}), inline=False)
    embed.add_field(name="文字数の分布: 引き継ぎ情報",
                    value=format_distribution(dists.get("info") or {}), inline=False)
    return embed


class _DocSelect(discord.ui.Select):
    def __init__(self, view: HistoryView):
        options = []
        for d in view.page_docs():
            options.append(discord.SelectOption(
                label=clip(f"{d['doc_id']} {d['team_name']}", 100), value=str(d["doc_id"]),
                description=clip(f"{_fmt_jst(d.get('created_at'))} / "
                                 f"{STATUS_LABELS.get(d.get('status'), d.get('status'))}", 100),
            ))
        super().__init__(placeholder="資料を選ぶ", options=options, row=0)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.view.choose(interaction, self.values[0])  # type: ignore[union-attr]


class HistoryView(_TimeoutGuard, TimeoutAwareView):
    """過去の資料の一覧から選び、Drive のリンクを返す。

    ``upload_failed`` の資料を選んだ人が班長以上なら、再アップロードのボタンを出す（P21）。
    ``delivered`` でも控えがあれば「Drive に上げ直す」ボタンを出す（Drive 側で消えたとき。仕様 8 章）。
    25 件を超える分はページを送って選ぶ。
    """

    def __init__(self, cog: HandoverCog, guild_id: int, owner_id: int, docs: list[dict],
                 *, team: str | None = None):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.docs = docs
        self.team = team
        self.selected: str | None = None
        self.page = 0
        self.can_reupload = False
        self._rebuild(can_reupload=False)

    @property
    def page_count(self) -> int:
        return max(1, -(-len(self.docs) // SELECT_MAX))

    def page_docs(self) -> list[dict]:
        start = self.page * SELECT_MAX
        return self.docs[start : start + SELECT_MAX]

    def _rebuild(self, *, can_reupload: bool) -> None:
        self.can_reupload = can_reupload
        self.clear_items()
        if self.docs:
            self.add_item(_DocSelect(self))
        if can_reupload:
            self.add_item(self.reupload)
        if self.page_count > 1:
            self.add_item(self.prev_docs)
            self.add_item(self.next_docs)

    async def turn_page(self, interaction: discord.Interaction, delta: int) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        self.page = (self.page + delta) % self.page_count
        self._rebuild(can_reupload=self.can_reupload)
        embed = history_embed(self.docs, self.team, page=self.page, page_count=self.page_count)
        await _edit_component(interaction, embed=embed, view=self.live())

    async def choose(self, interaction: discord.Interaction, doc_id: str) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        doc = await HandoverRepo(self.cog.db, self.guild_id).get_doc(str(doc_id))
        if doc is None:  # 別ギルドの資料 ID は読めない
            await _edit_component(interaction, embed=error_embed("資料が見つかりません。"),
                                  view=self.live())
            return
        self.selected = str(doc["doc_id"])
        can = await self._reuploadable(doc) and await self.cog.level_check(
            interaction, Level.L2
        )
        self._rebuild(can_reupload=bool(can))
        await _edit_component(interaction, embed=doc_embed(doc), view=self.live())

    async def _reuploadable(self, doc: dict | None) -> bool:
        """ボタンを出す資料か。``upload_failed`` は P21 のとおり。``delivered`` は Drive 側で
        消えたときの上げ直し（仕様 8 章）で、控えのファイルがあるときだけ。"""
        if not doc:
            return False
        status = doc.get("status")
        if status == "upload_failed":
            self.reupload.label = "Drive に再アップロード"
            return True
        if status == "delivered" and await self.cog.copy_of(self.guild_id, doc) is not None:
            self.reupload.label = "Drive に上げ直す"
            return True
        return False

    async def do_reupload(self, interaction: discord.Interaction) -> None:
        if await _deny_non_owner(interaction, self.owner_id):
            return
        if self.selected is None:
            return
        if not await self.cog.level_check(interaction, Level.L2):
            await _send(interaction, embed=error_embed("再アップロードは班長以上が実行できます。"))
            return
        try:
            await interaction.response.defer()
        except discord.HTTPException as e:
            log.warning("handover: defer に失敗 (guild=%s): %s", self.guild_id, type(e).__name__)
            return
        self.busy += 1
        try:
            ok, text = await self.cog.reupload(self.guild_id, self.selected)
        finally:
            self.busy -= 1
        doc = await HandoverRepo(self.cog.db, self.guild_id).get_doc(self.selected)
        self._rebuild(can_reupload=not ok and await self._reuploadable(doc))
        embed = doc_embed(doc) if doc else error_embed("資料が見つかりません。")
        embed.description = clip(f"{text}\n\n{embed.description or ''}", 4000)
        await _edit_component(interaction, embed=embed, view=self.live())

    @discord.ui.button(label="Drive に再アップロード", style=discord.ButtonStyle.primary, row=1)
    async def reupload(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.do_reupload(interaction)

    @discord.ui.button(label="前の資料", style=discord.ButtonStyle.secondary, row=2)
    async def prev_docs(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_page(interaction, -1)

    @discord.ui.button(label="次の資料", style=discord.ButtonStyle.secondary, row=2)
    async def next_docs(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.turn_page(interaction, 1)


def doc_embed(doc: dict) -> discord.Embed:
    status = STATUS_LABELS.get(doc.get("status"), doc.get("status"))
    lines = [
        f"資料 ID: `{doc['doc_id']}`",
        f"班: {safe_text(doc.get('team_name'))}",
        f"モード: {MODE_LABELS.get(doc.get('mode'), doc.get('mode'))}",
        f"作成: {_fmt_jst(doc.get('created_at'))}",
        f"状態: {status}",
    ]
    if doc.get("period_from") or doc.get("period_to"):
        lines.append(f"期間: {doc.get('period_from') or '最初'} 〜 {doc.get('period_to') or '最後'}")
    if doc.get("drive_link"):
        lines.append(f"Google Drive: {doc['drive_link']}")
    elif doc.get("status") == "upload_failed":
        lines.append("Drive への保存に失敗しました。控えは Bot のサーバーに残っています。")
    return info_embed("引き継ぎ資料", "\n".join(lines))


def history_embed(docs: list[dict], team: str | None, *, page: int = 0,
                  page_count: int | None = None) -> discord.Embed:
    """そのページ（25 件）の資料の一覧。件数の上限（HISTORY_LIMIT）で切ったときはそう書く。"""
    page_count = page_count or max(1, -(-len(docs) // SELECT_MAX))
    shown = docs[page * SELECT_MAX : (page + 1) * SELECT_MAX]
    lines = [
        f"`{d['doc_id']}` {_fmt_jst(d.get('created_at'))} {safe_text(d.get('team_name'), 30)}"
        f" / {MODE_LABELS.get(d.get('mode'), d.get('mode'))}"
        f" / {STATUS_LABELS.get(d.get('status'), d.get('status'))}"
        for d in shown
    ]
    title = "引き継ぎ資料の履歴" + (f"（{clip(team, 50)}）" if team else "")
    tail = "\n\n下のメニューで選ぶとリンクを表示します。"
    if page_count > 1:
        tail += f"\n{page + 1} / {page_count} ページ（全 {len(docs)} 件。「前の資料」「次の資料」で切り替え）"
    if len(docs) >= HISTORY_LIMIT:
        tail += (f"\n新しい順に {HISTORY_LIMIT} 件までを表示しています。古い資料は `team` で"
                 "班を絞って探してください。")
    return info_embed(title, bounded_lines(lines, 3000) + tail)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


async def _default_level_check(interaction: discord.Interaction, level: Level) -> bool:
    return await is_self_or_level(interaction, None, level)


class HandoverCog(commands.Cog):
    group = app_commands.Group(
        name="handover", description="引き継ぎ資料（フォーラムの投稿から Word の資料を作る）",
        guild_only=True,
    )

    def __init__(
        self,
        bot: Any,
        *,
        db: Any = None,
        settings: HandoverSettings | None = None,
        store: AssetStore | None = None,
        collector: Collector | None = None,
        fetch_url: FetchUrl | None = None,
        now: Callable[[], datetime] | None = None,
        llm: LLMClient | None = _DEFAULT,
        drive: DriveClient | None = None,
        build_document: Callable[..., Awaitable[Any]] | None = None,
        trace_source: Callable[..., Awaitable[dict | None]] | None = None,
        level_check: LevelCheck | None = None,
    ) -> None:
        self.bot = bot
        self.settings = settings or HandoverSettings.from_env()
        self.db = db if db is not None else bot.db
        self.store = store or AssetStore(self.settings.storage_dir)
        self.collector = collector or Collector(
            self.db, self.store, fetch_url=fetch_url, now=now,
            max_asset_bytes=self.settings.max_asset_bytes,
        )
        self.now = now or _utc_now
        # LLM・Drive の SDK はここでは読み込まない（各実装が最初の呼び出しで遅延 import）
        self.llm = AnthropicLLM(self.settings) if llm is _DEFAULT else llm
        self.drive = drive or GoogleDriveClient(
            self.settings.google_service_account_file,
            oauth_token_file=self.settings.google_oauth_token_file,
        )
        self.build_document = build_document or pipeline.build_document
        self.trace_source = trace_source or pipeline.trace_source
        self.level_check: LevelCheck = level_check or _default_level_check
        #: 実行中の build（ギルド・班の組）。プロセス内のロック（仕様 9 章「二重実行しない」）
        self._building: set[tuple[int, str]] = set()
        #: 再アップロード中の資料（ギルド・資料 ID の組）
        self._reuploading: set[tuple[int, str]] = set()

    async def cog_load(self) -> None:
        self.nightly_sweep.start()

    async def cog_unload(self) -> None:
        self.nightly_sweep.cancel()

    # -- イベント ---------------------------------------------------------

    @commands.Cog.listener()
    async def on_thread_create(self, thread: Any) -> None:
        try:
            await self.collector.handle_thread_create(thread)
        except Exception as e:  # noqa: BLE001  1 イベントの失敗を他へ波及させない
            log.warning("投稿の保存に失敗 (thread=%s): %s", getattr(thread, "id", None),
                        type(e).__name__)

    @commands.Cog.listener()
    async def on_message(self, message: Any) -> None:
        if getattr(message, "guild", None) is None:
            return  # DM
        try:
            await self.collector.handle_message(message)
        except Exception as e:  # noqa: BLE001
            log.warning("メッセージの保存に失敗 (guild=%s, message=%s): %s",
                        message.guild.id, getattr(message, "id", None), type(e).__name__)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: Any) -> None:
        guild_id = getattr(payload, "guild_id", None)
        if guild_id is None:
            return  # DM

        async def fetch_message(message_id: int) -> Any:
            channel = await self._resolve_channel(int(guild_id), int(payload.channel_id))
            if channel is None:
                raise discord.NotFound(_NoResponse(), "channel not found")
            return await channel.fetch_message(message_id)

        try:
            await self.collector.handle_raw_message_edit(payload, fetch_message=fetch_message)
        except Exception as e:  # noqa: BLE001
            log.warning("編集の保存に失敗 (guild=%s, message=%s): %s", guild_id,
                        getattr(payload, "message_id", None), type(e).__name__)

    async def _resolve_channel(self, guild_id: int, channel_id: int) -> Any | None:
        """そのギルドの中でだけチャンネル（スレッド）を解決する。"""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return None
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                return None
        if getattr(getattr(channel, "guild", None), "id", None) != guild_id:
            return None
        return channel

    # -- 夜間スイープ ------------------------------------------------------

    @tasks.loop(time=SWEEP_TIME)
    async def nightly_sweep(self) -> None:
        await self.run_sweep()
        await self.warn_storage_if_full()

    @nightly_sweep.before_loop
    async def _before_sweep(self) -> None:
        await self.bot.wait_until_ready()

    async def run_sweep(self) -> dict[int, list[SyncReport]]:
        """登録のあるギルドの全フォーラムを同期する。ギルド・フォーラムごとに例外を握る。"""
        try:
            guild_ids = await registered_guild_ids(self.db)
        except Exception as e:  # noqa: BLE001
            log.warning("スイープの対象ギルドを取得できなかった: %s", type(e).__name__)
            return {}
        results: dict[int, list[SyncReport]] = {}
        for guild_id in guild_ids:
            try:
                results[guild_id] = await self._sweep_guild(guild_id)
            except Exception as e:  # noqa: BLE001  ギルド間の影響を遮断
                log.warning("スイープに失敗 (guild=%s): %s", guild_id, type(e).__name__)
        return results

    async def _sweep_guild(self, guild_id: int) -> list[SyncReport]:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return []  # 退出済み（データは削除ジョブが扱う）
        reports: list[SyncReport] = []
        for row in await HandoverRepo(self.db, guild_id).list_forums(enabled_only=True):
            channel_id = int(row["channel_id"])
            try:
                forum = await self._resolve_channel(guild_id, channel_id)
                if forum is None or getattr(forum, "type", None) != discord.ChannelType.forum:
                    log.warning("登録したフォーラムが見つからない (guild=%s, forum=%s)",
                                guild_id, channel_id)
                    continue
                report = await self.collector.sync_forum(guild, forum)
                reports.append(report)
                if report.failed_threads or report.intent_suspect:
                    log.warning(
                        "スイープで取れなかった投稿がある (guild=%s, forum=%s, 件数=%d,"
                        " intent_suspect=%s)", guild_id, channel_id,
                        len(report.failed_threads), report.intent_suspect,
                    )
            except Exception as e:  # noqa: BLE001  フォーラム間の影響を遮断
                log.warning("フォーラムの同期に失敗 (guild=%s, forum=%s): %s",
                            guild_id, channel_id, type(e).__name__)
        return reports

    # -- 管理者への警告（P11） ----------------------------------------------

    async def _notify(self, text: str) -> None:
        """notify_admins を呼ぶ。何が起きても呼び出し側を失敗させない。"""
        try:
            await notify_admins(self.bot, text)
        except Exception as e:  # noqa: BLE001  警告の失敗で build・スイープを止めない
            log.warning("handover: 管理者への通知に失敗: %s", type(e).__name__)

    async def _usage_ratio(self) -> float | None:
        try:
            return await asyncio.to_thread(self.store.usage_ratio)
        except OSError as e:
            log.warning("handover: ストレージの使用率を取得できない: %s", type(e).__name__)
            return None

    async def warn_storage_if_full(self) -> bool:
        """使用率が 80% を超えていたら管理者に DM する（夜間スイープの終わりに 1 日 1 回）。"""
        ratio = await self._usage_ratio()
        if ratio is None or ratio <= STORAGE_WARN_RATIO:
            return False
        await self._notify(
            f"[引き継ぎ資料] ストレージの使用率が {ratio:.0%} です（80% を超えました）。"
            "保存先（HANDOVER_STORAGE_DIR）の容量を確かめてください。"
        )
        return True

    async def _warn_budget(self) -> None:
        budget = self.settings.monthly_budget_usd
        try:
            now = self.now().astimezone(JST)
            spent = await monthly_cost_usd(self.db, now.year, now.month)
            amount = f"（今月の累計 ${spent:.2f} / 上限 ${budget:.2f}）"
        except Exception as e:  # noqa: BLE001  金額が出せなくても警告は送る
            log.warning("handover: 当月の費用を取得できない: %s", type(e).__name__)
            amount = f"（上限 ${budget:.2f}）"
        await self._notify(
            f"[引き継ぎ資料] 今月の Claude API の利用額が上限の 80% を超えました{amount}。"
            "上限に達すると、その月は summary モードを止めて raw モードだけを受け付けます。"
        )

    # -- 共通 ---------------------------------------------------------------

    async def _team_ac(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        try:
            names = await HandoverRepo(self.db, interaction.guild.id).team_names()
        except Exception as e:  # noqa: BLE001  候補が出せなくてもコマンドは打てる
            log.warning("handover: 班の候補を取得できない: %s", type(e).__name__)
            return []
        cur = (current or "").strip().casefold()
        return [
            app_commands.Choice(name=n, value=n)
            for n in names
            if len(n) <= 100 and (not cur or cur in n.casefold())
        ][:SELECT_MAX]

    async def _channel_in(self, guild: Any, guild_id: int, channel_id: int) -> Any | None:
        """interaction のギルドの中でだけチャンネルを解決する。"""
        getter = getattr(guild, "get_channel_or_thread", None) or getattr(guild, "get_channel", None)
        channel = getter(channel_id) if getter else None
        if channel is None and hasattr(guild, "fetch_channel"):
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                return None
        if channel is None or getattr(getattr(channel, "guild", None), "id", None) != guild_id:
            return None
        if getattr(channel, "type", None) != discord.ChannelType.forum:
            return None
        return channel

    async def registered_forums(self, guild: Any, guild_id: int) -> tuple[list, list[str]]:
        """登録済みで有効なフォーラムを (解決できたもの, 解決できなかった ID) で返す。"""
        found, missing = [], []
        for row in await HandoverRepo(self.db, guild_id).list_forums(enabled_only=True):
            channel = await self._channel_in(guild, guild_id, int(row["channel_id"]))
            if channel is None:
                missing.append(str(row["channel_id"]))
            else:
                found.append(channel)
        return found, missing

    def build_context(self) -> pipeline.BuildContext:
        return pipeline.BuildContext(
            db=self.db, store=self.store, settings=self.settings, collector=self.collector,
            llm=self.llm, drive=self.drive, now=self.now,
        )

    async def save_drive_settings(self, guild_id: int, drive_raw: str, parent_raw: str) -> str | None:
        """Drive の設定を保存する。入力が不正ならエラーの文言を返す。"""
        drive_id = (drive_raw or "").strip()
        parent = (parent_raw or "").strip()
        if not _DRIVE_ID_RE.fullmatch(drive_id):
            return "保存先フォルダの ID は英数字・`-`・`_` で入力してください。"
        if parent and not _DRIVE_ID_RE.fullmatch(parent):
            return "親フォルダの ID は英数字・`-`・`_` で入力してください。"
        settings = SettingsRepository(self.db)
        await settings.set(guild_id, KEY_DRIVE_ID, drive_id)
        if parent:
            await settings.set(guild_id, KEY_DRIVE_PARENT, parent)
        else:
            await settings.delete(guild_id, KEY_DRIVE_PARENT)
        log.info("handover: Drive の設定を保存 (guild=%s)", guild_id)
        return None

    async def copy_of(self, guild_id: int, doc: dict) -> Path | None:
        """資料の控えのファイル。そのギルドのフォルダの中に実在するときだけ返す。"""
        raw_path = str(doc.get("file_path") or "")
        if not raw_path:
            return None
        try:
            path = self.store.doc_path(guild_id, Path(raw_path).name)
        except ValueError:
            return None

        def present() -> bool:
            return Path(raw_path).resolve() == path and path.is_file()

        return path if await asyncio.to_thread(present) else None

    async def reupload(self, guild_id: int, doc_id: str) -> tuple[bool, str]:
        """資料の控えを Drive に上げ直す。

        ``upload_failed``（P21）と、Drive 側で消えたときの ``delivered``（仕様 8 章）が対象。
        ``delivered`` を上げ直すと新しい Drive のファイルになり、``drive_file_id`` を更新する。
        """
        key = (guild_id, str(doc_id))
        if key in self._reuploading:
            return False, "この資料は再アップロード中です。"
        self._reuploading.add(key)
        try:
            repo = HandoverRepo(self.db, guild_id)
            doc = await repo.get_doc(str(doc_id))
            if doc is None:
                return False, "資料が見つかりません。"
            if doc.get("status") not in REUPLOADABLE_STATUSES:
                return False, "この資料は再アップロードの対象ではありません。"
            path = await self.copy_of(guild_id, doc)
            if path is None:
                return False, "控えのファイルが見つかりません。"
            settings = SettingsRepository(self.db)
            drive_id = (await settings.get(guild_id, KEY_DRIVE_ID) or "").strip()
            if not drive_id:
                return False, "保存先フォルダが設定されていません（/handover setup）。"
            parent = (await settings.get(guild_id, KEY_DRIVE_PARENT) or "").strip() or None
            try:
                uploaded = await self.drive.upload(
                    local_path=path, filename=path.name, team_name=str(doc["team_name"]),
                    drive_id=drive_id, parent_folder_id=parent,
                )
            except DriveConfigError as e:
                log.error("handover: 再アップロードできない。Drive の設定の誤り (guild=%s, doc=%s): %s",
                          guild_id, doc_id, e)
                return False, (f"Google Drive の設定に誤りがあります（{safe_text(str(e), 200)}）。"
                               "Bot の運営者に設定の確認を依頼してください。")
            except Exception as e:  # noqa: BLE001  失敗は控えを残したまま返す
                log.warning("handover: 再アップロードに失敗 (guild=%s, doc=%s): %s",
                            guild_id, doc_id, type(e).__name__)
                return False, "Google Drive への保存にまた失敗しました。時間をおいて再試行してください。"
            await repo.update_doc(str(doc_id), status="delivered", drive_file_id=uploaded.file_id,
                                  drive_link=uploaded.web_link, failure_detail=None)
            if doc.get("status") == "delivered":
                return True, "Google Drive に上げ直しました（新しいファイルです）。"
            return True, "Google Drive に保存しました。"
        finally:
            self._reuploading.discard(key)

    # -- build ------------------------------------------------------------

    async def run_build(
        self,
        guild: Any,
        guild_id: int,
        *,
        user_id: int,
        team: str,
        mode: str,
        since: date | None,
        until: date | None,
        reply: Reply,
    ) -> Any | None:
        """build を 1 回走らせ、同じメッセージ（``reply``）を段ごとに更新する。

        呼び出し側がロックを持っていること。結果の BuildResult を返す（例外なら None）。
        トークンの期限が切れたら、結果だけをチャンネルへ送る（``Reply``）。
        """
        await reply.progress(content=None, embed=progress_embed(team, mode, None), view=None)

        async def progress(stage: str) -> None:
            await reply.progress(embed=progress_embed(team, mode, stage), view=None)

        forums, missing = await self.registered_forums(guild, guild_id)
        if missing or not forums:
            text = ("収集するフォーラムが登録されていません。`/handover setup` で登録してください。"
                    if not forums and not missing else
                    f"登録したフォーラムのうち {len(missing)} 件を開けませんでした"
                    "（削除されたか、Bot に閲覧権限がありません）。資料は作っていません。")
            await reply.final(embed=error_embed(text), view=None)
            return None
        try:
            result = await self.build_document(
                self.build_context(), guild, forums=forums, team_name=team, mode=mode,
                since=since, until=until, created_by=str(user_id), progress=progress,
            )
        except Exception as e:  # noqa: BLE001  想定外の失敗は返事にして、ロックを残さない
            log.warning("handover: build に失敗 (guild=%s, team_len=%d): %s",
                        guild_id, len(team), type(e).__name__)
            await reply.final(embed=error_embed(
                "資料の作成中にエラーが起きました。時間をおいて再試行してください。"), view=None)
            return None

        if result.budget_warning:
            await self._warn_budget()

        embed = result_embed(guild_id, result, team=team, mode=mode)
        if result.status == "llm_unavailable" and mode == "summary":
            await self._offer_raw(guild, guild_id, user_id=user_id, team=team, since=since,
                                  until=until, reply=reply, embed=embed)
            return result
        await reply.final(embed=embed, view=None)
        return result

    async def _offer_raw(self, guild: Any, guild_id: int, *, user_id: int, team: str,
                         since: date | None, until: date | None,
                         reply: Reply, embed: discord.Embed) -> None:
        """LLM の障害のとき、raw に切り替えるかを実行者にボタンで確かめる（仕様 10 章）。"""

        async def on_confirm(button_interaction: discord.Interaction) -> None:
            key = (guild_id, team)
            if key in self._building:
                await _send(button_interaction, embed=info_embed(
                    "実行中", "この班の資料は今作成中です。終わってから確かめてください。"))
                return
            self._building.add(key)
            try:
                await self.run_build(guild, guild_id, user_id=user_id, team=team, mode="raw",
                                     since=since, until=until,
                                     reply=Reply(button_interaction))
            finally:
                self._building.discard(key)

        view = RawFallbackView(user_id, embed, on_confirm)
        embed.description = clip(
            f"{embed.description or ''}\n\n原文をそのまま並べる raw モードで作り直しますか？", 4000)
        message = await reply.final(embed=embed, view=view)
        if message is None:
            # 確認のボタンをどこにも出せない。raw を勝手に始めない（実行者の確認が要る）。
            # 失敗は handover_docs（failed）と /handover history から追える
            log.warning("handover: raw への切り替えの確認を出せなかった (guild=%s)", guild_id)
            view.stop()
            return
        view.message = message

    # -- コマンド ---------------------------------------------------------

    @group.command(name="setup", description="フォーラムを登録し、タグと班の対応・Drive の保存先を設定します。")
    @app_commands.describe(forum="引き継ぎ資料にするフォーラムチャンネル")
    @require_manage_guild_or(Level.L4)
    async def setup_cmd(self, interaction: discord.Interaction, forum: discord.ForumChannel):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        if getattr(getattr(forum, "guild", None), "id", None) != guild_id:
            await _send(interaction, embed=error_embed("このサーバーのフォーラムを選んでください。"))
            return
        if not await _defer(interaction, ephemeral=True):
            return
        repo = HandoverRepo(self.db, guild_id)
        await repo.upsert_forum(str(forum.id), enabled=True)
        teams = [str(t["team_name"]) for t in await MemberRepository(self.db).list_teams(guild_id)]
        tags = [(str(t.id), str(t.name)) for t in getattr(forum, "available_tags", None) or []]
        mapping = await repo.get_tag_map(str(forum.id))
        log.info("handover: フォーラムを登録 (guild=%s, forum=%s)", guild_id, forum.id)
        view = SetupView(self, guild_id, interaction.user.id, str(forum.id), tags, teams, mapping)
        drive_set = bool(await SettingsRepository(self.db).get(guild_id, KEY_DRIVE_ID))
        notice = (f"フォーラム <#{forum.id}> を登録しました。"
                  + ("" if drive_set else "\nGoogle Drive の保存先が未設定です（下のボタン）。"))
        view.message = await _send(interaction, embed=view.embed(notice), view=view)

    @group.command(name="sync", description="フォーラムの全投稿を読み直して保存します（夜間の同期の手動版）。")
    @app_commands.describe(forum="対象のフォーラム（省略すると登録済みのすべて）")
    @require(Level.L2)
    async def sync_cmd(self, interaction: discord.Interaction,
                       forum: discord.ForumChannel | None = None):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        if not await _defer(interaction, ephemeral=True):
            return
        guild = interaction.guild
        if forum is not None:
            registered = {str(f["channel_id"]) for f in
                          await HandoverRepo(self.db, guild_id).list_forums(enabled_only=True)}
            if str(forum.id) not in registered or getattr(
                getattr(forum, "guild", None), "id", None
            ) != guild_id:
                await _send(interaction, embed=error_embed(
                    "このフォーラムは登録されていません。`/handover setup` で登録してください。"))
                return
            forums, missing = [forum], []
        else:
            forums, missing = await self.registered_forums(guild, guild_id)
        if not forums and not missing:
            await _send(interaction, embed=error_embed(
                "フォーラムが登録されていません。`/handover setup` で登録してください。"))
            return
        lines: list[str] = []
        failed: list[dict] = []
        warn_intent = False
        for f in forums:
            try:
                report = await self.collector.sync_forum(guild, f)
            except Exception as e:  # noqa: BLE001  1 つのフォーラムの失敗で他を止めない
                log.warning("handover: 同期に失敗 (guild=%s, forum=%s): %s",
                            guild_id, getattr(f, "id", None), type(e).__name__)
                lines.append(f"- <#{f.id}>: 同期に失敗しました")
                continue
            failed.extend(report.failed_threads)
            warn_intent = warn_intent or report.intent_suspect
            lines.append(
                f"- <#{f.id}>: 投稿 {report.threads_synced} 件 / メッセージ {report.messages_seen} 件"
                f" / 欠落画像 {report.missing_assets} 件"
            )
        for cid in missing:
            lines.append(f"- フォーラム {cid}: 開けませんでした（削除されたか、閲覧権限がありません）")
        desc = "\n".join(lines)
        if warn_intent:
            desc += ("\n\n本文が空のメッセージが多いため、同期を止めました。Bot の "
                     "Message Content Intent が有効か確かめてください。")
        if failed:
            desc += ("\n\n**取得できなかった投稿**\n"
                     + bounded_lines(_failed_thread_lines(guild_id, failed), 2000))
        make = error_embed if (failed or warn_intent or missing) else (
            lambda d: success_embed("同期しました", d))
        # 同期は長くかかりうる。トークンの期限が切れていたら結果をチャンネルへ送る（Reply）
        async def followup(**kwargs: Any) -> Any:
            return await interaction.followup.send(ephemeral=True, wait=True, **kwargs)

        await Reply(interaction, primary=followup).final(embed=make(clip(desc, 4000)))

    @group.command(name="build", description="班の引き継ぎ資料を作って Google Drive に保存します。")
    @app_commands.describe(team="班（タグの対応で決めた班）", mode="summary（要約）か raw（原文）",
                           since="この日から（YYYY-MM-DD。省略すると最初から）",
                           until="この日まで（YYYY-MM-DD。省略すると最後まで）")
    @app_commands.choices(mode=[
        app_commands.Choice(name="summary（要約）", value="summary"),
        app_commands.Choice(name="raw（原文）", value="raw"),
    ])
    @app_commands.autocomplete(team=_team_ac)
    @require(Level.L2)
    async def build_cmd(self, interaction: discord.Interaction, team: str,
                        mode: app_commands.Choice[str] | None = None,
                        since: str | None = None, until: str | None = None):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        mode_value = mode.value if mode is not None else "summary"
        if mode_value not in pipeline.MODES:
            await _send(interaction, embed=error_embed("mode は summary か raw を選んでください。"))
            return
        try:
            since_d, until_d = parse_date(since), parse_date(until)
        except ValueError:
            await _send(interaction, embed=error_embed("日付は YYYY-MM-DD の形で入力してください。"))
            return
        if since_d and until_d and since_d > until_d:
            await _send(interaction, embed=error_embed("since は until より前の日付にしてください。"))
            return
        team = (team or "").strip()
        if team not in await HandoverRepo(self.db, guild_id).team_names():
            await _send(interaction, embed=error_embed(
                "その班はタグの対応にありません。`/handover setup` でタグと班を対応付けてください。"))
            return
        key = (guild_id, team)
        if key in self._building:
            await _send(interaction, embed=info_embed(
                "実行中", "この班の資料は今作成中です。終わってからもう一度実行してください。"))
            return
        self._building.add(key)  # 確認と登録の間に await を挟まない
        try:
            if not await _defer(interaction, ephemeral=False):
                return
            await self.run_build(interaction.guild, guild_id, user_id=interaction.user.id,
                                 team=team, mode=mode_value, since=since_d, until=until_d,
                                 reply=Reply(interaction))
        finally:
            self._building.discard(key)

    @group.command(name="trace", description="出典 ID から元メッセージのジャンプ URL と原文を表示します。")
    @app_commands.describe(doc="資料 ID（HD-…）", source="出典 ID（S-012 など）")
    @require(Level.L1)
    async def trace_cmd(self, interaction: discord.Interaction, doc: str, source: str):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        if not await _defer(interaction, ephemeral=True):
            return
        doc_id, source_id = normalize_doc_id(doc), normalize_source_id(source)
        found = await self.trace_source(self.db, guild_id, doc_id, source_id)
        if not found:  # 別ギルドの資料 ID は何も返さない
            await _send(interaction, embed=error_embed(
                "その資料 ID と出典 ID の組は、このサーバーの資料に見つかりません。"))
            return
        content = str(found.get("content") or "")
        if len(content) > TRACE_CONTENT_LIMIT:
            rest = len(content) - TRACE_CONTENT_LIMIT
            content = content[:TRACE_CONTENT_LIMIT] + f"\n…（以下 {rest} 文字を省略）"
        embed = info_embed(f"出典 {source_id}（{doc_id}）", content or "（本文なし）")
        embed.add_field(name="投稿者", value=safe_text(found.get("author_name"), 100) or "—")
        embed.add_field(name="日時", value=_fmt_jst(found.get("created_at")))
        embed.add_field(name="状態", value=safe_text(found.get("state"), 100) or "—")
        embed.add_field(name="元メッセージ", value=str(found.get("jump_url") or "—"), inline=False)
        await _send(interaction, embed=embed)

    @group.command(name="history", description="過去に作った引き継ぎ資料の一覧と Drive のリンクを表示します。")
    @app_commands.describe(team="班（省略するとすべて）")
    @app_commands.autocomplete(team=_team_ac)
    @require(Level.L1)
    async def history_cmd(self, interaction: discord.Interaction, team: str | None = None):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        if not await _defer(interaction, ephemeral=True):
            return
        team = (team or "").strip() or None
        docs = await HandoverRepo(self.db, guild_id).list_docs(team_name=team, limit=HISTORY_LIMIT)
        if not docs:
            await _send(interaction, embed=info_embed(
                "引き継ぎ資料の履歴", "まだ資料がありません。`/handover build` で作れます。"))
            return
        view = HistoryView(self, guild_id, interaction.user.id, docs, team=team)
        view.message = await _send(interaction, embed=history_embed(docs, team), view=view)

    @group.command(name="status", description="同期の状況・未分類の投稿・欠落画像・ストレージ使用率を表示します。")
    @require(Level.L2)
    async def status_cmd(self, interaction: discord.Interaction):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        if not await _defer(interaction, ephemeral=True):
            return
        await _send(interaction, embed=await self.status_embed(guild_id))

    async def status_embed(self, guild_id: int) -> discord.Embed:
        repo = HandoverRepo(self.db, guild_id)
        counts = await repo.status_counts()
        forums = await repo.list_forums(enabled_only=True)
        untagged = await repo.list_untagged_threads()
        missing = await repo.list_missing_assets()
        ratio = await self._usage_ratio()

        head = [
            f"最終同期: {_fmt_jst(counts.get('last_synced_at'))}",
            (f"登録フォーラム: {counts.get('forums', 0)} / 投稿: {counts.get('threads', 0)}"
             f" / メッセージ: {counts.get('messages', 0)}"),
        ]
        if ratio is None:
            head.append("ストレージ使用率: 取得できませんでした")
        else:
            head.append(f"ストレージ使用率: {ratio:.0%}")
            if ratio > STORAGE_WARN_RATIO:
                head.append("**警告: ストレージの使用率が 80% を超えています。** 管理者に連絡してください。")
        if any(f.get("intent_suspect") for f in forums):
            head.append("**警告: 前回の同期で本文が空のメッセージが多く、同期を止めました。**"
                        " Bot の Message Content Intent を確かめてください。")

        shown = untagged[:UNTAGGED_SHOWN]
        lines = [f"- {safe_text(t.title or '(無題)', 60)} {thread_url(guild_id, t.thread_id)}"
                 for t in shown]
        body = f"\n\n**未分類の投稿（班のタグが無い）: {len(untagged)} 件**"
        if untagged:
            body += ("\n資料に載りません。フォーラムで班のタグを付けてください。\n"
                     + bounded_lines(lines, 2400, total=len(untagged)))
        desc = "\n".join(head) + body
        embed = info_embed("引き継ぎ資料の状況", clip(desc, 3000))

        # 欠落画像（該当投稿ごとに）
        by_thread: dict[str, list[str]] = {}
        for a in missing:
            msg = await repo.get_message(a.message_id)
            tid = msg.thread_id if msg is not None else ""
            by_thread.setdefault(tid, []).append(a.filename)
        miss_lines = []
        for tid, names in by_thread.items():
            thread = await repo.get_thread(tid) if tid else None
            title = safe_text(thread.title if thread else "(不明な投稿)", 40)
            url = thread_url(guild_id, tid) if tid else ""
            miss_lines.append(f"- {title}（{len(names)} 枚） {url}".rstrip())
        embed.add_field(
            name=f"欠落画像: {len(missing)} 枚",
            value=bounded_lines(miss_lines, 1000) if miss_lines else "なし",
            inline=False,
        )
        excluded = counts.get("excluded") or {}
        ex_lines = [f"- {EXCLUDED_LABELS.get(k, k)}: {v} 件" for k, v in sorted(excluded.items())]
        embed.add_field(
            name=f"雑談として除外: {sum(excluded.values())} 件",
            value="\n".join(ex_lines) if ex_lines else "なし",
            inline=False,
        )
        return embed

    @group.command(name="terms", description="雑談の定型語（候補と採用済み）と短文の基準を確認・設定します。")
    @require(Level.L2)
    async def terms_cmd(self, interaction: discord.Interaction):
        guild_id = await ensure_guild(interaction)
        if guild_id is None:
            return
        if not await _defer(interaction, ephemeral=True):
            return
        view = TermsView(self, guild_id, interaction.user.id)
        embed = await view.load()
        view.message = await _send(interaction, embed=embed, view=view)


class RawFallbackView(_TimeoutGuard, ConfirmView):
    """LLM の障害のとき「raw モードで作り直す」を確かめる。押せるのは実行者だけ。

    タイムアウトしたら何もしない（ボタンを外すだけ）。押された後（raw の build の実行中）に
    タイムアウトの期限が来ても、表示を「時間切れ」に書き換えない（``_TimeoutGuard``）。
    """

    timeout_title = "時間切れです"
    timeout_message = "資料は作っていません。必要なら `/handover build mode: raw` を実行してください。"

    def __init__(self, owner_id: int, embed: discord.Embed,
                 on_confirm: Callable[[discord.Interaction], Awaitable[None]]):
        super().__init__(
            owner_id, embed, on_confirm, timeout=RAW_CONFIRM_TIMEOUT,
            confirm_label="raw モードで作る", cancel_label="やめる",
            cancel_title="中止しました", cancel_message="資料は作っていません。",
        )


class _NoResponse:
    """``discord.NotFound`` を API の応答なしで作るための最小の応答。"""

    status = 404
    reason = "Not Found"
