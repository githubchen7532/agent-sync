"""Conflict-free Git synchronization for ~/.local/share/agent-sync/events."""
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
from typing import Optional, Tuple


def _git_bin() -> str:
    return shutil.which("git") or ("git" if os.name == "nt" else "/usr/bin/git")


def _popen_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _run_git(repo: Path, *args: str, timeout: int = 45) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env["LC_MESSAGES"] = "C"
    return subprocess.run(
        [_git_bin(), "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        **_popen_kwargs(),
    )


def ensure_repo(events_dir: Path):
    events_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (events_dir / ".git").exists():
        subprocess.run(
            [_git_bin(), "init", "-b", "main", str(events_dir)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_popen_kwargs(),
        )
    name_check = _run_git(events_dir, "config", "user.name")
    if name_check.returncode != 0 or not name_check.stdout.strip():
        _run_git(events_dir, "config", "user.name", "agent-sync")
    email_check = _run_git(events_dir, "config", "user.email")
    if email_check.returncode != 0 or not email_check.stdout.strip():
        _run_git(events_dir, "config", "user.email", "agent-sync@local")
    gitignore = events_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("*.tmp\n.DS_Store\n", encoding="utf-8")


def get_remote_url(events_dir: Path) -> Optional[str]:
    if not (events_dir / ".git").exists():
        return None
    res = _run_git(events_dir, "remote", "get-url", "origin")
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None


def set_remote(events_dir: Path, url: str) -> Tuple[bool, str]:
    ensure_repo(events_dir)
    if get_remote_url(events_dir):
        res = _run_git(events_dir, "remote", "set-url", "origin", url)
    else:
        res = _run_git(events_dir, "remote", "add", "origin", url)
    if res.returncode != 0:
        return False, (res.stderr or res.stdout).strip()
    return True, url


def sync_git(events_dir: Path, device_id: str) -> Tuple[bool, str]:
    """Commit local device appends, pull remote devices' logs, and push."""
    ensure_repo(events_dir)
    remote = get_remote_url(events_dir)

    status = _run_git(events_dir, "status", "--porcelain")
    if status.returncode == 0 and status.stdout.strip():
        _run_git(events_dir, "add", "-A")
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        commit = _run_git(events_dir, "commit", "-m", f"sync({device_id}): {ts}")
        if commit.returncode != 0 and "nothing to commit" not in (commit.stdout + commit.stderr):
            return False, f"commit failed: {(commit.stderr or commit.stdout).strip()}"

    if not remote:
        return True, "local-only (no git remote configured)"

    fetch = _run_git(events_dir, "fetch", "origin", "main")
    if fetch.returncode == 0:
        has_head = _run_git(events_dir, "rev-parse", "--verify", "HEAD").returncode == 0
        if has_head:
            pull = _run_git(events_dir, "rebase", "-X", "theirs", "origin/main")
            if pull.returncode != 0:
                _run_git(events_dir, "rebase", "--abort")
                merge = _run_git(events_dir, "merge", "--no-edit", "-X", "ours", "origin/main")
                if merge.returncode != 0:
                    _run_git(events_dir, "merge", "--abort")
                    return False, f"rebase/merge failed: {(pull.stderr or pull.stdout).strip()}"
        else:
            _run_git(events_dir, "checkout", "-B", "main", "origin/main")
    else:
        err = (fetch.stderr or fetch.stdout).strip()
        if "couldn't find remote ref" not in err.lower() and "does not exist" not in err.lower():
            return False, f"fetch failed: {err}"

    if _run_git(events_dir, "rev-parse", "--verify", "HEAD").returncode == 0:
        push = _run_git(events_dir, "push", "-u", "origin", "main")
        if push.returncode != 0:
            return False, f"push failed: {(push.stderr or push.stdout).strip()}"

    return True, "synced"
