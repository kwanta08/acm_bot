"""handover の Cog の読み込み（HANDOVER_ENABLED）と、ギルド削除でのストレージの削除。

- フラグが無効なら cogs.handover を読み込まず、import もしない（常駐メモリを変えない）
- 有効なら COGS に加えて cogs.handover を読み込む。COGS の一覧そのものは変えない
- 拡張の読み込みは別プロセスで確かめる（``unload_extension`` は ``sys.modules`` から
  cogs.handover.* を消し、同じプロセスの他のテストが持つクラスと食い違うため）
- ギルドのデータ削除（``Reminders._purge_one``）で、そのギルドのフォルダだけが消える
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from unittest import mock

sys.modules.setdefault("dotenv", mock.MagicMock())  # config が読む

import bot as bot_module
from cogs.reminders import Reminders
from config import config
from repositories.guild_repository import GuildRepository
from utils.db import Database

BOT_ROOT = Path(__file__).resolve().parent.parent
GA = 100000000000000001
GB = 200000000000000002

HEAVY = ("docx", "PIL", "pillow_heif", "anthropic", "googleapiclient", "google.oauth2")


def run(coro):
    return asyncio.run(coro)


def _python(code: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("HANDOVER_")}
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)], cwd=str(BOT_ROOT), env=env,
        capture_output=True, text=True, timeout=120, check=False,
    )


# ---------------------------------------------------------------------------
# 読み込む拡張の一覧
# ---------------------------------------------------------------------------


def test_handover_is_not_in_cogs():
    assert "cogs.handover" not in bot_module.COGS
    assert bot_module.HANDOVER_EXTENSION == "cogs.handover"


def test_extensions_follow_the_flag():
    assert bot_module.extensions_to_load(False) == bot_module.COGS
    assert bot_module.extensions_to_load(True) == [*bot_module.COGS, "cogs.handover"]
    saved = config.handover_enabled
    try:
        config.handover_enabled = False
        assert bot_module.extensions_to_load() == bot_module.COGS
        config.handover_enabled = True
        assert bot_module.extensions_to_load() == [*bot_module.COGS, "cogs.handover"]
    finally:
        config.handover_enabled = saved


def test_setup_hook_loads_through_extensions_to_load():
    """setup_hook の読み込みのループがフラグで分けた一覧を回している（COGS 直書きに戻ると落ちる）。"""
    import inspect

    src = inspect.getsource(bot_module.ClubBot.setup_hook)
    assert "for cog in extensions_to_load():" in src
    assert "for cog in COGS:" not in src
    # 失敗は既存の Cog と同じく握る
    loop = src[src.index("for cog in extensions_to_load():"):]
    assert "except Exception:" in loop.split("TeamPickButton")[0]


def test_config_flag_parsing():
    from config import _get_bool

    with mock.patch.dict(os.environ, {"X_FLAG": "true"}):
        assert _get_bool("X_FLAG") is True
    for raw in ("1", "yes", "ON", ' "true" '):
        with mock.patch.dict(os.environ, {"X_FLAG": raw}):
            assert _get_bool("X_FLAG") is True, raw
    for raw in ("", "0", "false", "off", "maybe"):
        with mock.patch.dict(os.environ, {"X_FLAG": raw}):
            assert _get_bool("X_FLAG") is False, raw


# ---------------------------------------------------------------------------
# 別プロセス：フラグ無効 / 有効
# ---------------------------------------------------------------------------


def test_disabled_flag_does_not_import_handover():
    proc = _python(
        """
        import sys
        from unittest import mock
        sys.modules.setdefault("dotenv", mock.MagicMock())
        import bot
        assert bot.config.handover_enabled is False
        assert bot.build_intents().message_content is False
        assert bot.extensions_to_load() == bot.COGS
        loaded = sorted(m for m in sys.modules if m == "cogs.handover" or m.startswith("cogs.handover."))
        print("LOADED", loaded)
        """,
        {},
    )
    assert proc.returncode == 0, proc.stderr
    assert "LOADED []" in proc.stdout


def test_enabled_flag_loads_the_cog_without_heavy_libraries():
    with tempfile.TemporaryDirectory() as storage:
        proc = _python(
            f"""
            import asyncio, sys
            from unittest import mock
            sys.modules.setdefault("dotenv", mock.MagicMock())
            import discord
            from discord.ext import commands
            import bot

            assert bot.config.handover_enabled is True
            assert bot.build_intents().message_content is True
            assert bot.extensions_to_load()[-1] == "cogs.handover"

            class FakeBot(commands.Bot):
                def __init__(self):
                    super().__init__(command_prefix="!club ", intents=discord.Intents.none())
                    self.db = object()

            async def main():
                b = FakeBot()
                await b.load_extension("cogs.handover")
                cog = b.get_cog("HandoverCog")
                assert cog is not None
                names = sorted(n for n, _ in cog.get_listeners())
                print("LISTENERS", names)
                print("STORAGE", cog.store.root)
                print("RUNNING", cog.nightly_sweep.is_running())
                heavy = [m for m in {HEAVY!r} if m in sys.modules]
                print("HEAVY", heavy)
                await b.unload_extension("cogs.handover")
                for _ in range(50):  # 取り消しが処理されるまで待つ
                    if not cog.nightly_sweep.is_running():
                        break
                    await asyncio.sleep(0.01)
                print("STOPPED", not cog.nightly_sweep.is_running())

            asyncio.run(main())
            """,
            {"HANDOVER_ENABLED": "1", "HANDOVER_STORAGE_DIR": storage},
        )
    assert proc.returncode == 0, proc.stderr
    assert "LISTENERS ['on_message', 'on_raw_message_edit', 'on_thread_create']" in proc.stdout
    assert f"STORAGE {storage}" in proc.stdout
    assert "RUNNING True" in proc.stdout
    assert "HEAVY []" in proc.stdout
    assert "STOPPED True" in proc.stdout


# ---------------------------------------------------------------------------
# ギルドのデータ削除でストレージも消す（P22）
# ---------------------------------------------------------------------------


class _FakeBot:
    def __init__(self, db):
        self.db = db
        self.guilds = []

    def get_guild(self, guild_id):
        return None

    async def log_to_channel(self, *a, **kw):
        return None


def _reminders(db, root) -> Reminders:
    cog = Reminders.__new__(Reminders)  # ループを起動せずに組み立てる
    cog.bot = _FakeBot(db)
    cog.handover_storage_root = root
    return cog


async def _db(tmp_path) -> Database:
    db = Database(str(tmp_path / "purge.db"))
    await db.connect()
    return db


def _put(root: Path, guild_id: int, name: str) -> Path:
    from cogs.handover.storage import AssetStore

    _, rel = AssetStore(root).save(guild_id, name.encode(), "png")
    return AssetStore(root).abspath(rel)


def test_purge_removes_only_that_guilds_storage(tmp_path):
    async def scenario():
        db = await _db(tmp_path)
        root = tmp_path / "storage"
        try:
            a = _put(root, GA, "a")
            b = _put(root, GB, "b")
            repo = GuildRepository(db)
            await repo.ensure(GA, "A大学")
            await repo.ensure(GB, "B大学")
            await repo.request_purge(GA)
            assert not config.handover_enabled  # フラグが無効でも消す

            results = await _reminders(db, root).run_purge()

            assert set(results) == {GA}
            assert not a.exists() and not (root / str(GA)).exists()
            assert b.exists()
        finally:
            await db.close()

    run(scenario())


def test_storage_failure_does_not_change_the_db_purge(tmp_path):
    async def scenario():
        db = await _db(tmp_path)
        root = tmp_path / "storage"
        root.mkdir()
        (root / str(GA)).write_text("ギルドのフォルダではないファイル")  # purge_guild が ValueError
        try:
            repo = GuildRepository(db)
            await repo.ensure(GA, "A大学")
            await repo.request_purge(GA)
            cog = _reminders(db, root)
            deleted = await cog._purge_one(GA, {"left_at": None})
            assert deleted.get("guilds") == 1
            assert await repo.list_purge_due() == []
        finally:
            await db.close()

    run(scenario())


def test_purge_uses_the_configured_storage_dir_by_default(tmp_path):
    async def scenario():
        db = await _db(tmp_path)
        root = tmp_path / "env-storage"
        try:
            a = _put(root, GA, "a")
            cog = _reminders(db, None)
            with mock.patch.dict(os.environ, {"HANDOVER_STORAGE_DIR": str(root)}):
                removed = await cog._purge_handover_storage(GA)
            assert removed == 1 and not a.exists()
        finally:
            await db.close()

    run(scenario())


# ---------------------------------------------------------------------------
# prefix コマンドの解釈（message_content を持つときは走らせない）
# ---------------------------------------------------------------------------


def _club_bot(enabled: bool):
    saved = config.handover_enabled
    try:
        config.handover_enabled = enabled
        return bot_module.ClubBot()
    finally:
        config.handover_enabled = saved


def _guild_message(content: str):
    return mock.Mock(content=content, author=mock.Mock(bot=False), guild=mock.Mock(id=GA))


def test_enabled_bot_does_not_parse_prefix_commands_or_log_the_text(caplog):
    async def scenario():
        b = _club_bot(True)
        assert b.intents.message_content is True
        with caplog.at_level("DEBUG"):
            await b.on_message(_guild_message("!club himitsu tsuzuki"))
        await b.close()

    run(scenario())
    assert "himitsu" not in caplog.text
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_prefix_parsing_follows_the_same_flag_as_the_intent():
    async def scenario():
        calls = {True: 0, False: 0}
        for enabled in (True, False):
            b = _club_bot(enabled)
            assert b.intents.message_content is enabled

            async def get_context(message, *, cls=None, _e=enabled):
                calls[_e] += 1
                return mock.Mock(command=None, invoked_with=None)

            async def invoke(ctx):
                return None

            b.get_context = get_context  # インスタンス属性（モジュール変数は差し替えない）
            b.invoke = invoke
            await b.on_message(_guild_message("!club x"))
            await b.close()
        return calls

    calls = run(scenario())
    assert calls == {True: 0, False: 1}  # 無効のときは従来どおり解釈する
