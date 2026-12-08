"""``/handover`` コマンド群（W10。仕様 9 章・10 章、plan P7・P8・P10・P11・P13〜P15・P21）。

Discord には接続しない。Cog はコンストラクタに依存（db・store・collector・llm・drive・
pipeline の入口・権限の判定）を渡して組み立て、モジュール変数に ``mock.patch`` を当てない。
コマンドは ``Command.callback(cog, interaction, ...)`` で呼び、interaction は下の疑似物。

- 権限（P7）は、bot.tree に載った実際のコマンドの check を走らせて確かめる
  （宣言だけでなくデコレータが付いていること。Gotcha
  test-asserts-permission-but-decorator-missing）
- /help のカタログの検査（tests/test_help.py と同じ判定）を、handover を読み込んだ状態で行う。
  ドキュメント（OPERATION.md・GUIDE.md）への記載の検査は W11 が足す。ここでは
  未記載のコマンドを見つける関数 ``undocumented_handover_commands`` を用意し、
  その関数が未記載を見つけられることだけを確かめる
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())  # config が読む

import discord
import pytest
from discord import app_commands
from discord.ext import commands as ext_commands
from handover_fakes import (
    FIXED_NOW,
    FakeAuthor,
    FakeForum,
    FakeGuild,
    FakeLLM,
    FakeTag,
    HandoverEnv,
    IdGen,
    at,
    http_exception,
)

from config import GuildConfig, config
from utils.permissions import Level, PermissionDenied, command_required_level

G = 710000000000000001
GB = 720000000000000002
OWNER = 730000000000000003
OTHER = 730000000000000004
LEADER_ROLE = 740000000000000005

HANDOVER_COMMANDS = {
    "handover setup", "handover sync", "handover build", "handover trace",
    "handover history", "handover status", "handover terms",
}
EXPECTED_LEVELS = {
    "handover setup": Level.L4,  # 「サーバー管理」権限でも通る（require_manage_guild_or）
    "handover sync": Level.L2,
    "handover build": Level.L2,
    "handover status": Level.L2,
    "handover terms": Level.L2,
    "handover trace": Level.L1,
    "handover history": Level.L1,
}


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 疑似 interaction
# ---------------------------------------------------------------------------


class FakeSentMessage:
    def __init__(self, log: list):
        self.log = log

    async def edit(self, **kwargs):
        self.log.append(("message.edit", kwargs))
        return self


class FakeResponse:
    def __init__(self, it: FakeInteraction):
        self.it = it
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, **kwargs):
        self.it.calls.append(("defer", kwargs))
        self._done = True

    async def send_message(self, *args, **kwargs):
        if self.it.fail_send:
            raise http_exception(500)
        self.it.calls.append(("send_message", kwargs))
        self._done = True

    async def edit_message(self, **kwargs):
        self.it.calls.append(("edit_message", kwargs))
        self._done = True

    async def send_modal(self, modal):
        self.it.calls.append(("send_modal", modal))
        self._done = True


class FakeFollowup:
    def __init__(self, it: FakeInteraction):
        self.it = it

    async def send(self, *args, **kwargs):
        if self.it.fail_send or self.it.expired:
            raise http_exception(401 if self.it.expired else 500)
        self.it.calls.append(("followup", kwargs))
        return FakeSentMessage(self.it.calls)


class FakeChannel:
    """interaction のチャンネル。トークンが切れた後の結果の送り先。"""

    def __init__(self, it: FakeInteraction, *, fail: bool = False):
        self.it = it
        self.fail = fail

    async def send(self, **kwargs):
        if self.fail:
            raise http_exception(403)
        self.it.calls.append(("channel.send", kwargs))
        return FakeSentMessage(self.it.calls)


class FakeInteraction:
    """``edit_ok`` 回目までの ``edit_original_response`` だけが通る（以後は 401。トークン切れ）。
    ``expired=True`` なら ``is_expired()`` が True を返す。"""

    def __init__(self, guild=None, user=None, *, fail_send: bool = False,
                 edit_ok: int | None = None, expired: bool = False, channel_fail: bool = False):
        self.guild = guild
        self.user = user or _member(OWNER)
        self.calls: list[tuple[str, object]] = []
        self.fail_send = fail_send
        self.edit_ok = edit_ok
        self.expired = expired
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)
        self.channel = FakeChannel(self, fail=channel_fail)

    def is_expired(self) -> bool:
        return self.expired

    async def edit_original_response(self, **kwargs):
        if self.edit_ok is not None and len(self.of("edit_original")) >= self.edit_ok:
            self.calls.append(("edit_failed", kwargs))
            raise http_exception(401, "Invalid Webhook Token")
        self.calls.append(("edit_original", kwargs))
        return FakeSentMessage(self.calls)

    # -- 見る側 --
    def of(self, kind: str) -> list:
        return [kw for k, kw in self.calls if k == kind]

    def embeds(self) -> list[discord.Embed]:
        out = []
        for kind, kw in self.calls:
            if kind == "edit_failed":  # 届かなかった編集は数えない
                continue
            if isinstance(kw, dict) and kw.get("embed") is not None:
                out.append(kw["embed"])
        return out

    def last_embed(self) -> discord.Embed:
        return self.embeds()[-1]

    def text(self) -> str:
        parts = []
        for e in self.embeds():
            parts.append(e.title or "")
            parts.append(e.description or "")
            for f in e.fields:
                parts.append(f"{f.name}\n{f.value}")
        return "\n".join(parts)


def _member(user_id: int, *, manage_guild: bool = False, admin: bool = False,
            roles: tuple[int, ...] = (), guild_id: int = G):
    stub = mock.MagicMock(spec=discord.Member)
    stub.id = user_id
    stub.display_name = f"user{user_id}"
    stub.roles = [SimpleNamespace(id=r) for r in roles]
    stub.guild = SimpleNamespace(id=guild_id, owner_id=999)
    stub.guild_permissions = SimpleNamespace(administrator=admin, manage_guild=manage_guild)
    return stub


def _assert_embed_fits(embed: discord.Embed) -> None:
    assert len(embed) <= 6000
    assert len(embed.description or "") <= 4096
    assert len(embed.title or "") <= 256
    assert len(embed.fields) <= 25
    for f in embed.fields:
        assert len(f.name) <= 256 and len(f.value) <= 1024


def _assert_no_mentions(it: FakeInteraction) -> None:
    from cogs.handover.commands import NO_MENTIONS

    for kind, kw in it.calls:
        if kind in ("send_message", "followup", "edit_original", "edit_message"):
            assert kw.get("allowed_mentions") is NO_MENTIONS, kind


# ---------------------------------------------------------------------------
# 環境（DB・ストレージ・疑似フォーラム・Cog）
# ---------------------------------------------------------------------------


class FakeBot:
    def __init__(self, db, *, owner_ids=(OWNER,), team: bool = False, dm_fail: bool = False,
                 info_fail: bool = False):
        self.db = db
        self.dms: list[tuple[int, str]] = []
        self.dm_fail = dm_fail
        self.info_fail = info_fail
        self._owner_ids = list(owner_ids)
        self._team = team

    async def application_info(self):
        if self.info_fail:
            raise http_exception(503)
        if self._team:
            members = [SimpleNamespace(id=i, membership_state=discord.TeamMembershipState.accepted)
                       for i in self._owner_ids]
            members.append(SimpleNamespace(id=999, membership_state=discord.TeamMembershipState.invited))
            return SimpleNamespace(team=SimpleNamespace(members=members),
                                   owner=SimpleNamespace(id=1))
        return SimpleNamespace(team=None, owner=SimpleNamespace(id=self._owner_ids[0]))

    def get_user(self, uid):
        bot = self

        class _User:
            id = uid

            async def send(self, text, **kwargs):
                if bot.dm_fail:
                    raise http_exception(403)
                bot.dms.append((uid, text))

        return _User()

    async def fetch_user(self, uid):
        return self.get_user(uid)

    def get_guild(self, guild_id):
        return None


def _guild(guild_id: int, forums: list[FakeForum]) -> FakeGuild:
    guild = FakeGuild(guild_id)
    by_id = {f.id: f for f in forums}
    guild.get_channel_or_thread = lambda cid: by_id.get(int(cid))

    async def fetch_channel(cid):
        raise http_exception(404)

    guild.fetch_channel = fetch_channel
    return guild


class Env:
    """1 ギルド分（G）の疑似フォーラムと、登録済みの handover の設定。"""

    def __init__(self, tmp_path):
        self.base = HandoverEnv(tmp_path)
        self.ids = IdGen(1_600_000_000_000_000_000)
        self.guild = FakeGuild(G)
        self.tag_a = FakeTag(self.ids(), "設計")
        self.tag_b = FakeTag(self.ids(), "翼")
        self.forum = FakeForum(self.ids(), guild=self.guild, available_tags=[self.tag_a, self.tag_b])
        self.guild = _guild(G, [self.forum])
        self.forum.guild = self.guild
        author = FakeAuthor(self.ids(), "テスト太郎")
        for i in range(2):
            tid = self.ids()
            t = self.forum.create_thread(tid, title=f"投稿{i}", owner=author, tags=[self.tag_a],
                                         created_at=at(i), starter_content=f"投稿{i}の本文")
            t.add_message(self.ids(), author=author, content=f"投稿{i}の返信", created_at=at(i, 5))
        self.bot = None

    async def open(self) -> Env:
        await self.base.open()
        await self.base.register(G, self.forum, {self.tag_a.id: "設計", self.tag_b.id: "翼"})
        self.bot = FakeBot(self.base.db)
        return self

    @property
    def db(self):
        return self.base.db

    def repo(self, guild_id: int = G):
        return self.base.repo(guild_id)

    def cog(self, **kwargs):
        from cogs.handover.commands import HandoverCog

        kwargs.setdefault("llm", None)
        kwargs.setdefault("drive", self.base.drive)
        kwargs.setdefault("collector", self.base.collector)
        return HandoverCog(self.bot, db=self.db, settings=self.base.settings,
                           store=kwargs.pop("store", self.base.store),
                           now=lambda: self.base.now, **kwargs)

    async def close(self):
        await self.base.close()


def _result(status: str, **kwargs):
    from cogs.handover.pipeline import BuildResult

    return BuildResult(status, **kwargs)


class FakeBuild:
    """``build_document`` の差し替え。呼び出しを記録し、段を進めて決まった結果を返す。"""

    def __init__(self, *results, stages=("収集", "要約", "生成", "検証", "配信"), gate=None,
                 error: BaseException | None = None):
        self.results = list(results) or [_result("delivered", doc_id="HD-0000abcd",
                                                 drive_link="https://drive.example.invalid/f/1")]
        self.stages = stages
        self.gate = gate
        self.started = asyncio.Event()
        self.error = error
        self.calls: list[dict] = []
        self._called = asyncio.Condition()

    async def wait_calls(self, n: int) -> None:
        async with self._called:
            await self._called.wait_for(lambda: len(self.calls) >= n)

    async def __call__(self, ctx, guild, *, forums, team_name, mode="summary", since=None,
                       until=None, created_by, progress=None):
        self.calls.append({"guild_id": guild.id, "forums": [f.id for f in forums],
                           "team": team_name, "mode": mode, "since": since, "until": until,
                           "created_by": created_by, "ctx": ctx})
        self.started.set()
        async with self._called:
            self._called.notify_all()
        for s in self.stages:
            if progress:
                await progress(s)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.results[min(len(self.calls), len(self.results)) - 1]


def _cmd(cog, name: str):
    for c in cog.walk_app_commands():
        if isinstance(c, app_commands.Command) and c.qualified_name == f"handover {name}":
            return c
    raise KeyError(name)


async def _call(cog, name: str, it: FakeInteraction, *args, **kwargs):
    return await _cmd(cog, name).callback(cog, it, *args, **kwargs)


def _mode(value: str):
    return app_commands.Choice(name=value, value=value)


# ---------------------------------------------------------------------------
# 権限（P7）と DM の拒否
# ---------------------------------------------------------------------------


class _TreeBot(ext_commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!club ", intents=discord.Intents.none())
        self.db = None
        self.todoist_manager = None


def test_every_command_has_its_declared_level_and_rejects_dms(tmp_path):
    """bot.tree に載った実際のコマンドに、宣言どおりの権限の check が付いている。"""
    from cogs.handover import commands, settings

    async def scenario():
        bot = _TreeBot()
        await bot.add_cog(commands.HandoverCog(
            bot, settings=settings.HandoverSettings(storage_dir=tmp_path), llm=None))
        saved = config._guild_cache.get(G)
        config._guild_cache[G] = GuildConfig(guild_id=G, leader_role_ids=[LEADER_ROLE])
        try:
            cmds = {c.qualified_name: c for c in bot.tree.walk_commands()
                    if isinstance(c, app_commands.Command)}
            assert set(cmds) == HANDOVER_COMMANDS
            group = bot.tree.get_command("handover")
            assert isinstance(group, app_commands.Group)  # 親は実行できない入れ物
            assert group.guild_only is True
            for name, level in EXPECTED_LEVELS.items():
                assert command_required_level(cmds[name]) == level, name

            guild = SimpleNamespace(id=G)
            plain = FakeInteraction(guild, _member(OTHER))
            leader = FakeInteraction(guild, _member(OTHER, roles=(LEADER_ROLE,)))
            manager = FakeInteraction(guild, _member(OTHER, manage_guild=True))
            admin = FakeInteraction(guild, _member(OTHER, admin=True))
            dm = FakeInteraction(None, _member(OTHER, admin=True))

            async def allowed(cmd, it) -> bool:
                try:
                    return await cmd._check_can_run(it)
                except PermissionDenied:
                    return False

            for name, cmd in cmds.items():
                assert not await allowed(cmd, dm), f"/{name} が DM で通る"
                assert await allowed(cmd, admin), name
                level = EXPECTED_LEVELS[name]
                assert await allowed(cmd, plain) == (level == Level.L1), name
                assert await allowed(cmd, leader) == (level <= Level.L2), name
            # setup は「サーバー管理」権限だけで通り、その権限では build は通らない
            assert await allowed(cmds["handover setup"], manager)
            assert not await allowed(cmds["handover build"], manager)
            assert not await allowed(cmds["handover setup"], leader)
        finally:
            if saved is None:
                config._guild_cache.pop(G, None)
            else:
                config._guild_cache[G] = saved
            await bot.remove_cog("HandoverCog")

    run(scenario())


def test_dm_invocations_are_refused_before_doing_anything(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            build = FakeBuild()
            trace_calls = []

            async def trace(db, guild_id, doc_id, source_id):
                trace_calls.append(guild_id)

            cog = env.cog(build_document=build, trace_source=trace)
            cases = [
                ("setup", (env.forum,)), ("sync", ()), ("build", ("設計",)),
                ("trace", ("HD-00000000", "S-001")), ("history", ()), ("status", ()),
                ("terms", ()),
            ]
            for name, args in cases:
                it = FakeInteraction(None)
                await _call(cog, name, it, *args)
                assert it.of("defer") == [], name
                assert "サーバー内でのみ" in it.text(), name
            assert build.calls == [] and trace_calls == []
            assert await env.repo().list_docs() == []
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# setup（P8・P10）
# ---------------------------------------------------------------------------


async def _add_teams(db, guild_id: int, names: list[str]) -> None:
    for i, name in enumerate(names):
        await db.execute(
            "INSERT INTO teams (guild_id, team_key, team_name, active_flag) VALUES (?, ?, ?, 1)",
            (guild_id, f"k{i}", name),
        )


def test_setup_registers_the_forum_and_saves_the_tag_map(tmp_path):
    from cogs.handover.commands import SetupView

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            # 未登録のフォーラムを新しく登録する
            new_forum = FakeForum(env.ids(), guild=env.guild,
                                  available_tags=[FakeTag(env.ids(), "主翼"), FakeTag(env.ids(), "電装")])
            await _add_teams(env.db, G, ["主翼班", "電装班"])
            await _add_teams(env.db, GB, ["別大学の班"])
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "setup", it, new_forum)
            assert it.of("defer") and it.of("defer")[0]["ephemeral"] is True
            forums = {f["channel_id"] for f in await env.repo().list_forums()}
            assert str(new_forum.id) in forums
            view = it.of("followup")[-1]["view"]
            assert isinstance(view, SetupView)
            assert view.teams == ["主翼班", "電装班"]  # teams テーブルのこのギルドの班だけ
            assert view.message is not None

            t1, t2 = (str(t.id) for t in new_forum.available_tags)
            click = FakeInteraction(env.guild)
            await view.choose_tag(click, t1)
            await view.choose_team(click, "0")
            await view.choose_tag(click, t2)
            await view.choose_team(click, "1")
            assert await env.repo().get_tag_map(str(new_forum.id)) == {}  # 保存前は書かない
            await view.save_mapping(click)
            assert await env.repo().get_tag_map(str(new_forum.id)) == {t1: "主翼班", t2: "電装班"}
            # 対応を外して保存し直す
            await view.choose_tag(click, t2)
            await view.choose_team(click, "-")
            await view.save_mapping(click)
            assert await env.repo().get_tag_map(str(new_forum.id)) == {t1: "主翼班"}
            # 別ギルドには書かない
            assert await env.repo(GB).list_forums(enabled_only=False) == []
            for e in click.embeds():
                _assert_embed_fits(e)

            # 実行者以外は操作できない
            other = FakeInteraction(env.guild, _member(OTHER))
            await view.choose_tag(other, t2)
            await view.choose_team(other, "0")
            await view.save_mapping(other)
            assert await env.repo().get_tag_map(str(new_forum.id)) == {t1: "主翼班"}
            assert "実行者のみ" in other.text()
        finally:
            await env.close()

    run(scenario())


def test_setup_rejects_a_forum_of_another_guild(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            foreign = FakeForum(env.ids(), guild=FakeGuild(GB), available_tags=[])
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "setup", it, foreign)
            assert "このサーバーのフォーラム" in it.text()
            assert str(foreign.id) not in {f["channel_id"] for f in await env.repo().list_forums()}
        finally:
            await env.close()

    run(scenario())


def test_setup_pages_teams_beyond_the_select_limit(tmp_path):
    from cogs.handover.commands import SetupView

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            teams = [f"班{i:02d}" for i in range(30)]
            tags = [(str(i), f"タグ{i}") for i in range(30)]  # Discord の上限（20）を超える入力
            view = SetupView(env.cog(), G, OWNER, str(env.forum.id), tags, teams, {})
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            assert len(selects) == 2
            assert all(len(s.options) <= 25 for s in selects)
            assert selects[1].options[0].value == "-"
            assert len(selects[1].options) == 25  # 「対応を外す」+ 24 班
            click = FakeInteraction(env.guild)
            await view.turn_page(click, 1)
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            labels = [o.label for o in selects[1].options]
            assert labels[1:] == teams[24:]
            # 2 ページ目の班も選べる
            await view.choose_tag(click, "0")
            await view.choose_team(click, "29")
            assert view.mapping == {"0": "班29"}
            assert len(view.children) <= 25
            _assert_embed_fits(view.embed())
        finally:
            await env.close()

    run(scenario())


def test_drive_settings_modal_saves_and_validates(tmp_path):
    from cogs.handover import commands, settings
    from repositories.settings_repository import SettingsRepository

    DriveSettingsModal, SetupView = commands.DriveSettingsModal, commands.SetupView
    KEY_DRIVE_ID, KEY_DRIVE_PARENT = settings.KEY_DRIVE_ID, settings.KEY_DRIVE_PARENT

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            cog = env.cog()
            view = SetupView(cog, G, OWNER, str(env.forum.id), [], [], {})
            click = FakeInteraction(env.guild)
            await view.open_drive(click)
            (modal,) = click.of("send_modal")
            assert isinstance(modal, DriveSettingsModal)
            assert modal.drive_input.default == "fake-root-folder"  # 今の値を初期値に

            settings = SettingsRepository(env.db)
            modal.drive_input._value = "0ABCdef_12-xyz"
            modal.parent_input._value = "folder_ID-123"
            submit = FakeInteraction(env.guild)
            await modal.on_submit(submit)
            assert await settings.get(G, KEY_DRIVE_ID) == "0ABCdef_12-xyz"
            assert await settings.get(G, KEY_DRIVE_PARENT) == "folder_ID-123"
            assert await settings.get(GB, KEY_DRIVE_ID) is None

            modal.parent_input._value = ""  # 省略すると保存先フォルダの直下
            await modal.on_submit(FakeInteraction(env.guild))
            assert await settings.get(G, KEY_DRIVE_PARENT) is None

            bad = FakeInteraction(env.guild)
            modal.drive_input._value = "https://drive.google.com/x?y=1"
            await modal.on_submit(bad)
            assert await settings.get(G, KEY_DRIVE_ID) == "0ABCdef_12-xyz"
            assert "英数字" in bad.text()

            other = FakeInteraction(env.guild, _member(OTHER))
            modal.drive_input._value = "OtherDrive123"
            await modal.on_submit(other)
            assert await settings.get(G, KEY_DRIVE_ID) == "0ABCdef_12-xyz"
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# build（仕様 9 章・10 章）
# ---------------------------------------------------------------------------


def test_build_defers_updates_one_message_and_returns_the_drive_link(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            build = FakeBuild()
            cog = env.cog(build_document=build)
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計", _mode("summary"), "2026-05-01", "2026/05/31")
            assert it.calls[0][0] == "defer"
            assert it.calls[0][1]["ephemeral"] is False  # 実行チャンネルにリンクを返す
            # 以降は同じメッセージ（元の応答）の編集だけ
            kinds = {k for k, _ in it.calls[1:]}
            assert kinds == {"edit_original"}
            stages = [e.description for e in it.embeds()[:-1]]
            assert any("[実行中] 収集" in d for d in stages)
            assert any("[実行中] 配信" in d and "[済] 検証" in d for d in stages)
            final = it.last_embed()
            assert "https://drive.example.invalid/f/1" in final.description
            assert "HD-0000abcd" in final.description
            for _, kw in it.calls:  # .docx を Discord に添付しない
                assert "file" not in kw and "files" not in kw
            (call,) = build.calls
            assert call["guild_id"] == G and call["team"] == "設計" and call["mode"] == "summary"
            assert str(call["since"]) == "2026-05-01" and str(call["until"]) == "2026-05-31"
            assert call["forums"] == [env.forum.id]
            assert call["created_by"] == str(OWNER)
            assert call["ctx"].db is env.db and call["ctx"].drive is env.base.drive
            assert cog._building == set()
            _assert_no_mentions(it)
        finally:
            await env.close()

    run(scenario())


def test_build_validates_input_before_starting(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            build = FakeBuild()
            cog = env.cog(build_document=build)
            for args, needle in (
                (("存在しない班",), "タグの対応にありません"),
                (("設計", None, "5月1日"), "YYYY-MM-DD"),
                (("設計", None, "2026-06-01", "2026-05-01"), "until より前"),
            ):
                it = FakeInteraction(env.guild)
                await _call(cog, "build", it, *args)
                assert needle in it.text()
                assert it.of("defer") == []
            # 別ギルドの班名は使えない
            await env.repo(GB).upsert_forum("123", enabled=True)
            await env.repo(GB).set_tag_map("123", {"9": "別大学の班"})
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "別大学の班")
            assert "タグの対応にありません" in it.text()
            assert build.calls == []
        finally:
            await env.close()

    run(scenario())


def test_same_team_build_is_not_run_twice_and_the_lock_is_released(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            gate = asyncio.Event()
            build = FakeBuild(gate=gate)
            cog = env.cog(build_document=build)
            first = FakeInteraction(env.guild)
            task = asyncio.create_task(_call(cog, "build", first, "設計"))
            await build.started.wait()

            second = FakeInteraction(env.guild, _member(OTHER))
            # ロックが効いていなければ gate で止まるので、待ち切りで落とす（ハングさせない）
            await asyncio.wait_for(_call(cog, "build", second, "設計"), timeout=30)
            assert "実行中" in second.text()
            assert second.of("defer") == []
            assert len(build.calls) == 1

            # 別の班は同時に走れる
            other_team = FakeInteraction(env.guild)
            other_task = asyncio.create_task(_call(cog, "build", other_team, "翼"))
            await asyncio.wait_for(build.wait_calls(2), timeout=30)
            assert len(build.calls) == 2
            gate.set()
            await asyncio.gather(task, other_task)
            assert cog._building == set()

            # 例外で終わってもロックが残らない
            boom = FakeBuild(error=RuntimeError("boom"))
            cog2 = env.cog(build_document=boom)
            it = FakeInteraction(env.guild)
            await _call(cog2, "build", it, "設計")
            assert "エラー" in it.last_embed().description
            assert cog2._building == set()
            again = FakeInteraction(env.guild)
            await _call(cog2, "build", again, "設計")
            assert len(boom.calls) == 2
        finally:
            await env.close()

    run(scenario())


def test_llm_outage_asks_the_runner_whether_to_switch_to_raw(tmp_path):
    from cogs.handover.commands import RawFallbackView

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            build = FakeBuild(
                _result("llm_unavailable", message="LLM が使えなかったため資料を作りませんでした。"),
                _result("delivered", doc_id="HD-0000beef", drive_link="https://drive.example.invalid/raw"),
            )
            cog = env.cog(build_document=build)
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            last = it.of("edit_original")[-1]
            view = last["view"]
            assert isinstance(view, RawFallbackView)
            assert "raw モード" in last["embed"].description
            assert cog._building == set()

            # 実行者以外は押せない
            other = FakeInteraction(env.guild, _member(OTHER))
            await view.confirm.callback(other)
            assert "実行者のみ" in other.text()
            assert len(build.calls) == 1

            press = FakeInteraction(env.guild)
            await view.confirm.callback(press)
            assert [c["mode"] for c in build.calls] == ["summary", "raw"]
            assert build.calls[1]["team"] == "設計"
            assert "https://drive.example.invalid/raw" in press.last_embed().description
            assert cog._building == set()
        finally:
            await env.close()

    run(scenario())


def test_raw_confirmation_timeout_does_nothing(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            build = FakeBuild(_result("llm_unavailable", message="障害"))
            cog = env.cog(build_document=build)
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            view = it.of("edit_original")[-1]["view"]
            await view.on_timeout()
            assert len(build.calls) == 1
            assert it.of("message.edit")[-1]["view"] is None  # ボタンを外すだけ
            # raw で始めたときは確認を出さない
            raw_build = FakeBuild(_result("llm_unavailable", message="障害"))
            it2 = FakeInteraction(env.guild)
            await _call(env.cog(build_document=raw_build), "build", it2, "設計", _mode("raw"))
            assert it2.of("edit_original")[-1]["view"] is None
        finally:
            await env.close()

    run(scenario())


def test_build_failures_are_reported_as_in_spec_chapter_10(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            missing = [{"filename": f"写真_{i:03d}_{'長い名前' * 5}.heic",
                        "jump_url": f"https://discord.com/channels/{G}/1{i:018d}/2{i:018d}"}
                       for i in range(120)]
            failed = [{"thread_id": f"1{i:018d}", "title": f"@everyone 投稿 {i}", "reason": "Forbidden"}
                      for i in range(80)]
            cases = [
                (_result("verify_failed", doc_id="HD-00000001", missing_images=missing,
                         message="欠落している画像が 120 枚あるため、資料を作りませんでした。"),
                 [r"写真\_000\_", missing[0]["jump_url"], "ほか"]),
                (_result("collect_failed", failed_threads=failed,
                         message="取得できなかった投稿が 80 件あります。"),
                 ["投稿 0", f"https://discord.com/channels/{G}/1{0:018d}/1{0:018d}", "ほか"]),
                (_result("upload_failed", doc_id="HD-00000002", message="Google Drive への保存に失敗"),
                 ["HD-00000002", "/handover history"]),
                (_result("budget_blocked", message="上限に達しました"), ["mode: raw"]),
                (_result("not_configured", message="保存先フォルダが設定されていません"), ["保存先フォルダ"]),
                (_result("no_content", message="対象の期間に、この班の投稿がありません。"), ["投稿がありません"]),
            ]
            for result, needles in cases:
                cog = env.cog(build_document=FakeBuild(result))
                it = FakeInteraction(env.guild)
                await _call(cog, "build", it, "設計")
                final = it.last_embed()
                _assert_embed_fits(final)
                for n in needles:
                    assert n in final.description, (result.status, n)
                assert "drive.example" not in final.description
                assert "@everyone" not in final.description  # メンションを無効化して返す
                _assert_no_mentions(it)
        finally:
            await env.close()

    run(scenario())


def test_build_stops_when_a_registered_forum_cannot_be_opened(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            await env.repo().upsert_forum("999999999999999999", enabled=True)
            build = FakeBuild()
            it = FakeInteraction(env.guild)
            await _call(env.cog(build_document=build), "build", it, "設計")
            assert build.calls == []
            assert "開けませんでした" in it.last_embed().description
        finally:
            await env.close()

    run(scenario())


def test_build_with_the_real_pipeline_in_raw_mode(tmp_path):
    """本物の pipeline（raw・FakeDrive）を通して、Drive のリンクが返り添付しないこと。"""

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計", _mode("raw"))
            final = it.last_embed()
            assert "https://drive.example.invalid/file/fake-file-1" in final.description
            assert len(env.base.drive.uploads) == 1
            descs = [e.description or "" for e in it.embeds()]
            for stage in ("収集", "生成", "検証", "配信"):
                assert any(f"[実行中] {stage}" in d for d in descs), stage
            assert not any("要約" in d for d in descs)  # raw は要約の段を出さない
            for _, kw in it.calls:
                assert "file" not in kw and "files" not in kw
            (doc,) = await env.repo().list_docs()
            assert doc["status"] == "delivered" and doc["created_by"] == str(OWNER)
        finally:
            await env.close()

    run(scenario())


def test_real_pipeline_llm_outage_then_raw_by_button(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            cog = env.cog(llm=FakeLLM("unavailable"))
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            view = it.of("edit_original")[-1]["view"]
            assert env.base.drive.uploads == []
            press = FakeInteraction(env.guild)
            await view.confirm.callback(press)
            assert len(env.base.drive.uploads) == 1
            assert "fake-file-1" in press.last_embed().description
            statuses = sorted(d["status"] for d in await env.repo().list_docs())
            assert statuses == ["delivered", "failed"]
        finally:
            await env.close()

    run(scenario())


def test_default_drive_without_credentials_stops_before_the_llm(tmp_path, caplog):
    """既定の配線（drive を渡さない）で資格情報のファイルが未設定なら、LLM を呼ぶ前に
    「設定が足りない」と返し、ログにも設定の誤りと分かる行を出す（全体評価 指摘 2）。"""
    import logging

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            assert env.base.settings.google_service_account_file is None
            assert env.base.settings.google_oauth_token_file is None
            llm = FakeLLM()
            cog = env.cog(llm=llm, drive=None)
            caplog.set_level(logging.INFO)
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            assert llm.calls == [], "設定が欠けているのに LLM を呼んだ"
            text = it.last_embed().description
            assert "資格情報" in text and "設定" in text
            assert "時間をおいて" not in text
            assert await env.repo().list_docs() == []
            assert "設定の誤り" in caplog.text
        finally:
            await env.close()

    run(scenario())


def test_reupload_with_a_drive_config_error_asks_to_check_settings(tmp_path, caplog):
    import logging

    from cogs.handover.drive import DriveConfigError

    class ConfigBrokenDrive:
        async def upload(self, **kw):
            raise DriveConfigError("Google サービスアカウントのファイルが設定されていません")

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            copy = env.base.store.doc_path(G, "c.docx")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"x")
            doc = await _seed_doc(env, G, content="a", status="upload_failed", file_path=str(copy))
            caplog.set_level(logging.INFO)
            ok, text = await env.cog(drive=ConfigBrokenDrive()).reupload(G, doc)
            assert ok is False
            assert "設定" in text and "時間をおいて" not in text
            assert "設定の誤り" in caplog.text
            assert (await env.repo().get_doc(doc))["status"] == "upload_failed"
        finally:
            await env.close()

    run(scenario())


def test_delivered_doc_with_a_copy_can_be_uploaded_again(tmp_path):
    """仕様 8 章: Drive 側で消えても控えから上げ直せる（配信済みの資料。班長以上、控えがあるときだけ）。"""
    from cogs.handover.commands import HistoryView

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            copy = env.base.store.doc_path(G, "引き継ぎ_設計_20261115_HD-y.docx")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"docx")
            with_copy = await _seed_doc(env, G, content="a", link="https://drive.example.invalid/old",
                                        file_path=str(copy))
            await env.repo().update_doc(with_copy, drive_file_id="old-file")
            no_copy = await _seed_doc(env, G, content="b", link="https://drive.example.invalid/x")

            levels = {"ok": False}

            async def level_check(interaction, level):
                assert level == Level.L2
                return levels["ok"]

            cog = env.cog(level_check=level_check)
            it = FakeInteraction(env.guild, _member(OTHER))
            await _call(cog, "history", it)
            view = it.of("followup")[-1]["view"]
            assert isinstance(view, HistoryView)
            click = FakeInteraction(env.guild, _member(OTHER))

            await view.choose(click, with_copy)
            assert view.reupload not in view.children  # 一般メンバーには出さない
            levels["ok"] = True
            await view.choose(click, no_copy)
            assert view.reupload not in view.children  # 控えが無ければ出さない
            await view.choose(click, with_copy)
            assert view.reupload in view.children
            assert view.reupload.label == "Drive に上げ直す"

            press = FakeInteraction(env.guild, _member(OTHER))
            await view.reupload.callback(press)
            (up,) = env.base.drive.uploads
            assert Path(up.local_path) == copy.resolve()
            doc = await env.repo().get_doc(with_copy)
            assert doc["status"] == "delivered"
            assert doc["drive_file_id"] == "fake-file-1"
            assert doc["drive_link"].endswith("fake-file-1")
            assert "上げ直しました" in press.last_embed().description
            assert (await cog.reupload(G, no_copy))[0] is False
            assert len(env.base.drive.uploads) == 1
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 管理者への DM（P11）
# ---------------------------------------------------------------------------


def test_notify_admins_dms_the_owner_or_every_team_member():
    from cogs.handover.commands import notify_admins

    async def scenario():
        bot = FakeBot(None)
        assert await notify_admins(bot, "テスト") == 1
        assert bot.dms == [(OWNER, "テスト")]
        team_bot = FakeBot(None, owner_ids=(OWNER, OTHER), team=True)
        assert await notify_admins(team_bot, "x") == 2
        assert sorted(uid for uid, _ in team_bot.dms) == sorted([OWNER, OTHER])  # 招待中は除く
        # DM・アプリ情報の失敗は握る
        assert await notify_admins(FakeBot(None, dm_fail=True), "x") == 0
        assert await notify_admins(FakeBot(None, info_fail=True), "x") == 0

    run(scenario())


def test_budget_warning_dms_the_owner_and_a_failed_dm_does_not_break_the_build(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            result = _result("delivered", doc_id="HD-0000abcd",
                             drive_link="https://drive.example.invalid/f/1", budget_warning=True)
            cog = env.cog(build_document=FakeBuild(result))
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            assert len(env.bot.dms) == 1 and "80%" in env.bot.dms[0][1]
            assert "drive.example.invalid/f/1" in it.last_embed().description

            env.bot.dm_fail = True
            env.bot.dms.clear()
            it2 = FakeInteraction(env.guild)
            await _call(env.cog(build_document=FakeBuild(result)), "build", it2, "設計")
            assert env.bot.dms == []
            assert "drive.example.invalid/f/1" in it2.last_embed().description
            # 警告の無い build では送らない
            env.bot.dm_fail = False
            await _call(env.cog(build_document=FakeBuild()), "build", FakeInteraction(env.guild),
                        "設計")
            assert env.bot.dms == []
        finally:
            await env.close()

    run(scenario())


class _UsageStore:
    """使用率だけを差し替えた AssetStore。"""

    def __init__(self, inner, ratio):
        self._inner = inner
        self.ratio = ratio

    def usage_ratio(self):
        if isinstance(self.ratio, BaseException):
            raise self.ratio
        return self.ratio

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_nightly_sweep_warns_when_storage_is_over_80_percent(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            full = env.cog(store=_UsageStore(env.base.store, 0.85))
            await full.nightly_sweep.coro(full)
            assert len(env.bot.dms) == 1 and "85%" in env.bot.dms[0][1]

            env.bot.dms.clear()
            ok = env.cog(store=_UsageStore(env.base.store, 0.8))
            await ok.nightly_sweep.coro(ok)
            assert env.bot.dms == []

            env.bot.dm_fail = True  # DM の失敗でスイープが落ちない
            await full.nightly_sweep.coro(full)
            unreadable = env.cog(store=_UsageStore(env.base.store, OSError("x")))
            await unreadable.nightly_sweep.coro(unreadable)
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_lists_untagged_posts_missing_images_exclusions_and_storage(tmp_path):
    from cogs.handover.models import AssetRow, MessageSnap, ThreadSnap

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            repo = env.repo()
            fid = str(env.forum.id)
            for i in range(25):
                await repo.upsert_thread(ThreadSnap(
                    thread_id=f"5{i:018d}", channel_id=fid, title=f"<@{OTHER}> タグなし {i} " + "長" * 80,
                    owner_id="1", tag_ids=(), created_at=at(i).isoformat(), archived=False,
                    last_synced_at=None, deleted_at=None))
            tagged = "6" + "0" * 18
            await repo.upsert_thread(ThreadSnap(
                thread_id=tagged, channel_id=fid, title="画像の投稿", owner_id="1",
                tag_ids=(str(env.tag_a.id),), created_at=at(1).isoformat(), archived=False,
                last_synced_at=None, deleted_at=None))

            def msg(mid, reason=None):
                return MessageSnap(message_id=mid, thread_id=tagged, author_id="1",
                                   author_name="テスト", content="本文", created_at=at(1).isoformat(),
                                   edited_at=None, deleted_at=None, is_starter=mid == tagged,
                                   excluded_reason=reason, llm_class=None, sticker_count=0)

            await repo.upsert_message(msg(tagged))
            await repo.upsert_message(msg("7" + "0" * 18, "term"))
            await repo.upsert_message(msg("7" + "0" * 17 + "1", "llm_chatter"))
            await repo.upsert_message(msg("7" + "0" * 17 + "2", "llm_chatter"))
            await repo.upsert_asset(AssetRow(
                asset_id="a1", message_id=tagged, source="attachment", filename="治具.png",
                content_type="image/png", size=10, sha256=None, storage_path=None,
                is_spoiler=False, status="missing", source_url=None, missing_reason="read_failed"))
            await repo.mark_forum_synced(fid, FIXED_NOW.isoformat())

            cog = env.cog(store=_UsageStore(env.base.store, 0.9))
            it = FakeInteraction(env.guild)
            await _call(cog, "status", it)
            embed = it.last_embed()
            _assert_embed_fits(embed)
            text = it.text()
            assert "2026-11-15 12:00" in text  # 最終同期日時（JST）
            assert "未分類の投稿（班のタグが無い）: 25 件" in text
            assert text.count("タグなし") <= 20
            assert "ほか" in text
            assert f"https://discord.com/channels/{G}/5{0:018d}/5{0:018d}" in text
            assert f"<@{OTHER}>" not in text  # メンションを無効化
            assert "欠落画像: 1 枚" in text and "画像の投稿" in text
            assert "雑談として除外: 3 件" in text
            assert "90%" in text and "警告" in text
            _assert_no_mentions(it)

            # 別ギルドの status には何も出ない
            it_b = FakeInteraction(_guild(GB, []), _member(OWNER, guild_id=GB))
            await _call(env.cog(store=_UsageStore(env.base.store, 0.1)), "status", it_b)
            text_b = it_b.text()
            assert "未分類の投稿（班のタグが無い）: 0 件" in text_b
            assert "欠落画像: 0 枚" in text_b and "警告" not in text_b
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# terms（仕様 4 章「雑談の除外」、P13〜P15）
# ---------------------------------------------------------------------------


def test_terms_shows_candidates_and_reapplies_stage1_when_terms_change(tmp_path):
    from cogs.handover import commands, models, settings
    from repositories.settings_repository import SettingsRepository

    ChatterLenModal, TermsView = commands.ChatterLenModal, commands.TermsView
    MessageSnap, ThreadSnap = models.MessageSnap, models.ThreadSnap
    KEY_CHATTER_MAX_LEN = settings.KEY_CHATTER_MAX_LEN

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            repo = env.repo()
            tid = "8" + "0" * 18
            await repo.upsert_thread(ThreadSnap(
                thread_id=tid, channel_id=str(env.forum.id), title="t", owner_id="1",
                tag_ids=(str(env.tag_a.id),), created_at=at(0).isoformat(), archived=False,
                last_synced_at=None, deleted_at=None))

            def msg(mid, content, *, starter=False, reason=None, cls=None):
                return MessageSnap(message_id=mid, thread_id=tid, author_id="1", author_name="a",
                                   content=content, created_at=at(0).isoformat(), edited_at=None,
                                   deleted_at=None, is_starter=starter, excluded_reason=reason,
                                   llm_class=cls, sticker_count=0)

            reply = "9" + "0" * 17 + "1"
            await repo.upsert_message(msg(tid, "了解です", starter=True, cls="info"))
            await repo.upsert_message(msg(reply, "了解です！", cls="info"))
            await repo.upsert_message(msg("9" + "0" * 17 + "2", "おつかれ", reason="llm_chatter",
                                          cls="chatter"))
            await repo.upsert_candidate("了解です", 3)
            await repo.upsert_candidate("おつかれ", 2)
            await env.repo(GB).upsert_candidate("別ギルドの語", 9)

            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "terms", it)
            embed = it.last_embed()
            _assert_embed_fits(embed)
            text = it.text()
            assert "了解です（3 回）" in text and "おつかれ（2 回）" in text
            assert "別ギルドの語" not in text
            fields = {f.name: f.value for f in embed.fields}
            assert fields["文字数の分布: 雑談"].startswith("1 件")
            assert fields["文字数の分布: 引き継ぎ情報"].startswith("2 件")
            view = it.of("followup")[-1]["view"]
            assert isinstance(view, TermsView)
            idx = str([t["term"] for t in view.choices].index("了解です"))

            click = FakeInteraction(env.guild)
            await view.choose(click, idx)
            await view.decide(click, "active")
            assert (await repo.get_message(reply)).excluded_reason == "term"
            assert (await repo.get_message(tid)).excluded_reason is None  # スターターは除外しない
            assert [t["term"] for t in await repo.list_terms(status="active")] == ["了解です"]

            # 語を外すと除外が戻り、2 段目の判定も NULL に戻る（次の build でかけ直す）
            idx = str([t["term"] for t in view.choices].index("了解です"))
            await view.choose(click, idx)
            await view.decide(click, "remove")
            m = await repo.get_message(reply)
            assert m.excluded_reason is None and m.llm_class is None
            assert (await repo.get_message("9" + "0" * 17 + "2")).excluded_reason == "llm_chatter"

            idx = str([t["term"] for t in view.choices].index("おつかれ"))
            await view.choose(click, idx)
            await view.decide(click, "rejected")
            assert {t["term"]: t["status"] for t in await repo.list_terms()}["おつかれ"] == "rejected"
            assert await env.repo(GB).list_terms(status="rejected") == []

            # 基準値（Modal）
            settings = SettingsRepository(env.db)
            await view.open_length(click)
            (modal,) = click.of("send_modal")
            assert isinstance(modal, ChatterLenModal)
            modal.length_input._value = "12"
            await modal.on_submit(FakeInteraction(env.guild))
            assert await settings.get(G, KEY_CHATTER_MAX_LEN) == "12"
            bad = FakeInteraction(env.guild)
            modal.length_input._value = "abc"
            await modal.on_submit(bad)
            assert await settings.get(G, KEY_CHATTER_MAX_LEN) == "12" and "整数" in bad.text()
            modal.length_input._value = ""
            await modal.on_submit(FakeInteraction(env.guild))
            assert await settings.get(G, KEY_CHATTER_MAX_LEN) is None
            assert await settings.get(GB, KEY_CHATTER_MAX_LEN) is None

            # 実行者以外は操作できない
            other = FakeInteraction(env.guild, _member(OTHER))
            await view.choose(other, "0")
            await view.decide(other, "active")
            assert await repo.list_terms(status="active") == []
            for e in click.embeds():
                _assert_embed_fits(e)
        finally:
            await env.close()

    run(scenario())


def test_terms_page_turn_clears_the_selection(tmp_path):
    """1 ページ目で選んで 2 ページ目へ送り、何も選ばずに「削除」を押しても、見えていない語は消えない。"""

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            repo = env.repo()
            for i in range(30):
                await repo.upsert_candidate(f"語{i:02d}", 2)
            from cogs.handover.commands import TermsView

            view = TermsView(env.cog(), G, OWNER)
            await view.load()
            assert view.page_count == 2
            click = FakeInteraction(env.guild)
            await view.choose(click, "0")
            assert view.selected == 0
            await view.turn_page(click, 1)
            assert view.selected is None
            await view.decide(click, "remove")
            assert len(await repo.list_terms(status="candidate")) == 30
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# trace / history（テナント分離、P21）
# ---------------------------------------------------------------------------


async def _seed_doc(env: Env, guild_id: int, *, content: str, status: str = "delivered",
                    file_path: str | None = None, link: str | None = None) -> str:
    from cogs.handover.models import MessageSnap

    repo = env.repo(guild_id)
    mid = str(env.ids())
    await repo.upsert_message(MessageSnap(
        message_id=mid, thread_id=mid, author_id="1", author_name="@everyone 太郎",
        content=content, created_at=at(0).isoformat(), edited_at=None, deleted_at=None,
        is_starter=True, excluded_reason=None, llm_class=None, sticker_count=0))
    doc_id = await repo.create_doc(team_name="設計", mode="raw", period_from=None, period_to=None,
                                   created_by=str(OWNER), created_at=FIXED_NOW.isoformat())
    await repo.replace_doc_sources(doc_id, [("S-001", mid)])
    fields = {"status": status}
    if file_path:
        fields["file_path"] = file_path
    if link:
        fields["drive_link"] = link
    await repo.update_doc(doc_id, **fields)
    return doc_id


def test_trace_returns_the_jump_url_and_text_only_for_this_guild(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            long_text = f"@everyone <@{OTHER}> " + "あ" * 5000
            doc_a = await _seed_doc(env, G, content=long_text)
            doc_b = await _seed_doc(env, GB, content="別ギルドの本文")
            cog = env.cog()

            it = FakeInteraction(env.guild, _member(OTHER))
            await _call(cog, "trace", it, doc_a.upper().replace("HD-", "hd-"), "s-1")
            embed = it.last_embed()
            _assert_embed_fits(embed)
            assert "以下" in embed.description and "省略" in embed.description
            assert embed.description.startswith("@everyone")  # 原文は原文のまま返す
            fields = {f.name: f.value for f in embed.fields}
            assert fields["元メッセージ"].startswith(f"https://discord.com/channels/{G}/")
            assert "@everyone" not in fields["投稿者"]
            _assert_no_mentions(it)  # 原文のメンションは飛ばない

            it_b = FakeInteraction(env.guild)
            await _call(cog, "trace", it_b, doc_b, "S-001")
            assert "見つかりません" in it_b.text()
            assert "別ギルドの本文" not in it_b.text()
        finally:
            await env.close()

    run(scenario())


def test_history_lists_this_guilds_docs_and_offers_reupload_to_leaders(tmp_path):
    from cogs.handover.commands import HistoryView

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            store = env.base.store
            copy = store.doc_path(G, "引き継ぎ_設計_20261115_HD-x.docx")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"docx")
            delivered = await _seed_doc(env, G, content="a", link="https://drive.example.invalid/ok")
            failed = await _seed_doc(env, G, content="b", status="upload_failed", file_path=str(copy))
            foreign = await _seed_doc(env, GB, content="c", link="https://drive.example.invalid/b")

            levels = {"ok": True}

            async def level_check(interaction, level):
                assert level == Level.L2
                return levels["ok"]

            cog = env.cog(level_check=level_check)
            it = FakeInteraction(env.guild, _member(OTHER))
            await _call(cog, "history", it)
            view = it.of("followup")[-1]["view"]
            assert isinstance(view, HistoryView)
            ids = {d["doc_id"] for d in view.docs}
            assert ids == {delivered, failed} and foreign not in it.text()
            _assert_embed_fits(it.last_embed())

            user = _member(OTHER)
            click = FakeInteraction(env.guild, user)
            await view.choose(click, delivered)
            assert "https://drive.example.invalid/ok" in click.last_embed().description
            assert view.reupload not in view.children

            await view.choose(click, foreign)  # 別ギルドの資料 ID は読めない
            assert "見つかりません" in click.last_embed().description
            assert "drive.example.invalid/b" not in click.text()

            levels["ok"] = False
            await view.choose(click, failed)
            assert view.reupload not in view.children  # 一般メンバーには出さない
            levels["ok"] = True
            await view.choose(click, failed)
            assert view.reupload in view.children

            press = FakeInteraction(env.guild, user)
            await view.reupload.callback(press)
            (up,) = env.base.drive.uploads
            assert Path(up.local_path) == copy.resolve() and up.team_name == "設計"
            assert up.drive_id == "fake-root-folder"
            doc = await env.repo().get_doc(failed)
            assert doc["status"] == "delivered" and doc["drive_link"].endswith("fake-file-1")
            assert "fake-file-1" in press.last_embed().description

            # 再アップロードの対象でない資料・別ギルドの資料は上げない
            assert (await cog.reupload(G, delivered))[0] is False
            assert (await cog.reupload(G, foreign))[0] is False
            assert len(env.base.drive.uploads) == 1
        finally:
            await env.close()

    run(scenario())


def test_reupload_refuses_a_copy_outside_the_guild_folder(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            outside = tmp_path / "outside.docx"
            outside.write_bytes(b"x")
            doc = await _seed_doc(env, G, content="a", status="upload_failed", file_path=str(outside))
            ok, text = await env.cog().reupload(G, doc)
            assert ok is False and "見つかりません" in text
            assert env.base.drive.uploads == []
            # Drive の失敗は控えを残したまま返す
            copy = env.base.store.doc_path(G, "c.docx")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"x")
            doc2 = await _seed_doc(env, G, content="b", status="upload_failed", file_path=str(copy))
            env.base.drive.fail = True
            ok, _ = await env.cog().reupload(G, doc2)
            assert ok is False and (await env.repo().get_doc(doc2))["status"] == "upload_failed"
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


def test_sync_runs_the_collector_for_registered_forums_only(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "sync", it)
            assert "投稿 2 件" in it.text()
            assert len(await env.repo().list_threads()) == 2

            unregistered = FakeForum(env.ids(), guild=env.guild)
            it2 = FakeInteraction(env.guild)
            await _call(cog, "sync", it2, unregistered)
            assert "登録されていません" in it2.text()
            _assert_no_mentions(it)
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# /help のカタログ（tests/test_help.py と同じ判定）とドキュメントの検査の下ごしらえ
# ---------------------------------------------------------------------------


def undocumented_handover_commands(doc: str, names) -> list[str]:
    """``doc`` に `` `/name` `` / `` `/name ...` `` の形で載っていない handover のコマンド。

    tests/test_docs_commands.py の ``_is_documented`` と同じ判定。W11 が OPERATION.md と
    GUIDE.md の付録に記載したら、この関数でそれぞれ空になることを検査に足す。
    """
    from test_docs_commands import _is_documented

    return sorted(n for n in names if n.startswith("handover ") and not _is_documented(doc, n))


async def _load_with_handover(tmp_path):
    from bot import COGS
    from cogs.handover import commands, settings

    bot = _TreeBot()
    for cog in COGS:
        await bot.load_extension(cog)
    # load_extension("cogs.handover") ではなく add_cog で載せる（unload_extension が
    # sys.modules から cogs.handover.* を消し、他のテストのクラスと食い違うため）
    await bot.add_cog(commands.HandoverCog(
        bot, settings=settings.HandoverSettings(storage_dir=tmp_path), llm=None))
    return bot


async def _unload(bot) -> None:
    await bot.remove_cog("HandoverCog")
    for name in list(bot.extensions):
        await bot.unload_extension(name)


def test_handover_commands_pass_the_help_catalog_checks(tmp_path):
    from cogs.help import (
        CATEGORY_BY_COG,
        CATEGORY_ORDER,
        UNCATEGORIZED,
        build_catalog,
        category_embed,
        command_embed,
    )

    async def scenario():
        bot = await _load_with_handover(tmp_path)
        try:
            cmds = [c for c in bot.tree.walk_commands() if isinstance(c, app_commands.Command)]
            names = {c.qualified_name for c in cmds}
            assert HANDOVER_COMMANDS <= names
            catalog = build_catalog(bot.tree)
            listed = {c.qualified_name for cs in catalog.values() for c in cs}
            assert names == listed
            assert not catalog.get(UNCATEGORIZED), [c.qualified_name for c in catalog[UNCATEGORIZED]]
            category = CATEGORY_BY_COG["HandoverCog"]
            assert category in CATEGORY_ORDER
            assert {c.qualified_name for c in catalog[category]} == HANDOVER_COMMANDS
            bound = {type(c.binding).__name__ for c in cmds if c.binding is not None}
            assert not bound - set(CATEGORY_BY_COG)
            by_name = {c.qualified_name: c for c in cmds}
            for name, level in EXPECTED_LEVELS.items():
                assert command_required_level(by_name[name]) == level
            for viewer in (Level.L1, Level.L4):
                _assert_embed_fits(category_embed(category, catalog[category], viewer))
            for name in HANDOVER_COMMANDS:
                _assert_embed_fits(command_embed(by_name[name], Level.L1))
                assert len(by_name[name].description) <= 100
            assert len(set(CATEGORY_BY_COG.values())) <= 25
            for word in ["班名", "電装", "構造班", "ACM", "鳥人間コンテスト"]:
                assert word not in category

            # ドキュメントの検査の下ごしらえ（記載そのものは W11）
            assert undocumented_handover_commands("", names) == sorted(HANDOVER_COMMANDS)
            doc = "\n".join(f"| `/{n} 引数` | 説明 |" for n in sorted(HANDOVER_COMMANDS))
            assert undocumented_handover_commands(doc, names) == []
            assert undocumented_handover_commands(doc.replace("`/handover trace ", "`/x "),
                                                  names) == ["handover trace"]
        finally:
            await _unload(bot)

    run(scenario())


# ---------------------------------------------------------------------------
# 小物
# ---------------------------------------------------------------------------


def test_helpers_parse_dates_and_ids():
    from cogs.handover.commands import (
        bounded_lines,
        normalize_doc_id,
        normalize_source_id,
        parse_date,
    )

    assert str(parse_date("2026-5-1")) == "2026-05-01"
    assert str(parse_date(" 2026/05/31 ")) == "2026-05-31"
    assert parse_date("") is None and parse_date(None) is None
    for bad in ("2026-13-01", "5/1", "2026-05-01T00:00"):
        with pytest.raises(ValueError):
            parse_date(bad)
    assert normalize_source_id("s-12") == "S-012" and normalize_source_id("7") == "S-007"
    assert normalize_source_id("S-1234") == "S-1234"
    assert normalize_doc_id(" hd-ABCD1234 ") == "HD-abcd1234"
    text = bounded_lines([f"行{i}" * 10 for i in range(100)], 200)
    assert len(text) <= 200 and text.endswith("件")
    assert bounded_lines(["a", "b"], 100) == "a\nb"



# ---------------------------------------------------------------------------
# 2 周目: タイムアウトと実行中の処理（review-1 指摘 1）
# ---------------------------------------------------------------------------


class GatedBuild(FakeBuild):
    """summary は llm_unavailable、raw は gate が開くまで止まって delivered。"""

    def __init__(self):
        super().__init__(stages=("収集",))
        self.raw_gate = asyncio.Event()
        self.raw_started = asyncio.Event()

    async def __call__(self, ctx, guild, *, mode="summary", progress=None, **kwargs):
        self.calls.append({"mode": mode, **kwargs})
        if mode == "summary":
            return _result("llm_unavailable", message="LLM が使えなかったため資料を作りませんでした。")
        if progress:
            await progress("収集")
        self.raw_started.set()
        await self.raw_gate.wait()
        return _result("delivered", doc_id="HD-0000cafe", drive_link="https://drive.example.invalid/raw")


def test_timeout_during_the_raw_build_does_not_claim_nothing_was_made(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            build = GatedBuild()
            cog = env.cog(build_document=build)
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            view = it.of("edit_original")[-1]["view"]
            press = FakeInteraction(env.guild)
            task = asyncio.create_task(view.confirm.callback(press))
            await asyncio.wait_for(build.raw_started.wait(), timeout=30)
            # discord.py はコールバックの実行中でも期限が来ると stop してから on_timeout を起動する
            view.stop()
            await view.on_timeout()
            assert it.of("message.edit") == []  # 「時間切れ / 資料は作っていません」に書き換えない
            assert (G, "設計") in cog._building
            build.raw_gate.set()
            await asyncio.wait_for(task, timeout=30)
            assert "https://drive.example.invalid/raw" in press.last_embed().description
            assert cog._building == set()
        finally:
            await env.close()

    run(scenario())


def test_history_view_timeout_during_reupload_keeps_the_result(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            gate = asyncio.Event()
            drive = env.base.drive
            orig = drive.upload

            async def slow_upload(**kwargs):
                await gate.wait()
                return await orig(**kwargs)

            drive.upload = slow_upload
            copy = env.base.store.doc_path(G, "slow.docx")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"x")
            failed = await _seed_doc(env, G, content="a", status="upload_failed", file_path=str(copy))

            async def yes(interaction, level):
                return True

            cog = env.cog(level_check=yes)
            it = FakeInteraction(env.guild)
            await _call(cog, "history", it)
            view = it.of("followup")[-1]["view"]
            click = FakeInteraction(env.guild)
            await view.choose(click, failed)
            press = FakeInteraction(env.guild)
            task = asyncio.create_task(view.reupload.callback(press))
            for _ in range(1000):
                if view.busy:
                    break
                await asyncio.sleep(0)
            assert view.busy
            view.stop()
            await view.on_timeout()
            assert it.of("message.edit") == []
            gate.set()
            await asyncio.wait_for(task, timeout=30)
            final = press.of("edit_original")[-1]
            assert "Google Drive に保存しました" in final["embed"].description
            assert final["view"] is None  # 止まった View のボタンは付け直さない
        finally:
            await env.close()

    run(scenario())


def test_timeout_without_a_press_still_shows_the_timeout(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            cog = env.cog(build_document=GatedBuild())
            it = FakeInteraction(env.guild)
            await _call(cog, "build", it, "設計")
            view = it.of("edit_original")[-1]["view"]
            await view.on_timeout()
            (edit,) = it.of("message.edit")
            assert edit["view"] is None and "時間切れ" in edit["embed"].title
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 2 周目: 25 個を超える語と資料（指摘 2）
# ---------------------------------------------------------------------------


def test_terms_select_keeps_candidates_selectable_when_many_are_active(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            repo = env.repo()
            for i in range(30):
                await repo.decide_term(f"採用語{i:02d}", "active", "1")
            await repo.upsert_candidate("新しい候補", 5)
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "terms", it)
            view = it.of("followup")[-1]["view"]
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            labels = [o.label for o in selects[0].options]
            assert len(labels) == 25 and labels[0] == "新しい候補"
            assert view.prev_terms in view.children and view.next_terms in view.children
            _assert_embed_fits(it.last_embed())
            assert "1 / 2 ページ" in it.last_embed().description

            click = FakeInteraction(env.guild)
            await view.choose(click, selects[0].options[0].value)
            await view.decide(click, "active")
            assert "新しい候補" in {t["term"] for t in await repo.list_terms(status="active")}

            # 2 ページ目の採用済みも選べる
            await view.turn_page(click, 1)
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            second = [(o.label, o.value) for o in selects[0].options]
            assert len(second) == 31 - 25
            target_label, target_value = second[-1]
            await view.choose(click, target_value)
            await view.decide(click, "remove")
            assert target_label not in {t["term"] for t in await repo.list_terms()}
            for e in click.embeds():
                _assert_embed_fits(e)
        finally:
            await env.close()

    run(scenario())


def test_history_pages_beyond_25_docs(tmp_path):
    from cogs.handover import commands

    async def scenario():
        env = await Env(tmp_path).open()
        try:
            ids = [await _seed_doc(env, G, content=f"{i}", link=f"https://drive.example.invalid/{i}")
                   for i in range(30)]
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "history", it)
            view = it.of("followup")[-1]["view"]
            assert len(view.docs) == 30
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            assert len(selects[0].options) == 25
            assert "1 / 2 ページ" in it.last_embed().description
            _assert_embed_fits(it.last_embed())
            click = FakeInteraction(env.guild)
            await view.turn_page(click, 1)
            selects = [c for c in view.children if isinstance(c, discord.ui.Select)]
            page2 = [o.value for o in selects[0].options]
            assert len(page2) == 5 and set(page2) <= set(ids)
            assert set(page2).isdisjoint({d["doc_id"] for d in view.docs[:25]})
            await view.choose(click, page2[-1])
            assert "drive.example.invalid" in click.last_embed().description
            assert "2 / 2 ページ" in click.of("edit_message")[0]["embed"].description
            # 上限で切ったときは書く
            many = [{"doc_id": f"HD-{i:08x}", "team_name": "設計", "mode": "raw",
                     "status": "delivered", "created_at": FIXED_NOW.isoformat()}
                    for i in range(commands.HISTORY_LIMIT)]
            embed = commands.history_embed(many, None)
            _assert_embed_fits(embed)
            assert f"{commands.HISTORY_LIMIT} 件まで" in embed.description
        finally:
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 2 周目: 再アップロードの権限の既定の判定（指摘 3）
# ---------------------------------------------------------------------------


def test_default_level_check_gates_reupload_by_role(tmp_path):
    """level_check を渡さない Cog（本物の既定）で、L1 には出さず L2 には出す。"""

    async def scenario():
        env = await Env(tmp_path).open()
        saved = config._guild_cache.get(G)
        config._guild_cache[G] = GuildConfig(guild_id=G, leader_role_ids=[LEADER_ROLE])
        try:
            copy = env.base.store.doc_path(G, "lv.docx")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(b"x")
            failed = await _seed_doc(env, G, content="a", status="upload_failed", file_path=str(copy))
            cog = env.cog()  # level_check は既定（is_self_or_level）

            member = _member(OTHER)
            guild = env.guild
            it = FakeInteraction(guild, member)
            await _call(cog, "history", it)
            view = it.of("followup")[-1]["view"]
            await view.choose(FakeInteraction(guild, member), failed)
            assert view.reupload not in view.children  # 自分が実行した history でも L1 には出さない
            press = FakeInteraction(guild, member)
            await view.do_reupload(press)  # ボタンが無くても押せた場合に備えた再確認
            assert "班長以上" in press.text()
            assert env.base.drive.uploads == []
            assert (await env.repo().get_doc(failed))["status"] == "upload_failed"

            leader = _member(OTHER, roles=(LEADER_ROLE,))
            it2 = FakeInteraction(guild, leader)
            await _call(cog, "history", it2)
            view2 = it2.of("followup")[-1]["view"]
            await view2.choose(FakeInteraction(guild, leader), failed)
            assert view2.reupload in view2.children
            await view2.reupload.callback(FakeInteraction(guild, leader))
            assert len(env.base.drive.uploads) == 1
            assert (await env.repo().get_doc(failed))["status"] == "delivered"
        finally:
            if saved is None:
                config._guild_cache.pop(G, None)
            else:
                config._guild_cache[G] = saved
            await env.close()

    run(scenario())


# ---------------------------------------------------------------------------
# 2 周目: トークンの期限（15 分）を過ぎた後の結果（指摘 4）
# ---------------------------------------------------------------------------


def _channel_mentions_only_the_runner(kw: dict, user_id: int = OWNER) -> None:
    am = kw["allowed_mentions"]
    assert kw["content"] == f"<@{user_id}>"
    assert am.everyone is False and am.roles is False
    assert [u.id for u in am.users] == [user_id]


def test_build_result_goes_to_the_channel_after_the_token_expires(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            missing = [{"filename": "治具_a.png",
                        "jump_url": f"https://discord.com/channels/{G}/1/2"}]
            result = _result("verify_failed", doc_id="HD-00000009", missing_images=missing,
                             message="欠落している画像が 1 枚あるため、資料を作りませんでした。")
            cog = env.cog(build_document=FakeBuild(result))
            it = FakeInteraction(env.guild, edit_ok=1)  # 最初の 1 回だけ通る
            await _call(cog, "build", it, "設計")
            sent = it.of("channel.send")
            assert len(sent) == 1  # 進捗はチャンネルに流さず、結果だけ
            assert "治具" in sent[0]["embed"].description
            assert missing[0]["jump_url"] in sent[0]["embed"].description
            _channel_mentions_only_the_runner(sent[0])
            assert cog._building == set()

            # 最初から期限切れ（is_expired）でも結果はチャンネルへ
            it2 = FakeInteraction(env.guild, expired=True)
            await _call(env.cog(build_document=FakeBuild()), "build", it2, "設計")
            assert it2.of("edit_original") == []
            (sent2,) = it2.of("channel.send")
            assert "https://drive.example.invalid/f/1" in sent2["embed"].description

            # チャンネルにも送れなければ、例外を漏らさずに終わる（記録は handover_docs に残る）
            it3 = FakeInteraction(env.guild, expired=True, channel_fail=True)
            await _call(env.cog(build_document=FakeBuild(result)), "build", it3, "設計")
            assert it3.of("channel.send") == []
        finally:
            await env.close()

    run(scenario())


def test_raw_confirmation_after_expiry_is_posted_to_the_channel(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            from cogs.handover.commands import RawFallbackView

            build = FakeBuild(
                _result("llm_unavailable", message="障害"),
                _result("delivered", doc_id="HD-0000beef", drive_link="https://drive.example.invalid/raw"),
            )
            cog = env.cog(build_document=build)
            it = FakeInteraction(env.guild, expired=True)
            await _call(cog, "build", it, "設計")
            (sent,) = it.of("channel.send")
            view = sent["view"]
            assert isinstance(view, RawFallbackView)
            assert view.message is not None
            _channel_mentions_only_the_runner(sent)
            press = FakeInteraction(env.guild)
            await view.confirm.callback(press)
            assert [c["mode"] for c in build.calls] == ["summary", "raw"]

            # 確認をどこにも出せないときは raw を勝手に始めない
            build2 = FakeBuild(_result("llm_unavailable", message="障害"))
            it2 = FakeInteraction(env.guild, expired=True, channel_fail=True)
            await _call(env.cog(build_document=build2), "build", it2, "設計")
            assert [c["mode"] for c in build2.calls] == ["summary"]
        finally:
            await env.close()

    run(scenario())


def test_sync_result_goes_to_the_channel_after_the_token_expires(tmp_path):
    async def scenario():
        env = await Env(tmp_path).open()
        try:
            cog = env.cog()
            it = FakeInteraction(env.guild)
            await _call(cog, "sync", it)  # defer の前は期限内
            it_late = FakeInteraction(env.guild)
            orig_defer = it_late.response.defer

            async def defer_then_expire(**kwargs):
                await orig_defer(**kwargs)
                it_late.expired = True

            it_late.response.defer = defer_then_expire
            await _call(cog, "sync", it_late)
            (sent,) = it_late.of("channel.send")
            assert "投稿 2 件" in sent["embed"].description
            _channel_mentions_only_the_runner(sent)
        finally:
            await env.close()

    run(scenario())
