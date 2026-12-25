"""Secret scrubbing + LLM subprocess / REST hardening (audit regressions)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json

import pytest

import src.ai.llm_client as llm_mod
from src.ai.llm_client import sanitize_secret_text
from tests import isolate_environment

REDACTED = "***REDACTED***"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    attempts = isolate_environment(monkeypatch, tmp_path)
    yield
    assert not attempts, f"live external call attempted: {attempts}"


# ═════════════════════════════════════════════════════════════════════════════
# 1. sanitize_secret_text
# ═════════════════════════════════════════════════════════════════════════════


class TestSanitizeSecretText:
    @pytest.mark.parametrize(
        "raw, secret, expected_fragment",
        [
            pytest.param(
                "400 Client Error for url: https://generativelanguage.googleapis.com/v1beta/models/m:generateContent?key=AIzaSyFAKE-123_abc",
                "AIzaSyFAKE-123_abc", "?key=" + REDACTED, id="query-key-first",
            ),
            pytest.param(
                "GET https://x.example.com/api?alt=json&key=AIzaSyFAKE999&foo=bar",
                "AIzaSyFAKE999", "&key=" + REDACTED + "&foo=bar", id="query-key-middle-keeps-other-params",
            ),
            pytest.param(
                "Max retries exceeded with url: /bot123456789:AAH-fake_TOKEN_value/sendMessage",
                "AAH-fake_TOKEN_value", "/bot123456789:" + REDACTED + "/sendMessage", id="telegram-bot-token",
            ),
            pytest.param(
                "https://api.telegram.org/bot987654:ZZZ_secret-Part/getUpdates",
                "ZZZ_secret-Part", "bot987654:" + REDACTED, id="telegram-bot-token-url",
            ),
            pytest.param(
                "headers={'Authorization': 'Bearer xoxb-FAKE.TOKEN/123'}",
                "xoxb-FAKE.TOKEN/123", "Bearer " + REDACTED, id="bearer",
            ),
            pytest.param(
                'request headers {"x-goog-api-key": "AIzaSyHEADERSECRET"}',
                "AIzaSyHEADERSECRET", REDACTED, id="x-goog-api-key-header",
            ),
            pytest.param(
                "X-Goog-Api-Key=AIzaSyCASE", "AIzaSyCASE", REDACTED, id="x-goog-api-key-case-insensitive",
            ),
        ],
    )
    def test_scrubs_secret(self, raw, secret, expected_fragment):
        out = sanitize_secret_text(raw)
        assert secret not in out
        assert expected_fragment in out

    def test_scrubs_every_secret_in_one_string(self):
        raw = "a ?key=K1SECRET b bot42:T2SECRET c Bearer B3SECRET d"
        out = sanitize_secret_text(raw)
        for s in ("K1SECRET", "T2SECRET", "B3SECRET"):
            assert s not in out
        assert out.count(REDACTED) == 3

    @pytest.mark.parametrize("value", [None, ""])
    def test_empty_inputs_return_empty_string(self, value):
        assert sanitize_secret_text(value) == ""

    def test_non_str_input_is_stringified(self):
        assert sanitize_secret_text(RuntimeError("boom ?key=XYZ")) == f"boom ?key={REDACTED}"  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "text",
        [
            "RISK_ON | NAV 30,012,345원 (+0.04%) | 체결 2건 | Pages:OK | TG:OK",
            "keyword=value monkey=1 hotkey=2",  # no '?key=' / '&key='
            "robot 123 said hi",  # 'bot' not followed by digits:token
            "Bearer",  # no token after it
        ],
    )
    def test_ordinary_text_is_untouched(self, text):
        assert sanitize_secret_text(text) == text

    def test_idempotent(self):
        once = sanitize_secret_text("?key=ABC bot1:DEF Bearer GHI")
        assert sanitize_secret_text(once) == once


# ═════════════════════════════════════════════════════════════════════════════
# 2. LLM client hardening
# ═════════════════════════════════════════════════════════════════════════════


class _Resp:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class TestGeminiRestAuth:
    def test_api_key_sent_in_header_never_in_url(self, monkeypatch):
        captured: dict = {}

        def fake_post(url, headers=None, json=None, timeout=None, **kw):
            captured.update(url=url, headers=headers or {}, json=json)
            return _Resp({"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]})

        monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyTEST_ONLY_KEY")
        monkeypatch.setattr(llm_mod.requests, "post", fake_post)
        res = llm_mod._call_gemini_rest_api("prompt")
        assert res.data == {"ok": True}
        assert "key=" not in captured["url"] and "AIzaSyTEST_ONLY_KEY" not in captured["url"]
        assert captured["headers"]["x-goog-api-key"] == "AIzaSyTEST_ONLY_KEY"

    def test_chain_errors_are_sanitized(self, monkeypatch):
        def agy_fail(prompt, model, schema_path=None, timeout_sec=0):
            raise RuntimeError(f"agy({model}) exit 1: Authorization: Bearer AGYSECRET")

        def rest_fail(prompt, timeout_sec=0):
            raise RuntimeError("403 for url https://g.example/v1?key=RESTSECRET")

        monkeypatch.setattr(llm_mod, "_call_agy", agy_fail)
        monkeypatch.setattr(llm_mod, "_call_gemini_rest_api", rest_fail)
        monkeypatch.setenv("GEMINI_API_KEY", "set")
        res, errors = llm_mod.call_gemini_json("p", primary_model="m1", secondary_model="m2")
        assert res is None and len(errors) == 4  # agy×2 + REST + claude (disabled)
        joined = " | ".join(errors)
        assert "AGYSECRET" not in joined and "RESTSECRET" not in joined
        assert joined.count(REDACTED) == 3


class TestClaudeFallbackOptIn:
    @pytest.mark.parametrize("value", [None, "", "false", "0", "yes", "TRUE-ish"])
    def test_disabled_unless_explicitly_true(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("ALLOW_CLAUDE_FALLBACK", raising=False)
        else:
            monkeypatch.setenv("ALLOW_CLAUDE_FALLBACK", value)
        monkeypatch.setattr(llm_mod, "_find_bin", lambda *a, **k: pytest.fail("must not even look for the claude binary"))
        with pytest.raises(RuntimeError, match="disabled"):
            llm_mod._call_claude_emergency_fallback("p")

    def test_enabled_fallback_runs_isolated_without_tools(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ALLOW_CLAUDE_FALLBACK", "true")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:LEAKME")
        monkeypatch.setattr(llm_mod, "_find_bin", lambda *a, **k: "/fake/claude")
        seen: dict = {}

        def fake_run(cmd, cwd=None, env=None, **kw):
            seen.update(cmd=cmd, cwd=cwd, env=env)
            return SimpleNamespace(returncode=0, stdout=json.dumps({"result": '{"x": 1}'}), stderr="")

        monkeypatch.setattr(llm_mod.subprocess, "run", fake_run)
        res = llm_mod._call_claude_emergency_fallback("p")
        assert res.data == {"x": 1}
        i = seen["cmd"].index("--tools")
        assert seen["cmd"][i + 1] == ""
        assert Path(seen["cwd"]).name.startswith("apt-claude-") and not Path(seen["cwd"]).exists()  # temp dir cleaned up
        assert "TELEGRAM_BOT_TOKEN" not in seen["env"]


class TestAgySubprocessIsolation:
    def _install(self, monkeypatch, returncode=0, stdout=None, stderr=""):
        seen: dict = {}

        def fake_run(cmd, cwd=None, env=None, **kw):
            seen.update(cmd=cmd, cwd=cwd, env=env)
            out = stdout if stdout is not None else json.dumps({"status": "SUCCESS", "response": '{"a": 1}'})
            return SimpleNamespace(returncode=returncode, stdout=out, stderr=stderr)

        monkeypatch.setattr(llm_mod, "_find_bin", lambda *a, **k: "/fake/agy")
        monkeypatch.setattr(llm_mod.subprocess, "run", fake_run)
        return seen

    def test_runs_sandboxed_in_empty_tmpdir_with_minimal_env(self, monkeypatch):
        for k, v in {"GEMINI_API_KEY": "G-SECRET", "TELEGRAM_BOT_TOKEN": "1:T-SECRET", "X_BEARER_TOKEN": "X-SECRET",
                     "AWS_SECRET_ACCESS_KEY": "A-SECRET"}.items():
            monkeypatch.setenv(k, v)
        seen = self._install(monkeypatch)
        res = llm_mod._call_agy("hello", model="gemini-test")
        assert res.data == {"a": 1} and res.provider == "agy:gemini-test"
        assert "--sandbox" in seen["cmd"]
        cwd = Path(seen["cwd"])
        assert cwd.name.startswith("apt-llm-") and cwd != Path.cwd() and not cwd.exists()
        assert set(seen["env"]) <= {"HOME", "PATH", "LANG", "LC_ALL", "TMPDIR"}
        assert not any("SECRET" in v for v in seen["env"].values())

    def test_nonzero_exit_error_is_sanitized(self, monkeypatch):
        self._install(monkeypatch, returncode=2, stdout="", stderr="fetch failed: https://h/x?key=STDERRSECRET")
        with pytest.raises(RuntimeError) as ei:
            llm_mod._call_agy("hello", model="m")
        assert "STDERRSECRET" not in str(ei.value) and REDACTED in str(ei.value)

    def test_minimal_env_has_no_secrets(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "LEAK")
        env = llm_mod._minimal_clean_env()
        assert "GEMINI_API_KEY" not in env and "LEAK" not in env.values()
        assert env["HOME"] and "/usr/bin" in env["PATH"]
