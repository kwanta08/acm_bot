"""handover の build の進行（cogs/handover/pipeline.py、plan W9）。

受入テスト（test_handover_acceptance.py・test_handover_tenant.py）に加えて、期間の絞り込み、
除外の扱い、2 段目のかけ直し、検証の失敗、LLM の障害、費用の上限、Drive の失敗、
handover_docs の記録、重い処理のスレッドを確かめる。疑似フォーラムは小さく作る。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())  # config が読む

from handover_fakes import (
    FakeAttachment,
    FakeAuthor,
    FakeDrive,
    FakeForum,
    FakeGuild,
    FakeLLM,
    FakeTag,
    HandoverEnv,
    IdGen,
    at,
    make_image,
    scan_docx,
)

G = 300000000000000003
TEAM = "テスト翼班"
BOT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 小さな疑似フォーラム
# ---------------------------------------------------------------------------


@dataclass
class Post:
    thread_id: int
    msg_ids: list[int]
    contents: list[str]
    images: dict[int, list[FakeAttachment]] = field(default_factory=dict)  # メッセージ → 画像


@dataclass
class Forum:
    guild: FakeGuild
    forum: FakeForum
    tag: FakeTag
    other_tag: FakeTag
    author: FakeAuthor
    ids: IdGen
    posts: list[Post] = field(default_factory=list)
    seed: int = 0

    def image(self, name: str) -> FakeAttachment:
        self.seed += 1
        data, ext, ctype = make_image("png", 500 + self.seed)
        return FakeAttachment(self.ids(), f"{name}.{ext}", data, ctype)

    def post(self, day: int, contents: list[str], *, days: list[int] | None = None,
             image_on: tuple[int, ...] = (0,), tagged: bool = True) -> Post:
        tid = self.ids()
        msg_ids = [tid] + [self.ids() for _ in contents[1:]]
        p = Post(tid, msg_ids, list(contents))
        for k in image_on:
            p.images[msg_ids[k]] = [self.image(f"img_{tid}_{k}")]
        when = days or [day] * len(contents)
        thread = self.forum.create_thread(
            tid, title=f"翼の投稿{len(self.posts)}", owner=self.author,
            tags=[self.tag if tagged else self.other_tag], created_at=at(when[0]),
            starter_content=contents[0], attachments=p.images.get(tid, []))
        for k in range(1, len(contents)):
            thread.add_message(msg_ids[k], author=self.author, content=contents[k],
                               created_at=at(when[k], 5 * k),
                               attachments=p.images.get(msg_ids[k], []))
        self.posts.append(p)
        return p

    def thread(self, p: Post):
        return next(t for t in self.forum.all_threads if t.id == p.thread_id)


def _forum() -> Forum:
    ids = IdGen(1_700_000_000_000_000_000)
    guild = FakeGuild(G)
    tag, other = FakeTag(ids(), "翼"), FakeTag(ids(), "雑記")
    forum = FakeForum(ids(), guild=guild, available_tags=[tag, other])
    return Forum(guild, forum, tag, other, FakeAuthor(ids(), "テスト翼子"), ids)


async def _open(tmp_path, fx: Forum) -> HandoverEnv:
    env = await HandoverEnv(tmp_path).open()
    await env.register(G, fx.forum, {fx.tag.id: TEAM})
    return env


def _ctx(env: HandoverEnv, llm, **overrides):
    from cogs.handover.pipeline import BuildContext

    settings = overrides.pop("settings", env.settings)
    drive = overrides.pop("drive", env.drive)
    collector = overrides.pop("collector", env.collector)
    return BuildContext(db=env.db, store=env.store, settings=settings, collector=collector,
                        llm=llm, drive=drive, now=lambda: env.now, **overrides)


async def _build(env: HandoverEnv, fx: Forum, llm, *, mode="summary", since=None, until=None,
                 progress=None, **overrides):
    from cogs.handover.pipeline import build_document

    return await build_document(_ctx(env, llm, **overrides), fx.guild, forums=[fx.forum],
                                team_name=TEAM, mode=mode, since=since, until=until,
                                created_by="900000000000000009", progress=progress)


def _paragraph_of_asset(data: bytes) -> dict[str, int]:
    """asset_id → その画像のある段落の番号（scan_docx の段落の番号と同じ数え方）。"""
    import io

    import docx
    from docx.oxml.ns import qn

    body = docx.Document(io.BytesIO(data)).element.body
    out = {}
    for i, p in enumerate(body.iter(qn("w:p"))):
        for d in p.iter(qn("wp:docPr")):
            descr = d.get("descr") or ""
            if descr.startswith("asset:"):
                out[descr[len("asset:"):]] = i
    return out


# ---------------------------------------------------------------------------
# 期間・対象
# ---------------------------------------------------------------------------


def test_period_keeps_threads_with_messages_in_range_and_their_starters(tmp_path):
    """P12: 期間内のメッセージがある投稿だけ。スターターは期間外でも載る。"""
    fx = _forum()
    early = fx.post(0, ["前の投稿の本文", "前の投稿の返信"], image_on=(1,))
    mixed = fx.post(1, ["期間をまたぐ投稿の本文", "期間外の返信", "期間内の返信"],
                    days=[1, 1, 10], image_on=(0, 1, 2))
    late = fx.post(20, ["後の投稿の本文"], image_on=(0,))
    untagged = fx.post(10, ["タグの違う投稿の本文"], tagged=False)

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            day = date(2026, 5, 11)  # at(10) の JST の日付
            llm = FakeLLM()
            res = await _build(env, fx, llm, since=day, until=day)
            assert res.status == "delivered", (res.status, res.message)
            scan = scan_docx(env.drive.uploads[-1].data)
            text = scan.all_text
            assert "期間をまたぐ投稿の本文" in text and "期間内の返信" in text
            for gone in ("期間外の返信", early.contents[0], late.contents[0],
                         untagged.contents[0]):
                assert gone not in text
            assert sorted(llm.sent_bodies.values()) == sorted(
                ["期間をまたぐ投稿の本文", "期間内の返信"])
            rows = await env.repo(G).list_assets([str(m) for m in mixed.msg_ids])
            want = {r.asset_id for r in rows if r.message_id in
                    (str(mixed.msg_ids[0]), str(mixed.msg_ids[2]))}
            assert set(scan.asset_ids) == want and len(want) == 2
            doc = await env.repo(G).get_doc(res.doc_id)
            assert doc["period_from"] == doc["period_to"] == "2026-05-11"
            assert doc["thread_count"] == 1
        finally:
            await env.close()

    run(scenario())


def test_no_tagged_thread_gives_no_content_and_no_doc(tmp_path):
    fx = _forum()
    fx.post(0, ["タグの違う投稿の本文"], tagged=False)

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            res = await _build(env, fx, FakeLLM())
            assert res.status == "no_content" and res.doc_id is None
            assert await env.repo(G).list_docs() == []
        finally:
            await env.close()

    run(scenario())


def test_missing_drive_setting_is_not_configured(tmp_path):
    fx = _forum()
    fx.post(0, ["本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            from cogs.handover.settings import KEY_DRIVE_ID
            from repositories.settings_repository import SettingsRepository

            await SettingsRepository(env.db).set(G, KEY_DRIVE_ID, "")
            llm = FakeLLM()
            res = await _build(env, fx, llm)
            assert res.status == "not_configured"
            assert llm.calls == [] and env.drive.attempts == 0
        finally:
            await env.close()

    run(scenario())


def test_collect_failure_stops_the_build(tmp_path):
    """P20・仕様 10 章: 取れなかった投稿があれば一覧を返して生成を続けない。"""
    from handover_fakes import forbidden

    fx = _forum()
    fx.post(0, ["読める投稿の本文"])
    bad = fx.post(1, ["読めない投稿の本文"])
    fx.thread(bad).history_error = forbidden()

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            llm = FakeLLM()
            res = await _build(env, fx, llm)
            assert res.status == "collect_failed"
            assert [f["thread_id"] for f in res.failed_threads] == [str(bad.thread_id)]
            assert llm.calls == [] and env.drive.attempts == 0
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 除外と 2 段目
# ---------------------------------------------------------------------------


def test_excluded_message_images_go_to_chapter_3_and_the_source_list(tmp_path):
    """1 段目で除外したメッセージは本文と原文アーカイブに載らず、その画像は第 3 章と出典一覧に。"""
    fx = _forum()
    p = fx.post(0, ["除外の確認の本文", "👍"], image_on=(1,))

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            res = await _build(env, fx, FakeLLM())
            assert res.status == "delivered", (res.status, res.message)
            data = env.drive.uploads[-1].data
            scan = scan_docx(data)
            raw = scan.by_style("HandoverRaw")
            assert not any("👍" in x.text for x in raw)
            (row,) = await env.repo(G).list_assets([str(p.msg_ids[1])])
            ch3 = scan.first_index(lambda x: x.text.startswith("第3章"))
            appendix = scan.appendix_index
            assert ch3 < _paragraph_of_asset(data)[row.asset_id] < appendix
            # 出典一覧にそのメッセージの行がある
            repo = env.repo(G)
            sids = ["S-" + b[len("src_S_"):] for b in scan.bookmark_index if b.startswith("src_S_")]
            owners = [await repo.get_doc_source(res.doc_id, s) for s in sids]
            assert str(p.msg_ids[1]) in owners
        finally:
            await env.close()

    run(scenario())


def test_llm_chatter_stays_excluded_across_summary_builds(tmp_path):
    """2 回目の summary では雑談と判定済みのメッセージを送らず、載せず、理由も消えない。"""
    fx = _forum()
    p = fx.post(0, ["雑談の確認の本文", "おつかれさまです", "治具は 60 度で温める"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            repo = env.repo(G)
            first = FakeLLM()
            assert (await _build(env, fx, first)).status == "delivered"
            assert "おつかれさまです" in first.sent_bodies.values()
            snap = await repo.get_message(str(p.msg_ids[1]))
            assert (snap.excluded_reason, snap.llm_class) == ("llm_chatter", "chatter")
            assert (await repo.get_message(str(p.msg_ids[2]))).llm_class == "info"

            second = FakeLLM()
            res = await _build(env, fx, second)
            assert res.status == "delivered"
            assert "おつかれさまです" not in second.sent_bodies.values()
            assert "おつかれさまです" not in scan_docx(env.drive.uploads[-1].data).all_text
            snap = await repo.get_message(str(p.msg_ids[1]))
            assert (snap.excluded_reason, snap.llm_class) == ("llm_chatter", "chatter")

            # raw では載る
            raw = await _build(env, fx, FakeLLM(), mode="raw")
            assert raw.status == "delivered"
            assert any("おつかれさまです" in x.text for x in
                       scan_docx(env.drive.uploads[-1].data).by_style("HandoverRaw"))
        finally:
            await env.close()

    run(scenario())


def test_chatter_edited_later_is_sent_again(tmp_path):
    fx = _forum()
    p = fx.post(0, ["編集の確認の本文", "おつかれさまです"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            assert (await _build(env, fx, FakeLLM())).status == "delivered"
            msg = next(m for m in fx.thread(p).messages if m.id == p.msg_ids[1])
            msg.edit_content("訂正：治具は 70 度で温める", at(0, 30))

            llm = FakeLLM()
            assert (await _build(env, fx, llm)).status == "delivered"
            assert "訂正：治具は 70 度で温める" in llm.sent_bodies.values()
            snap = await env.repo(G).get_message(str(p.msg_ids[1]))
            assert snap.excluded_reason is None and snap.llm_class == "info"
        finally:
            await env.close()

    run(scenario())


def test_removing_a_term_sends_its_messages_to_stage_2_again(tmp_path):
    fx = _forum()
    p = fx.post(0, ["定型語の確認の本文", "了解です"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            repo = env.repo(G)
            await repo.decide_term("了解です", "active", "900000000000000009")
            first = FakeLLM()
            assert (await _build(env, fx, first)).status == "delivered"
            assert "了解です" not in first.sent_bodies.values()
            assert (await repo.get_message(str(p.msg_ids[1]))).excluded_reason == "term"

            await repo.remove_term("了解です")
            second = FakeLLM()
            assert (await _build(env, fx, second)).status == "delivered"
            assert "了解です" in second.sent_bodies.values()
            assert (await repo.get_message(str(p.msg_ids[1]))).excluded_reason is None
        finally:
            await env.close()

    run(scenario())


def test_llm_input_has_no_discord_ids(tmp_path):
    """LLM に渡すのは出典 ID・日付・表示名・本文だけ。"""
    fx = _forum()
    p = fx.post(0, ["ID の確認の本文", "返信の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            llm = FakeLLM()
            assert (await _build(env, fx, llm)).status == "delivered"
            assert llm.calls
            secret = [str(G), str(fx.author.id), str(fx.forum.id), *map(str, p.msg_ids),
                      "discord.com"]
            for c in llm.calls:
                for s in secret:
                    assert s not in c.user and s not in c.system
        finally:
            await env.close()

    run(scenario())


def test_term_candidates_are_counted_from_the_db(tmp_path):
    """P14: 雑談と判定された同じ本文が 2 回以上で候補。build を繰り返しても回数は増えない。"""
    fx = _forum()
    fx.post(0, ["候補の確認の本文 1", "おつかれさまです！"])
    fx.post(1, ["候補の確認の本文 2", "おつかれさまです"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            repo = env.repo(G)
            for _ in range(2):
                assert (await _build(env, fx, FakeLLM())).status == "delivered"
            terms = {t["term"]: t for t in await repo.list_terms()}
            assert list(terms) == ["おつかれさまです"]
            assert terms["おつかれさまです"]["hit_count"] == 2
            assert terms["おつかれさまです"]["status"] == "candidate"
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 画像と検証
# ---------------------------------------------------------------------------


def test_missing_image_in_db_stops_before_the_llm_and_docx(tmp_path):
    fx = _forum()
    p = fx.post(0, ["欠落の確認の本文", "返信"], image_on=(1,))
    p.images[p.msg_ids[1]][0].always_fail = True

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            llm = FakeLLM()
            res = await _build(env, fx, llm)
            assert res.status == "verify_failed" and res.file_path is None
            assert llm.calls == [], "欠落が分かっているのに LLM を呼んだ"
            assert list(env.root.rglob("*.docx")) == []
            doc = await env.repo(G).get_doc(res.doc_id)
            assert doc["status"] == "verify_failed" and doc["image_count"] == 1
        finally:
            await env.close()

    run(scenario())


def test_plan_dropping_an_image_fails_verification(tmp_path):
    """DocPlan の組み立てが画像を 1 枚落とすと、DB と突き合わせる検証が落として配信しない。"""
    from cogs.handover.pipeline import split_assets

    fx = _forum()
    p = fx.post(0, ["取りこぼしの確認の本文", "返信"], image_on=(0, 1))
    dropped = p.images[p.msg_ids[1]][0].filename

    def lossy(rows):
        images, files = split_assets(rows)
        return [r for r in images if r.filename != dropped], files

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            res = await _build(env, fx, FakeLLM(), split_assets=lossy)
            assert res.status == "verify_failed", (res.status, res.message)
            assert env.drive.attempts == 0 and res.drive_link is None and res.file_path is None
            assert res.report is not None and not res.report.ok
            assert [m["filename"] for m in res.missing_images] == [dropped]
            assert list(env.root.rglob("*.docx")) == []
            assert (await env.repo(G).get_doc(res.doc_id))["status"] == "verify_failed"
        finally:
            await env.close()

    run(scenario())


def test_image_embed_error_is_verify_failed_with_the_image(tmp_path):
    """変換も元形式の埋め込みもできない画像（保存済みの実体が壊れている）。"""
    fx = _forum()
    p = fx.post(0, ["壊れた画像の確認の本文", "返信"], image_on=(1,))
    att = p.images[p.msg_ids[1]][0]

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            await env.collector.sync_forum(fx.guild, fx.forum)
            (row,) = await env.repo(G).list_assets([str(p.msg_ids[1])])
            env.store.abspath(row.storage_path).write_bytes(b"not an image at all")
            res = await _build(env, fx, FakeLLM())
            assert res.status == "verify_failed", (res.status, res.message)
            assert res.missing_images == [{
                "filename": att.filename,
                "jump_url": f"https://discord.com/channels/{G}/{p.thread_id}/{p.msg_ids[1]}",
            }]
            assert env.drive.attempts == 0 and list(env.root.rglob("*.docx")) == []
        finally:
            await env.close()

    run(scenario())


def test_heavy_work_runs_off_the_event_loop_thread(tmp_path):
    """build_docx（その中の prepare_image）と verify_docx はイベントループのスレッドで動かない。"""
    from cogs.handover import docx_builder, images, verifier

    fx = _forum()
    fx.post(0, ["スレッドの確認の本文", "返信"], image_on=(0, 1))
    seen: dict[str, list[int]] = {"build": [], "prepare": [], "verify": []}

    def build(plan, out, **kw):
        seen["build"].append(threading.get_ident())
        # build_docx の中の prepare_image も同じスレッドで動く（記録のため同じ手順を呼ぶ）
        for t in plan.threads:
            for imgs in t.images_by_source.values():
                for i in imgs:
                    with open(i.path, "rb") as fh:
                        images.prepare_image(fh.read(), i.filename)
                    seen["prepare"].append(threading.get_ident())
        return docx_builder.build_docx(plan, out, **kw)

    def verify(*a, **kw):
        seen["verify"].append(threading.get_ident())
        return verifier.verify_docx(*a, **kw)

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            loop_thread = threading.get_ident()
            res = await _build(env, fx, FakeLLM(), build_docx=build, verify_docx=verify)
            assert res.status == "delivered", (res.status, res.message)
            return loop_thread
        finally:
            await env.close()

    loop_thread = run(scenario())
    assert seen["build"] and seen["verify"] and seen["prepare"]
    for ids in seen.values():
        assert loop_thread not in ids


# ---------------------------------------------------------------------------
# LLM の障害・費用
# ---------------------------------------------------------------------------


class _FailAfter:
    """n 回目までは FakeLLM の応答、その後は LLMUnavailable（トークン数つき）。"""

    def __init__(self, n: int):
        self.inner = FakeLLM()
        self.n = n
        self.calls = 0

    async def complete_json(self, **kw):
        from cogs.handover.llm import LLMUnavailable

        self.calls += 1
        if self.calls > self.n:
            raise LLMUnavailable("fake outage", input_tokens=50, output_tokens=7)
        return await self.inner.complete_json(**kw)


def test_llm_outage_records_used_tokens_and_makes_no_document(tmp_path):
    from cogs.handover.llm import estimate_cost_usd
    from cogs.handover.repo import monthly_cost_usd

    fx = _forum()
    fx.post(0, ["障害の確認の本文 1"])
    fx.post(1, ["障害の確認の本文 2"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            llm = _FailAfter(1)
            res = await _build(env, fx, llm)
            assert res.status == "llm_unavailable"
            assert env.drive.attempts == 0 and list(env.root.rglob("*.docx")) == []
            doc = await env.repo(G).get_doc(res.doc_id)
            assert doc["status"] == "failed"
            assert (doc["input_tokens"], doc["output_tokens"]) == (1200 + 50, 300 + 7)
            cost = estimate_cost_usd(1250, 307, env.settings)
            assert abs(doc["cost_usd"] - cost) < 1e-9
            assert abs(await monthly_cost_usd(env.db, 2026, 11) - cost) < 1e-9
        finally:
            await env.close()

    run(scenario())


def test_unavailable_llm_mode(tmp_path):
    fx = _forum()
    fx.post(0, ["障害の確認の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            res = await _build(env, fx, FakeLLM("unavailable"))
            assert res.status == "llm_unavailable"
            raw = await _build(env, fx, FakeLLM("unavailable"), mode="raw")
            assert raw.status == "delivered", (raw.status, raw.message)
        finally:
            await env.close()

    run(scenario())


async def _spend(env: HandoverEnv, usd: float) -> None:
    repo = env.repo(G)
    doc_id = await repo.create_doc(team_name="別の班", mode="summary", period_from=None,
                                   period_to=None, created_by="1",
                                   created_at=env.now.isoformat())
    await repo.update_doc(doc_id, status="delivered", cost_usd=usd)


def test_budget_reached_blocks_summary_but_not_raw(tmp_path):
    fx = _forum()
    fx.post(0, ["上限の確認の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            settings = replace(env.settings, monthly_budget_usd=1.0)
            await _spend(env, 1.0)
            llm = FakeLLM()
            res = await _build(env, fx, llm, settings=settings)
            assert res.status == "budget_blocked" and llm.calls == []
            raw = await _build(env, fx, llm, settings=settings, mode="raw")
            assert raw.status == "delivered" and llm.calls == []
            assert raw.budget_warning is False
        finally:
            await env.close()

    run(scenario())


def test_budget_warning_only_when_crossing_80_percent(tmp_path):
    fx = _forum()
    fx.post(0, ["警告の確認の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            settings = replace(env.settings, monthly_budget_usd=1.0)
            await _spend(env, 0.5)
            res = await _build(env, fx, FakeLLM(), settings=settings)
            assert res.status == "delivered" and res.budget_warning is False
            # 1 回の build は 2 回の呼び出しで 0.0108。ここまでの合計は 0.5 + 0.0108 + 0.28
            # = 0.7908（< 0.8）で、次の build でまたぐ
            await _spend(env, 0.28)
            res = await _build(env, fx, FakeLLM(), settings=settings)
            assert res.status == "delivered" and res.budget_warning is True
            res = await _build(env, fx, FakeLLM(), settings=settings)  # 既に超えている
            assert res.status == "delivered" and res.budget_warning is False
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 配信と記録
# ---------------------------------------------------------------------------


def test_drive_failure_keeps_the_copy(tmp_path):
    fx = _forum()
    fx.post(0, ["Drive の確認の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            res = await _build(env, fx, FakeLLM(), drive=FakeDrive(fail=True))
            assert res.status == "upload_failed" and res.drive_link is None
            assert res.file_path and os.path.isfile(res.file_path)
            doc = await env.repo(G).get_doc(res.doc_id)
            assert doc["status"] == "upload_failed" and doc["file_path"] == res.file_path
        finally:
            await env.close()

    run(scenario())


def test_doc_row_and_sources_are_recorded(tmp_path):
    from cogs.handover.pipeline import trace_source

    fx = _forum()
    p = fx.post(0, ["記録の確認の本文", "返信の本文"], image_on=(0, 1))

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            llm = FakeLLM()
            stages: list[str] = []

            async def progress(stage):
                stages.append(stage)

            res = await _build(env, fx, llm, progress=progress)
            assert res.status == "delivered"
            assert stages == ["収集", "要約", "生成", "検証", "配信"]
            repo = env.repo(G)
            doc = await repo.get_doc(res.doc_id)
            assert doc["status"] == "delivered"
            assert doc["input_tokens"] == llm.total_input_tokens > 0
            assert doc["output_tokens"] == llm.total_output_tokens > 0
            assert doc["cost_usd"] > 0
            assert doc["image_count"] == 2 and doc["source_count"] == 2
            assert doc["thread_count"] == 1
            assert doc["drive_link"] == res.drive_link and doc["file_path"] == res.file_path
            assert doc["drive_file_id"] == "fake-file-1"
            assert await repo.get_doc_source(res.doc_id, "S-001") == str(p.msg_ids[0])
            assert await repo.get_doc_source(res.doc_id, "S-002") == str(p.msg_ids[1])
            info = await trace_source(env.db, G, res.doc_id, "S-002")
            assert info["content"] == "返信の本文" and info["state"] == "通常"
            assert await trace_source(env.db, G + 1, res.doc_id, "S-002") is None

            # raw は LLM を呼ばず、トークンも額も 0
            raw = await _build(env, fx, FakeLLM(), mode="raw", progress=progress)
            raw_doc = await repo.get_doc(raw.doc_id)
            assert raw_doc["mode"] == "raw" and raw_doc["cost_usd"] == 0
            assert raw_doc["input_tokens"] == 0
        finally:
            await env.close()

    run(scenario())


def test_importing_pipeline_loads_no_heavy_dependency():
    heavy = ["docx", "PIL", "pillow_heif", "anthropic", "googleapiclient", "google.oauth2"]
    code = (
        f"import sys; sys.path.insert(0, {BOT_ROOT!r})\n"
        "import importlib; importlib.import_module('cogs.handover.pipeline')\n"
        f"print('LOADED:' + ','.join(m for m in {heavy!r} if m in sys.modules))\n"
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                          timeout=120, check=False, cwd=BOT_ROOT)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "LOADED:"


# ---------------------------------------------------------------------------
# 1 段目の当て直しと llm_chatter、Drive の設定（全体評価 1 周目）
# ---------------------------------------------------------------------------


def test_adopted_term_hides_earlier_llm_chatter_in_raw_and_removal_restores_stage_2(tmp_path):
    """1 段目の理由は llm_chatter より優先する（plan 9 節）。

    2 段目で雑談と判定された本文を定型語に採用すると、採用の前からあったメッセージも raw に
    載らない。語を外すと、次の summary で 2 段目にかけ直される。
    """
    fx = _forum()
    p = fx.post(0, ["定型語と雑談の確認の本文", "了解です", "了解です！"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            repo = env.repo(G)
            first = FakeLLM(chatter_markers=("了解",))
            assert (await _build(env, fx, first)).status == "delivered"
            for mid in p.msg_ids[1:]:
                snap = await repo.get_message(str(mid))
                assert (snap.excluded_reason, snap.llm_class) == ("llm_chatter", "chatter")

            await repo.decide_term("了解です", "active", "900000000000000009")
            # 採用の後に届いた同じ本文
            late = fx.ids()
            fx.thread(p).add_message(late, author=fx.author, content="了解です", created_at=at(0, 40))

            raw = await _build(env, fx, FakeLLM(), mode="raw")
            assert raw.status == "delivered", (raw.status, raw.message)
            paras = scan_docx(env.drive.uploads[-1].data).by_style("HandoverRaw")
            assert not any("了解です" in x.text for x in paras), "採用した定型語の本文が raw に載った"
            assert any("定型語と雑談の確認の本文" in x.text for x in paras)
            for mid in [*p.msg_ids[1:], late]:
                snap = await repo.get_message(str(mid))
                assert snap.excluded_reason == "term", mid
            assert (await repo.get_message(str(p.msg_ids[1]))).llm_class == "chatter"

            await repo.remove_term("了解です")
            again = FakeLLM()  # 「了解」を雑談にしない
            assert (await _build(env, fx, again)).status == "delivered"
            assert sorted(v for v in again.sent_bodies.values() if v.startswith("了解")) == \
                ["了解です", "了解です", "了解です！"]
            for mid in [*p.msg_ids[1:], late]:
                snap = await repo.get_message(str(mid))
                assert (snap.excluded_reason, snap.llm_class) == (None, "info"), mid
        finally:
            await env.close()

    run(scenario())


def test_commands_reapply_uses_the_same_rule(tmp_path):
    """/handover terms の当て直し（commands.reapply_stage1）も build と同じ規則で llm_chatter を見る。"""
    from cogs.handover import commands

    fx = _forum()
    p = fx.post(0, ["当て直しの確認の本文", "了解です", "了解です"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            repo = env.repo(G)
            assert (await _build(env, fx, FakeLLM(chatter_markers=("了解",)))).status == "delivered"
            await repo.decide_term("了解です", "active", "900000000000000009")
            assert await commands.reapply_stage1(env.db, G) == 2
            for mid in p.msg_ids[1:]:
                snap = await repo.get_message(str(mid))
                assert (snap.excluded_reason, snap.llm_class) == ("term", "chatter")
            assert await commands.reapply_stage1(env.db, G) == 0
            await repo.remove_term("了解です")
            assert await commands.reapply_stage1(env.db, G) == 2
            for mid in p.msg_ids[1:]:
                snap = await repo.get_message(str(mid))
                assert (snap.excluded_reason, snap.llm_class) == (None, None)
        finally:
            await env.close()

    run(scenario())


def test_missing_service_account_file_is_not_configured_before_the_llm(tmp_path, caplog):
    """既定の GoogleDriveClient でサービスアカウントのファイルが無いなら、収集も LLM も始めない。"""
    import logging

    from cogs.handover.drive import GoogleDriveClient

    fx = _forum()
    fx.post(0, ["Drive の設定の確認の本文"])
    secret_path = tmp_path / "sa-secret-location-xyz.json"

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            caplog.set_level(logging.INFO)
            for client, needle in ((GoogleDriveClient(None), "設定されていません"),
                                   (GoogleDriveClient(secret_path), "読めません")):
                llm = FakeLLM()
                res = await _build(env, fx, llm, drive=client)
                assert res.status == "not_configured", (res.status, res.message)
                assert needle in res.message and "サービスアカウント" in res.message
                assert "sa-secret-location-xyz" not in res.message
                assert llm.calls == [] and res.doc_id is None
            assert await env.repo(G).list_docs() == []
            assert "設定の誤り" in caplog.text
            assert "sa-secret-location-xyz" not in caplog.text
        finally:
            await env.close()

    run(scenario())


def test_drive_config_error_at_delivery_is_reported_as_a_setting_problem(tmp_path, caplog):
    import logging

    from cogs.handover.drive import DriveConfigError

    class ConfigBrokenDrive:
        attempts = 0

        async def upload(self, **kw):
            self.attempts += 1
            raise DriveConfigError("共有ドライブへの権限か ID を確かめてください: HttpError (HTTP 404)")

    fx = _forum()
    fx.post(0, ["配信の設定の確認の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            caplog.set_level(logging.INFO)
            res = await _build(env, fx, FakeLLM(), drive=ConfigBrokenDrive())
            assert res.status == "upload_failed"
            assert "設定" in res.message and "HTTP 404" in res.message
            assert res.file_path and os.path.isfile(res.file_path)
            doc = await env.repo(G).get_doc(res.doc_id)
            assert doc["failure_detail"] == "drive_config"
            assert "設定の誤り" in caplog.text
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 境界（JST）・収集の停止・編集の状態・検証前の控え（W9 の評価 1 周目）
# ---------------------------------------------------------------------------

UTC = timezone.utc


def test_period_boundaries_are_jst_dates(tmp_path):
    """P12: since・until は JST の日付で両端を含む（UTC の日付で切らない）。

    05-11（JST）だけを対象にすると、05-10T15:30Z（JST 05-11 00:30）と 05-11T14:59Z
    （JST 05-11 23:59）は入り、05-10T14:30Z（JST 05-10）と 05-11T15:30Z（JST 05-12）は入らない。
    """
    fx = _forum()
    p = fx.post(0, ["境界の確認の本文"], image_on=(0,))
    thread = fx.thread(p)
    cases = [
        ("JST 05-10 23:30 の返信", datetime(2026, 5, 10, 14, 30, tzinfo=UTC), False),
        ("JST 05-11 00:30 の返信", datetime(2026, 5, 10, 15, 30, tzinfo=UTC), True),
        ("JST 05-11 23:59 の返信", datetime(2026, 5, 11, 14, 59, tzinfo=UTC), True),
        ("JST 05-12 00:30 の返信", datetime(2026, 5, 11, 15, 30, tzinfo=UTC), False),
    ]
    in_ids = [str(p.thread_id)]
    for text, when, inside in cases:
        mid = fx.ids()
        thread.add_message(mid, author=fx.author, content=text, created_at=when,
                           attachments=[fx.image(f"edge_{mid}")])
        if inside:
            in_ids.append(str(mid))

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            day = date(2026, 5, 11)
            llm = FakeLLM()
            res = await _build(env, fx, llm, since=day, until=day)
            assert res.status == "delivered", (res.status, res.message)
            assert sorted(llm.sent_bodies.values()) == sorted(
                ["境界の確認の本文", "JST 05-11 00:30 の返信", "JST 05-11 23:59 の返信"])
            scan = scan_docx(env.drive.uploads[-1].data)
            rows = await env.repo(G).list_assets(in_ids)
            assert len(rows) == 3
            assert set(scan.asset_ids) == {r.asset_id for r in rows}
            for text, _, inside in cases:
                assert (text in scan.all_text) is inside, text
        finally:
            await env.close()

    run(scenario())


async def _spend_at(env: HandoverEnv, usd: float, created_at: str) -> None:
    repo = env.repo(G)
    doc_id = await repo.create_doc(team_name="別の班", mode="summary", period_from=None,
                                   period_to=None, created_by="1", created_at=created_at)
    await repo.update_doc(doc_id, status="delivered", cost_usd=usd)


def test_monthly_budget_uses_the_jst_month(tmp_path):
    """P11: 月は JST。JST 12/1 00:30（UTC 11/30）の build は、JST 11 月の利用額で止めない。"""
    fx = _forum()
    fx.post(0, ["月の境界の確認の本文"])
    now = datetime(2026, 11, 30, 15, 30, tzinfo=UTC)  # JST 2026-12-01 00:30

    async def scenario(root, spent_at: str, expected: str):
        root.mkdir()
        env = await _open(root, fx)
        env.now = now
        try:
            settings = replace(env.settings, monthly_budget_usd=1.0)
            await _spend_at(env, 1.0, spent_at)
            res = await _build(env, fx, FakeLLM(), settings=settings)
            assert res.status == expected, (spent_at, res.status, res.message)
        finally:
            await env.close()

    # JST 11-30 23:00 に使った分は 12 月の上限に入らない
    run(scenario(tmp_path / "prev", "2026-11-30T14:00:00+00:00", "delivered"))
    # JST 12-01 00:10 に使った分は入る
    run(scenario(tmp_path / "same", "2026-11-30T15:10:00+00:00", "budget_blocked"))


def test_intent_suspect_stops_the_build_instead_of_using_old_snapshots(tmp_path):
    """仕様 10 章: 本文が空のメッセージが多ければ収集を止め、古いスナップショットで資料を作らない。"""
    fx = _forum()
    p = fx.post(0, ["Intent の確認の本文", "返信の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            await env.collector.sync_forum(fx.guild, fx.forum)  # 以前の正常な同期
            thread = fx.thread(p)
            for m in thread.messages:
                m.content = ""
            for i in range(20):
                thread.add_message(fx.ids(), author=fx.author, content="", created_at=at(2, i))
            llm = FakeLLM()
            res = await _build(env, fx, llm)
            assert res.status == "collect_failed", (res.status, res.message)
            assert "Message Content Intent" in res.message
            assert llm.calls == [] and env.drive.attempts == 0
            assert await env.repo(G).list_docs() == []
        finally:
            await env.close()

    run(scenario())


class _BrokenCollector:
    async def sync_forum(self, guild, forum):
        from handover_fakes import http_exception

        raise http_exception(503, "fake outage")


def test_sync_exception_is_collect_failed(tmp_path):
    fx = _forum()
    fx.post(0, ["同期の例外の確認の本文"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            await env.collector.sync_forum(fx.guild, fx.forum)  # DB には以前の写しがある
            llm = FakeLLM()
            res = await _build(env, fx, llm, collector=_BrokenCollector())
            assert res.status == "collect_failed", (res.status, res.message)
            assert [f["thread_id"] for f in res.failed_threads] == [str(fx.forum.id)]
            assert llm.calls == [] and env.drive.attempts == 0
            assert await env.repo(G).list_docs() == []
        finally:
            await env.close()

    run(scenario())


def test_edited_message_is_marked_in_the_source_list_with_the_jst_date(tmp_path):
    """仕様 5 章: 編集されたメッセージは出典一覧に「編集あり（最終 yyyy-mm-dd）」（JST の日付）。"""
    from cogs.handover.pipeline import trace_source

    fx = _forum()
    p = fx.post(0, ["編集の状態の確認の本文", "直す前の返信"])

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            assert (await _build(env, fx, FakeLLM())).status == "delivered"
            msg = next(m for m in fx.thread(p).messages if m.id == p.msg_ids[1])
            msg.edit_content("直した後の返信", datetime(2026, 5, 20, 15, 30, tzinfo=UTC))
            res = await _build(env, fx, FakeLLM())
            assert res.status == "delivered", (res.status, res.message)
            state = "編集あり（最終 2026-05-21）"  # UTC 05-20 15:30 = JST 05-21 00:30
            repo = env.repo(G)
            sid = None
            for s in ("S-001", "S-002"):
                if await repo.get_doc_source(res.doc_id, s) == str(p.msg_ids[1]):
                    sid = s
            assert sid is not None
            row_text, _ = scan_docx(env.drive.uploads[-1].data).bookmark_context[
                "src_" + sid.replace("-", "_")]
            assert state in row_text
            info = await trace_source(env.db, G, res.doc_id, sid)
            assert info["state"] == state and info["content"] == "直した後の返信"
            other = await trace_source(env.db, G, res.doc_id,
                                       "S-001" if sid == "S-002" else "S-002")
            assert other["state"] == "通常"
        finally:
            await env.close()

    run(scenario())


def test_unexpected_error_after_writing_leaves_no_unverified_docx(tmp_path):
    """想定外の例外で止まっても、検証に通っていない .docx をストレージに残さない。"""
    import pytest

    fx = _forum()
    fx.post(0, ["例外の確認の本文"], image_on=(0,))
    written: list[str] = []

    def broken_verify(path, *a, **kw):
        written.append(str(path))
        assert os.path.isfile(path)  # 書き終えてから止まる
        raise RuntimeError("fake verifier crash")

    async def scenario():
        env = await _open(tmp_path, fx)
        try:
            with pytest.raises(RuntimeError):
                await _build(env, fx, FakeLLM(), verify_docx=broken_verify)
            assert written
            assert list(env.root.rglob("*.docx")) == []
            (doc,) = await env.repo(G).list_docs()
            assert doc["status"] == "failed" and doc["file_path"] is None
            assert env.drive.attempts == 0
        finally:
            await env.close()

    run(scenario())
