from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import os
import shutil
import subprocess

from ..ai.llm_client import sanitize_secret_text
from ..config import ROOT_DIR
from ..db import Database
from ..web import app as web_app

DOCS_DIR = ROOT_DIR / "docs"
STATIC_INDEX = ROOT_DIR / "src" / "web" / "static" / "index.html"
DEFAULT_PUBLIC_URL = "https://ysh096.github.io/isa-paper-trader/"


def get_public_dashboard_url() -> str:
    return os.getenv("DASHBOARD_PUBLIC_URL", DEFAULT_PUBLIC_URL).strip() or DEFAULT_PUBLIC_URL


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def export_static_dashboard(db: Database | None = None, docs_dir: Path | None = None) -> Path:
    """
    FastAPI 엔드포인트와 100% 동일한 JSON 스냅샷 + index.html을 docs/에 생성해
    GitHub Pages에서 정적으로 바로 열람할 수 있게 한다.
    (실자산/.env/로컬 DB 파일은 절대 포함하지 않는다.)
    """
    docs_dir = docs_dir or DOCS_DIR
    api_dir = docs_dir / "api"
    docs_dir.mkdir(parents=True, exist_ok=True)
    if api_dir.exists():
        shutil.rmtree(api_dir)
    (docs_dir / ".nojekyll").write_text("", encoding="utf-8")
    shutil.copy2(STATIC_INDEX, docs_dir / "index.html")

    orig_get_db = web_app.get_db
    if db is not None:
        web_app.get_db = lambda: db  # type: ignore[assignment]

    try:
        summary = web_app.api_summary()
        nav = web_app.api_nav()
        trades = web_app.api_trades()
        decisions = web_app.api_decisions()
        lessons = web_app.api_lessons()
        reports_list = web_app.api_reports()

        _write_json(api_dir / "summary.json", summary)
        _write_json(api_dir / "nav.json", nav)
        _write_json(api_dir / "trades.json", trades)
        _write_json(api_dir / "decisions.json", decisions)
        _write_json(api_dir / "lessons.json", lessons)
        _write_json(api_dir / "reports.json", reports_list)

        # facts / investors / leaders (latest + 최대 180일 날짜별 + chosen date 포함해 404 방지)
        for name, fn in (
            ("facts", web_app.api_facts),
            ("investors", web_app.api_investors),
            ("leaders", web_app.api_leaders),
        ):
            latest = fn(date_=None)
            _write_json(api_dir / name / "latest.json", latest)
            dates_to_export = list(dict.fromkeys((latest.get("available_dates") or [])[:180]))
            chosen = latest.get("date")
            if chosen and chosen not in dates_to_export:
                dates_to_export.append(chosen)
            for dt in dates_to_export:
                _write_json(api_dir / name / f"{dt}.json", fn(date_=dt))

        # 일일 마크다운 리포트 JSON (app.py는 "dates" 키 반환)
        report_dates = reports_list.get("dates") or [
            r["date"] for r in (reports_list.get("items") or []) if isinstance(r, dict) and r.get("date")
        ]
        for dt in report_dates[:180]:
            try:
                _write_json(api_dir / "reports" / f"{dt}.json", web_app.api_report_detail(dt))
            except Exception:
                continue
    finally:
        web_app.get_db = orig_get_db  # type: ignore[assignment]

    return docs_dir


def publish_to_github_pages(
    label: str = "snapshot",
    db: Database | None = None,
    push: bool = True,
) -> tuple[bool, str]:
    """
    docs/ 정적 대시보드를 export하고 안전하게 origin main으로 푸시한다.
    보안 가드:
    - 현재 브랜치가 main이 아니면 푸시 거부
    - 정확한 경로(docs/index.html, docs/.nojekyll, docs/api)만 스테이징
    - origin/main..HEAD에 docs/ 외 파일이 섞여 있으면 푸시 거부 (미완성 코드/비밀 유출 원천 차단)
    """
    try:
        export_static_dashboard(db=db)
        if not push:
            return True, "exported locally (push=False)"

        git_env = os.environ.copy()
        git_env["GIT_TERMINAL_PROMPT"] = "0"

        rem = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=10,
            env=git_env,
        )
        if rem.returncode != 0:
            return False, "git origin remote 미설정"

        br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=10,
            env=git_env,
        )
        if br.stdout.strip() != "main":
            return False, f"pages push skipped: not on main branch ({br.stdout.strip()})"

        subprocess.run(
            ["git", "add", "-A", "--", "docs/index.html", "docs/.nojekyll", "docs/api"],
            cwd=ROOT_DIR,
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
            env=git_env,
        )
        diff = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "--", "docs/index.html", "docs/.nojekyll", "docs/api"],
            cwd=ROOT_DIR,
            capture_output=True,
            timeout=10,
            env=git_env,
        )
        if diff.returncode != 0:
            subprocess.run(
                ["git", "commit", "-m", f"chore(pages): update dashboard {label}", "--", "docs/index.html", "docs/.nojekyll", "docs/api"],
                cwd=ROOT_DIR,
                check=True,
                capture_output=True,
                text=True,
                timeout=20,
                env=git_env,
            )

        # origin/main 대비 푸시될 커밋이 오직 docs/만 건드리는지 검증
        unpushed = subprocess.run(
            ["git", "diff", "--name-only", "origin/main..HEAD"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=10,
            env=git_env,
        )
        if unpushed.returncode == 0:
            changed = [line.strip() for line in unpushed.stdout.splitlines() if line.strip()]
            if not changed:
                return True, f"no changes ({get_public_dashboard_url()})"
            non_docs = [p for p in changed if not p.startswith("docs/")]
            if non_docs:
                return False, f"refused push: non-docs commits pending on main ({non_docs[:3]})"

        push_proc = subprocess.run(
            ["git", "push", "origin", "main"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=45,
            env=git_env,
        )
        if push_proc.returncode != 0:
            return False, sanitize_secret_text(f"git push failed: {(push_proc.stderr or push_proc.stdout)[:200]}")
        return True, f"published ({get_public_dashboard_url()})"
    except Exception as exc:
        return False, sanitize_secret_text(f"pages publish error: {exc}")
