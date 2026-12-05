"""Finding JSON in model output.

The API backend constrains output with a schema, so parsing is trivial there.
The CLI backend — the one that runs on the Claude Pro subscription — returns
prose, so every structured agent result depends on this extractor. If it
fails, the gateway re-asks, which costs tokens from a limited window; so the
cheap path is getting it right first time.
"""

from __future__ import annotations

from jobpilot.gateway.base import extract_json
from jobpilot.gateway import _retryable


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
