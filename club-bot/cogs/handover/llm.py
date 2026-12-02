"""Claude API の包み（``LLMClient``）と費用の計算（plan 4.6、仕様 10 章）。

- 構造化出力は ``output_config.format``（json_schema）、考える量は ``output_config.effort``。
  ``thinking`` / ``temperature`` / ``top_p`` / ``top_k`` / 強制 ``tool_choice`` /
  assistant の prefill は送らない（``claude-sonnet-5-5`` ではどれも 400）
- ``stop_reason`` が ``refusal`` / ``max_tokens`` のときは content を使わず ``LLMError``
- ``HandoverSettings.llm_fallbacks`` が True のときは ``fallbacks="default"`` と beta
  ``server-side-fallback-2026-07-01`` を付けて beta のエンドポイントで呼ぶ
- 障害・タイムアウト・認証・課金・レート制限は ``LLMUnavailable``。リクエスト自体の誤り（400 など）や
  使えない応答は ``LLMError``
- API キーは SDK が環境変数 ``ANTHROPIC_API_KEY`` から読む。ここでは持たない
- 例外のメッセージとログには型名とステータスコードだけを出す（本文・キーを含めない）

``anthropic`` は関数の中で遅延 import する（ADR 0013。import しただけでは ``sys.modules`` に載らない）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from cogs.handover.settings import HandoverSettings

logger = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"

# 使えない応答として扱う stop_reason（content を読まない）
_UNUSABLE_STOP_REASONS = frozenset({"refusal", "max_tokens"})
# 再試行しても同じ結果になるリクエストの誤り。LLMError にする
_REQUEST_ERROR_STATUS = frozenset({400, 404, 413, 422})


@dataclass(frozen=True)
class LLMResult:
    data: dict
    input_tokens: int
    output_tokens: int


class LLMError(Exception):
    """応答は来たが使えない（refusal、max_tokens、JSON でない）。

    応答を受け取っていて課金が発生しているときは、その分のトークン数を持つ
    （P11：失敗した build も使った分を残す）。取れなければ 0。
    """

    def __init__(self, message: str = "", *, input_tokens: int = 0, output_tokens: int = 0):
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class LLMUnavailable(LLMError):
    """障害・タイムアウト・認証・レート制限。"""


class LLMClient(Protocol):
    async def complete_json(
        self, *, system: str, user: str, schema: dict, max_tokens: int = 16000
    ) -> LLMResult: ...


def estimate_cost_usd(input_tokens: int, output_tokens: int, settings: HandoverSettings) -> float:
    """概算の費用（USD）。単価は 100 万トークンあたり（設定値）。"""
    return (
        max(0, input_tokens) * settings.price_input_per_mtok
        + max(0, output_tokens) * settings.price_output_per_mtok
    ) / 1_000_000


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


# usage.iterations のうち、モデルの呼び出し 1 回分を表す種類（compaction は含めない）
_ITERATION_TYPES = ("message", "fallback_message")


def _usage_tokens(response: Any) -> tuple[int, int]:
    """(入力, 出力) のトークン数。

    ``usage.iterations`` があれば試行ごとの合計を使う（フォールバックが動くと、断った側の
    試行の分はトップレベルの ``usage`` に入らないため）。無ければトップレベルの ``usage``。
    """
    usage = getattr(response, "usage", None)
    iterations = getattr(usage, "iterations", None)
    if isinstance(iterations, (list, tuple)):
        rows = [it for it in iterations if getattr(it, "type", None) in _ITERATION_TYPES]
        if rows:
            return (
                sum(_count(getattr(it, "input_tokens", 0)) for it in rows),
                sum(_count(getattr(it, "output_tokens", 0)) for it in rows),
            )
    return _count(getattr(usage, "input_tokens", 0)), _count(getattr(usage, "output_tokens", 0))


class AnthropicLLM:
    """``LLMClient`` の実装。

    ``client`` を渡すと（テスト用）それを使い、SDK のクライアントを作らない。
    省略時は最初の呼び出しで ``anthropic.AsyncAnthropic`` を作る。
    """

    def __init__(self, settings: HandoverSettings, *, client: Any | None = None):
        self._settings = settings
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            import anthropic  # 遅延 import（ADR 0013）

            try:
                self._client = anthropic.AsyncAnthropic(
                    timeout=self._settings.llm_timeout_seconds
                )
            except (anthropic.AnthropicError, TypeError) as exc:  # 認証情報の解決の失敗など
                logger.warning("handover llm: client init failed (%s)", type(exc).__name__)
                raise LLMUnavailable(f"client init failed ({type(exc).__name__})") from exc
        return self._client

    def _request(self, *, system: str, user: str, schema: dict, max_tokens: int) -> dict:
        s = self._settings
        return {
            "model": s.llm_model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {
                "effort": s.llm_effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        }

    async def complete_json(
        self, *, system: str, user: str, schema: dict, max_tokens: int = 16000
    ) -> LLMResult:
        import anthropic  # 遅延 import（例外の型の判定に使う）

        kwargs = self._request(system=system, user=user, schema=schema, max_tokens=max_tokens)
        client = self._get_client()
        try:
            if self._settings.llm_fallbacks:
                response = await client.beta.messages.create(
                    **kwargs, fallbacks="default", betas=[FALLBACK_BETA]
                )
            else:
                response = await client.messages.create(**kwargs)
        except anthropic.APIStatusError as exc:
            status = getattr(exc, "status_code", None)
            logger.warning("handover llm: API error (%s, status=%s)", type(exc).__name__, status)
            if status in _REQUEST_ERROR_STATUS:
                raise LLMError(f"request rejected ({type(exc).__name__}, status={status})") from exc
            # 401 / 402 / 403 / 408 / 409 / 429 / 5xx（529 を含む）
            raise LLMUnavailable(
                f"API unavailable ({type(exc).__name__}, status={status})"
            ) from exc
        except anthropic.APIConnectionError as exc:  # APITimeoutError を含む
            logger.warning("handover llm: connection error (%s)", type(exc).__name__)
            raise LLMUnavailable(f"connection failed ({type(exc).__name__})") from exc
        except (anthropic.AnthropicError, TypeError) as exc:
            # キー未設定は SDK が送信の直前に TypeError で知らせる。認証情報の取得の失敗など、
            # 上のどれにも当たらない SDK の例外も、使えない状態として扱う
            logger.warning("handover llm: request failed (%s)", type(exc).__name__)
            raise LLMUnavailable(f"request failed ({type(exc).__name__})") from exc

        return self._parse(response)

    @staticmethod
    def _parse(response: Any) -> LLMResult:
        input_tokens, output_tokens = _usage_tokens(response)

        def fail(message: str) -> LLMError:
            return LLMError(message, input_tokens=input_tokens, output_tokens=output_tokens)

        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason in _UNUSABLE_STOP_REASONS:
            raise fail(f"unusable response (stop_reason={stop_reason})")

        text = next(
            (
                block.text
                for block in (getattr(response, "content", None) or [])
                if getattr(block, "type", None) == "text" and isinstance(block.text, str)
            ),
            None,
        )
        if not text:
            raise fail("no text block in response")
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise fail("response is not valid JSON") from exc
        if not isinstance(data, dict):
            raise fail("response JSON is not an object")
        return LLMResult(data=data, input_tokens=input_tokens, output_tokens=output_tokens)
