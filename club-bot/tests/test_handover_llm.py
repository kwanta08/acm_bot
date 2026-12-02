"""handover: Claude API の包み（llm.py）の単体テスト。

SDK はモックする（ネットワークに出ない）。API キーの実値は使わない。
``anthropic`` は関数の中で import する（このファイルの先頭では読まない）。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from cogs.handover import llm
from cogs.handover.settings import HandoverSettings

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["a"],
    "properties": {"a": {"type": "string"}},
}


def run(coro):
    return asyncio.run(coro)


def _response(text='{"a": "x"}', *, stop_reason="end_turn", input_tokens=11, output_tokens=7,
              content=None):
    blocks = content if content is not None else [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=blocks,
        usage=SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens),
    )


class FakeEndpoint:
    def __init__(self, owner, name):
        self.owner = owner
        self.name = name

    async def create(self, **kwargs):
        self.owner.calls.append((self.name, kwargs))
        item = self.owner.queue.pop(0) if self.owner.queue else _response()
        if isinstance(item, BaseException):
            raise item
        return item


class FakeAnthropic:
    """``AsyncAnthropic`` の代わり。messages と beta.messages の呼び出しを記録する。"""

    def __init__(self, *queue):
        self.queue = list(queue)
        self.calls: list[tuple[str, dict]] = []
        self.messages = FakeEndpoint(self, "messages")
        self.beta = SimpleNamespace(messages=FakeEndpoint(self, "beta.messages"))


def _call(settings: HandoverSettings, client: FakeAnthropic, **kw):
    ai = llm.AnthropicLLM(settings, client=client)
    return run(ai.complete_json(system="SYS", user="USER", schema=SCHEMA, **kw))


# ---------------------------------------------------------------------------
# リクエストの形
# ---------------------------------------------------------------------------

FORBIDDEN_KWARGS = {
    "thinking", "temperature", "top_p", "top_k", "tool_choice", "tools", "stream",
}


def test_request_without_fallbacks_uses_the_plain_endpoint_and_structured_output():
    client = FakeAnthropic()
    settings = HandoverSettings(llm_fallbacks=False, llm_effort="low")
    result = _call(settings, client)

    assert result == llm.LLMResult(data={"a": "x"}, input_tokens=11, output_tokens=7)
    (endpoint, kwargs), = client.calls
    assert endpoint == "messages"
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["max_tokens"] == 16000
    assert kwargs["system"] == "SYS"
    assert kwargs["messages"] == [{"role": "user", "content": "USER"}]
    assert kwargs["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": SCHEMA},
    }
    assert not FORBIDDEN_KWARGS & set(kwargs)
    assert "fallbacks" not in kwargs and "betas" not in kwargs
    # assistant の prefill を送らない（最後の発言は user）
    assert kwargs["messages"][-1]["role"] == "user"


def test_request_uses_model_effort_and_max_tokens_from_settings_and_arguments():
    client = FakeAnthropic()
    settings = HandoverSettings(llm_fallbacks=False, llm_model="claude-test-model",
                                llm_effort="high")
    _call(settings, client, max_tokens=1234)
    _, kwargs = client.calls[0]
    assert kwargs["model"] == "claude-test-model"
    assert kwargs["max_tokens"] == 1234
    assert kwargs["output_config"]["effort"] == "high"


def test_request_with_fallbacks_uses_the_beta_endpoint_with_default_fallbacks():
    client = FakeAnthropic()
    result = _call(HandoverSettings(llm_fallbacks=True), client)

    assert result.data == {"a": "x"}
    (endpoint, kwargs), = client.calls
    assert endpoint == "beta.messages"
    assert kwargs["fallbacks"] == "default"
    assert kwargs["betas"] == ["server-side-fallback-2026-07-01"]
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["output_config"]["format"] == {"type": "json_schema", "schema": SCHEMA}
    assert not FORBIDDEN_KWARGS & set(kwargs)


def test_installed_sdk_accepts_the_arguments_we_send():
    """導入済みの SDK の create が、送る引数をすべて受け付ける（記憶ではなくソースで確かめる）。"""
    from anthropic.resources.beta.messages import AsyncMessages as BetaMessages
    from anthropic.resources.messages import AsyncMessages

    sent = {"model", "max_tokens", "system", "messages", "output_config"}
    assert sent <= set(inspect.signature(AsyncMessages.create).parameters)
    beta_sent = sent | {"fallbacks", "betas"}
    assert beta_sent <= set(inspect.signature(BetaMessages.create).parameters)


def test_the_real_client_is_built_lazily_with_the_configured_timeout(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    import anthropic

    ai = llm.AnthropicLLM(HandoverSettings(llm_timeout_seconds=33.0))
    assert ai._client is None

    async def build():
        return ai._get_client()

    client = run(build())
    assert isinstance(client, anthropic.AsyncAnthropic)
    assert client.timeout == 33.0
    assert run(build()) is client


# ---------------------------------------------------------------------------
# 応答の読み取り
# ---------------------------------------------------------------------------


def test_usage_is_read_from_the_response():
    client = FakeAnthropic(_response(input_tokens=1234, output_tokens=56))
    result = _call(HandoverSettings(llm_fallbacks=False), client)
    assert (result.input_tokens, result.output_tokens) == (1234, 56)


def test_the_first_text_block_is_used_and_other_blocks_are_skipped():
    blocks = [
        SimpleNamespace(type="fallback", text=None),
        SimpleNamespace(type="text", text='{"a": "first"}'),
        SimpleNamespace(type="text", text='{"a": "second"}'),
    ]
    client = FakeAnthropic(_response(content=blocks))
    assert _call(HandoverSettings(), client).data == {"a": "first"}


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_refusal_and_max_tokens_are_llm_errors_and_the_content_is_not_used(stop_reason):
    secret_body = '{"a": "must-not-be-used"}'
    client = FakeAnthropic(_response(secret_body, stop_reason=stop_reason))
    with pytest.raises(llm.LLMError) as info:
        _call(HandoverSettings(), client)
    assert not isinstance(info.value, llm.LLMUnavailable)
    assert stop_reason in str(info.value)
    assert "must-not-be-used" not in str(info.value)


@pytest.mark.parametrize(
    "text",
    ["", "not json", "[1, 2]", '"x"', "null", '{"a": '],
)
def test_unusable_text_is_an_llm_error(text):
    client = FakeAnthropic(_response(text))
    with pytest.raises(llm.LLMError) as info:
        _call(HandoverSettings(), client)
    assert not isinstance(info.value, llm.LLMUnavailable)


def test_a_response_without_a_text_block_is_an_llm_error():
    client = FakeAnthropic(_response(content=[SimpleNamespace(type="fallback", text=None)]))
    with pytest.raises(llm.LLMError):
        _call(HandoverSettings(), client)
    client = FakeAnthropic(_response(content=[]))
    with pytest.raises(llm.LLMError):
        _call(HandoverSettings(), client)


def test_llm_unavailable_is_an_llm_error_subclass():
    assert issubclass(llm.LLMUnavailable, llm.LLMError)


# ---------------------------------------------------------------------------
# 例外の分類
# ---------------------------------------------------------------------------


def _status_error(cls_name: str, status: int, message: str = "boom"):
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.invalid/v1/messages")
    response = httpx2.Response(status, request=request)
    return getattr(anthropic, cls_name)(message, response=response, body=None)


def _connection_errors():
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.invalid/v1/messages")
    return [
        anthropic.APIConnectionError(request=request),
        anthropic.APITimeoutError(request=request),
    ]


def test_connection_errors_and_timeouts_are_unavailable():
    for exc in _connection_errors():
        client = FakeAnthropic(exc)
        with pytest.raises(llm.LLMUnavailable):
            _call(HandoverSettings(), client)


@pytest.mark.parametrize(
    ("cls_name", "status"),
    [
        ("RateLimitError", 429),
        ("InternalServerError", 500),
        ("InternalServerError", 503),
        ("OverloadedError", 529),
        ("AuthenticationError", 401),
        ("PermissionDeniedError", 403),
        ("RequestTimeoutError", 408),
    ],
)
def test_rate_limit_server_auth_errors_are_unavailable(cls_name, status):
    client = FakeAnthropic(_status_error(cls_name, status))
    with pytest.raises(llm.LLMUnavailable) as info:
        _call(HandoverSettings(), client)
    assert str(status) in str(info.value)


@pytest.mark.parametrize(
    ("cls_name", "status"),
    [("BadRequestError", 400), ("NotFoundError", 404), ("UnprocessableEntityError", 422)],
)
def test_request_errors_are_llm_errors_but_not_unavailable(cls_name, status):
    client = FakeAnthropic(_status_error(cls_name, status))
    with pytest.raises(llm.LLMError) as info:
        _call(HandoverSettings(), client)
    assert not isinstance(info.value, llm.LLMUnavailable)


def test_error_messages_do_not_carry_the_sdk_message():
    """SDK の例外メッセージ（リクエストの内容やキーの断片を含みうる）を出さない。"""
    client = FakeAnthropic(_status_error("AuthenticationError", 401, "key sk-test-leak invalid"))
    with pytest.raises(llm.LLMUnavailable) as info:
        _call(HandoverSettings(), client)
    assert "sk-test-leak" not in str(info.value)


def test_the_failures_are_raised_on_the_fallback_endpoint_too():
    client = FakeAnthropic(_status_error("RateLimitError", 429))
    with pytest.raises(llm.LLMUnavailable):
        _call(HandoverSettings(llm_fallbacks=True), client)
    assert client.calls[0][0] == "beta.messages"


def test_missing_api_key_is_unavailable_with_the_real_sdk(monkeypatch, tmp_path):
    """キー未設定は、SDK が送信の直前に TypeError で知らせる。ネットワークには出ない。"""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    ai = llm.AnthropicLLM(HandoverSettings(llm_fallbacks=False))
    with pytest.raises(llm.LLMUnavailable) as info:
        run(ai.complete_json(system="s", user="u", schema=SCHEMA))
    assert "TypeError" in str(info.value)


def test_other_sdk_errors_and_type_errors_are_unavailable():
    import anthropic

    for exc in (anthropic.AnthropicError("x"), TypeError("Could not resolve authentication")):
        client = FakeAnthropic(exc)
        with pytest.raises(llm.LLMUnavailable) as info:
            _call(HandoverSettings(), client)
        assert "Could not resolve" not in str(info.value)


def test_unusable_responses_carry_the_tokens_that_were_billed():
    for stop in ("max_tokens", "refusal"):
        client = FakeAnthropic(_response(stop_reason=stop, input_tokens=5000, output_tokens=16000))
        with pytest.raises(llm.LLMError) as info:
            _call(HandoverSettings(), client)
        assert (info.value.input_tokens, info.value.output_tokens) == (5000, 16000)
    client = FakeAnthropic(_response("not json", input_tokens=40, output_tokens=2))
    with pytest.raises(llm.LLMError) as info:
        _call(HandoverSettings(), client)
    assert (info.value.input_tokens, info.value.output_tokens) == (40, 2)


def test_llm_errors_without_a_response_carry_zero_tokens():
    assert (llm.LLMError("x").input_tokens, llm.LLMError("x").output_tokens) == (0, 0)
    client = FakeAnthropic(_status_error("RateLimitError", 429))
    with pytest.raises(llm.LLMUnavailable) as info:
        _call(HandoverSettings(), client)
    assert (info.value.input_tokens, info.value.output_tokens) == (0, 0)


def test_usage_iterations_are_summed_when_the_fallback_ran():
    iterations = [
        SimpleNamespace(type="message", input_tokens=1000, output_tokens=50),
        SimpleNamespace(type="fallback_message", input_tokens=1000, output_tokens=400),
        SimpleNamespace(type="compaction", input_tokens=9999, output_tokens=9999),
    ]
    response = _response(input_tokens=1000, output_tokens=400)
    response.usage.iterations = iterations
    result = _call(HandoverSettings(), FakeAnthropic(response))
    assert (result.input_tokens, result.output_tokens) == (2000, 450)


def test_client_construction_failure_is_unavailable(monkeypatch):
    import anthropic

    def boom(*args, **kwargs):
        raise anthropic.AnthropicError("no credentials")

    monkeypatch.setattr(anthropic, "AsyncAnthropic", boom)
    ai = llm.AnthropicLLM(HandoverSettings())
    with pytest.raises(llm.LLMUnavailable):
        run(ai.complete_json(system="s", user="u", schema=SCHEMA))


# ---------------------------------------------------------------------------
# 費用
# ---------------------------------------------------------------------------


def test_estimate_cost_uses_the_settings_prices_per_million_tokens():
    s = HandoverSettings()  # 2.00 / 10.00
    assert llm.estimate_cost_usd(1_000_000, 0, s) == pytest.approx(2.0)
    assert llm.estimate_cost_usd(0, 1_000_000, s) == pytest.approx(10.0)
    assert llm.estimate_cost_usd(1500, 300, s) == pytest.approx(0.003 + 0.003)
    assert llm.estimate_cost_usd(0, 0, s) == 0.0

    custom = HandoverSettings(price_input_per_mtok=1.5, price_output_per_mtok=7.0)
    assert llm.estimate_cost_usd(2_000_000, 1_000_000, custom) == pytest.approx(10.0)


def test_estimate_cost_ignores_negative_counts():
    assert llm.estimate_cost_usd(-5, -5, HandoverSettings()) == 0.0


def test_result_is_json_round_trippable():
    result = _call(HandoverSettings(), FakeAnthropic(_response(json.dumps({"a": "日本語"}))))
    assert result.data == {"a": "日本語"}
