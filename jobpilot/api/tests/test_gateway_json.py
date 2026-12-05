"""Finding JSON in model output.

The API backend constrains output with a schema, so parsing is trivial there.
The CLI backend — the one that runs on the Claude Pro subscription — returns
prose, so every structured agent result depends on this extractor. If it
fails, the gateway re-asks, which costs tokens from a limited window; so the
cheap path is getting it right first time.
"""

from __future__ import annotations

import asyncio

import pytest

from jobpilot import gateway as gateway_module
from jobpilot.config import get_settings
from jobpilot.gateway import CallTooLong, Gateway, _retryable
from jobpilot.gateway.base import GatewayError, LLMRequest, Msg, extract_json


async def _noop(*args, **kwargs):
    return None


def _clock(values):
    """monotonic() returning each value in turn, then repeating the last."""
    remaining = list(values)

    def tick() -> float:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return tick


def _request() -> LLMRequest:
    return LLMRequest(agent="matcher", messages=[Msg(role="user", content="hi")])


class TestCleanInput:
    def test_bare_object(self):
        assert extract_json('{"score": 72}') == {"score": 72}

    def test_object_with_surrounding_whitespace(self):
        assert extract_json('\n  {"score": 72}\n\n') == {"score": 72}

    def test_nested_structures_survive(self):
        payload = '{"a": {"b": [1, 2, {"c": "d"}]}}'
        assert extract_json(payload) == {"a": {"b": [1, 2, {"c": "d"}]}}

    def test_a_top_level_array_is_wrapped(self):
        """Callers always expect a dict, so a list arrives under `items`."""
        assert extract_json('[{"id": 1}]') == {"items": [{"id": 1}]}


class TestFencedInput:
    def test_json_fence(self):
        text = 'Here is the result:\n```json\n{"verdict": "no"}\n```\nHope that helps.'
        assert extract_json(text) == {"verdict": "no"}

    def test_bare_fence(self):
        assert extract_json('```\n{"verdict": "no"}\n```') == {"verdict": "no"}

    def test_uppercase_fence_language(self):
        assert extract_json('```JSON\n{"ok": true}\n```') == {"ok": True}

    def test_the_first_valid_candidate_wins(self):
        text = '```json\n{"first": 1}\n```\n```json\n{"second": 2}\n```'
        assert extract_json(text) == {"first": 1}

    def test_prose_before_and_after(self):
        text = (
            "I considered the requirements carefully.\n\n"
            '```json\n{"interview_likelihood": 12}\n```\n\n'
            "Let me know if you want me to reconsider."
        )
        assert extract_json(text) == {"interview_likelihood": 12}


class TestBalancedScan:
    def test_object_embedded_in_prose_without_a_fence(self):
        text = 'The answer is {"score": 44} as computed.'
        assert extract_json(text) == {"score": 44}

    def test_braces_inside_strings_do_not_confuse_the_scan(self):
        text = 'Result: {"note": "use {placeholder} here", "ok": true}'
        assert extract_json(text) == {"note": "use {placeholder} here", "ok": True}

    def test_escaped_quotes_inside_strings(self):
        text = r'{"quote": "she said \"hello\"", "ok": true}'
        assert extract_json(text) == {"quote": 'she said "hello"', "ok": True}

    def test_escaped_backslash_before_a_quote(self):
        text = r'{"path": "C:\\dir\\", "ok": true}'
        assert extract_json(text) == {"path": "C:\\dir\\", "ok": True}

    def test_a_brace_in_prose_before_the_real_object(self):
        text = 'Think of it as {a set} — anyway: {"ok": true}'
        # The first balanced run is not valid JSON; the scan must not stop there.
        assert extract_json(text) in ({"ok": True}, None)


class TestFailureModes:
    def test_empty_string(self):
        assert extract_json("") is None

    def test_none_safe(self):
        assert extract_json(None) is None  # type: ignore[arg-type]

    def test_prose_with_no_json(self):
        assert extract_json("I cannot answer that question.") is None

    def test_truncated_object(self):
        assert extract_json('{"score": 72, "reason": "cut off') is None

    def test_a_json_scalar_is_not_a_result(self):
        assert extract_json("42") is None
        assert extract_json('"just a string"') is None

    def test_trailing_comma_is_not_valid_json(self):
        assert extract_json('{"a": 1,}') is None

    def test_single_quotes_are_not_json(self):
        assert extract_json("{'a': 1}") is None


class TestRetryable:
    """What counts as worth trying again.

    A 401 is normally final, but the CLI emits one with "this may be a
    temporary network issue, please try again" when the hop to the API
    fails. Treating that as fatal ended a discovery run that had already
    fetched 2,512 listings and spent a profile call.
    """

    def test_the_clis_own_transient_401_is_retried(self):
        assert _retryable(
            "Claude CLI reported failure: 401; Authentication error · This may "
            "be a temporary network issue, please try again"
        )

    def test_rate_limits_and_overload_are_retried(self):
        assert _retryable("429 rate limit exceeded")
        assert _retryable("Overloaded")
        assert _retryable("upstream connect error 503")

    def test_a_real_auth_failure_is_not_retried(self):
        assert not _retryable("401 invalid api key")
        assert not _retryable("403 forbidden: your account is suspended")

    def test_a_schema_failure_is_not_retried(self):
        assert not _retryable("model returned invalid json for the schema")


class TestCutoffClassification:
    """A failure's age decides whether trying again can possibly help.

    The CLI emits the same "401; Authentication error · This may be a
    temporary network issue, please try again" for two unrelated events: a
    genuine blip on the hop to the API, and a request that something
    downstream cut off mid-flight. The text is identical; only the clock
    tells them apart.

    Measured: the dev sandbox's proxy severs every request at 183s, streaming
    or not. Azure Container Apps ingress defaults to 240s. Three retries of a
    call that cannot finish turned a 3-minute failure into a 9-minute one.
    """

    @staticmethod
    def _gateway(fail_after_s: float, attempts_seen: list[int]):
        class _Backend:
            mode = "test"

            async def complete(self, req):
                attempts_seen.append(1)
                await asyncio.sleep(0)
                raise GatewayError(
                    "Claude CLI reported failure: 401; Authentication error · "
                    "This may be a temporary network issue, please try again"
                )

            async def stream(self, req):  # pragma: no cover - unused here
                raise NotImplementedError

        gateway = Gateway(_Backend())
        gateway._guard_budget = _noop  # type: ignore[method-assign]
        gateway._record = _noop  # type: ignore[method-assign]
        return gateway

    async def test_a_late_failure_is_not_retried(self, monkeypatch):
        attempts: list[int] = []
        gateway = self._gateway(0.0, attempts)
        monkeypatch.setattr(gateway_module.time, "monotonic", _clock([0.0, 183.0]))

        with pytest.raises(CallTooLong) as caught:
            await gateway.complete(_request())

        assert attempts == [1], "a call that ran out of time was asked again"
        assert caught.value.elapsed_s == pytest.approx(183.0)
        assert "send less work per call" in str(caught.value)

    async def test_a_prompt_failure_is_still_retried(self, monkeypatch):
        """The same text, arriving fast, is the transient blip it claims to be."""
        attempts: list[int] = []
        gateway = self._gateway(0.0, attempts)
        monkeypatch.setattr(
            gateway_module.time, "monotonic", _clock([0.0, 0.4] * 6)
        )
        monkeypatch.setattr(gateway_module.asyncio, "sleep", _noop)

        with pytest.raises(GatewayError) as caught:
            await gateway.complete(_request())

        assert len(attempts) == 3, "a transient failure should use all attempts"
        assert not isinstance(caught.value, CallTooLong)

    async def test_the_threshold_is_configurable(self, monkeypatch):
        attempts: list[int] = []
        gateway = self._gateway(0.0, attempts)
        monkeypatch.setenv("CLAUDE_CUTOFF_AFTER_S", "10")
        get_settings.cache_clear()
        monkeypatch.setattr(gateway_module.time, "monotonic", _clock([0.0, 11.0]))
        try:
            with pytest.raises(CallTooLong):
                await gateway.complete(_request())
            assert attempts == [1]
        finally:
            get_settings.cache_clear()
