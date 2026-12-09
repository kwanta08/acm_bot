"""handover のホスト側の設定（環境変数）。

ギルドごとに変わる設定（保存先フォルダの ID など）は ``settings`` テーブルに置き、
ここにはホスト全体で 1 つの値だけを置く。秘密情報の値はこのモジュールでは持たない
（``ANTHROPIC_API_KEY`` は SDK が環境変数から直接読む）。

標準ライブラリだけを import する（重い依存を読み込まない）。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# ギルド別設定（settings テーブル）のキー
KEY_DRIVE_ID = "HANDOVER_DRIVE_ID"
KEY_DRIVE_PARENT = "HANDOVER_DRIVE_PARENT_FOLDER_ID"
KEY_CHATTER_MAX_LEN = "HANDOVER_CHATTER_MAX_LEN"

DEFAULT_STORAGE_DIR = Path("/var/lib/acm_bot/handover")

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _clean(value: str | None) -> str:
    """前後の空白と、値全体を囲む引用符を取り除く。"""
    if value is None:
        return ""
    value = value.replace("﻿", "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1].strip()
    return value


def _bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _clean(environ.get(name)).lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    return default


def _float(environ: Mapping[str, str], name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = _clean(environ.get(name))
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    # nan / inf / 範囲外は既定値に戻す（nan は比較がすべて偽になり上限を素通りするため）
    if not math.isfinite(value) or value < minimum:
        return default
    return value


def _int(environ: Mapping[str, str], name: str, default: int, *, minimum: int = 1) -> int:
    raw = _clean(environ.get(name))
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _path(environ: Mapping[str, str], name: str) -> Path | None:
    raw = _clean(environ.get(name))
    return Path(raw) if raw else None


@dataclass(frozen=True)
class HandoverSettings:
    enabled: bool = False
    storage_dir: Path = DEFAULT_STORAGE_DIR
    llm_model: str = "claude-sonnet-5-5"
    llm_effort: str = "medium"
    llm_timeout_seconds: float = 120.0
    llm_fallbacks: bool = True
    price_input_per_mtok: float = 2.0
    price_output_per_mtok: float = 10.0
    monthly_budget_usd: float = 50.0
    google_service_account_file: Path | None = None
    google_oauth_token_file: Path | None = None
    template_path: Path | None = None  # None なら同梱のテンプレート
    max_asset_bytes: int = 104_857_600

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> HandoverSettings:
        """環境変数から読む。未設定・不正な値は既定値に戻す（起動を止めない）。"""
        env = os.environ if environ is None else environ
        d = cls()
        return cls(
            enabled=_bool(env, "HANDOVER_ENABLED", d.enabled),
            storage_dir=_path(env, "HANDOVER_STORAGE_DIR") or d.storage_dir,
            llm_model=_clean(env.get("HANDOVER_LLM_MODEL")) or d.llm_model,
            llm_effort=_clean(env.get("HANDOVER_LLM_EFFORT")) or d.llm_effort,
            llm_timeout_seconds=_float(
                env, "HANDOVER_LLM_TIMEOUT_SECONDS", d.llm_timeout_seconds, minimum=1.0
            ),
            llm_fallbacks=_bool(env, "HANDOVER_LLM_FALLBACKS", d.llm_fallbacks),
            price_input_per_mtok=_float(
                env, "HANDOVER_PRICE_INPUT_PER_MTOK", d.price_input_per_mtok
            ),
            price_output_per_mtok=_float(
                env, "HANDOVER_PRICE_OUTPUT_PER_MTOK", d.price_output_per_mtok
            ),
            monthly_budget_usd=_float(
                env, "HANDOVER_MONTHLY_BUDGET_USD", d.monthly_budget_usd
            ),
            google_service_account_file=_path(env, "HANDOVER_GOOGLE_SERVICE_ACCOUNT_FILE"),
            google_oauth_token_file=_path(env, "HANDOVER_GOOGLE_OAUTH_TOKEN_FILE"),
            template_path=_path(env, "HANDOVER_TEMPLATE_PATH"),
            max_asset_bytes=_int(env, "HANDOVER_MAX_ASSET_BYTES", d.max_asset_bytes),
        )
