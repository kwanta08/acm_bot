"""handover: ホスト側の設定（環境変数）の読み取り。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from cogs.handover import settings as hs


def test_defaults_without_environment():
    s = hs.HandoverSettings.from_env({})
    assert s == hs.HandoverSettings()
    assert s.enabled is False
    assert s.storage_dir == Path("/var/lib/acm_bot/handover")
    assert s.llm_model == "claude-sonnet-5-5"
    assert s.monthly_budget_usd == 50.0
    assert s.google_service_account_file is None
    assert s.google_oauth_token_file is None
    assert s.template_path is None
    assert s.max_asset_bytes == 104_857_600


def test_values_are_read():
    s = hs.HandoverSettings.from_env(
        {
            "HANDOVER_ENABLED": "true",
            "HANDOVER_STORAGE_DIR": "/data/h",
            "HANDOVER_LLM_MODEL": "m",
            "HANDOVER_LLM_EFFORT": "high",
            "HANDOVER_LLM_TIMEOUT_SECONDS": "30",
            "HANDOVER_LLM_FALLBACKS": "0",
            "HANDOVER_PRICE_INPUT_PER_MTOK": "1.5",
            "HANDOVER_PRICE_OUTPUT_PER_MTOK": "7",
            "HANDOVER_MONTHLY_BUDGET_USD": "20",
            "HANDOVER_GOOGLE_SERVICE_ACCOUNT_FILE": "/keys/sa.json",
            "HANDOVER_GOOGLE_OAUTH_TOKEN_FILE": "/keys/token.json",
            "HANDOVER_TEMPLATE_PATH": "/t/base.docx",
            "HANDOVER_MAX_ASSET_BYTES": "1000",
        }
    )
    assert s.enabled is True
    assert s.storage_dir == Path("/data/h")
    assert (s.llm_model, s.llm_effort) == ("m", "high")
    assert s.llm_timeout_seconds == 30.0
    assert s.llm_fallbacks is False
    assert (s.price_input_per_mtok, s.price_output_per_mtok) == (1.5, 7.0)
    assert s.monthly_budget_usd == 20.0
    assert s.google_service_account_file == Path("/keys/sa.json")
    assert s.google_oauth_token_file == Path("/keys/token.json")
    assert s.template_path == Path("/t/base.docx")
    assert s.max_asset_bytes == 1000


def test_invalid_values_fall_back_to_defaults():
    s = hs.HandoverSettings.from_env(
        {
            "HANDOVER_ENABLED": "maybe",
            "HANDOVER_LLM_FALLBACKS": "",
            "HANDOVER_LLM_TIMEOUT_SECONDS": "abc",
            "HANDOVER_MONTHLY_BUDGET_USD": "nan",
            "HANDOVER_PRICE_INPUT_PER_MTOK": "-1",
            "HANDOVER_MAX_ASSET_BYTES": "0",
        }
    )
    d = hs.HandoverSettings()
    assert s.enabled is d.enabled
    assert s.llm_fallbacks is d.llm_fallbacks
    assert s.llm_timeout_seconds == d.llm_timeout_seconds
    assert s.monthly_budget_usd == d.monthly_budget_usd
    assert s.price_input_per_mtok == d.price_input_per_mtok
    assert s.max_asset_bytes == d.max_asset_bytes


def test_quotes_and_whitespace_are_stripped():
    s = hs.HandoverSettings.from_env(
        {"HANDOVER_ENABLED": ' "TRUE" ', "HANDOVER_STORAGE_DIR": " '/x/y' "}
    )
    assert s.enabled is True
    assert s.storage_dir == Path("/x/y")


def test_from_env_reads_os_environ_by_default(monkeypatch):
    monkeypatch.setenv("HANDOVER_ENABLED", "yes")
    assert hs.HandoverSettings.from_env().enabled is True
    monkeypatch.delenv("HANDOVER_ENABLED")
    assert hs.HandoverSettings.from_env().enabled is False


def test_guild_setting_keys():
    assert hs.KEY_DRIVE_ID == "HANDOVER_DRIVE_ID"
    assert hs.KEY_DRIVE_PARENT == "HANDOVER_DRIVE_PARENT_FOLDER_ID"
    assert hs.KEY_CHATTER_MAX_LEN == "HANDOVER_CHATTER_MAX_LEN"
