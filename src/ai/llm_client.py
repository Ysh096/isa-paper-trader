from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
import json
import os
import re
import shutil
import subprocess
import tempfile

import requests

_SECRET_PATTERNS = [
    (re.compile(r"([?&]key=)[^&\s\"']+"), r"\1***REDACTED***"),
    (re.compile(r"(bot\d+:)[\w-]+"), r"\1***REDACTED***"),
    (re.compile(r"(Bearer\s+)[^\s\"']+"), r"\1***REDACTED***"),
    (re.compile(r"(x-goog-api-key[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+", re.I), r"\1***REDACTED***"),
]


def sanitize_secret_text(text: str | None) -> str:
    if not text:
        return ""
    out = str(text)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


@dataclass
class LLMResult:
    data: dict[str, Any]
    provider: str
    duration_seconds: float | None = None


def _strip_json_fences(text: str) -> str:
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", t, re.S)
    if m:
        return m.group(1).strip()
    start = t.find("{")
    end = t.rfind("}")
    if start != -1 and end != -1 and end > start:
        return t[start : end + 1]
    return t


def _parse_json_strict(text: str) -> dict[str, Any]:
    cleaned = _strip_json_fences(text)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response is not a JSON object")
    return parsed


def _find_bin(name: str, extra_paths: list[str]) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for p in extra_paths:
        if Path(p).is_file():
            return p
    return None


def _minimal_clean_env() -> dict[str, str]:
    """프롬프트 인젝션 방어: .env 비밀키를 제외한 최소 환경변수만 하위 CLI에 전달."""
    home = str(Path.home())
    env: dict[str, str] = {
        "HOME": home,
        "PATH": f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
    }
    if os.environ.get("TMPDIR"):
        env["TMPDIR"] = os.environ["TMPDIR"]
    return env


def _call_agy(
    prompt: str,
    model: str,
    schema_path: Path | None = None,
    timeout_sec: int = 180,
) -> LLMResult:
    agy_bin = _find_bin("agy", [str(Path.home() / ".local" / "bin" / "agy"), "/usr/local/bin/agy"])
    if not agy_bin:
        raise FileNotFoundError("agy CLI not found")

    cmd = [
        agy_bin,
        "--model",
        model,
        "--sandbox",
        "--output-format",
        "json",
        "--disable-slash-commands",
        "--print-timeout",
        f"{timeout_sec}s",
    ]
    if schema_path and schema_path.exists():
        cmd.extend(["--json-schema", str(schema_path)])
    cmd.append(f"--print={prompt}")

    # 빈 임시 디렉토리 + 최소 환경변수로 격리 실행 (.env 접근 차단)
    with tempfile.TemporaryDirectory(prefix="apt-llm-") as tmpdir:
        proc = subprocess.run(
            cmd,
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=timeout_sec + 30,
            env=_minimal_clean_env(),
        )
    if proc.returncode != 0:
        raise RuntimeError(sanitize_secret_text(f"agy({model}) exit {proc.returncode}: {(proc.stderr or proc.stdout)[:400]}"))

    envelope = json.loads(proc.stdout.strip())
    if envelope.get("status") not in (None, "SUCCESS"):
        raise RuntimeError(f"agy({model}) status={envelope.get('status')}")
    raw_resp = envelope.get("response", "")
    data = _parse_json_strict(raw_resp)
    return LLMResult(
        data=data,
        provider=f"agy:{model}",
        duration_seconds=envelope.get("duration_seconds"),
    )


def _call_gemini_rest_api(prompt: str, timeout_sec: int = 120) -> LLMResult:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not set")
    model = os.getenv("GEMINI_API_MODEL", "gemini-2.5-pro")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    resp = requests.post(
        url,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        json=body,
        timeout=timeout_sec,
    )
    resp.raise_for_status()
    cand = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    return LLMResult(data=_parse_json_strict(cand), provider=f"gemini-api:{model}")


def _call_claude_emergency_fallback(prompt: str, timeout_sec: int = 180) -> LLMResult:
    """
    기본 Gemini 모델 우선 사용; 모든 Gemini 경로 실패 시에만 예비 폴백 호출.
    프롬프트 인젝션 방어를 위해 빈 임시 디렉토리 + 최소 env + 도구 비활성화(--tools "")로 격리 실행한다.
    """
    if os.getenv("ALLOW_CLAUDE_FALLBACK", "false").lower() != "true":
        raise RuntimeError("Claude fallback disabled (set ALLOW_CLAUDE_FALLBACK=true in .env to enable)")
    claude_bin = _find_bin("claude", ["/opt/homebrew/bin/claude", "/usr/local/bin/claude"])
    if not claude_bin:
        raise FileNotFoundError("claude CLI not found")

    with tempfile.TemporaryDirectory(prefix="apt-claude-") as tmpdir:
        proc = subprocess.run(
            [claude_bin, "--print", "--output-format", "json", "--tools", "", prompt],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=_minimal_clean_env(),
        )
    if proc.returncode != 0:
        raise RuntimeError(sanitize_secret_text(f"claude fallback exit {proc.returncode}: {(proc.stderr or proc.stdout)[:400]}"))

    raw = proc.stdout.strip()
    try:
        env_json = json.loads(raw)
        content = env_json.get("result") or env_json.get("response") or raw
        data = _parse_json_strict(content if isinstance(content, str) else json.dumps(content))
    except Exception:
        data = _parse_json_strict(raw)
    return LLMResult(data=data, provider="FALLBACK_CLAUDE_CLI")


def call_gemini_json(
    prompt: str,
    schema_path: Path | None = None,
    primary_model: str = "gemini-4-neon-high",
    secondary_model: str = "gemini-4-carbon-high",
    timeout_sec: int = 180,
) -> tuple[LLMResult | None, list[str]]:
    """
    Gemini 우선 호출 체인:
    1) agy CLI (primary Gemini model, --sandbox 격리)
    2) agy CLI (secondary Gemini model, --sandbox 격리)
    3) Gemini REST API (GEMINI_API_KEY 설정 시, header 인증)
    4) 최후 비상 폴백: claude CLI (ALLOW_CLAUDE_FALLBACK=true이고 모든 Gemini 실패 시에만)
    """
    errors: list[str] = []

    for model in (primary_model, secondary_model):
        try:
            return _call_agy(prompt, model=model, schema_path=schema_path, timeout_sec=timeout_sec), errors
        except Exception as exc:
            errors.append(sanitize_secret_text(f"agy:{model} failed -> {exc}"))

    if os.getenv("GEMINI_API_KEY", "").strip():
        try:
            return _call_gemini_rest_api(prompt, timeout_sec=timeout_sec), errors
        except Exception as exc:
            errors.append(sanitize_secret_text(f"gemini-api failed -> {exc}"))

    try:
        return _call_claude_emergency_fallback(prompt, timeout_sec=timeout_sec), errors
    except Exception as exc:
        errors.append(sanitize_secret_text(f"claude-fallback failed -> {exc}"))

    return None, errors
