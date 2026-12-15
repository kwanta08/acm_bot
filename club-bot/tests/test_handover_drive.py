"""handover の Drive 保存（cogs/handover/drive.py）。

実 API には出ない。Drive のサービスオブジェクトをフェイクに差し替える。
資格情報のファイルは、テストが一時フォルダに作り物の中身で置く。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path

import pytest

DRIVE_ID = "root-folder-1"  # 保存先ルートフォルダの ID（ADR 0041）


class FakeHttpError(Exception):
    """googleapiclient.errors.HttpError の代わり（resp.status だけ読まれる）。"""

    def __init__(self, status: int, body: str = "body-with-details"):
        super().__init__(body)
        self.resp = type("Resp", (), {"status": status})()


class _Request:
    def __init__(self, service, kind: str, kwargs: dict):
        self._service = service
        self._kind = kind
        self._kwargs = kwargs

    def execute(self):
        return self._service._execute(self._kind, self._kwargs)


class _Files:
    def __init__(self, service):
        self._service = service

    def list(self, **kwargs):
        return _Request(self._service, "list", kwargs)

    def create(self, **kwargs):
        return _Request(self._service, "create", kwargs)


class FakeService:
    """Drive のサービスオブジェクト。呼び出しを記録し、フォルダの一覧と失敗を返す。"""

    def __init__(self):
        self.folders: list[dict] = []  # list が返すフォルダ（古い順）
        self.calls: list[tuple[str, dict]] = []
        self.threads: list[int] = []
        self.failures: list[BaseException] = []  # 先頭から 1 件ずつ、create(ファイル)で投げる
        self.list_failures: list[BaseException] = []
        #: 作成は成功したが応答が失われた（Drive には残る）回数
        self.lost_responses = 0
        self.stored: list[dict] = []  # Drive に実際にできたファイル

    def files(self):
        return _Files(self)

    def _execute(self, kind: str, kwargs: dict):
        self.threads.append(threading.get_ident())
        self.calls.append((kind, kwargs))
        if kind == "list":
            if "appProperties" in kwargs["q"]:  # 再試行前の「もう上がっているか」の確認
                hits = [
                    {"id": f["id"], "webViewLink": f["link"]}
                    for f in self.stored
                    if f"value='{f['token']}'" in kwargs["q"]
                ]
                return {"files": hits}
            if self.list_failures:
                raise self.list_failures.pop(0)
            return {"files": list(self.folders)}
        body = kwargs["body"]
        if body.get("mimeType") == "application/vnd.google-apps.folder":
            return {"id": "new-folder-id"}
        if self.lost_responses > 0:
            self.lost_responses -= 1
            n = len(self.stored) + 1
            self.stored.append(
                {
                    "id": f"stored-{n}",
                    "link": f"https://drive.example.invalid/f/stored-{n}",
                    "token": body["appProperties"]["handover_upload_token"],
                }
            )
            raise TimeoutError("response lost")
        if self.failures:
            raise self.failures.pop(0)
        return {"id": "file-id-1", "webViewLink": "https://drive.example.invalid/f/file-id-1"}


async def _no_sleep(_seconds: float) -> None:
    return None


def _client(service: FakeService, **kw):
    from cogs.handover import drive

    return drive.GoogleDriveClient(service_factory=lambda: service, sleep=_no_sleep, **kw)


def _docx(tmp_path: Path) -> Path:
    p = tmp_path / "doc.docx"
    p.write_bytes(b"fake docx bytes")
    return p


def _upload(client, tmp_path, **kw):
    args = {
        "local_path": _docx(tmp_path),
        "filename": "引き継ぎ.docx",
        "team_name": "第一班",
        "drive_id": DRIVE_ID,
        "parent_folder_id": None,
    }
    args.update(kw)
    return asyncio.run(client.upload(**args))


# --- フォルダの探索と作成 ------------------------------------------------------


def test_creates_the_team_folder_when_missing_and_uploads_into_it(tmp_path):
    svc = FakeService()
    result = _upload(_client(svc), tmp_path)
    assert result.file_id == "file-id-1"
    assert result.web_link == "https://drive.example.invalid/f/file-id-1"
    kinds = [k for k, _ in svc.calls]
    assert kinds == ["list", "create", "create"]
    folder_body = svc.calls[1][1]["body"]
    assert folder_body["name"] == "第一班"
    assert folder_body["parents"] == [DRIVE_ID]  # 親が無ければ保存先ルートフォルダの直下
    file_body = svc.calls[2][1]["body"]
    assert file_body["name"] == "引き継ぎ.docx"
    assert file_body["parents"] == ["new-folder-id"]


def test_reuses_an_existing_team_folder(tmp_path):
    svc = FakeService()
    svc.folders = [{"id": "existing-folder", "name": "第一班"}]
    _upload(_client(svc), tmp_path)
    assert [k for k, _ in svc.calls] == ["list", "create"]
    assert svc.calls[1][1]["body"]["parents"] == ["existing-folder"]


def test_uses_the_oldest_when_several_folders_have_the_same_name(tmp_path):
    svc = FakeService()
    svc.folders = [{"id": "oldest"}, {"id": "newer"}]
    _upload(_client(svc), tmp_path)
    list_kwargs = svc.calls[0][1]
    assert list_kwargs["orderBy"] == "createdTime"
    assert svc.calls[1][1]["body"]["parents"] == ["oldest"]


def test_the_configured_parent_folder_is_searched_and_used(tmp_path):
    svc = FakeService()
    _upload(_client(svc), tmp_path, parent_folder_id="parent-folder")
    q = svc.calls[0][1]["q"]
    assert "'parent-folder' in parents" in q
    assert svc.calls[1][1]["body"]["parents"] == ["parent-folder"]


def test_the_search_query_escapes_quotes_and_backslashes(tmp_path):
    svc = FakeService()
    _upload(_client(svc), tmp_path, team_name="A班' or name contains '\\")
    q = svc.calls[0][1]["q"]
    assert "name = 'A班\\' or name contains \\'\\\\'" in q
    # 班名はフォルダ名としてはそのまま使う（エスケープはクエリだけ）
    assert svc.calls[1][1]["body"]["name"] == "A班' or name contains '\\"


def test_the_search_is_limited_to_live_folders_under_the_root_folder(tmp_path):
    svc = FakeService()
    _upload(_client(svc), tmp_path)
    kw = svc.calls[0][1]
    assert "mimeType = 'application/vnd.google-apps.folder'" in kw["q"]
    assert "trashed = false" in kw["q"]
    assert f"'{DRIVE_ID}' in parents" in kw["q"]  # 保存先フォルダの配下だけを探す
    assert "corpora" not in kw and "driveId" not in kw  # 共有ドライブ前提の指定はしない


# --- マイドライブ前提のリクエスト ------------------------------------------------


def test_no_call_uses_shared_drive_parameters(tmp_path):
    svc = FakeService()
    svc.lost_responses = 1  # 再試行前の確認の一覧も含めて確かめる
    _upload(_client(svc), tmp_path)
    assert svc.calls
    for kind, kwargs in svc.calls:
        assert "supportsAllDrives" not in kwargs, kind
        assert "includeItemsFromAllDrives" not in kwargs, kind
        assert "driveId" not in kwargs, kind
        assert kwargs.get("corpora") != "drive", kind


def test_the_kwargs_are_accepted_by_the_real_drive_client_library(tmp_path):
    """引数の綴りを導入済みの SDK の定義（discovery）で確かめる。リクエストは送らない。"""
    from googleapiclient.discovery import build

    real = build("drive", "v3", developerKey="unused", static_discovery=True)
    svc = FakeService()
    _upload(_client(svc), tmp_path)
    for kind, kwargs in svc.calls:
        getattr(real.files(), kind)(**kwargs)  # 未知の引数なら TypeError


# --- 再試行 -------------------------------------------------------------------


def test_retries_up_to_three_times_then_succeeds(tmp_path):
    svc = FakeService()
    svc.failures = [FakeHttpError(503), FakeHttpError(500), OSError("reset")]
    result = _upload(_client(svc), tmp_path)
    assert result.file_id == "file-id-1"
    file_creates = [c for k, c in svc.calls if k == "create" and "mimeType" not in c["body"]]
    assert len(file_creates) == 4  # 最初の 1 回 + 再試行 3 回


def test_raises_drive_error_after_the_retries_are_used_up(tmp_path):
    from cogs.handover.drive import DriveError

    svc = FakeService()
    svc.failures = [FakeHttpError(503) for _ in range(10)]
    with pytest.raises(DriveError):
        _upload(_client(svc), tmp_path)
    file_creates = [c for k, c in svc.calls if k == "create" and "mimeType" not in c["body"]]
    assert len(file_creates) == 4


def test_waits_between_retries(tmp_path):
    from cogs.handover import drive

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    svc = FakeService()
    svc.failures = [FakeHttpError(503), FakeHttpError(503)]
    client = drive.GoogleDriveClient(service_factory=lambda: svc, sleep=record)
    _upload(client, tmp_path)
    assert waits == [1.0, 2.0]


def test_a_failing_folder_search_is_retried_too(tmp_path):
    svc = FakeService()
    svc.list_failures = [FakeHttpError(502)]
    _upload(_client(svc), tmp_path)
    folder_lists = [c for k, c in svc.calls if k == "list" and "appProperties" not in c["q"]]
    assert len(folder_lists) == 2


def test_a_lost_response_does_not_upload_the_file_twice(tmp_path):
    svc = FakeService()
    svc.lost_responses = 1  # 作成は成功したが、応答が届かなかった
    result = _upload(_client(svc), tmp_path)
    assert result.file_id == "stored-1"
    assert result.web_link == "https://drive.example.invalid/f/stored-1"
    file_creates = [c for k, c in svc.calls if k == "create" and "mimeType" not in c["body"]]
    assert len(file_creates) == 1
    assert len(svc.stored) == 1


def test_the_first_attempt_does_not_look_for_a_previous_upload(tmp_path):
    svc = FakeService()
    _upload(_client(svc), tmp_path)
    assert all("appProperties" not in c.get("q", "") for k, c in svc.calls if k == "list")


def test_two_uploads_of_the_same_name_are_not_confused(tmp_path):
    """目印は upload 呼び出しごと。同名の資料を別の呼び出しで上げれば、別のファイルになる。"""
    svc = FakeService()
    svc.lost_responses = 1
    _upload(_client(svc), tmp_path)  # 1 回目（再試行で確認される）
    _upload(_client(svc), tmp_path)  # 2 回目は新しいファイルを作る
    assert len(svc.stored) == 1
    file_creates = [c for k, c in svc.calls if k == "create" and "mimeType" not in c["body"]]
    assert len(file_creates) == 2
    assert len({c["body"]["appProperties"]["handover_upload_token"] for c in file_creates}) == 2


def _forbidden(reason: str | None) -> FakeHttpError:
    e = FakeHttpError(403)
    e.error_details = [{"domain": "usageLimits", "reason": reason}] if reason else []
    return e


@pytest.mark.parametrize("reason", ["rateLimitExceeded", "userRateLimitExceeded"])
def test_a_rate_limited_403_is_retried(tmp_path, reason):
    svc = FakeService()
    svc.failures = [_forbidden(reason), _forbidden(reason)]
    result = _upload(_client(svc), tmp_path)
    assert result.file_id == "file-id-1"


def test_a_rate_limited_403_is_recognised_from_the_response_body_too(tmp_path):
    svc = FakeService()
    e = FakeHttpError(403)
    e.content = (
        b'{"error": {"code": 403, "errors": [{"domain": "usageLimits",'
        b' "reason": "userRateLimitExceeded"}]}}'
    )
    svc.failures = [e]
    assert _upload(_client(svc), tmp_path).file_id == "file-id-1"


@pytest.mark.parametrize("reason", [None, "forbidden", "insufficientFilePermissions"])
def test_a_permission_403_is_not_retried(tmp_path, reason):
    from cogs.handover.drive import DriveError

    svc = FakeService()
    svc.failures = [_forbidden(reason) for _ in range(5)]
    with pytest.raises(DriveError):
        _upload(_client(svc), tmp_path)
    file_creates = [c for k, c in svc.calls if k == "create" and "mimeType" not in c["body"]]
    assert len(file_creates) == 1


@pytest.mark.parametrize("status", [400, 401, 404])
def test_a_permanent_http_error_is_not_retried(tmp_path, status):
    from cogs.handover.drive import DriveError

    svc = FakeService()
    svc.failures = [FakeHttpError(status) for _ in range(5)]
    with pytest.raises(DriveError) as ei:
        _upload(_client(svc), tmp_path)
    file_creates = [c for k, c in svc.calls if k == "create" and "mimeType" not in c["body"]]
    assert len(file_creates) == 1
    assert str(status) in str(ei.value)


def test_the_error_message_and_log_do_not_carry_the_api_body(tmp_path, caplog):
    from cogs.handover.drive import DriveError

    svc = FakeService()
    svc.failures = [FakeHttpError(500, "SECRET-BODY-TEXT") for _ in range(10)]
    caplog.set_level(logging.DEBUG)
    with pytest.raises(DriveError) as ei:
        _upload(_client(svc), tmp_path)
    assert "SECRET-BODY-TEXT" not in str(ei.value)
    assert "SECRET-BODY-TEXT" not in caplog.text
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__


# --- 引数の検査 ----------------------------------------------------------------


def test_missing_drive_id_or_file_is_a_drive_error(tmp_path):
    from cogs.handover.drive import DriveError

    svc = FakeService()
    with pytest.raises(DriveError):
        _upload(_client(svc), tmp_path, drive_id="")
    with pytest.raises(DriveError):
        _upload(_client(svc), tmp_path, local_path=tmp_path / "nope.docx")
    with pytest.raises(DriveError):
        _upload(_client(svc), tmp_path, team_name="  ")
    assert svc.calls == []


# --- 資格情報 -------------------------------------------------------------------


def test_unset_service_account_file_is_a_drive_error(tmp_path):
    from cogs.handover.drive import DriveError, GoogleDriveClient

    with pytest.raises(DriveError):
        _upload(GoogleDriveClient(None, sleep=_no_sleep), tmp_path)


def test_unreadable_service_account_file_is_a_drive_error_without_leaking(tmp_path, caplog):
    from cogs.handover.drive import DriveError, GoogleDriveClient

    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    sa_file = tmp_path / "sa-credentials-xyz.json"
    sa_file.write_text('{"private_key": "CONTENT-SENTINEL-NOT-A-KEY"', encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    client = GoogleDriveClient(sa_file, sleep=record)
    with pytest.raises(DriveError) as ei:
        _upload(client, tmp_path)
    missing = GoogleDriveClient(tmp_path / "absent-file-abc.json", sleep=record)
    with pytest.raises(DriveError) as ei2:
        _upload(missing, tmp_path)
    for err in (ei.value, ei2.value):
        text = str(err)
        assert "sa-credentials-xyz" not in text and "absent-file-abc" not in text
        assert "CONTENT-SENTINEL" not in text
        assert err.__cause__ is None
    assert "sa-credentials-xyz" not in caplog.text
    assert "absent-file-abc" not in caplog.text
    assert "CONTENT-SENTINEL" not in caplog.text
    assert waits == []  # 資格情報の失敗は再試行しない


def test_config_problems_are_drive_config_errors_and_checked_up_front(tmp_path, caplog):
    """設定の誤り（ファイルの未設定・読めない、401 / 403 / 404）は DriveConfigError（DriveError の
    一種）で、ログに「設定の誤り」の行が出る。check_config はネットワークに出ずに欠けを返す。"""
    from cogs.handover.drive import (
        DriveConfigError,
        DriveError,
        GoogleDriveClient,
        drive_config_problem,
    )

    caplog.set_level(logging.DEBUG)
    with pytest.raises(DriveConfigError):
        _upload(GoogleDriveClient(None, sleep=_no_sleep), tmp_path)
    assert "設定の誤り" in caplog.text
    for status in (401, 404):
        svc = FakeService()
        svc.failures = [FakeHttpError(status) for _ in range(5)]
        with pytest.raises(DriveConfigError):
            _upload(_client(svc), tmp_path)
    svc = FakeService()
    svc.failures = [_forbidden("forbidden") for _ in range(5)]
    with pytest.raises(DriveConfigError):
        _upload(_client(svc), tmp_path)
    svc = FakeService()
    svc.failures = [FakeHttpError(400) for _ in range(5)]
    with pytest.raises(DriveError) as ei:
        _upload(_client(svc), tmp_path)
    assert not isinstance(ei.value, DriveConfigError)  # 400 は設定の誤りと決めつけない

    absent = tmp_path / "absent-sa-file-qwe.json"
    present = tmp_path / "present-sa-file.json"
    present.write_text("{}", encoding="utf-8")

    async def checks():
        return (await drive_config_problem(GoogleDriveClient(None)),
                await drive_config_problem(GoogleDriveClient(absent)),
                await drive_config_problem(GoogleDriveClient(present)),
                await drive_config_problem(GoogleDriveClient(service_factory=lambda: None)),
                await drive_config_problem(object()))  # check_config の無いクライアント

    unset, unreadable, ok, factory, other = asyncio.run(checks())
    assert unset and "設定されていません" in unset
    assert unreadable and "読めません" in unreadable and "absent-sa-file-qwe" not in unreadable
    assert ok is None and factory is None and other is None


def test_a_failing_service_factory_is_a_drive_error_without_retry(tmp_path):
    from cogs.handover.drive import DriveError, GoogleDriveClient

    calls = []

    def factory():
        calls.append(1)
        raise ValueError("path /secret/location")

    client = GoogleDriveClient(service_factory=factory, sleep=_no_sleep)
    with pytest.raises(DriveError) as ei:
        _upload(client, tmp_path)
    assert "/secret/location" not in str(ei.value)
    assert len(calls) == 1


# --- OAuth ユーザー認証（ADR 0041） ----------------------------------------------


def _token_file(tmp_path: Path) -> Path:
    import json as _json

    p = tmp_path / "oauth-token.json"
    p.write_text(
        _json.dumps(
            {
                "token": "access-token-1",
                "refresh_token": "refresh-token-1",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "client-1",
                "client_secret": "secret-1",
                "scopes": ["https://www.googleapis.com/auth/drive"],
                "expiry": "2999-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return p


def test_oauth_credentials_are_built_from_the_token_file(tmp_path, monkeypatch):
    """トークンファイルから authorized user の資格情報が作られ、サービス構築に渡る。"""
    import googleapiclient.discovery
    from google.oauth2.credentials import Credentials

    from cogs.handover.drive import GoogleDriveClient

    captured: dict = {}
    svc = FakeService()

    def fake_build(api, version, credentials=None, cache_discovery=True):
        captured.update(api=api, version=version, credentials=credentials)
        return svc

    monkeypatch.setattr(googleapiclient.discovery, "build", fake_build)
    client = GoogleDriveClient(oauth_token_file=_token_file(tmp_path), sleep=_no_sleep)
    result = _upload(client, tmp_path)
    assert result.file_id == "file-id-1"
    assert captured["api"] == "drive" and captured["version"] == "v3"
    creds = captured["credentials"]
    assert isinstance(creds, Credentials)
    assert creds.refresh_token == "refresh-token-1"


def test_oauth_is_preferred_when_both_credentials_are_configured(tmp_path, monkeypatch):
    from cogs.handover import drive

    oauth_svc, sa_svc = FakeService(), FakeService()
    monkeypatch.setattr(drive, "_build_service_from_oauth_file", lambda path: oauth_svc)
    monkeypatch.setattr(drive, "_build_service_from_file", lambda path: sa_svc)
    client = drive.GoogleDriveClient(
        tmp_path / "sa.json", oauth_token_file=tmp_path / "token.json", sleep=_no_sleep
    )
    _upload(client, tmp_path)
    assert oauth_svc.calls and sa_svc.calls == []


def test_the_service_account_is_the_fallback_without_oauth(tmp_path, monkeypatch):
    from cogs.handover import drive

    sa_svc = FakeService()
    monkeypatch.setattr(drive, "_build_service_from_file", lambda path: sa_svc)
    client = drive.GoogleDriveClient(tmp_path / "sa.json", sleep=_no_sleep)
    _upload(client, tmp_path)
    assert sa_svc.calls


def test_check_config_covers_the_oauth_token_file(tmp_path):
    from cogs.handover.drive import GoogleDriveClient, drive_config_problem

    async def checks():
        return (
            await drive_config_problem(
                GoogleDriveClient(oauth_token_file=tmp_path / "absent-token-xyz.json")
            ),
            await drive_config_problem(GoogleDriveClient(oauth_token_file=_token_file(tmp_path))),
            await drive_config_problem(GoogleDriveClient()),
        )

    unreadable, ok, unset = asyncio.run(checks())
    assert unreadable and "読めません" in unreadable and "absent-token-xyz" not in unreadable
    assert ok is None
    assert unset and "HANDOVER_GOOGLE_OAUTH_TOKEN_FILE" in unset


def test_a_broken_oauth_token_file_is_a_config_error_without_leaking(tmp_path, caplog):
    from cogs.handover.drive import DriveConfigError, GoogleDriveClient

    bad = tmp_path / "broken-token-abc.json"
    bad.write_text('{"refresh_token": "CONTENT-SENTINEL"', encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    with pytest.raises(DriveConfigError) as ei:
        _upload(GoogleDriveClient(oauth_token_file=bad, sleep=_no_sleep), tmp_path)
    assert "broken-token-abc" not in str(ei.value)
    assert "CONTENT-SENTINEL" not in str(ei.value)
    assert "CONTENT-SENTINEL" not in caplog.text


# --- スレッド -------------------------------------------------------------------


def test_the_sdk_is_called_off_the_event_loop_thread(tmp_path):
    svc = FakeService()
    loop_thread: list[int] = []

    async def run():
        loop_thread.append(threading.get_ident())
        return await _client(svc).upload(
            local_path=_docx(tmp_path),
            filename="a.docx",
            team_name="第一班",
            drive_id=DRIVE_ID,
            parent_folder_id=None,
        )

    asyncio.run(run())
    assert svc.threads
    assert all(t != loop_thread[0] for t in svc.threads)


# --- 型 -------------------------------------------------------------------------


def test_the_drive_file_is_immutable_and_matches_the_fake_drive_shape():
    import dataclasses

    from cogs.handover.drive import DriveFile

    f = DriveFile(file_id="a", web_link="b")
    with pytest.raises(dataclasses.FrozenInstanceError):
        f.file_id = "c"  # type: ignore[misc]
