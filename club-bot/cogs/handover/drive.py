"""Google Drive への保存（マイドライブのフォルダ。ADR 0041）。

資料は、運営者が指定したマイドライブのルートフォルダの下の「班名のフォルダ」に置く。
班フォルダは、親（設定された親フォルダ。無ければルートフォルダ）の下で名前が班名に
一致するものを探し、無ければ作る。フォルダ ID は保存しない（P10）。同名のフォルダが
複数あるときは、作成日時がいちばん古いものを使う。

認証は 2 方式ある（ADR 0041）。環境変数 ``HANDOVER_GOOGLE_OAUTH_TOKEN_FILE`` があれば
OAuth ユーザー認証（運営者本人のアカウントとして保存する。こちらが通常の方式）、
無ければサービスアカウント（後方互換）。

- 検索は保存先フォルダの配下に限る（``'<フォルダ ID>' in parents``）。共有ドライブ前提の
  ``corpora="drive"`` / ``driveId`` / ``supportsAllDrives`` は使わない
- 同期 SDK の呼び出しは ``asyncio.to_thread`` 経由で動かす
- 失敗したら最初の 1 回に加えて最大 ``MAX_RETRIES`` 回再試行し、それでも失敗なら
  ``DriveError``。資格情報の未設定・読み込み失敗と、再試行しても直らない 4xx は
  再試行しない（403 は、使用量の制限の reason のときだけ再試行する）
- 再試行の前には、同じ upload 呼び出しの目印（appProperties）を持つファイルが班
  フォルダに既にあるかを確かめ、あればそれを返す（応答だけが失われた作成の二重化を防ぐ）
- ``googleapiclient`` / ``google.oauth2`` は関数の中で遅延 import する（ADR 0013）
- サービスアカウントのファイルのパスと中身、API の応答の本文は、ログにも例外の
  メッセージにも出さない（出すのは例外の型名と HTTP ステータスだけ）
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

#: 最初の 1 回に加えて再試行する回数（仕様 10 章「保存に失敗したら 3 回再試行」）
MAX_RETRIES = 3
#: 再試行の前に待つ秒数（1 回目の再試行の前から順に）
RETRY_DELAYS = (1.0, 2.0, 4.0)
#: 再試行しても直らない HTTP ステータス
_NO_RETRY_STATUSES = frozenset({400, 401, 403, 404})
#: 403 のうち、待てば直る使用量の制限（これは再試行する）
_RATE_LIMIT_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"}
)
#: アップロードの 1 回の呼び出しを見分ける目印（appProperties のキー）。再試行で
#: 応答が失われた作成が実は成功していたとき、同じファイルを二重に作らないために使う
UPLOAD_TOKEN_KEY = "handover_upload_token"


@dataclass(frozen=True)
class DriveFile:
    file_id: str
    web_link: str


class DriveError(Exception):
    """Drive への保存に失敗した。メッセージに秘密情報を入れない。"""


class DriveConfigError(DriveError):
    """設定の誤りで保存できない（時間をおいても直らない）。

    資格情報ファイルの未設定・読めない、保存先フォルダへの権限が無い（401 / 403）、
    保存先フォルダ・親フォルダが見つからない（404）。メッセージに秘密情報を入れない。
    """


#: 設定の誤りと見なす HTTP ステータス（403 は使用量の制限を除く）
_CONFIG_STATUSES = frozenset({401, 403, 404})


class DriveClient(Protocol):
    # ``drive_id`` は名前の由来こそ共有ドライブ時代のものだが、ADR 0041 以後は
    # 「保存先ルートフォルダの ID」を指す（settings のキー名も互換のため維持）。
    async def upload(
        self,
        *,
        local_path: Path,
        filename: str,
        team_name: str,
        drive_id: str,
        parent_folder_id: str | None,
    ) -> DriveFile: ...


class _NotRetryable(Exception):
    """再試行しても直らない失敗（資格情報など）。"""


class _ConfigProblem(_NotRetryable):
    """設定の誤り（資格情報の未設定・読み込みの失敗）。"""


async def drive_config_problem(client: Any) -> str | None:
    """DriveClient が保存の準備ができていなければ、欠けているもの（パスや中身を含まない文）。

    ``check_config`` を持たないクライアント（テストのフェイクなど）は準備済みとして扱う。
    """
    check = getattr(client, "check_config", None)
    if check is None:
        return None
    return await check()


def escape_query_literal(value: str) -> str:
    """Drive の検索クエリの文字列リテラル（'...'）に埋め込む値のエスケープ。"""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _status_of(exc: BaseException) -> int | None:
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _error_reasons(exc: BaseException) -> set[str]:
    """HttpError の reason の一覧（本文は返さない。reason は固定の語彙）。"""
    reasons: set[str] = set()
    details = getattr(exc, "error_details", None)
    if isinstance(details, list):
        for d in details:
            if isinstance(d, dict) and isinstance(d.get("reason"), str):
                reasons.add(d["reason"])
    content = getattr(exc, "content", None)
    if isinstance(content, (bytes, bytearray)):
        try:
            errors = json.loads(bytes(content)).get("error", {}).get("errors", [])
            for d in errors:
                if isinstance(d, dict) and isinstance(d.get("reason"), str):
                    reasons.add(d["reason"])
        except (ValueError, AttributeError, TypeError):
            pass
    return reasons


def _is_permanent(exc: BaseException) -> bool:
    status = _status_of(exc)
    if status not in _NO_RETRY_STATUSES:
        return False
    # 403 のうち使用量の制限は待てば直る
    return not (status == 403 and _error_reasons(exc) & _RATE_LIMIT_REASONS)


def _describe(exc: BaseException) -> str:
    """ログとメッセージに出してよい要約（型名と HTTP ステータスだけ）。"""
    status = _status_of(exc)
    name = type(exc).__name__
    return f"{name} (HTTP {status})" if status is not None else name


def _build_service_from_file(path: Path) -> Any:
    """サービスアカウントのファイルから Drive のサービスを作る（同期。ネットワークには出ない）。"""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_file(str(path), scopes=SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _build_service_from_oauth_file(path: Path) -> Any:
    """OAuth のトークンファイルから Drive のサービスを作る（同期）。

    トークンは運営者が一度だけ同意して得た authorized user 形式の JSON（refresh token を
    含む）。アクセストークンの期限が切れていれば、SDK のトランスポートがリクエスト時に
    refresh token で自動更新する（この関数自体はネットワークに出ない）。
    """
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(path), SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _readable(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            fh.read(1)
        return True
    except OSError:
        return False


class GoogleDriveClient:
    """``DriveClient`` の実装。

    ``service_factory`` は同期の関数で、Drive のサービスオブジェクトを返す。省略すると
    資格情報のファイルから作る（``oauth_token_file`` があれば OAuth、無ければ
    ``service_account_file``）。サービスは呼び出しのたびに作る
    （httplib2 はスレッドをまたいで共有できないため）。
    """

    def __init__(
        self,
        service_account_file: Path | None = None,
        *,
        oauth_token_file: Path | None = None,
        service_factory: Callable[[], Any] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._file = service_account_file
        self._oauth_file = oauth_token_file
        self._service_factory = service_factory
        self._sleep = sleep

    # ---- 公開 ------------------------------------------------------------

    async def check_config(self) -> str | None:
        """保存の準備ができているか（ネットワークには出ない）。欠けていればその説明。

        見るのは資格情報ファイルの指定と、そのファイルが読めるかだけ。
        説明にパスや中身を入れない。
        """
        if self._service_factory is not None:
            return None
        if self._oauth_file is not None:
            if not await asyncio.to_thread(_readable, Path(self._oauth_file)):
                return "Google OAuth のトークンファイルを読めません"
            return None
        if self._file is None:
            return ("Google の資格情報が設定されていません"
                    "（HANDOVER_GOOGLE_OAUTH_TOKEN_FILE）")
        if not await asyncio.to_thread(_readable, Path(self._file)):
            return "Google サービスアカウントのファイルを読めません"
        return None

    async def upload(
        self,
        *,
        local_path: Path,
        filename: str,
        team_name: str,
        drive_id: str,
        parent_folder_id: str | None,
    ) -> DriveFile:
        if not drive_id:
            raise DriveError("保存先フォルダの ID が設定されていません")
        if not team_name.strip():
            raise DriveError("班名が空です")
        if not Path(local_path).is_file():
            raise DriveError("アップロードするファイルがありません")

        attempts = MAX_RETRIES + 1
        token = uuid.uuid4().hex  # この upload 呼び出しの目印（再試行をまたいで同じ）
        for attempt in range(attempts):
            try:
                return await asyncio.to_thread(
                    self._upload_sync,
                    Path(local_path),
                    filename,
                    team_name,
                    drive_id,
                    parent_folder_id,
                    token,
                    attempt > 0,
                )
            except _ConfigProblem as e:
                log.error("Drive の設定の誤り: %s", e)
                raise DriveConfigError(str(e)) from None
            except _NotRetryable as e:
                raise DriveError(str(e)) from None
            except Exception as e:  # noqa: BLE001 - SDK の例外は多岐にわたる
                reason = _describe(e)
                last = attempt == attempts - 1
                if _is_permanent(e) and _status_of(e) in _CONFIG_STATUSES:
                    log.error("Drive の設定の誤り（権限か保存先フォルダの ID）: %s", reason)
                    raise DriveConfigError(
                        f"保存先フォルダへの権限か ID を確かめてください: {reason}"
                    ) from None
                if last or _is_permanent(e):
                    log.error("Drive への保存に失敗しました: %s", reason)
                    raise DriveError(f"Drive への保存に失敗しました: {reason}") from None
                log.warning("Drive への保存に失敗したので再試行します: %s", reason)
                await self._sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
        raise DriveError("Drive への保存に失敗しました")  # pragma: no cover

    # ---- 同期の本体（to_thread の中で動く） ------------------------------------

    def _service(self) -> Any:
        if self._service_factory is not None:
            try:
                return self._service_factory()
            except Exception as e:  # noqa: BLE001
                log.error("Drive の資格情報を読み込めませんでした: %s", type(e).__name__)
                raise _ConfigProblem("Drive の資格情報を読み込めませんでした") from None
        if self._oauth_file is not None:
            builder, path = _build_service_from_oauth_file, self._oauth_file
        elif self._file is not None:
            builder, path = _build_service_from_file, self._file
        else:
            raise _ConfigProblem("Google の資格情報が設定されていません")
        try:
            return builder(path)
        except Exception as e:  # noqa: BLE001 - パスや中身を含みうるので型名だけ
            log.error("Drive の資格情報を読み込めませんでした: %s", type(e).__name__)
            raise _ConfigProblem("Drive の資格情報を読み込めませんでした") from None

    def _upload_sync(
        self,
        local_path: Path,
        filename: str,
        team_name: str,
        drive_id: str,
        parent_folder_id: str | None,
        token: str,
        is_retry: bool,
    ) -> DriveFile:
        from googleapiclient.http import MediaFileUpload

        service = self._service()
        parent = parent_folder_id or drive_id  # 親が無ければ保存先ルートフォルダの直下
        folder_id = self._find_or_create_folder(service, team_name, parent)

        if is_retry:
            # 前の試行は応答が届かなかっただけで、作成は成功していたかもしれない
            done = self._find_uploaded(service, folder_id, token)
            if done is not None:
                return done

        media = MediaFileUpload(str(local_path), mimetype=DOCX_MIME, resumable=False)
        created = (
            service.files()
            .create(
                body={
                    "name": filename,
                    "parents": [folder_id],
                    "appProperties": {UPLOAD_TOKEN_KEY: token},
                },
                media_body=media,
                fields="id, webViewLink",
            )
            .execute()
        )
        file_id = created.get("id") if isinstance(created, dict) else None
        if not file_id:
            raise DriveError("Drive の応答にファイル ID がありません")
        link = created.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"
        return DriveFile(file_id=str(file_id), web_link=str(link))

    def _find_uploaded(
        self, service: Any, folder_id: str, token: str
    ) -> DriveFile | None:
        query = (
            f"appProperties has {{ key='{UPLOAD_TOKEN_KEY}' and value='{token}' }}"
            f" and '{escape_query_literal(folder_id)}' in parents and trashed = false"
        )
        found = (
            service.files()
            .list(
                q=query,
                spaces="drive",
                pageSize=1,
                fields="files(id, webViewLink)",
            )
            .execute()
        )
        files = found.get("files") if isinstance(found, dict) else None
        if not files or not files[0].get("id"):
            return None
        file_id = str(files[0]["id"])
        link = files[0].get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"
        return DriveFile(file_id=file_id, web_link=str(link))

    def _find_or_create_folder(
        self, service: Any, team_name: str, parent: str
    ) -> str:
        query = (
            f"name = '{escape_query_literal(team_name)}'"
            f" and '{escape_query_literal(parent)}' in parents"
            f" and mimeType = '{FOLDER_MIME}' and trashed = false"
        )
        found = (
            service.files()
            .list(
                q=query,
                spaces="drive",
                orderBy="createdTime",  # 同名が複数あれば、いちばん古いものを使う
                pageSize=10,
                fields="files(id, name)",
            )
            .execute()
        )
        files = found.get("files") if isinstance(found, dict) else None
        if files:
            return str(files[0]["id"])
        folder = (
            service.files()
            .create(
                body={"name": team_name, "mimeType": FOLDER_MIME, "parents": [parent]},
                fields="id",
            )
            .execute()
        )
        folder_id = folder.get("id") if isinstance(folder, dict) else None
        if not folder_id:
            raise DriveError("Drive の応答にフォルダ ID がありません")
        return str(folder_id)
