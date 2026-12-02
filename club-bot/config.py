"""
設定読み込みモジュール（マルチテナント版）

.env を読み込み、必要項目の欠落を検証する。

マルチテナント化:
- GUILD_ID は任意（後方互換用の「レガシーギルド」指定）。validate() は
  DISCORD_TOKEN のみを必須とする。
- チャンネル ID・ロール ID などのギルド固有情報は settings テーブルから
  guild_id キーで解決する。config.for_guild(guild_id) がキャッシュ付きの
  GuildConfig を返す。解決順は「ギルド別 DB 設定 > 環境変数 > デフォルト」。
- Google Sheets 連携は撤去済み。記録の正本は SQLite/PostgreSQL で、
  CSV 出力は Web ダッシュボードと /report export-tasks が担う。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import load_dotenv

if TYPE_CHECKING:
    from utils.db import Database

# .env の場所に依存しないように、config.py の場所を基準に探索する
# 探索順: 1) プロジェクト直下（config.py の1つ上 = app/ の親） 2) app/ 内
#         3) 見つからなければカレントディレクトリから .env を探す
_HERE = Path(__file__).resolve().parent
_ENV_CANDIDATES = [_HERE.parent / ".env", _HERE / ".env"]

# encoding="utf-8-sig" で読むことで、Windows メモ帳等で付けられる先頭 BOM を
# 除去する（BOM が残ると最後の改行が曇って読み込めなくなるため）
_loaded_env_path = None
for _candidate in _ENV_CANDIDATES:
    if _candidate.is_file():
        load_dotenv(_candidate, override=False, encoding="utf-8-sig")
        _loaded_env_path = str(_candidate)
        break
else:
    # フォールバック: カレントディレクトリ基準
    load_dotenv(override=False, encoding="utf-8-sig")

# systemd の EnvironmentFile 等で OS 環境変数が既に注入されている場合
# override=False によりそれらを優先する（.env で上書きしない）


def _clean(value: str | None) -> str:
    """CR・BOM・前後空白・囲い引用符を除去する（手書き集 .env への防衛）"""
    if value is None:
        return ""
    # BOM・CR・NBSP・全角スペースなどの不可視文字を除去
    value = (
        value.replace("\ufeff", "").replace("\r", "").replace("\u00a0", " ").replace("\u3000", " ")
    )
    value = value.strip()
    # 値全体を囲む引用符を除去（"xxx" / 'xxx'）
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1].strip()
    return value


def _get_str(name: str, default: str = "") -> str:
    return _clean(os.getenv(name, default))


def _get_int(name: str, default: int | None = None) -> int | None:
    raw = _clean(os.getenv(name, ""))
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _get_bool(name: str, default: bool = False) -> bool:
    """真偽値。1/true/yes/on なら True、0/false/no/off なら False、それ以外は既定値。"""
    raw = _clean(os.getenv(name, "")).lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _get_int_list(name: str) -> list[int]:
    raw = _clean(os.getenv(name, ""))
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        part = _clean(part)
        if part.isdigit():
            out.append(int(part))
    return out


def _get_team_role_map(name: str) -> dict[str, int]:
    raw = _clean(os.getenv(name, ""))
    if not raw:
        return {}
    result: dict[str, int] = {}
    for part in raw.split(","):
        part = _clean(part)
        if ":" not in part:
            continue
        key, val = part.split(":", 1)
        key, val = _clean(key), _clean(val)
        if key and val.isdigit():
            result[key] = int(val)
    return result


# サーバー退出後にデータを保持する既定日数。
# ギルド別設定 DATA_RETENTION_DAYS で上書きできる。
DEFAULT_DATA_RETENTION_DAYS = 30

# 積層セッションの押し忘れ検知（G4-2）。ギルド別設定
# LAYER_SESSION_ALERT_MINUTES / LAYER_SESSION_AUTO_CANCEL_MINUTES で上書きできる。
# **0 以下でその機能を無効にする**（催促だけ切る、自動取り消しだけ切る、が選べる）。
DEFAULT_LAYER_SESSION_ALERT_MINUTES = 240
DEFAULT_LAYER_SESSION_AUTO_CANCEL_MINUTES = 720

# 週次ダイジェストを流す曜日（0 = 月曜）。ギルド別設定
# WEEKLY_DIGEST_WEEKDAY で上書きできる。範囲外の値は既定に落とす。
# 送るかどうかは WEEKLY_DIGEST_ENABLED（既定 OFF）が決める（ADR 0024）。
DEFAULT_WEEKLY_DIGEST_WEEKDAY = 0

# 日程調整の投票 UI 方式。'buttons' = 全候補を1メッセージに集約しボタンで
# 投票（候補が横に並ぶ）、'reaction' = 候補ごとに1メッセージ＋リアクション
# （従来）。ギルド別設定 SCHEDULE_UI_STYLE で上書きできる。
# 不正値は既定へ落とす（例外を投げるとそのギルドの全コマンドが死ぬ）。
SCHEDULE_UI_STYLES = ("buttons", "reaction")
DEFAULT_SCHEDULE_UI_STYLE = "buttons"

# 複数のロールをカンマ区切りで保存する設定キー（GuildConfig 側は list[int]）。
# 追加するときは GuildConfig の属性も list[int] にすること。
# /setup（cogs/setup_wizard.py）と /set_role（cogs/settings.py）が
# 同じ一覧を見るように、定義はここ1箇所に置く。
MULTI_ROLE_KEYS: frozenset[str] = frozenset({"LEADER_ROLE_IDS"})


@dataclass
class GuildConfig:
    """
    ギルドごとに解決された設定（チャンネル ID・ロール ID など）。

    config.for_guild(guild_id) で取得する。解決順は
    「ギルド別 DB 設定 > 環境変数（グローバル）> デフォルト」。
    """

    guild_id: int

    # チャンネル ID
    bot_log_channel_id: int | None = None
    default_announce_channel_id: int | None = None
    default_schedule_channel_id: int | None = None
    default_progress_channel_id: int | None = None
    default_task_channel_id: int | None = None
    today_label_channel_id: int | None = None
    # 新入生オンボーディングの案内先（DM を拒否している人向け）。
    # 未設定なら何も送らない（送信できる最初のチャンネルへ落とさない）
    welcome_channel_id: int | None = None

    # ロール ID
    exec_role_id: int | None = None
    admin_role_id: int | None = None
    leader_role_ids: list[int] = field(default_factory=list)
    primary_team_role_ids: dict[str, int] = field(default_factory=dict)
    secondary_team_role_ids: dict[str, int] = field(default_factory=dict)

    # サークル名（未設定時は汎用表現にフォールバック）
    club_name: str | None = None

    # サーバー退出後にデータを保持する日数。この日数を過ぎたギルドの
    # データは自動削除される（0 なら退出時点で削除対象）。
    data_retention_days: int = DEFAULT_DATA_RETENTION_DAYS

    # 大会の日付（YYYY-MM-DD）。**既定値は持たない**
    # （大会も日程もサークルごとに違うため、未設定なら /countdown は案内で終わる）
    competition_date: str | None = None

    # 新入生オンボーディング（on_member_join で班選択を送る）。
    # **既定は OFF。** ON にしたギルドでだけ動く（ADR 0024）
    welcome_enabled: bool = False

    # 週次ダイジェストの自動投稿（G4-5）。**既定は OFF**。
    # ON にしたギルドでだけ、指定曜日の朝に /report weekly と同じ内容を
    # 公開チャンネルへ投稿する。既存ギルドの通知量は変わらない
    weekly_digest_enabled: bool = False
    weekly_digest_weekday: int = DEFAULT_WEEKLY_DIGEST_WEEKDAY

    # 積層セッションの押し忘れ検知（G4-2）。分。0 以下でその機能を無効にする
    layer_session_alert_minutes: int = DEFAULT_LAYER_SESSION_ALERT_MINUTES
    layer_session_auto_cancel_minutes: int = DEFAULT_LAYER_SESSION_AUTO_CANCEL_MINUTES

    # 日程調整のリアクション絵文字（カスタム絵文字 ID。未設定は既定 ✅❓❌）
    schedule_emoji_ok_id: int | None = None
    schedule_emoji_maybe_id: int | None = None
    schedule_emoji_ng_id: int | None = None

    # 日程調整の投票 UI 方式（SCHEDULE_UI_STYLES のいずれか）
    schedule_ui_style: str = DEFAULT_SCHEDULE_UI_STYLE

    @property
    def today_channel_id(self) -> int | None:
        return self.today_label_channel_id or self.default_task_channel_id

    @property
    def club_name_or_default(self) -> str:
        """表示用のサークル名。未設定時は汎用表現「サークル」。"""
        return self.club_name or "サークル"


@dataclass
class Config:
    """
    設定クラス
    環境変数 > データベース（レガシーギルド）の優先順でグローバル設定を読み込む。
    ギルド固有設定は for_guild() で解決する。
    """

    # Discord - 環境変数のみ（DISCORD_TOKEN は必須）
    discord_token: str = _get_str("DISCORD_TOKEN")
    # GUILD_ID は任意（後方互換のためのレガシーギルド ID。
    # 指定時はそのギルドの DB 設定をグローバル設定としても読み込み、
    # コマンド同期をこのギルドへ即時反映する）
    guild_id: int | None = _get_int("GUILD_ID")

    # チャンネルID - 環境変数 or データベース（ギルド別解決のフォールバック）
    bot_log_channel_id: int | None = _get_int("BOT_LOG_CHANNEL_ID")
    default_announce_channel_id: int | None = _get_int("DEFAULT_ANNOUNCE_CHANNEL_ID")
    default_schedule_channel_id: int | None = _get_int("DEFAULT_SCHEDULE_CHANNEL_ID")
    default_progress_channel_id: int | None = _get_int("DEFAULT_PROGRESS_CHANNEL_ID")
    default_task_channel_id: int | None = _get_int("DEFAULT_TASK_CHANNEL_ID")

    # ロールID - 環境変数 or データベース（ギルド別解決のフォールバック）
    exec_role_id: int | None = _get_int("EXEC_ROLE_ID")
    admin_role_id: int | None = _get_int("ADMIN_ROLE_ID")
    leader_role_ids: list[int] = field(default_factory=lambda: _get_int_list("LEADER_ROLE_IDS"))
    primary_team_role_ids: dict[str, int] = field(
        default_factory=lambda: _get_team_role_map("PRIMARY_TEAM_ROLE_IDS")
    )
    secondary_team_role_ids: dict[str, int] = field(
        default_factory=lambda: _get_team_role_map("SECONDARY_TEAM_ROLE_IDS")
    )

    # Todoist - ギルド別管理（todoist_configs テーブル + /todoist-setup）。
    # トークン・プロジェクトIDは環境変数・settings からは読まない
    # （平文保存を廃止。/todoist-setup で暗号化して DB 登録する）。
    # today_label_channel_id は通知先チャンネルの設定（ギルド別解決のフォールバック）
    today_label_channel_id: int | None = _get_int("TODAY_LABEL_CHANNEL_ID")

    # Google Sheets 連携は撤去済み。記録の正本は SQLite/PostgreSQL で、
    # 表示・CSV 出力は Web ダッシュボード（dashboard/）が担う。
    # 旧 Sheets 関連の設定項目（SPREADSHEET_ID, SHEET_*, LAYER_SPREADSHEET_ID,
    # GOOGLE_CREDENTIALS_PATH）は一回限りの移行スクリプトでのみ使用する。

    # 共通 - 環境変数 or デフォルト
    tz: str = _get_str("TZ", "Asia/Tokyo")
    # SQLite のパス（ローカル開発・テスト用。デフォルト: ./data/club.db）
    db_path: str = _get_str("DB_PATH", "./data/club.db")
    # PostgreSQL 接続 URL（本番の NocoDB 構成用。
    # 設定時は PostgreSQL に接続し、db_path の SQLite は使わない）
    database_url: str = _get_str("DATABASE_URL")

    # 引き継ぎ資料（handover）の機能フラグ（既定は無効）。有効のときだけ
    # Message Content Intent を要求し、cogs.handover を読み込む（bot.py）。
    # 無効のときの Bot の動作（インテント・読み込む Cog）は従来と同じ
    handover_enabled: bool = _get_bool("HANDOVER_ENABLED", False)

    # データベース接続（設定読み込み用。setup_hook で接続後に保持される）
    _db: Database | None = None

    # ギルド別設定キャッシュ（guild_id -> GuildConfig）
    _guild_cache: dict[int, GuildConfig] = field(default_factory=dict)

    @property
    def today_channel_id(self) -> int | None:
        return self.today_label_channel_id or self.default_task_channel_id

    def validate(self) -> list[str]:
        """
        必須設定の検証。欠落項目のリストを返す（空なら正常）
        マルチテナント化により GUILD_ID は必須ではない。
        """
        missing: list[str] = []
        if not self.discord_token:
            missing.append("DISCORD_TOKEN")
        return missing

    def loaded_env_path(self) -> str:
        """
        実際に読み込んだ .env の絶対パス。OS 環境変数のみの場合は空。
        """
        return _loaded_env_path or ""

    # リアクション絵文字ID
    # 他の設定値と同じく _get_int（_clean 経由）で読む。手書き .env の
    # 囲い引用符・空白・不正値で例外を投げると for_guild() が失敗し、
    # 権限チェックを含む全コマンドが動かなくなるため（不正値は未設定扱い）。
    @property
    def schedule_ui_style(self) -> str:
        raw = _get_str("SCHEDULE_UI_STYLE").lower()
        return raw if raw in SCHEDULE_UI_STYLES else DEFAULT_SCHEDULE_UI_STYLE

    @property
    def schedule_emoji_ok_id(self) -> int | None:
        return _get_int("SCHEDULE_EMOJI_OK_ID")

    @property
    def schedule_emoji_maybe_id(self) -> int | None:
        return _get_int("SCHEDULE_EMOJI_MAYBE_ID")

    @property
    def schedule_emoji_ng_id(self) -> int | None:
        return _get_int("SCHEDULE_EMOJI_NG_ID")

    # ------------------------------------------------------------------
    # ギルド別設定解決
    # ------------------------------------------------------------------
    async def for_guild(
        self, guild_id: int, db: Database | None = None, force_reload: bool = False
    ) -> GuildConfig:
        """
        ギルド固有設定をキャッシュ付きで返す。

        解決順: ギルド別 DB 設定 > 環境変数（グローバルフォールバック）。
        db 未指定時は setup_hook で保持した接続を使う（未接続なら env のみ）。
        """
        if not force_reload and guild_id in self._guild_cache:
            return self._guild_cache[guild_id]

        db = db or self._db
        gc = GuildConfig(
            guild_id=guild_id,
            bot_log_channel_id=self.bot_log_channel_id,
            default_announce_channel_id=self.default_announce_channel_id,
            default_schedule_channel_id=self.default_schedule_channel_id,
            default_progress_channel_id=self.default_progress_channel_id,
            default_task_channel_id=self.default_task_channel_id,
            today_label_channel_id=self.today_label_channel_id,
            exec_role_id=self.exec_role_id,
            admin_role_id=self.admin_role_id,
            leader_role_ids=list(self.leader_role_ids),
            primary_team_role_ids=dict(self.primary_team_role_ids),
            secondary_team_role_ids=dict(self.secondary_team_role_ids),
            schedule_emoji_ok_id=self.schedule_emoji_ok_id,
            schedule_emoji_maybe_id=self.schedule_emoji_maybe_id,
            schedule_emoji_ng_id=self.schedule_emoji_ng_id,
            schedule_ui_style=self.schedule_ui_style,
        )

        if db is not None:
            from repositories.settings_repository import SettingsRepository

            repo = SettingsRepository(db)

            for key, attr in (
                ("BOT_LOG_CHANNEL_ID", "bot_log_channel_id"),
                ("DEFAULT_ANNOUNCE_CHANNEL_ID", "default_announce_channel_id"),
                ("DEFAULT_SCHEDULE_CHANNEL_ID", "default_schedule_channel_id"),
                ("DEFAULT_PROGRESS_CHANNEL_ID", "default_progress_channel_id"),
                ("DEFAULT_TASK_CHANNEL_ID", "default_task_channel_id"),
                ("TODAY_LABEL_CHANNEL_ID", "today_label_channel_id"),
                ("WELCOME_CHANNEL_ID", "welcome_channel_id"),
                ("EXEC_ROLE_ID", "exec_role_id"),
                ("ADMIN_ROLE_ID", "admin_role_id"),
                ("SCHEDULE_EMOJI_OK_ID", "schedule_emoji_ok_id"),
                ("SCHEDULE_EMOJI_MAYBE_ID", "schedule_emoji_maybe_id"),
                ("SCHEDULE_EMOJI_NG_ID", "schedule_emoji_ng_id"),
                ("DATA_RETENTION_DAYS", "data_retention_days"),
                ("LAYER_SESSION_ALERT_MINUTES", "layer_session_alert_minutes"),
                ("LAYER_SESSION_AUTO_CANCEL_MINUTES", "layer_session_auto_cancel_minutes"),
            ):
                val = await repo.get_int(guild_id, key)
                if val is not None:
                    setattr(gc, attr, val)

            leader_ids = await repo.get_int_list(guild_id, "LEADER_ROLE_IDS")
            if leader_ids:
                gc.leader_role_ids = leader_ids

            # 真偽値の設定。不正値は既定（OFF）扱いで例外を投げない
            gc.welcome_enabled = await repo.get_bool(guild_id, "WELCOME_ENABLED")
            gc.weekly_digest_enabled = await repo.get_bool(guild_id, "WEEKLY_DIGEST_ENABLED")

            # 曜日は 0〜6 以外を保存されても既定へ落とす（例外を投げると
            # そのギルドの全コマンドが死ぬ。gotcha one-guild-loses-all-features）
            weekday = await repo.get_int(guild_id, "WEEKLY_DIGEST_WEEKDAY")
            if weekday is not None and 0 <= weekday <= 6:
                gc.weekly_digest_weekday = weekday

            club_name = await repo.get(guild_id, "CLUB_NAME")
            if club_name:
                gc.club_name = club_name

            # 投票 UI 方式。不正値は既定のまま（例外を投げない）
            ui_style = await repo.get(guild_id, "SCHEDULE_UI_STYLE")
            if ui_style and ui_style.strip().lower() in SCHEDULE_UI_STYLES:
                gc.schedule_ui_style = ui_style.strip().lower()

            competition_date = await repo.get(guild_id, "COMPETITION_DATE")
            if competition_date:
                gc.competition_date = competition_date.strip()

            for key, attr in (
                ("PRIMARY_TEAM_ROLE_IDS", "primary_team_role_ids"),
                ("SECONDARY_TEAM_ROLE_IDS", "secondary_team_role_ids"),
            ):
                raw = await repo.get_dict(guild_id, key)
                parsed = {k: int(v) for k, v in raw.items() if v.isdigit()}
                if parsed:
                    setattr(gc, attr, parsed)

        self._guild_cache[guild_id] = gc
        return gc

    def invalidate_guild(self, guild_id: int) -> None:
        """ギルド別設定キャッシュを破棄する（設定変更後に呼ぶ）。"""
        self._guild_cache.pop(guild_id, None)

    def clear_guild_cache(self) -> None:
        self._guild_cache.clear()

    async def load_from_db(self, db: Database) -> None:
        """
        データベースから設定を読み込む（環境変数が優先）。

        DB 接続を保持し、レガシーギルド（GUILD_ID 指定時）の settings 行を
        グローバル設定として読み込む（単一サーバー運用との後方互換）。
        ギルド別設定は for_guild() で解決する。
        """
        self._db = db

        if not self.guild_id:
            # レガシーギルド未指定: グローバル読み込みは行わない
            return

        from repositories.settings_repository import SettingsRepository

        gid = self.guild_id
        repo = SettingsRepository(db)

        # 環境変数が設定されていない場合のみ、データベースから読み込む
        if self.bot_log_channel_id is None:
            val = await repo.get_int(gid, "BOT_LOG_CHANNEL_ID")
            if val is not None:
                self.bot_log_channel_id = val

        if self.default_announce_channel_id is None:
            val = await repo.get_int(gid, "DEFAULT_ANNOUNCE_CHANNEL_ID")
            if val is not None:
                self.default_announce_channel_id = val

        if self.default_schedule_channel_id is None:
            val = await repo.get_int(gid, "DEFAULT_SCHEDULE_CHANNEL_ID")
            if val is not None:
                self.default_schedule_channel_id = val

        if self.default_progress_channel_id is None:
            val = await repo.get_int(gid, "DEFAULT_PROGRESS_CHANNEL_ID")
            if val is not None:
                self.default_progress_channel_id = val

        if self.default_task_channel_id is None:
            val = await repo.get_int(gid, "DEFAULT_TASK_CHANNEL_ID")
            if val is not None:
                self.default_task_channel_id = val

        if self.exec_role_id is None:
            val = await repo.get_int(gid, "EXEC_ROLE_ID")
            if val is not None:
                self.exec_role_id = val

        if self.admin_role_id is None:
            val = await repo.get_int(gid, "ADMIN_ROLE_ID")
            if val is not None:
                self.admin_role_id = val

        if not self.leader_role_ids:
            val = await repo.get_int_list(gid, "LEADER_ROLE_IDS")
            if val:
                self.leader_role_ids = val

        if self.today_label_channel_id is None:
            val = await repo.get_int(gid, "TODAY_LABEL_CHANNEL_ID")
            if val is not None:
                self.today_label_channel_id = val

        if self.tz == "Asia/Tokyo":  # デフォルト値の場合
            val = await repo.get(gid, "TZ")
            if val:
                self.tz = val

        if self.db_path == "./data/club.db":  # デフォルト値の場合
            val = await repo.get(gid, "DB_PATH")
            if val:
                self.db_path = val

        # レガシーギルドのグローバル値が変わった可能性があるためキャッシュを破棄
        self.clear_guild_cache()


config = Config()

# 機能ごとの Embed カラー（改訂版 13.2）
COLOR_SCHEDULE = 0x3498DB  # 青
COLOR_TASKS = 0xE67E22  # 橙
COLOR_MEMBERS = 0x9B59B6  # 紫
COLOR_ERROR = 0xE74C3C  # 赤
COLOR_INFO = 0x95A5A6  # 情報（灰）
COLOR_SUCCESS = 0x2ECC71  # 成功（緑）

# 班（teams）は config.py の固定配列ではなく、DB（teams テーブル）で
# ギルド単位に管理する。参照は services/team_service.py、登録・変更は
# /team-add 等の管理コマンド（cogs/teams.py）で行う。
# 新規ギルドは空の状態で開始する。
