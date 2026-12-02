"""handover の収集（collector）と夜間スイープ・イベントリスナー（commands）の単体テスト。

疑似 discord オブジェクト（tests/handover_fakes.py）と差し替えた ``fetch_url`` で動かす。
ネットワークには出ない。DB は SQLite の一時ファイル、ストレージは一時フォルダ。
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from datetime import timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())  # config が読む

from handover_fakes import (
    FIXED_NOW,
    EmbedMedia,
    FakeAttachment,
    FakeAuthor,
    FakeEmbed,
    FakeForum,
    FakeGuild,
    FakeTag,
    HandoverEnv,
    IdGen,
    asset_key,
    at,
    forbidden,
    http_exception,
    png_bytes,
)
from test_handover_acceptance import TEAM, G, _build_forum

GB = 200000000000000002
#: 同期の開始（env の固定の時計）より後に Discord で作られたメッセージ・投稿の時刻
AFTER_START = FIXED_NOW + timedelta(minutes=1)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 小さな疑似フォーラム
# ---------------------------------------------------------------------------


class Small:
    """投稿 3 件（1 件はアーカイブ済み）。各投稿はスターター + 返信 2 件。"""

    def __init__(self, guild_id: int = G, base: int = 1_500_000_000_000_000_000):
        ids = IdGen(base)
        self.ids = ids
        self.guild = FakeGuild(guild_id)
        self.tag = FakeTag(ids(), "設計")
        self.forum = FakeForum(ids(), guild=self.guild, available_tags=[self.tag])
        self.author = FakeAuthor(ids(), "テスト太郎")
        self.other = FakeAuthor(ids(), "テスト花子")
        self.threads = []
        for i in range(3):
            tid = ids()
            t = self.forum.create_thread(
                tid, title=f"投稿{i}", owner=self.author, tags=[self.tag], created_at=at(i),
                starter_content=f"投稿{i}のスターター", archived=(i == 2),
            )
            for k in (1, 2):
                t.add_message(ids(), author=self.other, content=f"投稿{i}の返信{k}",
                              created_at=at(i, 10 * k))
            self.threads.append(t)

    def msg_ids(self) -> list[str]:
        return [str(m.id) for t in self.forum.all_threads for m in t.messages]


async def _env(tmp_path, *forums_by_guild) -> HandoverEnv:
    env = await HandoverEnv(tmp_path).open()
    for guild_id, forum in forums_by_guild:
        await env.repo(guild_id).upsert_forum(str(forum.id), enabled=True)
    return env


async def _count(env: HandoverEnv, table: str) -> int:
    row = await env.db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
    return int(row["n"])


def _stored_files(env: HandoverEnv) -> list:
    return [p for p in env.store.root.rglob("*") if p.is_file()]


# ---------------------------------------------------------------------------
# 受入テストの疑似フォーラム（50 枚）
# ---------------------------------------------------------------------------


def test_sync_of_the_acceptance_forum_saves_every_image(tmp_path):
    async def scenario():
        sc = _build_forum()
        env = await HandoverEnv(tmp_path).open()
        try:
            for url, data in sc.embed_payloads.items():
                env.fetcher.register(url, data)
            await env.register(G, sc.forum, {sc.team_tag.id: TEAM})

            report = await env.collector.sync_forum(sc.guild, sc.forum)

            assert report.failed_threads == []
            assert report.intent_suspect is False
            assert report.missing_assets == 0
            assert report.threads_synced == 21
            assert report.messages_seen == len(sc.msgs) == 61

            repo = env.repo(G)
            rows = await repo.list_assets([str(m) for m in sc.msgs])
            images = [r for r in rows if r.is_image]
            in_scope = {str(m.message_id) for m in sc.in_scope_msgs}
            scoped = [r for r in images if r.message_id in in_scope]
            assert len(scoped) == 50
            assert {asset_key(r) for r in scoped} == sc.expected_image_keys
            assert all(r.status == "ok" and r.sha256 and r.storage_path for r in images)
            for r in images:
                assert env.store.exists(r.storage_path)
                assert r.storage_path.replace("\\", "/").startswith(f"{G}/")
            # スポイラー・埋め込みの元リンク
            assert sum(1 for r in scoped if r.is_spoiler) == 2
            embeds = [r for r in scoped if r.source == "embed"]
            assert len(embeds) == 3 and all(r.source_url for r in embeds)
            # 画像以外の添付も実体を保存する（仕様 6 章）
            files = {r.filename: r for r in rows if not r.is_image}
            assert set(files) == set(sc.files)
            assert all(r.status == "ok" and env.store.exists(r.storage_path)
                       for r in files.values())
            # 1 段目の除外、スターター、UTC の ISO 8601
            emoji = await repo.get_message(str(sc.emoji_msg_id))
            assert emoji.excluded_reason == "emoji_only"
            for tid in sc.thread_ids:
                starter = await repo.get_message(str(tid))
                assert starter.is_starter is True and starter.excluded_reason is None
                assert starter.created_at.endswith("+00:00")
            forums = await repo.list_forums()
            assert forums[0]["last_synced_at"] is not None
            assert forums[0]["intent_suspect"] is False
        finally:
            await env.close()

    run(scenario())


def test_sync_reads_active_and_archived_threads_oldest_first(tmp_path):
    async def scenario():
        s = Small()
        # 古い順でない並びで足しても、時刻の順に入る
        s.threads[0].add_message(s.ids(), author=s.other, content="あとから足した古い返信",
                                 created_at=at(0, 5))
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            threads = {t.thread_id: t for t in await repo.list_threads()}
            assert set(threads) == {str(t.id) for t in s.threads}
            assert threads[str(s.threads[2].id)].archived is True
            assert all(t.tag_ids == (str(s.tag.id),) for t in threads.values())
            for t in s.threads:
                stored = [m.content for m in await repo.list_messages(str(t.id))]
                expected = [m.content for m in sorted(t.messages, key=lambda m: m.created_at)]
                assert stored == expected
            for t in s.threads:
                assert t.history_calls == 1
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 新規・編集・削除
# ---------------------------------------------------------------------------


def test_edit_is_versioned_and_reapplies_stage1(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            target = s.threads[0].messages[1]
            await repo.set_llm_class([str(target.id)], "chatter")
            await repo.set_excluded_reason(str(target.id), "llm_chatter")

            target.edit_content("👍", at(5))
            await env.collector.sync_forum(s.guild, s.forum)

            snap = await repo.get_message(str(target.id))
            assert snap.content == "👍"
            assert snap.llm_class is None
            assert snap.excluded_reason == "emoji_only"  # 1 段目の当て直し
            assert snap.edited_at is not None
            assert [r["content"] for r in await repo.list_revisions(str(target.id))] \
                == ["投稿0の返信1"]

            # 本文が変わらなければ 2 段目の判定に触れない
            other = s.threads[1].messages[1]
            await repo.set_llm_class([str(other.id)], "chatter")
            await repo.set_excluded_reason(str(other.id), "llm_chatter")
            await env.collector.sync_forum(s.guild, s.forum)
            snap = await repo.get_message(str(other.id))
            assert (snap.llm_class, snap.excluded_reason) == ("chatter", "llm_chatter")
        finally:
            await env.close()

    run(scenario())


def test_vanished_messages_and_threads_get_deleted_at_and_come_back(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            gone_msg = s.threads[0].delete_message(s.threads[0].messages[2].id)
            gone_thread = s.forum.remove_thread(s.threads[1].id)

            await env.collector.sync_forum(s.guild, s.forum)
            snap = await repo.get_message(str(gone_msg.id))
            assert snap.deleted_at is not None
            assert snap.content == gone_msg.content  # 中身は消さない
            assert (await repo.get_thread(str(gone_thread.id))).deleted_at is not None
            # 他は消えていない
            assert (await repo.get_thread(str(s.threads[0].id))).deleted_at is None
            assert (await repo.get_message(str(s.threads[0].id))).deleted_at is None

            # 再び見えたら戻る
            s.threads[0].messages.append(gone_msg)
            s.forum.all_threads.append(gone_thread)
            await env.collector.sync_forum(s.guild, s.forum)
            assert (await repo.get_message(str(gone_msg.id))).deleted_at is None
            assert (await repo.get_thread(str(gone_thread.id))).deleted_at is None
        finally:
            await env.close()

    run(scenario())


async def _deleted_rows(env: HandoverEnv) -> int:
    a = await env.db.fetchone(
        "SELECT COUNT(*) AS n FROM handover_messages WHERE deleted_at IS NOT NULL")
    b = await env.db.fetchone(
        "SELECT COUNT(*) AS n FROM handover_threads WHERE deleted_at IS NOT NULL")
    return int(a["n"]) + int(b["n"])


def test_history_failure_midway_does_not_mark_anything_deleted(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            t = s.threads[0]
            t.history_error = http_exception(500)
            t.history_fail_after = 1  # スターターだけ返して落ちる

            report = await env.collector.sync_forum(s.guild, s.forum)

            assert report.failed_threads == [
                {"thread_id": str(t.id), "title": t.name, "reason": "http_error"}]
            assert await _deleted_rows(env) == 0
            assert report.threads_synced == 2
        finally:
            await env.close()

    run(scenario())


def test_forbidden_thread_is_listed_and_the_rest_continue(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            locked = s.threads[1]
            locked.history_error = forbidden()
            s.threads[2].add_message(s.ids(), author=s.other, content="新しい返信",
                                     created_at=at(2, 30))

            report = await env.collector.sync_forum(s.guild, s.forum)

            assert report.failed_threads == [
                {"thread_id": str(locked.id), "title": locked.name, "reason": "forbidden"}]
            assert await _deleted_rows(env) == 0
            contents = [m.content for m in await env.repo(G).list_messages(str(s.threads[2].id))]
            assert "新しい返信" in contents
        finally:
            await env.close()

    run(scenario())


def test_failed_archived_listing_does_not_mark_threads_deleted(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            s.forum.archived_error = forbidden()

            report = await env.collector.sync_forum(s.guild, s.forum)

            # アーカイブ済みの投稿は今回見えないが、削除扱いにしない
            assert await _deleted_rows(env) == 0
            assert [f["reason"] for f in report.failed_threads] == ["forbidden"]
            assert report.failed_threads[0]["thread_id"] == str(s.forum.id)
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# Intent 無効の検知（P18）
# ---------------------------------------------------------------------------


def _blank_forum(n_blank: int, n_text: int) -> tuple[FakeGuild, FakeForum, list]:
    ids = IdGen(1_600_000_000_000_000_000)
    guild = FakeGuild(G)
    forum = FakeForum(ids(), guild=guild)
    author = FakeAuthor(ids(), "テスト太郎")
    tid = ids()
    t = forum.create_thread(tid, title="投稿", owner=author, tags=[], created_at=at(0),
                            starter_content="")
    for i in range(n_blank - 1):
        t.add_message(ids(), author=author, content="", created_at=at(0, i + 1))
    for i in range(n_text):
        t.add_message(ids(), author=author, content=f"本文{i}", created_at=at(1, i))
    return guild, forum, [t]


def test_intent_suspect_stops_the_sync_without_writing(tmp_path):
    async def scenario():
        guild, forum, _ = _blank_forum(n_blank=21, n_text=19)
        env = await _env(tmp_path, (G, forum))
        try:
            report = await env.collector.sync_forum(guild, forum)
            assert report.intent_suspect is True
            assert await _count(env, "handover_messages") == 0
            assert await _count(env, "handover_threads") == 0
            assert (await env.repo(G).list_forums())[0]["intent_suspect"] is True
        finally:
            await env.close()

    run(scenario())


def test_intent_suspect_after_a_good_sync_keeps_content_and_marks_nothing_deleted(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            before = (await env.repo(G).list_forums())[0]["last_synced_at"]
            # Intent が切れて本文が空で届く（20 件以上・過半数）
            for t in s.threads:
                for m in t.messages:
                    m.content = ""
                for i in range(6):
                    t.add_message(s.ids(), author=s.other, content="", created_at=at(9, i))
            t0 = s.threads[0]
            t0.delete_message(t0.messages[1].id)

            report = await env.collector.sync_forum(s.guild, s.forum)

            assert report.intent_suspect is True
            assert await _deleted_rows(env) == 0
            stored = await env.repo(G).list_messages(str(t0.id))
            assert [m.content for m in stored] == ["投稿0のスターター", "投稿0の返信1", "投稿0の返信2"]
            forum_row = (await env.repo(G).list_forums())[0]
            assert forum_row["last_synced_at"] == before
        finally:
            await env.close()

    run(scenario())


def test_a_blank_view_of_a_stored_message_does_not_erase_its_content(tmp_path):
    """しきい値に届かなくても、空で見えたメッセージで保存済みの本文を上書きしない。"""

    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            target = s.threads[0].messages[1]
            target.content = ""
            report = await env.collector.sync_forum(s.guild, s.forum)
            assert report.intent_suspect is False
            snap = await env.repo(G).get_message(str(target.id))
            assert snap.content == "投稿0の返信1" and snap.deleted_at is None
            assert await env.repo(G).list_revisions(str(target.id)) == []
        finally:
            await env.close()

    run(scenario())


def test_few_blank_messages_are_not_an_intent_problem(tmp_path):
    async def scenario():
        guild, forum, _ = _blank_forum(n_blank=19, n_text=0)  # 件数が 20 未満
        guild2, forum2, _ = _blank_forum(n_blank=20, n_text=20)  # ちょうど半分（超えない）
        env = await _env(tmp_path, (G, forum))
        try:
            assert (await env.collector.sync_forum(guild, forum)).intent_suspect is False
            await env.repo(G).upsert_forum(str(forum2.id))
            assert (await env.collector.sync_forum(guild2, forum2)).intent_suspect is False
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 添付と埋め込み画像
# ---------------------------------------------------------------------------


class RecordingStore:
    """AssetStore の save を呼んだスレッドを記録する（委譲）。"""

    def __init__(self, inner):
        self.inner = inner
        self.root = inner.root
        self.save_threads: list[int] = []

    def save(self, guild_id, data, ext):
        self.save_threads.append(threading.get_ident())
        return self.inner.save(guild_id, data, ext)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_store_save_runs_off_the_event_loop_thread(tmp_path):
    async def scenario():
        from cogs.handover import collector

        s = Small()
        att = FakeAttachment(s.ids(), "a.png", png_bytes(3), "image/png")
        s.threads[0].messages[1].attachments.append(att)
        env = await _env(tmp_path, (G, s.forum))
        try:
            store = RecordingStore(env.store)
            c = collector.Collector(env.db, store, fetch_url=env.fetcher)
            await c.sync_forum(s.guild, s.forum)
            loop_thread = threading.get_ident()
            assert store.save_threads, "save が呼ばれていない"
            assert loop_thread not in store.save_threads
        finally:
            await env.close()

    run(scenario())


def test_attachment_read_is_retried_with_fetch_message(tmp_path):
    async def scenario():
        s = Small()
        t = s.threads[0]
        flaky = FakeAttachment(s.ids(), "flaky.png", png_bytes(4), "image/png", fail_reads=2)
        dead = FakeAttachment(s.ids(), "dead.png", png_bytes(5), "image/png", always_fail=True)
        t.messages[1].attachments.extend([flaky, dead])
        fetched = []
        original = t.fetch_message

        async def counting_fetch(mid):
            fetched.append(int(mid))
            return await original(mid)

        t.fetch_message = counting_fetch
        env = await _env(tmp_path, (G, s.forum))
        try:
            report = await env.collector.sync_forum(s.guild, s.forum)
            rows = {r.filename: r for r in await env.repo(G).list_assets([str(t.messages[1].id)])}
            assert rows["flaky.png"].status == "ok" and flaky.read_calls == 3
            assert rows["dead.png"].status == "missing" and dead.read_calls == 3
            assert rows["dead.png"].missing_reason == "not_found"
            assert rows["dead.png"].storage_path is None
            assert fetched and set(fetched) == {t.messages[1].id}
            assert report.missing_assets == 1
            missing = await env.repo(G).list_missing_assets()
            assert [r.filename for r in missing] == ["dead.png"]

            # 次の同期で取れれば ok に戻る。保存済みの添付は読み直さない
            dead.always_fail = False
            await env.collector.sync_forum(s.guild, s.forum)
            assert await env.repo(G).list_missing_assets() == []
            assert flaky.read_calls == 3
        finally:
            await env.close()

    run(scenario())


def test_a_stored_file_that_disappeared_is_fetched_again(tmp_path):
    async def scenario():
        s = Small()
        att = FakeAttachment(s.ids(), "photo.png", png_bytes(6), "image/png")
        s.threads[0].messages[1].attachments.append(att)
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            (row,) = await env.repo(G).list_assets([str(s.threads[0].messages[1].id)])
            env.store.abspath(row.storage_path).unlink()
            await env.collector.sync_forum(s.guild, s.forum)
            assert env.store.exists(row.storage_path) and att.read_calls == 2

            env.store.abspath(row.storage_path).unlink()
            att.always_fail = True
            await env.collector.sync_forum(s.guild, s.forum)
            (row2,) = await env.repo(G).list_assets([str(s.threads[0].messages[1].id)])
            assert row2.status == "missing"
        finally:
            await env.close()

    run(scenario())


def test_embed_images_are_fetched_only_from_discord_proxy_hosts(tmp_path):
    async def scenario():
        s = Small()
        msg = s.threads[0].messages[1]
        good = "https://images-ext-1.discordapp.net/external/abc/pic.png"
        cases = [
            EmbedMedia(url="https://example.com/pic.png", proxy_url=good),
            EmbedMedia(url="https://example.com/evil.png",
                       proxy_url="https://evil.example.com/evil.png"),
            EmbedMedia(url="https://example.com/plain.png",
                       proxy_url="http://media.discordapp.net/plain.png"),
            EmbedMedia(url="https://example.com/noproxy.png", proxy_url=None),
            EmbedMedia(url="https://example.com/fake.png",
                       proxy_url="https://media.discordapp.net.evil.com/fake.png"),
        ]
        msg.embeds.extend(FakeEmbed(url=f"https://example.com/page{i}", image=m)
                          for i, m in enumerate(cases))
        # image と thumbnail の両方があれば image の 1 枚だけ
        both = FakeEmbed(url="https://example.com/both", image=EmbedMedia(
            url="https://example.com/i.png", proxy_url="https://media.discordapp.net/i.png"),
            thumbnail=EmbedMedia(url="https://example.com/t.png",
                                 proxy_url="https://media.discordapp.net/t.png"))
        msg.embeds.append(both)
        msg.embeds.append(FakeEmbed(url="https://example.com/no-image"))  # 画像なし
        env = await _env(tmp_path, (G, s.forum))
        env.fetcher.register(good, png_bytes(7))
        env.fetcher.register("https://media.discordapp.net/i.png", png_bytes(8))
        env.fetcher.register("https://media.discordapp.net/t.png", png_bytes(9))
        for url in ("https://evil.example.com/evil.png", "http://media.discordapp.net/plain.png",
                    "https://media.discordapp.net.evil.com/fake.png"):
            env.fetcher.register(url, png_bytes(10))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            assert set(env.fetcher.calls) == {good, "https://media.discordapp.net/i.png"}
            rows = sorted(await env.repo(G).list_assets([str(msg.id)]), key=lambda r: r.asset_id)
            assert len(rows) == 6
            by_name = {r.filename: r for r in rows}
            assert by_name["pic.png"].status == "ok"
            assert by_name["pic.png"].source_url == "https://example.com/page0"
            assert by_name["i.png"].status == "ok"
            for name in ("evil.png", "plain.png", "fake.png"):
                assert by_name[name].status == "missing"
                assert by_name[name].missing_reason == "host_not_allowed"
            assert by_name["noproxy.png"].missing_reason == "no_proxy_url"
        finally:
            await env.close()

    run(scenario())


def test_assets_over_the_size_limit_are_missing(tmp_path):
    async def scenario():
        from cogs.handover import collector

        s = Small()
        msg = s.threads[0].messages[1]
        small = png_bytes(11)
        big = FakeAttachment(s.ids(), "big.png", b"x" * 5000, "image/png")
        ok = FakeAttachment(s.ids(), "ok.png", small, "image/png")
        msg.attachments.extend([big, ok])
        proxy = "https://media.discordapp.net/external/x/huge.png"
        msg.embeds.append(FakeEmbed(url="https://example.com/huge",
                                    image=EmbedMedia(url="https://example.com/huge.png",
                                                     proxy_url=proxy)))
        env = await _env(tmp_path, (G, s.forum))
        env.fetcher.register(proxy, b"y" * 5000)
        try:
            c = collector.Collector(env.db, env.store, fetch_url=env.fetcher,
                                    max_asset_bytes=len(small) + 10)
            await c.sync_forum(s.guild, s.forum)
            rows = {r.filename: r for r in await env.repo(G).list_assets([str(msg.id)])}
            assert rows["big.png"].status == "missing"
            assert rows["big.png"].missing_reason == "too_large"
            assert big.read_calls == 0  # 読みに行かない
            assert rows["huge.png"].status == "missing"
            assert rows["huge.png"].missing_reason == "too_large"
            assert rows["ok.png"].status == "ok"
        finally:
            await env.close()

    run(scenario())


def test_default_fetch_rejects_non_https_and_other_hosts_without_network():
    from cogs.handover import collector

    for url in ("http://media.discordapp.net/a.png", "ftp://cdn.discordapp.com/a.png",
                "file:///etc/passwd", "https://example.com/a.png",
                "https://user@media.discordapp.net/a.png",
                "https://media.discordapp.net:8443/a.png",
                "https://images-ext-1.discordapp.net.example.com/a.png", ""):
        assert collector.is_allowed_embed_url(url) is False, url
        try:
            run(collector.fetch_proxy_image(url))
        except collector.FetchRejected:
            pass
        else:
            raise AssertionError(f"拒否しなかった: {url}")
    for url in ("https://media.discordapp.net/a.png", "https://cdn.discordapp.com/a.png",
                "https://images-ext-2.discordapp.net/external/x/a.png"):
        assert collector.is_allowed_embed_url(url) is True, url


# ---------------------------------------------------------------------------
# 1 メッセージの失敗
# ---------------------------------------------------------------------------


class FailingDb:
    """指定したメッセージの INSERT だけ RuntimeError にする DB の包み。"""

    def __init__(self, inner, message_id: str):
        self.inner = inner
        self.message_id = message_id

    async def execute(self, sql, params=()):
        if sql.startswith("INSERT INTO handover_messages") and self.message_id in map(str, params):
            raise RuntimeError("メッセージの更新が他の更新と重なり続けた")
        return await self.inner.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_one_failing_message_does_not_stop_the_others(tmp_path):
    async def scenario():
        from cogs.handover import collector

        s = Small()
        bad = s.threads[0].messages[1]
        env = await _env(tmp_path, (G, s.forum))
        try:
            c = collector.Collector(FailingDb(env.db, str(bad.id)), env.store,
                                    fetch_url=env.fetcher)
            report = await c.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            assert await repo.get_message(str(bad.id)) is None
            assert (await repo.get_message(str(s.threads[0].messages[2].id))) is not None
            assert await _count(env, "handover_messages") == 8
            assert report.failed_threads == [
                {"thread_id": str(s.threads[0].id), "title": "投稿0", "reason": "store_failed"}]
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# テナント分離・登録していないフォーラム
# ---------------------------------------------------------------------------


def test_unregistered_forum_and_foreign_guild_write_nothing(tmp_path):
    async def scenario():
        s = Small()
        other = Small(guild_id=GB, base=1_700_000_000_000_000_000)
        att = FakeAttachment(s.ids(), "x.png", png_bytes(12), "image/png")
        s.threads[0].messages[1].attachments.append(att)
        env = await _env(tmp_path)
        # guild B にだけ登録する（s.forum は guild A のもの）
        await env.repo(GB).upsert_forum(str(other.forum.id))
        try:
            report = await env.collector.sync_forum(s.guild, s.forum)
            assert report.threads_synced == 0
            # guild B に同じ ID を登録していても、guild A のフォーラムとしては扱わない
            await env.repo(GB).upsert_forum(str(s.forum.id))
            await env.collector.sync_forum(s.guild, s.forum)
            msg = s.threads[0].messages[1]
            await env.collector.handle_message(msg)
            await env.collector.handle_thread_create(s.threads[0])
            assert await _count(env, "handover_messages") == 0
            assert await _count(env, "handover_threads") == 0
            assert await _count(env, "handover_assets") == 0
            assert _stored_files(env) == []
            assert att.read_calls == 0
            # フォーラムとギルドの食い違いは同期しない
            try:
                await env.collector.sync_forum(other.guild, s.forum)
            except ValueError:
                pass
            else:
                raise AssertionError("別ギルドのフォーラムを同期した")
            assert await _count(env, "handover_messages") == 0
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# イベント
# ---------------------------------------------------------------------------


def test_events_store_new_messages_and_edits(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            repo = env.repo(G)
            t = s.forum.create_thread(s.ids(), title="新しい投稿", owner=s.author,
                                      tags=[s.tag], created_at=at(7),
                                      starter_content="新しい投稿のスターター")
            await env.collector.handle_thread_create(t)
            assert (await repo.get_thread(str(t.id))).title == "新しい投稿"

            att = FakeAttachment(s.ids(), "e.png", png_bytes(13), "image/png")
            reply = t.add_message(s.ids(), author=s.other, content="返信です",
                                  created_at=at(7, 1), attachments=[att])
            await env.collector.handle_message(reply)
            snap = await repo.get_message(str(reply.id))
            assert snap.content == "返信です" and snap.is_starter is False
            (row,) = await repo.list_assets([str(reply.id)])
            assert row.status == "ok"

            await repo.set_llm_class([str(reply.id)], "chatter")
            reply.edit_content("返信を直した", at(7, 2))
            fetched = []

            async def fetch_message(mid):
                fetched.append(mid)
                return await t.fetch_message(mid)

            payload = mock.Mock(guild_id=G, channel_id=t.id, message_id=reply.id, message=None)
            await env.collector.handle_raw_message_edit(payload, fetch_message=fetch_message)
            snap = await repo.get_message(str(reply.id))
            assert snap.content == "返信を直した" and snap.llm_class is None
            assert fetched == [reply.id]
            assert [r["content"] for r in await repo.list_revisions(str(reply.id))] == ["返信です"]

            # スレッドの作成イベントより先にメッセージが届いても投稿ごと入る
            t2 = s.forum.create_thread(s.ids(), title="先に届く", owner=s.author, tags=[s.tag],
                                       created_at=at(8), starter_content="スターター")
            await env.collector.handle_message(t2.messages[0])
            assert (await repo.get_thread(str(t2.id))) is not None
            assert (await repo.get_message(str(t2.id))).is_starter is True
        finally:
            await env.close()

    run(scenario())


def test_edit_events_outside_registered_forums_do_not_fetch(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path)  # 何も登録しない
        await env.repo(GB).upsert_forum(str(s.forum.id))  # 別ギルドの登録
        try:
            calls = []

            async def fetch_message(mid):
                calls.append(mid)
                raise AssertionError("取得してはいけない")

            msg = s.threads[0].messages[1]
            for guild_id in (G, None):
                payload = mock.Mock(guild_id=guild_id, channel_id=s.threads[0].id,
                                    message_id=msg.id, message=None)
                await env.collector.handle_raw_message_edit(payload, fetch_message=fetch_message)
            assert calls == []
            assert await _count(env, "handover_messages") == 0
        finally:
            await env.close()

    run(scenario())


def test_edit_event_without_payload_message_attribute_fetches_and_stores(tmp_path):
    """discord.py 2.4 の RawMessageUpdateEvent には ``message`` が無い。まだ DB に無い投稿への
    編集でも落ちずに取り直し、登録したフォーラムの投稿なら保存し、そうでなければ捨てる。"""
    from types import SimpleNamespace

    async def scenario():
        s = Small()
        other = FakeForum(s.ids(), guild=s.guild)  # 登録していないチャンネル
        t_other = other.create_thread(s.ids(), title="対象外", owner=s.author, tags=[],
                                      created_at=at(1), starter_content="対象外の本文")
        env = await _env(tmp_path, (G, s.forum))
        try:
            repo = env.repo(G)
            t = s.threads[0]
            assert await repo.get_thread(str(t.id)) is None
            msg = t.messages[1]
            msg.edit_content("2.4 で届いた編集", at(0, 30))
            payload = SimpleNamespace(guild_id=G, channel_id=t.id, message_id=msg.id)
            assert not hasattr(payload, "message")
            await env.collector.handle_raw_message_edit(payload, fetch_message=t.fetch_message)
            assert (await repo.get_message(str(msg.id))).content == "2.4 で届いた編集"
            assert (await repo.get_thread(str(t.id))) is not None

            stray = SimpleNamespace(guild_id=G, channel_id=t_other.id, message_id=t_other.id)
            await env.collector.handle_raw_message_edit(stray,
                                                        fetch_message=t_other.fetch_message)
            assert await repo.get_message(str(t_other.id)) is None
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# Cog（リスナーと夜間スイープ）
# ---------------------------------------------------------------------------


class HookAttachment(FakeAttachment):
    """``read()`` の中で一度だけ ``hook`` を待つ（同期の書き込みの途中にイベントを挟む）。"""

    def __init__(self, *a, hook=None, **kw):
        super().__init__(*a, **kw)
        self.hook = hook

    async def read(self, *, use_cached: bool = False) -> bytes:
        hook, self.hook = self.hook, None
        if hook is not None:
            await hook()
        return await super().read(use_cached=use_cached)


def test_events_during_a_sync_are_not_marked_deleted_or_overwritten(tmp_path):
    """同期が履歴を読んだ後・書き込みの途中に入ったイベントを、削除扱いにも古い写しでの上書きにもしない。"""

    async def scenario():
        from handover_fakes import FakeMessage

        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            first, later = s.threads[0], s.threads[1]
            stale = later.messages[1]
            added = {}

            async def events():
                # 後ろの投稿への返信（同期は読み終えている）
                reply = later.add_message(s.ids(), author=s.other, content="同期中の返信",
                                          created_at=AFTER_START)
                await env.collector.handle_message(reply)
                # 新しい投稿
                t = s.forum.create_thread(s.ids(), title="同期中の投稿", owner=s.author,
                                          tags=[s.tag], created_at=AFTER_START,
                                          starter_content="同期中のスターター")
                await env.collector.handle_thread_create(t)
                await env.collector.handle_message(t.messages[0])
                # 同期が読んだ写しより新しい編集（API の写しは別オブジェクト）
                fresh = FakeMessage(stale.id, channel=later, author=stale.author,
                                    content="同期中に直した本文", created_at=stale.created_at)
                fresh.edited_at = at(1, 45)
                later.messages[later.messages.index(stale)] = fresh
                payload = mock.Mock(guild_id=G, channel_id=later.id, message_id=stale.id,
                                    message=None)
                await env.collector.handle_raw_message_edit(payload,
                                                            fetch_message=later.fetch_message)
                added.update(reply=reply, thread=t)

            first.messages[1].attachments.append(
                HookAttachment(s.ids(), "hook.png", png_bytes(20), "image/png", hook=events))

            report = await env.collector.sync_forum(s.guild, s.forum)

            assert added, "イベントが同期の途中で走っていない"
            assert report.failed_threads == []
            reply = await repo.get_message(str(added["reply"].id))
            assert reply is not None and reply.deleted_at is None
            new_thread = await repo.get_thread(str(added["thread"].id))
            assert new_thread is not None and new_thread.deleted_at is None
            assert (await repo.get_message(str(added["thread"].id))).deleted_at is None
            edited = await repo.get_message(str(stale.id))
            assert edited.content == "同期中に直した本文"
            assert [r["content"] for r in await repo.list_revisions(str(stale.id))] \
                == ["投稿1の返信1"]

            # 次の同期（時計が進んだ後）では普通に扱われる（見えなくなれば消える）
            s.forum.remove_thread(added["thread"].id)
            env.now = AFTER_START + timedelta(hours=1)
            await env.collector.sync_forum(s.guild, s.forum)
            assert (await repo.get_thread(str(added["thread"].id))).deleted_at is not None
        finally:
            await env.close()

    run(scenario())


class GatedAttachment(FakeAttachment):
    """``read()`` に入ったら ``entered`` を立て、``release`` が立つまで止まる。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def read(self, *, use_cached: bool = False) -> bytes:
        self.entered.set()
        await self.release.wait()
        return await super().read(use_cached=use_cached)


def test_sync_judges_deletion_while_an_event_is_still_writing(tmp_path):
    """イベントが行を入れた直後（添付のダウンロード中）に同期が削除を判定しても、削除扱いにしない。

    順序は待ち合わせで固定する: 同期の書き込みの途中（投稿 0 の添付の read）でイベントを
    タスクとして流し、イベントが行を入れて添付の read に入るまで待ってから同期を進める。
    イベントは同期が終わるまで添付の read で止めておく。
    """

    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            await env.collector.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            later = s.threads[1]
            reply_att = GatedAttachment(s.ids(), "reply.png", png_bytes(30), "image/png")
            starter_att = GatedAttachment(s.ids(), "starter.png", png_bytes(31), "image/png")
            tasks = []

            async def start_events():
                reply = later.add_message(s.ids(), author=s.other, content="画像付きの返信",
                                          created_at=AFTER_START, attachments=[reply_att])
                t = s.forum.create_thread(s.ids(), title="画像付きの新しい投稿",
                                          owner=s.author, tags=[s.tag],
                                          created_at=AFTER_START,
                                          starter_content="スターター",
                                          attachments=[starter_att])
                tasks.append(asyncio.create_task(env.collector.handle_message(reply)))
                tasks.append(asyncio.create_task(env.collector.handle_message(t.messages[0])))
                # 両方のイベントが行を入れ、添付の read に入るまで同期を止めておく
                await reply_att.entered.wait()
                await starter_att.entered.wait()
                assert await repo.get_message(str(reply.id)) is not None
                assert await repo.get_thread(str(t.id)) is not None
                tasks.extend([reply, t])

            s.threads[0].messages[1].attachments.append(
                HookAttachment(s.ids(), "hook.png", png_bytes(32), "image/png",
                               hook=start_events))

            report = await env.collector.sync_forum(s.guild, s.forum)
            reply_task, thread_task, reply, t = tasks

            assert not reply_task.done() and not thread_task.done(), "イベントが先に終わった"
            assert report.failed_threads == []
            assert (await repo.get_message(str(reply.id))).deleted_at is None
            assert (await repo.get_thread(str(t.id))).deleted_at is None
            assert (await repo.get_message(str(t.id))).deleted_at is None

            reply_att.release.set()
            starter_att.release.set()
            await asyncio.gather(reply_task, thread_task)
            assert (await repo.get_message(str(reply.id))).deleted_at is None
            assert (await repo.get_thread(str(t.id))).deleted_at is None
            rows = await repo.list_assets([str(reply.id), str(t.id)])
            assert sorted(r.filename for r in rows if r.status == "ok") \
                == ["reply.png", "starter.png"]
        finally:
            await env.close()

    run(scenario())


def test_messages_and_threads_from_before_the_sync_are_still_deleted(tmp_path):
    """境目より前に作られた行は、見えなくなれば同期で削除扱いになる（境目が判定を止めすぎない）。"""

    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            # 同期の開始の少し前（余裕の幅より前）に作られたもの
            just_before = FIXED_NOW - timedelta(minutes=11)
            t = s.forum.create_thread(s.ids(), title="直前の投稿", owner=s.author,
                                      tags=[s.tag], created_at=just_before,
                                      starter_content="直前")
            m = s.threads[0].add_message(s.ids(), author=s.other, content="直前の返信",
                                         created_at=just_before)
            # 余裕の幅の中に作られたもの（時計のずれに備えて、この同期では消さない）
            inside = FIXED_NOW - timedelta(minutes=1)
            m2 = s.threads[0].add_message(s.ids(), author=s.other, content="余裕の中の返信",
                                          created_at=inside)
            await env.collector.sync_forum(s.guild, s.forum)
            s.forum.remove_thread(t.id)
            s.threads[0].delete_message(m.id)
            s.threads[0].delete_message(m2.id)
            await env.collector.sync_forum(s.guild, s.forum)
            repo = env.repo(G)
            assert (await repo.get_thread(str(t.id))).deleted_at is not None
            assert (await repo.get_message(str(m.id))).deleted_at is not None
            assert (await repo.get_message(str(m2.id))).deleted_at is None
            # 時計が進めば、次の同期で消える
            env.now = FIXED_NOW + timedelta(hours=1)
            await env.collector.sync_forum(s.guild, s.forum)
            assert (await repo.get_message(str(m2.id))).deleted_at is not None
        finally:
            await env.close()

    run(scenario())


def test_rows_without_a_readable_created_at_are_never_judged_deleted():
    from cogs.handover import collector

    cutoff = FIXED_NOW
    assert collector._deletable("2026-11-14T00:00:00+00:00", cutoff) is True
    assert collector._deletable("2026-11-14T09:00:00", cutoff) is True  # 時差なしは UTC
    assert collector._deletable(FIXED_NOW.isoformat(), cutoff) is False
    for broken in (None, "", "not-a-date"):
        assert collector._deletable(broken, cutoff) is False, broken


def test_assets_removed_from_a_message_lose_their_rows(tmp_path):
    async def scenario():
        s = Small()
        msg = s.threads[0].messages[1]
        dead = FakeAttachment(s.ids(), "dead.png", png_bytes(21), "image/png", always_fail=True)
        kept = FakeAttachment(s.ids(), "kept.png", png_bytes(22), "image/png")
        gone_ok = FakeAttachment(s.ids(), "gone.png", png_bytes(23), "image/png")
        msg.attachments.extend([dead, kept, gone_ok])
        msg.embeds.append(FakeEmbed(url="https://example.com/p", image=EmbedMedia(
            url="https://example.com/noproxy.png", proxy_url=None)))
        env = await _env(tmp_path, (G, s.forum))
        try:
            repo = env.repo(G)
            await env.collector.sync_forum(s.guild, s.forum)
            assert len(await repo.list_missing_assets()) == 2
            # 別ギルドの同じ ID の行は消さない
            other = env.repo(GB)
            (row_dead,) = [r for r in await repo.list_assets([str(msg.id)])
                           if r.filename == "dead.png"]
            await other.upsert_asset(row_dead)

            msg.attachments.remove(dead)
            msg.embeds.clear()
            await env.collector.sync_forum(s.guild, s.forum)
            assert await repo.list_missing_assets() == []
            names = sorted(r.filename for r in await repo.list_assets([str(msg.id)]))
            assert names == ["gone.png", "kept.png"]

            # 編集のイベントでも外れた添付の行が消える
            msg.attachments.remove(gone_ok)
            payload = mock.Mock(guild_id=G, channel_id=s.threads[0].id, message_id=msg.id,
                                message=None)
            await env.collector.handle_raw_message_edit(
                payload, fetch_message=s.threads[0].fetch_message)
            names = [r.filename for r in await repo.list_assets([str(msg.id)])]
            assert names == ["kept.png"]
            assert [r.filename for r in await other.list_missing_assets()] == ["dead.png"]
            # 実体のファイルは残す（ギルドの削除で消える）
            assert len(_stored_files(env)) >= 2
        finally:
            await env.close()

    run(scenario())


class FakeBot:
    def __init__(self, db, guilds):
        self.db = db
        self._guilds = {g.id: g for g in guilds}
        self.get_guild_calls: list[int] = []

    def get_guild(self, guild_id):
        self.get_guild_calls.append(guild_id)
        return self._guilds.get(guild_id)


def _guild_with(forum: FakeForum):
    guild = forum.guild
    guild.get_channel_or_thread = lambda cid: forum if int(cid) == forum.id else None

    async def fetch_channel(cid):
        raise http_exception(404)

    guild.fetch_channel = fetch_channel
    return guild


def _cog(env: HandoverEnv, bot, collector=None):
    from cogs.handover import commands

    return commands.HandoverCog(bot, db=env.db, settings=env.settings, store=env.store,
                                collector=collector or env.collector)


def test_sweep_visits_only_registered_guilds_and_isolates_failures(tmp_path):
    async def scenario():
        a = Small()
        b = Small(guild_id=GB, base=1_800_000_000_000_000_000)
        unregistered = FakeGuild(300000000000000003)
        _guild_with(a.forum)
        _guild_with(b.forum)

        class Boom(FakeForum):
            @property
            def threads(self):
                raise RuntimeError("guild A が壊れている")

        a.forum.__class__ = Boom
        env = await _env(tmp_path, (G, a.forum), (GB, b.forum))
        try:
            bot = FakeBot(env.db, [a.guild, b.guild, unregistered])
            cog = _cog(env, bot)
            results = await cog.run_sweep()
            assert results[G] == []  # フォーラムの失敗はそのギルドの中で握る
            assert len(results[GB]) == 1 and results[GB][0].threads_synced == 3
            assert unregistered.id not in bot.get_guild_calls
            assert len(await env.repo(GB).list_threads()) == 3
            assert await env.repo(G).list_threads() == []
        finally:
            await env.close()

    run(scenario())


def test_sweep_survives_a_guild_level_failure(tmp_path):
    async def scenario():
        a = Small()
        b = Small(guild_id=GB, base=1_800_000_000_000_000_000)
        _guild_with(b.forum)
        env = await _env(tmp_path, (G, a.forum), (GB, b.forum))
        try:
            bot = FakeBot(env.db, [a.guild, b.guild])
            orig = bot.get_guild

            def get_guild(gid):
                if gid == G:
                    raise RuntimeError("guild A の解決で落ちる")
                return orig(gid)

            bot.get_guild = get_guild
            results = await _cog(env, bot).run_sweep()
            assert set(results) == {GB}
            assert len(results[GB]) == 1 and results[GB][0].threads_synced == 3
        finally:
            await env.close()

    run(scenario())


def test_listeners_swallow_errors_and_ignore_dms(tmp_path):
    async def scenario():
        s = Small()
        env = await _env(tmp_path, (G, s.forum))
        try:
            class ExplodingCollector:
                calls = 0

                async def handle_message(self, message):
                    ExplodingCollector.calls += 1
                    raise RuntimeError("boom")

                async def handle_thread_create(self, thread):
                    raise RuntimeError("boom")

                async def handle_raw_message_edit(self, payload, *, fetch_message):
                    raise RuntimeError("boom")

            bot = FakeBot(env.db, [s.guild])
            cog = _cog(env, bot, collector=ExplodingCollector())
            dm = mock.Mock(guild=None)
            await cog.on_message(dm)
            assert ExplodingCollector.calls == 0
            await cog.on_message(s.threads[0].messages[1])
            assert ExplodingCollector.calls == 1
            await cog.on_thread_create(s.threads[0])
            await cog.on_raw_message_edit(mock.Mock(guild_id=G, channel_id=1, message_id=2))
            await cog.on_raw_message_edit(mock.Mock(guild_id=None, channel_id=1, message_id=2))

            # 本物の collector で、DM 相当（guild なし）の on_message は何も書かない
            cog2 = _cog(env, bot)
            await cog2.on_message(dm)
            await cog2.on_message(s.threads[0].messages[1])
            assert await _count(env, "handover_messages") == 1
        finally:
            await env.close()

    run(scenario())


def test_sweep_runs_daily_at_four_jst():
    from cogs.handover import commands

    (t,) = commands.HandoverCog.nightly_sweep.time
    assert (t.hour, t.minute) == (4, 0)
    assert str(t.tzinfo) == "Asia/Tokyo"
