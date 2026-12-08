"""build 全体の進行（plan 4.12、仕様 4 章の順序・10 章のエラー時の挙動と費用の上限）。

収集 → 保存 → 要約 → 生成 → 検証 → 配信 の順に進める。

- 収集: 対象フォーラムを collector で同期する（P20）。取れなかった投稿があれば止める
- 対象の投稿と期間（P12）を決めた直後に ``repo.list_image_assets_in_scope`` で画像の
  期待集合（``db_images``）を引く。これは DocPlan を組み立てる経路を通さない（plan 4.9）。
  欠落があれば .docx を作らずに止める
- 要約: LLM に渡すのは出典 ID・日付・表示名・本文だけ。出典 ID は資料全体の通し番号で、
  LLM に渡した ID がそのまま資料の出典 ID になる（P6、W0 の仮決め 8・29）
- 生成と検証は重い同期処理なので ``asyncio.to_thread`` で呼ぶ
- ``handover_docs`` の行は対象が決まった時点で ``building`` で作り、どの終わり方でも
  状態・トークン数・概算額を更新する（P11）

DB へのアクセスは ``HandoverRepo(db, guild_id)`` を通す（ギルドをまたぐのは月の費用の
合計 ``monthly_cost_usd`` だけ）。ログには本文・API キー・サービスアカウントのパスを出さない。
重いライブラリ（docx・PIL など）はこのモジュールの import では読み込まない。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from cogs.handover import chatter, docx_builder, verifier
from cogs.handover.drive import DriveClient, DriveConfigError, drive_config_problem
from cogs.handover.llm import LLMClient, LLMError, LLMUnavailable, estimate_cost_usd
from cogs.handover.models import (
    SECTION_KEYS,
    AssetRow,
    DocFile,
    DocImage,
    DocPlan,
    DocThread,
    MessageSnap,
    SourceEntry,
    Statement,
    ThreadSnap,
    ThreadSummary,
)
from cogs.handover.repo import HandoverRepo, monthly_cost_usd, teams_for_thread
from cogs.handover.settings import (
    KEY_CHATTER_MAX_LEN,
    KEY_DRIVE_ID,
    KEY_DRIVE_PARENT,
    HandoverSettings,
)
from cogs.handover.storage import AssetStore
from cogs.handover.summarizer import summarize_team, summarize_thread
from cogs.handover.verifier import ExpectedImage, VerifyReport

if TYPE_CHECKING:
    from cogs.handover.collector import Collector

log = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")

MODES = ("summary", "raw")
STAGE_COLLECT = "収集"
STAGE_SUMMARIZE = "要約"
STAGE_GENERATE = "生成"
STAGE_VERIFY = "検証"
STAGE_DELIVER = "配信"

#: 費用の警告を出す割合（P11）
BUDGET_WARNING_RATIO = 0.8

STATE_NORMAL = "通常"
STATE_DELETED = "削除済み"

# 1 段目の除外理由（raw モードでも除外する）
_STAGE1_REASONS = frozenset({chatter.REASON_EMOJI_ONLY, chatter.REASON_TERM})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def split_assets(rows: list[AssetRow]) -> tuple[list[AssetRow], list[AssetRow]]:
    """資料に載せる添付を (画像, 画像以外) に分ける（DocPlan の画像の選別）。

    BuildContext.split_assets の既定。検証が DocPlan の取りこぼしを捕まえることを確かめる
    テストは、ここを差し替えて画像を落とす。
    """
    images = [r for r in rows if r.is_image]
    files = [r for r in rows if not r.is_image]
    return images, files


@dataclass
class BuildContext:
    db: Any
    store: AssetStore
    settings: HandoverSettings
    collector: Collector
    llm: LLMClient | None
    drive: DriveClient
    now: Callable[[], datetime] = _utc_now
    # 以下は差し替えられる処理（既定は本物）。テストが呼び出しのスレッドを記録したり、
    # DocPlan の選別を壊したりするために渡す。Cog のモジュール変数に mock.patch を当てない
    split_assets: Callable[[list[AssetRow]], tuple[list[AssetRow], list[AssetRow]]] = split_assets
    build_docx: Callable[..., None] = docx_builder.build_docx
    verify_docx: Callable[..., VerifyReport] = verifier.verify_docx


@dataclass
class BuildResult:
    status: str  # 'delivered' | 'verify_failed' | 'upload_failed' | 'collect_failed'
    # | 'llm_unavailable' | 'budget_blocked' | 'no_content' | 'not_configured'
    doc_id: str | None = None
    drive_link: str | None = None
    file_path: str | None = None
    report: VerifyReport | None = None
    failed_threads: list[dict] = field(default_factory=list)
    missing_images: list[dict] = field(default_factory=list)
    budget_warning: bool = False
    message: str = ""


# ---------------------------------------------------------------------------
# 小物
# ---------------------------------------------------------------------------


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _jst_iso(value: str | None) -> str:
    dt = _parse(value)
    return dt.astimezone(JST).isoformat() if dt is not None else str(value or "")


def _jst_date(value: str | None) -> str:
    dt = _parse(value)
    return dt.astimezone(JST).strftime("%Y-%m-%d") if dt is not None else str(value or "")[:10]


def _source_id(n: int) -> str:
    """資料ごとの通し番号（P6）。3 桁、1000 件以降は桁が増える。"""
    return f"S-{n:03d}"


def message_state(msg: MessageSnap) -> str:
    """出典一覧の状態（仕様 5 章）。"""
    if msg.deleted_at:
        return STATE_DELETED
    if msg.edited_at:
        return f"編集あり（最終 {_jst_date(msg.edited_at)}）"
    return STATE_NORMAL


def _period_bounds(since: date | None, until: date | None) -> tuple[datetime | None, datetime | None]:
    """JST の日付の両端を含む期間を [since 0 時, until の翌日 0 時) に直す（P12）。"""
    lo = datetime.combine(since, time(0), JST) if since is not None else None
    hi = datetime.combine(until + timedelta(days=1), time(0), JST) if until is not None else None
    return lo, hi


def _in_period(msg: MessageSnap, lo: datetime | None, hi: datetime | None) -> bool:
    if lo is None and hi is None:
        return True
    dt = _parse(msg.created_at)
    if dt is None:
        return False
    return (lo is None or dt >= lo) and (hi is None or dt < hi)


async def _report_progress(progress: Callable[[str], Awaitable[None]] | None, stage: str) -> None:
    if progress is None:
        return
    try:
        await progress(stage)
    except Exception as exc:  # noqa: BLE001  進捗の表示の失敗で build を止めない
        log.warning("handover build: progress callback failed (%s)", type(exc).__name__)


def _abspath(store: AssetStore, rel: str | None) -> Path | None:
    if not rel:
        return None
    try:
        return store.abspath(rel)
    except ValueError:
        return None


def _expected_images(
    store: AssetStore, rows: list[AssetRow], guild_id: int, thread_of: dict[str, str]
) -> list[ExpectedImage]:
    """DB の行から検証の期待値を作る（同期。to_thread で呼ぶ）。"""
    out = []
    for r in rows:
        tid = thread_of.get(r.message_id, "")
        out.append(
            ExpectedImage(
                asset_id=r.asset_id,
                filename=r.filename,
                jump_url=verifier.jump_url(guild_id, tid, r.message_id),
                status=r.status,
                abspath=_abspath(store, r.storage_path),
            )
        )
    return out


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("handover build: could not remove an unverified document")


# ---------------------------------------------------------------------------
# 対象の選別
# ---------------------------------------------------------------------------


@dataclass
class _ThreadScope:
    thread: ThreadSnap
    messages: list[MessageSnap]  # 対象のメッセージ（期間内 + スターター）。古い順
    all_messages: list[MessageSnap]  # その投稿の DB 上の全メッセージ


async def stage1_rules(db: Any, guild_id: int) -> tuple[set[str], int | None]:
    """そのギルドの 1 段目の規則（採用済みの定型語、短文の基準）。"""
    from repositories.settings_repository import SettingsRepository

    repo = HandoverRepo(db, int(guild_id))
    terms = {str(t["term"]) for t in await repo.list_terms(status="active")}
    max_len = await SettingsRepository(db).get_int(int(guild_id), KEY_CHATTER_MAX_LEN)
    if max_len is not None and max_len <= 0:
        max_len = None
    return terms, max_len


def stage1_target(msg: MessageSnap, terms: set[str], max_len: int | None) -> str | None:
    """今の規則で当て直した後の ``excluded_reason``（plan 9 節。この規則はここだけに置く）。

    - 1 段目が当たれば、その理由（``emoji_only`` / ``term``）。2 段目の ``llm_chatter`` より優先する
    - 当たらなければ、いままで 1 段目の理由だった行は NULL（次の summary で 2 段目にかけ直す）
    - それ以外（NULL、当たらない ``llm_chatter``）はそのまま
    """
    reason = chatter.stage1_reason(msg, terms, max_len)
    if reason is not None:
        return reason
    if msg.excluded_reason in _STAGE1_REASONS:
        return None
    return msg.excluded_reason


async def reapply_stage1(
    repo: HandoverRepo, msgs: list[MessageSnap], terms: set[str], max_len: int | None
) -> tuple[list[MessageSnap], int]:
    """1 段目を今の規則で当て直して DB に書く。(当て直した後のメッセージ, 変えた件数)。

    build（このモジュール）と、定型語・基準を変えたとき（commands）の両方がこれを呼ぶ。
    1 段目の除外が外れた行は ``llm_class`` も NULL に戻す（P15）。``llm_chatter`` から
    1 段目の理由に変わった行の ``llm_class`` はそのまま（``chatter``）。
    """
    out = []
    changed = 0
    for m in msgs:
        target = stage1_target(m, terms, max_len)
        if target != m.excluded_reason:
            await repo.set_excluded_reason(m.message_id, target)
            llm_class = m.llm_class
            if m.excluded_reason in _STAGE1_REASONS and target is None:
                await repo.set_llm_class([m.message_id], None)
                llm_class = None
            m = replace(m, excluded_reason=target, llm_class=llm_class)
            changed += 1
        out.append(m)
    return out, changed


async def _select_threads(
    repo: HandoverRepo,
    forum_ids: set[str],
    team_name: str,
    lo: datetime | None,
    hi: datetime | None,
    terms: set[str],
    max_len: int | None,
) -> list[_ThreadScope]:
    maps = {cid: await repo.get_tag_map(cid) for cid in forum_ids}
    threads = [
        t
        for t in await repo.list_threads(include_deleted=True)
        if t.channel_id in forum_ids and team_name in teams_for_thread(t.tag_ids, maps[t.channel_id])
    ]
    threads.sort(key=lambda t: (_parse(t.created_at) or datetime.min.replace(tzinfo=timezone.utc),
                                int(t.thread_id) if t.thread_id.isdigit() else 0, t.thread_id))
    scopes = []
    for t in threads:
        msgs = await repo.list_messages(t.thread_id)
        if not any(_in_period(m, lo, hi) for m in msgs):
            continue
        msgs, _ = await reapply_stage1(repo, msgs, terms, max_len)
        in_scope = [m for m in msgs if m.is_starter or _in_period(m, lo, hi)]
        scopes.append(_ThreadScope(t, in_scope, msgs))
    return scopes


def _shown(msg: MessageSnap, mode: str) -> bool:
    """本文・原文アーカイブに載せるか（除外の扱い。仕様 4 章、P15）。"""
    if msg.is_starter:
        return True
    if mode == "raw":
        return msg.excluded_reason not in _STAGE1_REASONS
    return msg.excluded_reason is None


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------


class _Run:
    """1 回の build の状態（トークン数・資料の行）。"""

    def __init__(self, ctx: BuildContext, repo: HandoverRepo, spent_before: float):
        self.ctx = ctx
        self.repo = repo
        self.spent_before = spent_before
        self.doc_id: str | None = None
        self.input_tokens = 0
        self.output_tokens = 0
        self.image_count = 0
        self.source_count = 0
        self.thread_count = 0
        #: 書いたが検証に通っていない .docx。どの終わり方でも、これが残っていれば消す
        self.unverified_path: Path | None = None

    def add_tokens(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens += max(0, int(input_tokens or 0))
        self.output_tokens += max(0, int(output_tokens or 0))

    @property
    def cost(self) -> float:
        return estimate_cost_usd(self.input_tokens, self.output_tokens, self.ctx.settings)

    async def finish(self, doc_status: str, result: BuildResult, **fields: Any) -> BuildResult:
        """資料の行を最後の状態にして、費用の警告を判定する。"""
        result.doc_id = self.doc_id
        if self.doc_id is not None:
            await self.repo.update_doc(
                self.doc_id,
                status=doc_status,
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cost_usd=self.cost,
                image_count=self.image_count,
                source_count=self.source_count,
                thread_count=self.thread_count,
                **fields,
            )
        if self.cost > 0:
            result.budget_warning = await _crossed_warning(self.ctx, self.spent_before)
        return result


async def _month_cost(ctx: BuildContext) -> float:
    now = ctx.now().astimezone(JST)
    return await monthly_cost_usd(ctx.db, now.year, now.month)


async def _crossed_warning(ctx: BuildContext, before: float) -> bool:
    budget = ctx.settings.monthly_budget_usd
    if budget <= 0:
        return False
    after = await _month_cost(ctx)
    line = budget * BUDGET_WARNING_RATIO
    return before < line <= after


async def build_document(
    ctx: BuildContext,
    guild: Any,
    *,
    forums: list,
    team_name: str,
    mode: str = "summary",
    since: date | None = None,
    until: date | None = None,
    created_by: str,
    progress: Callable[[str], Awaitable[None]] | None = None,
) -> BuildResult:
    """班の引き継ぎ資料を作って Drive に保存する。"""
    if mode not in MODES:
        raise ValueError(f"不明な mode: {mode!r}")
    if since is not None and until is not None and since > until:
        raise ValueError("since が until より後")
    guild_id = int(guild.id)
    repo = HandoverRepo(ctx.db, guild_id, now=ctx.now)

    from repositories.settings_repository import SettingsRepository

    settings_repo = SettingsRepository(ctx.db)
    drive_id = (await settings_repo.get(guild_id, KEY_DRIVE_ID) or "").strip()
    if not drive_id:
        return BuildResult(
            "not_configured", message="保存先フォルダが設定されていません（/handover setup）。"
        )
    parent_id = (await settings_repo.get(guild_id, KEY_DRIVE_PARENT) or "").strip() or None
    # Drive に上げるためのホスト側の設定（OAuth のトークン等）。LLM を呼ぶ前に確かめる
    problem = await drive_config_problem(ctx.drive)
    if problem:
        log.error("handover build: Drive の設定の誤り (guild=%s): %s", guild_id, problem)
        return BuildResult(
            "not_configured",
            message=f"Google Drive に保存するための設定が足りません（{problem}）。"
                    "Bot の運営者に設定の確認を依頼してください。",
        )

    if mode == "summary" and ctx.llm is None:
        return BuildResult(
            "llm_unavailable", message="要約に使う LLM が設定されていません。raw モードなら作れます。"
        )

    spent_before = await _month_cost(ctx)
    if mode == "summary" and spent_before >= ctx.settings.monthly_budget_usd:
        return BuildResult(
            "budget_blocked",
            message="今月の LLM の利用額が上限に達しました。今月は raw モードだけ使えます。",
        )

    # --- 収集（P20）
    await _report_progress(progress, STAGE_COLLECT)
    failed: list[dict] = []
    intent_suspect = False
    for forum in forums:
        try:
            report = await ctx.collector.sync_forum(guild, forum)
        except Exception as exc:  # noqa: BLE001  1 つのフォーラムの失敗は一覧にして返す
            log.warning("handover build: sync failed (guild=%s, forum=%s): %s",
                        guild_id, getattr(forum, "id", "?"), type(exc).__name__)
            failed.append({"thread_id": str(getattr(forum, "id", "")),
                           "title": str(getattr(forum, "name", "") or ""),
                           "reason": type(exc).__name__})
            continue
        failed.extend(report.failed_threads)
        intent_suspect = intent_suspect or report.intent_suspect
    if intent_suspect:
        return BuildResult(
            "collect_failed", failed_threads=failed,
            message="本文が空のメッセージが多く、Message Content Intent が無効の疑いがあるため"
                    "収集を止めました。Bot の設定を確かめてください。",
        )
    if failed:
        return BuildResult(
            "collect_failed", failed_threads=failed,
            message=f"取得できなかった投稿が {len(failed)} 件あります。権限を確かめてください。",
        )

    # --- 対象の投稿と期間（P12）
    enabled = {str(f["channel_id"]) for f in await repo.list_forums(enabled_only=True)}
    forum_ids = {str(f.id) for f in forums} & enabled
    tag_names: dict[str, str] = {}
    for forum in forums:
        for tag in getattr(forum, "available_tags", None) or []:
            tag_names[str(tag.id)] = str(tag.name)
    lo, hi = _period_bounds(since, until)
    terms, max_len = await stage1_rules(ctx.db, guild_id)
    scopes = await _select_threads(repo, forum_ids, team_name, lo, hi, terms, max_len)
    if not scopes:
        return BuildResult("no_content", message="対象の期間に、この班の投稿がありません。")

    run = _Run(ctx, repo, spent_before)
    now = ctx.now()
    run.doc_id = await repo.create_doc(
        team_name=team_name, mode=mode,
        period_from=since.isoformat() if since else None,
        period_to=until.isoformat() if until else None,
        created_by=str(created_by), created_at=now.isoformat(),
    )
    run.thread_count = len(scopes)
    try:
        return await _build(ctx, run, guild_id, scopes, team_name=team_name, mode=mode,
                            since=since, until=until, lo=lo, hi=hi, now=now,
                            tag_names=tag_names, drive_id=drive_id, parent_id=parent_id,
                            progress=progress)
    except Exception as exc:
        log.warning("handover build failed (guild=%s, doc=%s): %s",
                    guild_id, run.doc_id, type(exc).__name__)
        try:
            await run.finish("failed", BuildResult("failed"), failure_detail=type(exc).__name__)
        except Exception:  # noqa: BLE001
            log.warning("handover build: could not record the failure (doc=%s)", run.doc_id)
        raise
    finally:
        # 想定外の例外・取り消しで止まったときも、検証に通っていない .docx を残さない
        if run.unverified_path is not None:
            path, run.unverified_path = run.unverified_path, None
            await asyncio.to_thread(_unlink_quietly, path)


async def _build(
    ctx: BuildContext,
    run: _Run,
    guild_id: int,
    scopes: list[_ThreadScope],
    *,
    team_name: str,
    mode: str,
    since: date | None,
    until: date | None,
    lo: datetime | None,
    hi: datetime | None,
    now: datetime,
    tag_names: dict[str, str],
    drive_id: str,
    parent_id: str | None,
    progress: Callable[[str], Awaitable[None]] | None,
) -> BuildResult:
    repo = run.repo
    thread_ids = [s.thread.thread_id for s in scopes]
    thread_of = {m.message_id: s.thread.thread_id for s in scopes for m in s.all_messages}
    known = {(s.thread.thread_id, m.message_id) for s in scopes for m in s.all_messages}

    # --- 画像の期待集合は DB から直接引く（DocPlan の組み立てを通さない。plan 4.9）
    until_iso = hi.isoformat() if hi is not None else None
    since_iso = lo.isoformat() if lo is not None else None
    db_rows = await repo.list_image_assets_in_scope(thread_ids, since_iso, until_iso)
    db_images = await asyncio.to_thread(_expected_images, ctx.store, db_rows, guild_id, thread_of)
    run.image_count = len(db_images)
    missing = await asyncio.to_thread(verifier.find_missing_images, db_images)
    if missing:
        return await run.finish(
            "verify_failed",
            BuildResult("verify_failed", missing_images=missing,
                        message=f"欠落している画像が {len(missing)} 枚あるため、資料を作りませんでした。"),
            failure_detail="missing_images",
        )

    # --- 添付と出典 ID（資料全体の通し番号）
    message_ids = [m.message_id for s in scopes for m in s.messages]
    asset_rows = await repo.list_assets(message_ids)
    image_rows, file_rows = ctx.split_assets(asset_rows)
    has_assets = {r.message_id for r in asset_rows}

    sid_of: dict[str, str] = {}
    for s in scopes:
        for m in s.messages:
            if _shown(m, mode) or m.message_id in has_assets:
                sid_of[m.message_id] = _source_id(len(sid_of) + 1)

    # --- 要約（summary モード）
    summaries: dict[str, ThreadSummary] = {}
    overview: list[Statement] = []
    open_issues: list[Statement] = []
    chatter_now: set[str] = set()
    if mode == "summary":
        await _report_progress(progress, STAGE_SUMMARIZE)
        try:
            for s in scopes:
                lines = [(sid_of[m.message_id], m) for m in s.messages if _shown(m, mode)]
                if not lines:
                    continue
                summary = await summarize_thread(ctx.llm, thread_title=s.thread.title, lines=lines)
                run.add_tokens(summary.input_tokens, summary.output_tokens)
                summaries[s.thread.thread_id] = summary
                chatter_ids = list(summary.chatter_message_ids)
                info_ids = [m.message_id for _, m in lines if m.message_id not in set(chatter_ids)]
                for mid in chatter_ids:
                    await repo.set_excluded_reason(mid, chatter.REASON_LLM_CHATTER)
                if chatter_ids:
                    await repo.set_llm_class(chatter_ids, "chatter")
                if info_ids:
                    await repo.set_llm_class(info_ids, "info")
                chatter_now.update(chatter_ids)
            titled = [(s.thread.title, summaries[s.thread.thread_id])
                      for s in scopes if s.thread.thread_id in summaries]
            team = await summarize_team(ctx.llm, team_name=team_name, thread_summaries=titled)
            run.add_tokens(team.input_tokens, team.output_tokens)
            overview, open_issues = team.summary, team.open_issues
        except LLMError as exc:
            run.add_tokens(exc.input_tokens, exc.output_tokens)
            unavailable = isinstance(exc, LLMUnavailable)
            # __cause__ に SDK の例外が残るので exc_info を付けない（W4 の申し送り）
            log.warning("handover build: LLM %s (guild=%s, doc=%s)",
                        "unavailable" if unavailable else "error", guild_id, run.doc_id)
            return await run.finish(
                "failed",
                BuildResult("llm_unavailable",
                            message="LLM が使えなかったため資料を作りませんでした。"
                                    "raw モードなら LLM を使わずに作れます。"),
                failure_detail="llm_unavailable" if unavailable else "llm_error",
            )
        if chatter_now:
            await _refresh_term_candidates(repo)

    # --- DocPlan
    plan = _assemble_plan(
        ctx, guild_id, run.doc_id or "", scopes, club_name=await _club_name(ctx, guild_id),
        mode=mode, team_name=team_name,
        since=since, until=until, now=now, tag_names=tag_names, sid_of=sid_of,
        summaries=summaries, overview=overview, open_issues=open_issues,
        excluded_now=chatter_now, image_rows=image_rows, file_rows=file_rows,
    )
    run.source_count = len(plan.sources)
    await repo.replace_doc_sources(
        run.doc_id or "", [(src.source_id, src.message_id) for src in plan.sources]
    )

    # --- 生成
    await _report_progress(progress, STAGE_GENERATE)
    filename = docx_builder.docx_filename(team_name, now.astimezone(JST).strftime("%Y%m%d"),
                                          run.doc_id or "")
    out_path = ctx.store.doc_path(guild_id, filename)
    run.unverified_path = out_path
    try:
        await asyncio.to_thread(ctx.build_docx, plan, out_path,
                                template_path=ctx.settings.template_path)
    except docx_builder.ImageEmbedError as exc:
        log.warning("handover build: image could not be embedded (guild=%s, asset=%s)",
                    guild_id, exc.asset_id)
        await asyncio.to_thread(_unlink_quietly, out_path)
        bad = [{"filename": i.filename, "jump_url": i.jump_url}
               for i in db_images if i.asset_id == exc.asset_id]
        if not bad:
            bad = [{"filename": exc.filename, "jump_url": ""}]
        return await run.finish(
            "verify_failed",
            BuildResult("verify_failed", missing_images=bad,
                        message="資料に入れられない画像があるため、配信を止めました。"),
            failure_detail="image_embed_failed",
        )

    # --- 検証
    await _report_progress(progress, STAGE_VERIFY)
    report = await asyncio.to_thread(
        ctx.verify_docx, out_path, plan, guild_id=guild_id, db_images=db_images,
        known_message_ids=known,
    )
    if report.ok:
        run.unverified_path = None  # 検証に通った控え（配信・再アップロードに使う）
    else:
        await asyncio.to_thread(_unlink_quietly, out_path)
        bad = list(report.missing_images)
        absent = set(getattr(report, "absent_asset_ids", []) or [])
        for i in db_images:
            item = {"filename": i.filename, "jump_url": i.jump_url}
            if i.asset_id in absent and item not in bad:
                bad.append(item)
        log.warning("handover build: verification failed (guild=%s, doc=%s)", guild_id, run.doc_id)
        return await run.finish(
            "verify_failed",
            BuildResult("verify_failed", report=report, missing_images=bad,
                        message="生成した資料の検証に失敗したため、配信を止めました。"),
            failure_detail="verify_failed",
        )

    # --- 配信
    await _report_progress(progress, STAGE_DELIVER)
    try:
        uploaded = await ctx.drive.upload(local_path=out_path, filename=filename,
                                          team_name=team_name, drive_id=drive_id,
                                          parent_folder_id=parent_id)
    except DriveConfigError as exc:
        # 時間では直らない（ホスト側の設定・保存先フォルダへの権限・ID）。文言に秘密情報は無い
        log.error("handover build: Drive の設定の誤り (guild=%s, doc=%s): %s",
                  guild_id, run.doc_id, exc)
        return await run.finish(
            "upload_failed",
            BuildResult("upload_failed", report=report, file_path=str(out_path),
                        message=f"Google Drive の設定に誤りがあるため保存できませんでした（{exc}）。"
                                "Bot の運営者に設定の確認を依頼してください。控えは残してあり、"
                                "設定を直した後に再アップロードできます。"),
            file_path=str(out_path), failure_detail="drive_config",
        )
    except Exception as exc:  # noqa: BLE001  控えを残して失敗を返す（仕様 10 章、P21）
        log.warning("handover build: upload failed (guild=%s, doc=%s): %s",
                    guild_id, run.doc_id, type(exc).__name__)
        return await run.finish(
            "upload_failed",
            BuildResult("upload_failed", report=report, file_path=str(out_path),
                        message="Google Drive への保存に失敗しました。控えは残してあり、"
                                "後で再アップロードできます。"),
            file_path=str(out_path), failure_detail="upload_failed",
        )
    return await run.finish(
        "delivered",
        BuildResult("delivered", report=report, file_path=str(out_path),
                    drive_link=uploaded.web_link, message="資料を Google Drive に保存しました。"),
        file_path=str(out_path), drive_file_id=uploaded.file_id, drive_link=uploaded.web_link,
    )


def _assemble_plan(
    ctx: BuildContext,
    guild_id: int,
    doc_id: str,
    scopes: list[_ThreadScope],
    *,
    club_name: str,
    mode: str,
    team_name: str,
    since: date | None,
    until: date | None,
    now: datetime,
    tag_names: dict[str, str],
    sid_of: dict[str, str],
    summaries: dict[str, ThreadSummary],
    overview: list[Statement],
    open_issues: list[Statement],
    excluded_now: set[str],
    image_rows: list[AssetRow],
    file_rows: list[AssetRow],
) -> DocPlan:
    """DocPlan を作る。画像の置き場所は plan 4.1「画像の置き場所の規則」に従う。"""
    msg_of = {m.message_id: m for s in scopes for m in s.messages}

    def shown(m: MessageSnap) -> bool:
        return _shown(m, mode) and m.message_id not in excluded_now

    def doc_image(r: AssetRow) -> DocImage:
        m = msg_of[r.message_id]
        path = _abspath(ctx.store, r.storage_path)
        return DocImage(
            asset_id=r.asset_id, source_id=sid_of[r.message_id], path=str(path or ""),
            filename=r.filename, author_name=m.author_name, date=_jst_date(m.created_at),
            is_spoiler=r.is_spoiler, from_embed=r.source == "embed", source_url=r.source_url,
        )

    images_by_msg: dict[str, list[DocImage]] = {}
    for r in image_rows:
        if r.message_id in msg_of and r.message_id in sid_of:
            images_by_msg.setdefault(r.message_id, []).append(doc_image(r))

    sources: list[SourceEntry] = []
    threads: list[DocThread] = []
    other_images: list[DocImage] = []
    for s in scopes:
        t = s.thread
        starter = next((m for m in s.all_messages if m.is_starter), None)
        head = starter or (s.all_messages[0] if s.all_messages else None)
        owner = next((m.author_name for m in s.all_messages if m.author_id == t.owner_id),
                     None) or "不明"
        for m in s.messages:
            sid = sid_of.get(m.message_id)
            if sid is None:
                continue
            sources.append(SourceEntry(
                source_id=sid, message_id=m.message_id, thread_id=t.thread_id,
                thread_title=t.title, author_name=m.author_name,
                created_at=_jst_iso(m.created_at), state=message_state(m),
                jump_url=verifier.jump_url(guild_id, t.thread_id, m.message_id),
                content=m.content if shown(m) else None,
            ))

        visible = [m for m in s.messages if m.message_id in sid_of and shown(m)]
        hidden = [m for m in s.messages if m.message_id in sid_of and not shown(m)]
        images_by_source: dict[str, list[DocImage]] = {}
        sections: dict[str, list[Statement]] = {}
        raw_ids: list[str] = []
        unsummarized: list[str] = []
        if mode == "raw":
            raw_ids = [sid_of[m.message_id] for m in visible]
            for m in visible:
                if m.message_id in images_by_msg:
                    images_by_source[sid_of[m.message_id]] = images_by_msg[m.message_id]
        else:
            summary = summaries.get(t.thread_id)
            if summary is not None:
                sections = {k: list(summary.sections.get(k) or []) for k in SECTION_KEYS}
                unsummarized = [sid_of[mid] for mid in summary.unsummarized_message_ids
                                if mid in sid_of]
            cited = {sid for stmts in sections.values() for st in stmts for sid in st.sources}
            placeable = cited | set(unsummarized)
            for m in visible:
                imgs = images_by_msg.get(m.message_id)
                if not imgs:
                    continue
                if sid_of[m.message_id] in placeable:
                    images_by_source[sid_of[m.message_id]] = imgs
                else:
                    other_images.extend(imgs)  # どの記述にも引用されなかった画像
        for m in hidden:
            other_images.extend(images_by_msg.get(m.message_id, []))  # 除外したメッセージの画像

        threads.append(DocThread(
            thread_id=t.thread_id, title=t.title,
            tag_names=[tag_names[x] for x in t.tag_ids if x in tag_names],
            owner_name=owner, created_date=_jst_date(t.created_at),
            jump_url=verifier.jump_url(guild_id, t.thread_id,
                                       head.message_id if head else t.thread_id),
            sections=sections, raw_source_ids=raw_ids, unsummarized_source_ids=unsummarized,
            images_by_source=images_by_source,
        ))

    files = [
        DocFile(filename=r.filename, size=r.size,
                jump_url=verifier.jump_url(guild_id, msg_of[r.message_id].thread_id, r.message_id),
                source_id=sid_of[r.message_id])
        for r in file_rows if r.message_id in msg_of and r.message_id in sid_of
    ]
    return DocPlan(
        guild_id=guild_id, doc_id=doc_id, club_name=club_name, team_name=team_name, mode=mode,
        period_from=since.isoformat() if since else None,
        period_to=until.isoformat() if until else None,
        generated_at=now.astimezone(JST).isoformat(),
        overview=list(overview), open_issues=list(open_issues), threads=threads,
        other_images=other_images, files=files, sources=sources,
    )


async def _club_name(ctx: BuildContext, guild_id: int) -> str:
    """表紙のサークル名（ギルド別設定 CLUB_NAME。P8）。

    ``config.for_guild`` と同じ設定キーを読み、同じ既定（``club_name_or_default``）に落とす。
    ``config.for_guild`` はプロセス全体のキャッシュに書くので、ここでは使わない。
    """
    from config import GuildConfig
    from repositories.settings_repository import SettingsRepository

    try:
        name = await SettingsRepository(ctx.db).get(guild_id, "CLUB_NAME")
    except Exception as exc:  # noqa: BLE001  表紙の名前の取得の失敗で build を止めない
        log.warning("handover build: could not read the club name (%s)", type(exc).__name__)
        name = None
    return GuildConfig(guild_id=guild_id, club_name=(name or "").strip() or None).club_name_or_default


async def _refresh_term_candidates(repo: HandoverRepo) -> None:
    """定型語の候補を DB から数え直す（P14。build を繰り返しても増えない）。"""
    try:
        texts = []
        for t in await repo.list_threads(include_deleted=True):
            for m in await repo.list_messages(t.thread_id):
                if m.excluded_reason == chatter.REASON_LLM_CHATTER:
                    texts.append(m.content)
        for term, hits in chatter.candidate_counts(texts).items():
            await repo.upsert_candidate(term, hits)
    except Exception as exc:  # noqa: BLE001  候補の集計の失敗で build を止めない
        log.warning("handover build: could not refresh term candidates (%s)", type(exc).__name__)


# ---------------------------------------------------------------------------
# 逆引き
# ---------------------------------------------------------------------------


async def trace_source(db: Any, guild_id: int, doc_id: str, source_id: str) -> dict | None:
    """出典 ID から元メッセージのジャンプ URL と原文を返す（仕様 5 章）。別ギルドの資料は None。"""
    repo = HandoverRepo(db, int(guild_id))
    message_id = await repo.get_doc_source(str(doc_id), str(source_id).strip())
    if message_id is None:
        return None
    msg = await repo.get_message(message_id)
    if msg is None:
        return None
    return {
        "jump_url": verifier.jump_url(int(guild_id), msg.thread_id, msg.message_id),
        "content": msg.content,
        "author_name": msg.author_name,
        "created_at": _jst_iso(msg.created_at),
        "state": message_state(msg),
    }
