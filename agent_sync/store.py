"""Conflict-free per-device JSONL event log + SQLite FTS5 + Obsidian Vault + Thread Handoff projections."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .git_sync import _git_bin, _popen_kwargs
from .parsers import RawMessage, is_claude_noise_text
from .redactor import redact_text
from .stitcher import (
    load_agy_custom_titles,
    load_claude_custom_titles,
    load_codex_index_titles,
    sync_codex_thread_name,
)
from .threads import Thread, ThreadError, ThreadStore, extract_thread_tag

HOME = Path.home().resolve()
DATA_DIR = HOME / ".local/share/agent-sync"
EVENTS_DIR = DATA_DIR / "events"
DB_PATH = DATA_DIR / "index.db"
MAX_TEXT_CHARS = 4000
MAX_WEB_SHARE_CHARS = 16000
MAX_LIVE_EVENTS = 30
MAX_LATEST_EVENTS = 20
MAX_LIVE_ITEM_CHARS = 1200
MAJOR_THREAD_MIN_MSGS = 30

EXCLUDED_PROJECT_DIRS = {
    HOME,
    Path("/"),
    Path("/tmp"),
    Path("/var"),
    Path("/etc"),
    Path("/usr"),
    Path("/opt"),
}

NOISE_HOME_TOPDIRS = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".config",
    ".local",
    ".claude",
    ".codex",
    ".gemini",
    ".cache",
    ".claude-guard",
    ".npm",
    ".cargo",
    ".rustup",
    ".vscode",
    "下载",
    "音乐",
    "桌面",
    "文档",
    "图片",
    "视频",
    "模板",
    "公共",
    "Downloads",
    "Music",
    "Desktop",
    "Documents",
    "Pictures",
    "Videos",
    "snap",
    "claude-merge-backups",
}

GIT_URL_RE = re.compile(
    r"^(?:git@([^:]+):|https?://(?:[^@]+@)?([^/]+)/|ssh://(?:[^@]+@)?([^/:]+)(?::\d+)?/)(.+?)(?:\.git)?/?$"
)
HOME_PATH_EXTRACT_RE = re.compile(
    r"(?:/home/[^/\s\"'`<>|()]+|~/)/?([^\s\"'`<>|():,;]+)"
)
HANDOFF_RECAP_LINE_RE = re.compile(
    r"^\s*[-*•]\s*`?\[(?:\d{4}-)?\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?\]`?.*$"
)
HANDOFF_RECAP_HEADER_RE = re.compile(
    r"^\s*(?:#{1,4}\s*|\*{1,2})?(?:最近(?:聊天|对话|交互|同步)?记录|历史(?:聊天|对话)记录|Recent\s+(?:Turns|Messages|Conversation))[:：]?\*{0,2}\s*$",
    re.IGNORECASE,
)


def filter_handoff_recap_for_storage(text: str) -> Tuple[Optional[str], Optional[str]]:
    """Detect assistant handoff-recap replies (carrying `〔thread: t-...〕` + >=2 timestamped
    recap bullets). Returns ``(text_to_store_or_None, extracted_thread_id)``.

    - Pure handoff recap replies (no code blocks) return ``(None, tid)`` so the session
      still auto-binds to ``tid`` without polluting remote JSONL logs, Obsidian threads,
      or future handoff context with duplicated history.
    - Mixed replies containing real code/work strip only the recap bullet block and keep
      the substantive work.
    """
    tid = extract_thread_tag(text)
    if not tid:
        return text, None
    lines = text.splitlines()
    recap_indices = {i for i, ln in enumerate(lines) if HANDOFF_RECAP_LINE_RE.match(ln)}
    if len(recap_indices) < 2:
        return text, tid
    if "```" not in text:
        return None, tid

    kept: List[str] = []
    for i, ln in enumerate(lines):
        if i in recap_indices:
            continue
        if HANDOFF_RECAP_HEADER_RE.match(ln):
            continue
        kept.append(ln)
    stripped = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return (stripped or None), tid


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _parse_utc_to_local(ts: str) -> Optional[datetime]:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_local_tz())
    except ValueError:
        return None


def format_local_iso(ts: str) -> str:
    """Format UTC ISO timestamp into Obsidian Date & time YAML value: `YYYY-MM-DDTHH:MM:SS`."""
    dt = _parse_utc_to_local(ts)
    if dt is None:
        return ts
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def format_local_display(ts: str) -> str:
    """Format UTC ISO timestamp into readable local timestamp: `YYYY-MM-DD HH:MM:SS`."""
    dt = _parse_utc_to_local(ts)
    if dt is None:
        return ts
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def format_local_date(ts: str, fallback: str = "unknown-date") -> str:
    """Format UTC ISO timestamp into local date `YYYY-MM-DD`."""
    dt = _parse_utc_to_local(ts)
    if dt is None:
        return ts[:10] if isinstance(ts, str) and len(ts) >= 10 else fallback
    return dt.strftime("%Y-%m-%d")


def format_local_month(ts: str, fallback: str = "unknown") -> str:
    """Format UTC ISO timestamp into local month `YYYY-MM`."""
    dt = _parse_utc_to_local(ts)
    if dt is None:
        return ts[:7] if isinstance(ts, str) and len(ts) >= 7 else fallback
    return dt.strftime("%Y-%m")


def format_local_now() -> str:
    """Format current local wall-clock time with UTC offset, e.g. `2026-12-01 03:10 (UTC+08:00)`."""
    dt = datetime.now().astimezone()
    off = dt.strftime("%z")
    tz_label = f"UTC{off[:3]}:{off[3:]}" if len(off) == 5 else (dt.tzname() or "local")
    return f"{dt.strftime('%Y-%m-%d %H:%M')} ({tz_label})"


def get_device_id() -> str:
    override = os.environ.get("AGENT_SYNC_DEVICE")
    raw = override or socket.gethostname() or "linux"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
    return cleaned or "device"


def project_slug(project_key: str) -> str:
    raw = project_key
    if raw.startswith("git:"):
        raw = raw[4:]
    elif raw.startswith("dir:"):
        raw = raw[4:]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "__", raw).strip("_")
    return slug[:96] or "global"


def _is_valid_project_dir(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_dir() or resolved in EXCLUDED_PROJECT_DIRS or resolved.parent == resolved:
        return False
    if resolved in HOME.parents:
        return False
    for forbidden in NOISE_HOME_TOPDIRS:
        fdir = HOME / forbidden
        if resolved == fdir or resolved.is_relative_to(fdir):
            return False
    return True


def _format_workspace_display(path_str: str) -> str:
    try:
        resolved = Path(path_str).expanduser().resolve()
    except OSError:
        return path_str
    try:
        rel = resolved.relative_to(HOME)
        return f"~/{rel.as_posix()}" if str(rel) != "." else "~"
    except ValueError:
        return str(resolved)


def _git_toplevel_cached(path: Path, cache: Dict[str, Optional[str]]) -> Optional[str]:
    key = str(path)
    if key in cache:
        return cache[key]
    git_cmd = _git_bin()
    res = subprocess.run(
        [git_cmd, "-C", key, "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        **_popen_kwargs(),
    )
    out = str(Path(res.stdout.strip()).resolve()) if res.returncode == 0 and res.stdout.strip() else None
    cache[key] = out
    return out


def canonical_project_key(cwd: Optional[str]) -> Tuple[str, Optional[str]]:
    """Return (project_key, valid_local_project_path_or_None)."""
    if not cwd:
        return "global", None
    p = Path(cwd).expanduser()
    if not _is_valid_project_dir(p):
        return "global", None
    resolved = p.resolve()
    git_cmd = _git_bin()
    res = subprocess.run(
        [git_cmd, "-C", str(resolved), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        **_popen_kwargs(),
    )
    project_root = Path(res.stdout.strip()).resolve() if res.returncode == 0 and res.stdout.strip() else resolved
    if not _is_valid_project_dir(project_root):
        return "global", None

    rem = subprocess.run(
        [git_cmd, "-C", str(project_root), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        **_popen_kwargs(),
    )
    if rem.returncode == 0 and rem.stdout.strip():
        m = GIT_URL_RE.match(rem.stdout.strip())
        if m:
            host = (m.group(1) or m.group(2) or m.group(3) or "").lower()
            repo_path = m.group(4).strip("/")
            return f"git:{host}/{repo_path}", str(project_root)
    return f"dir:{project_root.name}", str(project_root)


def make_event_id(device: str, agent: str, session_id: str, line_no: int, ts: str, role: str, text: str) -> str:
    h = hashlib.sha256()
    h.update(f"{device}|{agent}|{session_id}|{line_no}|{ts}|{role}|".encode("utf-8"))
    h.update(text[:256].encode("utf-8", errors="replace"))
    return h.hexdigest()[:24]


def make_web_share_event_id(agent: str, session_id: str, turn_index: int, role: str, text: str) -> str:
    """Deterministic, device- and timestamp-independent event ID for web share imports."""
    h = hashlib.sha256()
    text_digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    h.update(f"webshare|{agent}|{session_id}|{turn_index}|{role}|{text_digest}".encode("utf-8"))
    return h.hexdigest()[:24]


def _atomic_write(target: Path, content: str):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp"
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def _ensure_symlink(link_path: Path, target_path: Path):
    """Link target into the Obsidian vault; fall back to file copy on Windows without symlink privileges."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        if target_path.is_file():
            try:
                _atomic_write(link_path, target_path.read_text(encoding="utf-8"))
            except OSError:
                pass
        return
    if link_path.is_symlink():
        if os.readlink(link_path) == str(target_path):
            return
        link_path.unlink()
    elif link_path.exists():
        return
    try:
        link_path.symlink_to(target_path)
    except OSError:
        if target_path.is_file():
            _atomic_write(link_path, target_path.read_text(encoding="utf-8"))


def _safe_filename(title: str, max_len: int = 48) -> str:
    safe = re.sub(r'[\\/:*?"<>|\r\n\t#\[\]^|]+', " ", title or "")
    safe = re.sub(r"\s+", " ", safe).strip(" ._-")[:max_len]
    return safe or "untitled"


def _norm_turn_sig(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()[:160]


def deduplicate_thread_rows(rows: List[dict]) -> List[dict]:
    """Remove Claude internal noise, same-session/same-agent fork duplicates, and cross-agent overlap turns."""
    out: List[dict] = []
    seen_exact = set()
    seen_same_agent = set()
    # Track (role, norm_160) -> set of agents that already emitted it
    seen_cross: Dict[Tuple[str, str], Set[str]] = {}
    for r in rows:
        agent = r["agent"]
        text = r["text"]
        if isinstance(agent, str) and agent.startswith("claude") and is_claude_noise_text(text):
            continue
        exact_sig = (agent, r["session_id"], r["ts"], r["role"], text[:200])
        if exact_sig in seen_exact:
            continue
        seen_exact.add(exact_sig)

        norm = _norm_turn_sig(text)
        # Same-agent forked sessions copy identical pre-fork history with exact same (ts, role, text)
        same_agent_sig = (agent, r["ts"], r["role"], norm)
        if same_agent_sig in seen_same_agent:
            continue
        seen_same_agent.add(same_agent_sig)

        cross_key = (r["role"], norm)
        prev_agents = seen_cross.get(cross_key)
        # Skip cross-agent duplicate copy when text is substantive (>= 16 chars)
        if len(norm) >= 16 and prev_agents and agent not in prev_agents:
            continue
        seen_cross.setdefault(cross_key, set()).add(agent)
        out.append(r)
    return out


class SyncStore:
    def __init__(self, data_dir: Path = DATA_DIR, device_id: Optional[str] = None):
        self.data_dir = Path(data_dir)
        self.events_dir = self.data_dir / "events"
        self.memory_dir = self.events_dir / "memory"
        self.threads_dir = self.events_dir / "threads"
        self.ignored_sessions_path = self.events_dir / "ignored_sessions.json"
        self.vault_dir = self.data_dir / "vault"
        self.latest_context_path = self.data_dir / "latest-context.md"
        self.db_path = self.data_dir / "index.db"
        self.device_id = device_id or get_device_id()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.events_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.memory_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.threads_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.vault_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.threads = ThreadStore(self.threads_dir, device_id=self.device_id)
        self._git_root_cache: Dict[str, Optional[str]] = {}
        self._init_vault_skeleton()
        self.conn = sqlite3.connect(str(self.db_path), timeout=15)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self):
        self.conn.close()

    def _init_vault_skeleton(self):
        global_mem = self.memory_dir / "global/MEMORY.md"
        if not global_mem.exists():
            global_mem.parent.mkdir(parents=True, exist_ok=True)
            global_mem.write_text(
                "# Global Long-Term Memory\n\n"
                "Record stable cross-project preferences, environment notes, and reusable decisions here.\n",
                encoding="utf-8",
            )
        _ensure_symlink(self.vault_dir / "memory/MEMORY.md", global_mem)
        (self.vault_dir / "threads").mkdir(parents=True, exist_ok=True)
        (self.vault_dir / "sessions").mkdir(parents=True, exist_ok=True)
        base_file = self.vault_dir / "会话看板.base"
        if not base_file.exists():
            base_file.write_text(
                "properties:\n"
                "  note.title:\n    displayName: 标题\n"
                "  note.agents:\n    displayName: 跨越 Agent\n"
                "  note.agent:\n    displayName: Agent\n"
                "  note.sessions_count:\n    displayName: 合并场次\n"
                "  note.workspaces:\n    displayName: 涉及工作空间\n"
                "  note.messages:\n    displayName: 消息数\n"
                "  note.updated_at:\n    displayName: 最近更新\n"
                "  note.started_at:\n    displayName: 开始时间\n"
                "  note.thread:\n    displayName: 所属长期主题\n"
                "  note.parent_thread:\n    displayName: 分叉自父主题\n"
                "  note.child_threads:\n    displayName: 衍生分支\n"
                "  note.forked_from:\n    displayName: 原分支来源\n\n"
                "views:\n"
                "  - type: table\n"
                "    name: 长期主题\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("threads")\n'
                "    order:\n      - file.name\n      - agents\n      - sessions_count\n      - workspaces\n      - messages\n      - updated_at\n      - parent_thread\n"
                "    sort:\n      - property: updated_at\n        direction: DESC\n\n"
                "  - type: table\n"
                "    name: 全部会话（按时间）\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("sessions")\n'
                "    order:\n      - file.name\n      - agent\n      - workspaces\n      - messages\n      - updated_at\n      - thread\n"
                "    sort:\n      - property: updated_at\n        direction: DESC\n\n"
                "  - type: table\n"
                "    name: 按 Agent 分组\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("sessions")\n'
                "    groupBy:\n      property: agent\n      direction: ASC\n"
                "    order:\n      - file.name\n      - workspaces\n      - messages\n      - updated_at\n      - thread\n"
                "    sort:\n      - property: updated_at\n        direction: DESC\n\n"
                "  - type: table\n"
                "    name: 跨 Agent 联动主题\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("threads")\n'
                "        - sessions_count >= 2\n"
                "    order:\n      - file.name\n      - agents\n      - sessions_count\n      - workspaces\n      - messages\n      - updated_at\n"
                "    sort:\n      - property: updated_at\n        direction: DESC\n\n"
                "  - type: table\n"
                "    name: 重磅项目（按消息数）\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("threads")\n'
                "    order:\n      - file.name\n      - messages\n      - agents\n      - workspaces\n      - started_at\n      - updated_at\n"
                "    sort:\n      - property: messages\n        direction: DESC\n\n"
                "  - type: table\n"
                "    name: 分支族谱\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("threads")\n'
                "        - or:\n            - parent_thread != null\n            - child_threads != null\n"
                "    order:\n      - file.name\n      - parent_thread\n      - child_threads\n      - workspaces\n      - messages\n      - updated_at\n"
                "    sort:\n      - property: updated_at\n        direction: DESC\n\n"
                "  - type: table\n"
                "    name: AGY 手改名会话\n"
                "    filters:\n      and:\n"
                '        - file.inFolder("sessions/antigravity")\n'
                "    order:\n      - file.name\n      - workspaces\n      - messages\n      - updated_at\n      - thread\n"
                "    sort:\n      - property: updated_at\n        direction: DESC\n",
                encoding="utf-8",
            )

    def _init_schema(self):
        self.conn.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                ts TEXT NOT NULL,
                device TEXT NOT NULL,
                agent TEXT NOT NULL,
                session_id TEXT NOT NULL,
                project_key TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_project_ts ON events(project_key, ts);
            CREATE INDEX IF NOT EXISTS idx_events_session_ts ON events(agent, session_id, ts);
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

            CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
                event_id UNINDEXED,
                project_key,
                agent,
                device,
                role,
                text
            );

            CREATE TABLE IF NOT EXISTS cursors (
                file_path TEXT PRIMARY KEY,
                inode INTEGER NOT NULL,
                offset INTEGER NOT NULL,
                line_no INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS session_workspaces (
                agent TEXT NOT NULL,
                session_id TEXT NOT NULL,
                cwd TEXT NOT NULL,
                PRIMARY KEY (agent, session_id)
            );

            CREATE TABLE IF NOT EXISTS project_registry (
                project_key TEXT NOT NULL,
                local_path TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (project_key, local_path)
            );
            """
        )
        self.conn.commit()

    def get_cursor(self, path: Path) -> Tuple[int, int]:
        try:
            inode = path.stat().st_ino
        except OSError:
            return 0, 0
        row = self.conn.execute(
            "SELECT inode, offset, line_no FROM cursors WHERE file_path = ?",
            (str(path),),
        ).fetchone()
        if row is None or row["inode"] != inode:
            return 0, 0
        return int(row["offset"]), int(row["line_no"])

    def set_cursor(self, path: Path, offset: int, line_no: int):
        try:
            inode = path.stat().st_ino
        except OSError:
            return
        self.conn.execute(
            """
            INSERT INTO cursors(file_path, inode, offset, line_no)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                inode = excluded.inode,
                offset = excluded.offset,
                line_no = excluded.line_no
            """,
            (str(path), inode, offset, line_no),
        )
        self.conn.commit()

    def load_session_cwds(self) -> Dict[str, str]:
        rows = self.conn.execute("SELECT session_id, cwd FROM session_workspaces").fetchall()
        return {row["session_id"]: row["cwd"] for row in rows}

    def save_session_cwd(self, agent: str, session_id: str, cwd: str):
        self.conn.execute(
            """
            INSERT INTO session_workspaces(agent, session_id, cwd)
            VALUES (?, ?, ?)
            ON CONFLICT(agent, session_id) DO UPDATE SET cwd = excluded.cwd
            """,
            (agent, session_id, cwd),
        )
        self.conn.commit()

    def register_project(self, project_key: str, local_path: str):
        if project_key == "global":
            return
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            """
            INSERT INTO project_registry(project_key, local_path, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(project_key, local_path) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (project_key, local_path, now),
        )
        self.conn.commit()

    def _insert_event_row(self, event: dict) -> bool:
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO events(event_id, ts, device, agent, session_id, project_key, role, text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event["event_id"],
                event["ts"],
                event["device"],
                event["agent"],
                event["session_id"],
                event["project_key"],
                event["role"],
                event["text"],
            ),
        )
        if cur.rowcount > 0:
            self.conn.execute(
                """
                INSERT INTO events_fts(event_id, project_key, agent, device, role, text)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event["event_id"],
                    event["project_key"],
                    event["agent"],
                    event["device"],
                    event["role"],
                    event["text"],
                ),
            )
            return True
        return False

    def load_ignored_sessions(self) -> Set[Tuple[str, str]]:
        if not self.ignored_sessions_path.is_file():
            return set()
        try:
            data = json.loads(self.ignored_sessions_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        out: Set[Tuple[str, str]] = set()
        if isinstance(data, list):
            for rec in data:
                if isinstance(rec, dict) and rec.get("agent") and rec.get("session_id"):
                    out.add((str(rec["agent"]), str(rec["session_id"])))
        return out

    def add_ignored_sessions(self, pairs: Iterable[Tuple[str, str]]) -> int:
        existing = self.load_ignored_sessions()
        before = len(existing)
        for ag, sid in pairs:
            if ag and sid:
                existing.add((str(ag), str(sid)))
        ordered = [{"agent": a, "session_id": s} for a, s in sorted(existing)]
        _atomic_write(self.ignored_sessions_path, json.dumps(ordered, ensure_ascii=False, indent=2) + "\n")
        return len(existing) - before

    def purge_sessions(self, pairs: Iterable[Tuple[str, str]]) -> dict:
        """Remove specified (agent, session_id) pairs from index, events, threads, and vault,
        and add them to ignored_sessions.json so they are never re-imported.
        Never touches native ~/.claude/ or ~/.codex/ source files.
        """
        target_set = {(str(a), str(s)) for a, s in pairs if a and s}
        if not target_set:
            return {"purged_sessions": 0, "deleted_events": 0, "rewritten_logs": 0, "deleted_vault_notes": 0}

        self.add_ignored_sessions(target_set)

        # 1. Remove from SQLite (events, events_fts, session_workspaces)
        deleted_events = 0
        for ag, sid in target_set:
            eids = [
                r["event_id"]
                for r in self.conn.execute(
                    "SELECT event_id FROM events WHERE agent = ? AND session_id = ?", (ag, sid)
                ).fetchall()
            ]
            if eids:
                deleted_events += len(eids)
                for i in range(0, len(eids), 500):
                    chunk = eids[i : i + 500]
                    qmarks = ",".join("?" for _ in chunk)
                    self.conn.execute(f"DELETE FROM events_fts WHERE event_id IN ({qmarks})", chunk)
                self.conn.execute("DELETE FROM events WHERE agent = ? AND session_id = ?", (ag, sid))
            self.conn.execute("DELETE FROM session_workspaces WHERE agent = ? AND session_id = ?", (ag, sid))
        self.conn.commit()

        # 2. Rewrite device JSONL logs atomically to exclude purged sessions
        rewritten_logs = 0
        for dev_dir in sorted(self.events_dir.iterdir()):
            if not dev_dir.is_dir() or dev_dir.name.startswith(".") or dev_dir.name in ("memory", "threads"):
                continue
            for jsonl in sorted(dev_dir.glob("*.jsonl")):
                try:
                    raw_lines = jsonl.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                kept = []
                removed_any = False
                for ln in raw_lines:
                    if not ln.strip():
                        continue
                    try:
                        ev = json.loads(ln)
                    except ValueError:
                        kept.append(ln)
                        continue
                    if (ev.get("agent"), ev.get("session_id")) in target_set:
                        removed_any = True
                    else:
                        kept.append(ln)
                if removed_any:
                    _atomic_write(jsonl, ("\n".join(kept) + "\n") if kept else "")
                    self.set_cursor(jsonl, jsonl.stat().st_size, len(kept))
                    rewritten_logs += 1

        # 3. Clean up Thread references (delete empty Threads, unlink purged sessions from multi-session ones)
        removed_threads = 0
        removed_thread_ids: Set[str] = set()
        for t in self.threads.list(include_archived=True):
            changed = False
            for ag in list(t.native_sessions.keys()):
                before_entries = t.native_sessions[ag]
                after_entries = [e for e in before_entries if (ag, e.get("id")) not in target_set]
                if len(after_entries) != len(before_entries):
                    changed = True
                    if after_entries:
                        t.native_sessions[ag] = after_entries
                    else:
                        t.native_sessions.pop(ag, None)
            if changed:
                t.links = [lk for lk in t.links if (lk.get("agent"), lk.get("session_id")) not in target_set]
                if t.session_count() == 0:
                    mp = self.threads.meta_path(t.id)
                    if mp.exists():
                        mp.unlink()
                    hdir = self.threads_dir / t.id
                    if hdir.is_dir():
                        shutil.rmtree(hdir, ignore_errors=True)
                    removed_thread_ids.add(t.id)
                    removed_threads += 1
                else:
                    self.threads.save(t, touch=False)

        # 4. Delete purged vault/sessions/<agent>/*.md and emptied vault/threads/*.md notes
        deleted_vault_notes = 0
        for ag, sid in target_set:
            agent_dir = self.vault_dir / "sessions" / ag
            if not agent_dir.is_dir():
                continue
            safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", sid)[:24]
            short_sid = re.sub(r"[^A-Za-z0-9]+", "", sid)[-8:] or safe_sid[:8]
            for md in list(agent_dir.glob("*.md")):
                if f"[{short_sid}].md" in md.name or f"_{safe_sid}.md" in md.name:
                    try:
                        # Double check frontmatter session_id matches to avoid short_sid collisions
                        head = md.read_text(encoding="utf-8", errors="replace")[:500]
                        if f"session_id: {sid}" in head:
                            md.unlink()
                            deleted_vault_notes += 1
                    except OSError:
                        pass

        if removed_thread_ids:
            threads_vdir = self.vault_dir / "threads"
            if threads_vdir.is_dir():
                for md in list(threads_vdir.glob("*.md")):
                    if any(f"[{tid}].md" in md.name for tid in removed_thread_ids):
                        try:
                            md.unlink()
                            deleted_vault_notes += 1
                        except OSError:
                            pass

        return {
            "purged_sessions": len(target_set),
            "deleted_events": deleted_events,
            "rewritten_logs": rewritten_logs,
            "removed_threads": removed_threads,
            "deleted_vault_notes": deleted_vault_notes,
        }

    def append_local_messages(self, messages: List[RawMessage]) -> Tuple[int, List[str], List[Tuple[str, str]]]:
        """Persist redacted local messages to this device's JSONL log and local SQLite."""
        added = 0
        touched_projects: Set[str] = set()
        touched_sessions: Set[Tuple[str, str]] = set()
        ignored = self.load_ignored_sessions()
        dev_dir = self.events_dir / self.device_id
        dev_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        by_month: Dict[str, List[dict]] = {}
        for msg in messages:
            if (msg.agent, msg.session_id) in ignored:
                continue
            cleaned = redact_text(msg.text).strip()
            if not cleaned:
                continue
            if msg.role == "assistant":
                cleaned_for_store, handoff_tid = filter_handoff_recap_for_storage(cleaned)
                if handoff_tid:
                    self._bind_session_by_thread_tag(
                        msg.agent, msg.session_id, self.device_id, msg.ts, handoff_tid
                    )
                if cleaned_for_store is None:
                    # Pure handoff recap: already shown to user & bound to Thread; skip persisting
                    # so remote events/*.jsonl and Obsidian vault stay free of duplicated history.
                    continue
                cleaned = cleaned_for_store
            if len(cleaned) > MAX_TEXT_CHARS:
                cleaned = cleaned[:MAX_TEXT_CHARS] + "\n... [truncated]"
            project_key, local_path = canonical_project_key(msg.cwd)
            if local_path:
                self.save_session_cwd(msg.agent, msg.session_id, local_path)
                self.register_project(project_key, local_path)
            eid = make_event_id(
                self.device_id, msg.agent, msg.session_id, msg.line_no, msg.ts, msg.role, cleaned
            )
            event = {
                "event_id": eid,
                "ts": msg.ts,
                "device": self.device_id,
                "agent": msg.agent,
                "session_id": msg.session_id,
                "project_key": project_key,
                "role": msg.role,
                "text": cleaned,
            }
            if self._insert_event_row(event):
                month = msg.ts[:7] if len(msg.ts) >= 7 else datetime.now(timezone.utc).strftime("%Y-%m")
                by_month.setdefault(month, []).append(event)
                added += 1
                touched_sessions.add((msg.agent, msg.session_id))
                if project_key != "global":
                    touched_projects.add(project_key)

        if added:
            for month, evs in by_month.items():
                log_file = dev_dir / f"{month}.jsonl"
                with log_file.open("a", encoding="utf-8") as fh:
                    for ev in evs:
                        fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.conn.commit()
        return added, sorted(touched_projects), sorted(touched_sessions)

    def save_session_title(self, agent: str, session_id: str, title: str) -> None:
        """Persist a custom display title for ``(agent, session_id)`` in synced device metadata."""
        cleaned = " ".join((title or "").split()).strip()
        if not cleaned or not agent or not session_id:
            return
        meta_file = self.events_dir / self.device_id / "meta" / "sessions.jsonl"
        records: List[dict] = []
        updated = False
        if meta_file.is_file():
            for line in meta_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("agent") == agent and rec.get("session_id") == session_id:
                    rec["title"] = cleaned
                    updated = True
                records.append(rec)
        if not updated:
            records.append({"agent": agent, "session_id": session_id, "title": cleaned})
        _atomic_write(meta_file, "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n")

    def import_web_share(
        self,
        conv,
        thread_ref: Optional[str] = None,
        custom_title: Optional[str] = None,
        pin: bool = False,
    ) -> dict:
        """Idempotently import a fetched public web share conversation into events, SQLite, Threads, and Vault."""
        agent = str(conv.agent)
        session_id = str(conv.share_id)
        title = " ".join((custom_title or conv.title or session_id[:12]).split()).strip()

        existing_last = self.conn.execute(
            "SELECT MAX(ts) AS last_ts FROM events WHERE agent = ? AND session_id = ?",
            (agent, session_id),
        ).fetchone()
        base_dt = datetime.now(timezone.utc)
        if existing_last and existing_last["last_ts"]:
            parsed_last = _parse_utc_to_local(existing_last["last_ts"])
            if parsed_last is not None:
                last_utc = parsed_last.astimezone(timezone.utc)
                if last_utc >= base_dt:
                    base_dt = last_utc + timedelta(seconds=1)
        else:
            base_dt = base_dt - timedelta(seconds=max(1, len(conv.turns)))

        dev_dir = self.events_dir / self.device_id
        dev_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        by_month: Dict[str, List[dict]] = {}
        added = 0
        skipped = 0

        for idx, turn in enumerate(conv.turns, 1):
            cleaned = redact_text(turn.text).strip()
            if not cleaned:
                continue
            if len(cleaned) > MAX_WEB_SHARE_CHARS:
                cleaned = cleaned[:MAX_WEB_SHARE_CHARS] + "\n... [truncated]"
            eid = make_web_share_event_id(agent, session_id, idx, turn.role, cleaned)
            ts = (base_dt + timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
            event = {
                "event_id": eid,
                "ts": ts,
                "device": self.device_id,
                "agent": agent,
                "session_id": session_id,
                "project_key": "global",
                "role": turn.role,
                "text": cleaned,
            }
            if self._insert_event_row(event):
                month = ts[:7]
                by_month.setdefault(month, []).append(event)
                added += 1
            else:
                skipped += 1

        if added:
            for month, evs in by_month.items():
                log_file = dev_dir / f"{month}.jsonl"
                with log_file.open("a", encoding="utf-8") as fh:
                    for ev in evs:
                        fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.conn.commit()

        self.save_session_title(agent, session_id, title)

        # Bind to existing/requested Thread or auto-promote if pinned / major conversation
        bound_thread: Optional[Thread] = self.threads.find_by_native(agent, session_id)
        if thread_ref:
            try:
                target_t = self.threads.get(thread_ref)
                if bound_thread is None or bound_thread.id != target_t.id:
                    bound_thread = self.threads.bind_native(
                        target_t.id,
                        agent,
                        session_id,
                        device=self.device_id,
                        reason="web_share_import",
                        confidence="manual",
                    )
                else:
                    bound_thread = target_t
            except ThreadError:
                # Create a new named Thread when the requested thread name does not exist yet
                if bound_thread is None:
                    row_span = self.conn.execute(
                        "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM events WHERE agent = ? AND session_id = ?",
                        (agent, session_id),
                    ).fetchone()
                    first_ts = (row_span["first_ts"] if row_span and row_span["first_ts"] else None) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    last_ts = (row_span["last_ts"] if row_span and row_span["last_ts"] else None) or first_ts
                    bound_thread = self.threads.new(
                        name=thread_ref,
                        created_at=first_ts,
                        updated_at=last_ts,
                        native_sessions={agent: [{"id": session_id, "device": self.device_id, "bound_at": first_ts}]},
                        last_agent=agent,
                        name_locked=True,
                    )
                    bound_thread = self.threads.set_pinned(bound_thread.id, True)
        elif pin or len(conv.turns) >= MAJOR_THREAD_MIN_MSGS:
            if bound_thread is None:
                row_span = self.conn.execute(
                    "SELECT MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM events WHERE agent = ? AND session_id = ?",
                    (agent, session_id),
                ).fetchone()
                first_ts = (row_span["first_ts"] if row_span and row_span["first_ts"] else None) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                last_ts = (row_span["last_ts"] if row_span and row_span["last_ts"] else None) or first_ts
                bound_thread = self.threads.new(
                    name=title,
                    created_at=first_ts,
                    updated_at=last_ts,
                    native_sessions={agent: [{"id": session_id, "device": self.device_id, "bound_at": first_ts}]},
                    last_agent=agent,
                    name_locked=bool(custom_title),
                )
            if pin and bound_thread is not None and not bound_thread.pinned:
                bound_thread = self.threads.set_pinned(bound_thread.id, True)

        # Refresh Vault views for this session & optional thread
        title_maps = {
            "meta": self._load_session_titles(),
            "agy": load_agy_custom_titles(),
            "claude": load_claude_custom_titles(),
            "codex": load_codex_index_titles(),
        }
        thread_link_map: Dict[Tuple[str, str], str] = {}
        if bound_thread is not None:
            children_map = self.threads.children_map()
            by_id = {t.id: t for t in self.threads.list(include_archived=True)}
            stem = self.refresh_thread_note(bound_thread, children_map=children_map, all_threads_by_id=by_id)
            self.refresh_thread_handoff(bound_thread)
            if stem:
                thread_link_map[(agent, session_id)] = f"threads/{stem}"
        self.refresh_session_note(agent, session_id, title_maps=title_maps, thread_link_map=thread_link_map)
        self.refresh_vault_index()
        self.refresh_timeline(title_maps=title_maps)
        self.refresh_latest_context()

        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", session_id)[:24]
        short_sid = re.sub(r"[^A-Za-z0-9]+", "", session_id)[-8:] or safe_sid[:8]
        session_note = ""
        agent_dir = self.vault_dir / "sessions" / agent
        if agent_dir.is_dir():
            for md in agent_dir.glob("*.md"):
                if f"[{short_sid}].md" in md.name:
                    session_note = str(md)
                    break

        return {
            "agent": agent,
            "share_id": session_id,
            "source_url": conv.final_url,
            "title": title,
            "total_turns": len(conv.turns),
            "added": added,
            "skipped": skipped,
            "thread_id": bound_thread.id if bound_thread else None,
            "thread_name": bound_thread.name if bound_thread else None,
            "session_note": session_note,
        }

    def ingest_event_files(self) -> Tuple[int, List[str], List[Tuple[str, str]]]:
        """Import any new events from all device directories (e.g. after git pull)."""
        added = 0
        touched_projects: Set[str] = set()
        touched_sessions: Set[Tuple[str, str]] = set()
        ignored = self.load_ignored_sessions()
        for dev_dir in sorted(self.events_dir.iterdir()):
            if not dev_dir.is_dir() or dev_dir.name.startswith(".") or dev_dir.name in ("memory", "threads"):
                continue
            for jsonl in sorted(dev_dir.glob("*.jsonl")):
                offset, line_no = self.get_cursor(jsonl)
                try:
                    size = jsonl.stat().st_size
                except OSError:
                    continue
                if size < offset:
                    offset, line_no = 0, 0
                if size == offset:
                    continue
                with jsonl.open("rb") as fh:
                    fh.seek(offset)
                    while True:
                        raw = fh.readline()
                        if not raw or not raw.endswith(b"\n"):
                            break
                        offset = fh.tell()
                        line_no += 1
                        try:
                            ev = json.loads(raw.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(ev, dict) or "event_id" not in ev:
                            continue
                        if (ev.get("agent"), ev.get("session_id")) in ignored:
                            continue
                        if self._insert_event_row(ev):
                            added += 1
                            touched_sessions.add((ev.get("agent", "unknown"), ev.get("session_id", "unknown")))
                            pk = ev.get("project_key", "global")
                            if pk != "global":
                                touched_projects.add(pk)
                self.set_cursor(jsonl, offset, line_no)
        if added:
            self.conn.commit()
        return added, sorted(touched_projects), sorted(touched_sessions)

    def extract_session_workspaces(self, agent: str, session_id: str) -> List[str]:
        """Collect all real local workspaces/git repos touched by (agent, session_id)."""
        found: List[str] = []
        seen: Set[str] = set()

        def _add_path(p: Path):
            if not _is_valid_project_dir(p):
                return
            resolved = p.resolve()
            top = _git_toplevel_cached(resolved, self._git_root_cache)
            target = Path(top) if top and _is_valid_project_dir(Path(top)) else resolved
            disp = _format_workspace_display(str(target))
            if disp not in seen:
                seen.add(disp)
                found.append(disp)

        # 1. Recorded session cwd
        row = self.conn.execute(
            "SELECT cwd FROM session_workspaces WHERE agent = ? AND session_id = ?",
            (agent, session_id),
        ).fetchone()
        if row and row["cwd"]:
            _add_path(Path(row["cwd"]))

        # 2. Project keys registered on events of this session
        pk_rows = self.conn.execute(
            "SELECT DISTINCT project_key FROM events WHERE agent = ? AND session_id = ? AND project_key != 'global'",
            (agent, session_id),
        ).fetchall()
        for pr in pk_rows:
            for lp in self.project_paths_for(pr["project_key"]):
                _add_path(lp)

        # 3. Real directories / git repos mentioned in conversation text
        text_rows = self.conn.execute(
            "SELECT text FROM events WHERE agent = ? AND session_id = ? ORDER BY ts ASC LIMIT 200",
            (agent, session_id),
        ).fetchall()
        for tr in text_rows:
            txt = tr["text"]
            for m in HOME_PATH_EXTRACT_RE.finditer(txt):
                rel_raw = m.group(1).strip().rstrip(".,;:!?`'\"）)]}")
                if not rel_raw:
                    continue
                parts = [seg for seg in rel_raw.split("/") if seg]
                if not parts or parts[0] in NOISE_HOME_TOPDIRS or parts[0].startswith("."):
                    continue
                # Check deepest valid candidate up to 3 levels under HOME (to catch git subrepos)
                for depth in range(min(3, len(parts)), 0, -1):
                    cand = HOME.joinpath(*parts[:depth])
                    try:
                        if cand.is_dir():
                            _add_path(cand)
                            break
                    except OSError:
                        continue
            if len(found) >= 8:
                break

        return found[:8]

    def _is_forked_handoff_tag(self, target: Thread, agent: str, sid: str, ts: str) -> bool:
        """Detect a `claude --fork-session` copy carrying its parent session's old `〔thread: ...〕` tag."""
        if not agent.startswith("claude") or not ts:
            return False
        other_sids = [
            str(e.get("id") or "")
            for e in target.native_sessions.get(agent, [])
            if str(e.get("id") or "") and str(e.get("id") or "") != sid
        ]
        if not other_sids:
            return False
        for e in target.native_sessions.get(agent, []):
            if str(e.get("id") or "") != sid and str(e.get("bound_at") or "") == ts:
                return True
        placeholders = ",".join("?" for _ in other_sids)
        row = self.conn.execute(
            f"SELECT 1 FROM events WHERE agent = ? AND ts = ? AND session_id IN ({placeholders}) LIMIT 1",
            (agent, ts, *other_sids),
        ).fetchone()
        return row is not None

    def _bind_session_by_thread_tag(
        self,
        agent: str,
        sid: str,
        device: str,
        ts: str,
        tid: str,
    ) -> Optional[str]:
        """Bind (agent, sid) to Thread `tid` if valid; fork copies spawn a linked child Thread instead."""
        try:
            t = self.threads.get(tid)
        except ThreadError:
            return None
        owner = self.threads.find_by_native(agent, sid)
        if owner is None:
            if self._is_forked_handoff_tag(t, agent, sid, ts):
                custom_title = load_claude_custom_titles().get(sid, "").strip()
                if custom_title and custom_title.casefold() != t.name.casefold():
                    child_name = custom_title
                    lock_name = True
                else:
                    child_name = f"{t.name} (分支 {sid[:6]})"
                    lock_name = False
                child = self.threads.new(
                    name=child_name,
                    created_at=ts,
                    updated_at=ts,
                    native_sessions={agent: [{"id": sid, "device": device, "bound_at": ts}]},
                    last_agent=agent,
                    parent_thread_id=t.id,
                    name_locked=lock_name,
                )
                wss = self.extract_session_workspaces(agent, sid)
                if wss:
                    self.threads.add_workspaces(child.id, wss)
                return child.id
            self.threads.bind_native(
                t.id,
                agent,
                sid,
                device=device,
                reason="handoff_tag",
                confidence="high",
                bound_at=ts,
                touch=True,
            )
            wss = self.extract_session_workspaces(agent, sid)
            if wss:
                self.threads.add_workspaces(t.id, wss)
            if agent == "codex":
                sync_codex_thread_name(sid, t.name)
            return t.id
        if owner.id != t.id and owner.session_count() == 1:
            # Never pull an explicitly detached/child or user-named branch back into its parent thread
            if owner.parent_thread_id == t.id or owner.name_locked:
                return None
            if self._is_forked_handoff_tag(t, agent, sid, ts):
                if not owner.parent_thread_id:
                    self.threads.set_parent(owner.id, t.id)
                return None
            self.threads.merge(t.id, [owner.id], reason="handoff_tag", confidence="high")
            if agent == "codex":
                sync_codex_thread_name(sid, t.name)
            return t.id
        return None

    def process_thread_tags(self, sessions_to_check: Iterable[Tuple[str, str]]) -> List[str]:
        """Inspect recent messages for `〔thread: t-...〕` handoff tags and auto-bind to Thread."""
        touched_tids: Set[str] = set()
        for agent, sid in sessions_to_check:
            rows = self.conn.execute(
                """
                SELECT ts, device, text FROM events
                WHERE agent = ? AND session_id = ?
                ORDER BY ts ASC
                LIMIT 10
                """,
                (agent, sid),
            ).fetchall()
            for r in rows:
                tid = extract_thread_tag(r["text"])
                if not tid:
                    continue
                bound = self._bind_session_by_thread_tag(agent, sid, r["device"], r["ts"], tid)
                if bound:
                    touched_tids.add(bound)
                else:
                    owner = self.threads.find_by_native(agent, sid)
                    if owner is not None and owner.id == tid:
                        touched_tids.add(tid)
                break
        return sorted(touched_tids)

    def project_paths_for(self, project_key: str) -> List[Path]:
        rows = self.conn.execute(
            "SELECT local_path FROM project_registry WHERE project_key = ?",
            (project_key,),
        ).fetchall()
        return [Path(r["local_path"]) for r in rows if Path(r["local_path"]).is_dir()]

    def memory_file_for(self, project_key: Optional[str] = None) -> Path:
        if not project_key or project_key == "global":
            p = self.memory_dir / "global/MEMORY.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        slug = project_slug(project_key)
        p = self.memory_dir / "projects" / slug / "MEMORY.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def append_memory(self, note: str, project_key: Optional[str] = None) -> Path:
        cleaned = redact_text(note).strip()
        if not cleaned:
            raise ValueError("Memory note cannot be empty")
        mem_file = self.memory_file_for(project_key)
        if not mem_file.exists():
            title = f"# Long-Term Memory — `{project_key}`\n\n" if project_key and project_key != "global" else "# Global Long-Term Memory\n\n"
            mem_file.write_text(title, encoding="utf-8")
        ts = format_local_now()
        with mem_file.open("a", encoding="utf-8") as fh:
            fh.write(f"\n- [{ts}] ({self.device_id}) {cleaned}\n")
        if project_key and project_key != "global":
            self.refresh_project_context(project_key)
        elif os.name == "nt":
            _ensure_symlink(self.vault_dir / "memory/MEMORY.md", mem_file)
        return mem_file

    def _render_turns_markdown(
        self,
        rows,
        max_chars: int = MAX_LIVE_ITEM_CHARS,
        show_agent_switches: bool = False,
    ) -> List[str]:
        lines: List[str] = []
        prev_agent: Optional[str] = None
        for r in rows:
            curr_agent = r["agent"]
            ts_local = format_local_display(r["ts"])
            if show_agent_switches and prev_agent is not None and curr_agent != prev_agent:
                lines.extend([
                    "---",
                    "",
                    f"> 🔄 **切换 Agent**：`{prev_agent}` → `{curr_agent}` ({ts_local})",
                    "",
                ])
            prev_agent = curr_agent
            role_label = "User" if r["role"] == "user" else "Assistant"
            body = r["text"].strip()
            if len(body) > max_chars:
                body = body[:max_chars] + "\n... [truncated]"
            lines.append(f"### [{ts_local}] `{curr_agent}` @ `{r['device']}` — **{role_label}**")
            lines.append("")
            lines.append(body)
            lines.append("")
        return lines

    def _fetch_thread_events(self, thread: Thread, limit: Optional[int] = None) -> List[dict]:
        pairs = thread.all_native_pairs()
        if not pairs:
            return []
        clauses = " OR ".join("(agent = ? AND session_id = ?)" for _ in pairs)
        params: list = []
        for ag, sid in pairs:
            params.extend([ag, sid])
        sql = f"SELECT ts, device, agent, session_id, project_key, role, text FROM events WHERE {clauses} ORDER BY ts ASC"
        raw = [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        deduped = deduplicate_thread_rows(raw)
        if limit is not None and len(deduped) > limit:
            return deduped[-limit:]
        return deduped

    def _thread_msg_count(self, thread: Thread) -> int:
        pairs = thread.all_native_pairs()
        if not pairs:
            return 0
        clauses = " OR ".join("(agent = ? AND session_id = ?)" for _ in pairs)
        params: list = []
        for ag, sid in pairs:
            params.extend([ag, sid])
        row = self.conn.execute(f"SELECT COUNT(*) FROM events WHERE {clauses}", params).fetchone()
        return int(row[0]) if row else 0

    def _is_composite_thread(
        self,
        thread: Thread,
        children_map: Dict[str, List[Thread]],
        msg_count: Optional[int] = None,
        agy_titles: Optional[Dict[str, str]] = None,
    ) -> bool:
        """True if this Thread belongs in the long-term `vault/threads/` & `INDEX.md` catalog:
        - Explicitly pinned (`pinned=True`)
        - Multi-session (cross-agent or cross-account continuation, >= 2 sessions)
        - Part of a parent/child fork relationship
        - Hand-named AGY CLI session
        - Major historical project (>= MAJOR_THREAD_MIN_MSGS messages)
        """
        if (
            thread.pinned
            or thread.session_count() >= 2
            or bool(thread.parent_thread_id)
            or bool(children_map.get(thread.id))
        ):
            return True
        if agy_titles is not None:
            for ag, sid in thread.all_native_pairs():
                if ag == "antigravity" and sid in agy_titles:
                    return True
        cnt = msg_count if msg_count is not None else self._thread_msg_count(thread)
        return cnt >= MAJOR_THREAD_MIN_MSGS

    def _clean_fallback_title(self, agent: str, session_id: str, title_maps: Optional[dict] = None) -> str:
        if title_maps is None:
            title_maps = {
                "meta": self._load_session_titles(),
                "agy": load_agy_custom_titles(),
                "claude": load_claude_custom_titles(),
                "codex": load_codex_index_titles(),
            }
        cand = ""
        if agent == "antigravity":
            cand = title_maps["agy"].get(session_id, "")
        elif agent.startswith("claude"):
            cand = title_maps["claude"].get(session_id, "")
        elif agent == "codex":
            cand = title_maps["codex"].get(session_id, "")
        if not cand:
            cand = title_maps["meta"].get((agent, session_id), "")
        if cand and not cand.startswith("<") and cand.casefold() not in ("claude", "接力", "继续"):
            return cand
        rows = self.conn.execute(
            "SELECT text FROM events WHERE agent = ? AND session_id = ? AND role = 'user' ORDER BY ts ASC LIMIT 12",
            (agent, session_id),
        ).fetchall()
        skip_prefixes = (
            "<recommended_plugins>",
            "<external_codex_apps",
            "<command-message>",
            "<command-name>",
            "<send_user_message",
            "[request interrupted",
            "this session is being continued from a previous conversation",
            "# files mentioned by the user:",
        )
        for r in rows:
            for ln in r["text"].splitlines():
                s = re.sub(r"^/[a-z_-]+\s+", "", ln.strip()).strip()
                low = s.casefold()
                if not s or len(s) < 3 or low in ("接力", "继续", "继续刚才的", "claude", "hello", "hi", "你好"):
                    continue
                if any(low.startswith(p) for p in skip_prefixes) or s.startswith("<"):
                    continue
                return s[:48]
        return cand or session_id[:12]

    def ensure_major_threads(self, title_maps: Optional[dict] = None) -> int:
        """Ensure every major historical session (>= MAJOR_THREAD_MIN_MSGS) or hand-named AGY session has a Thread."""
        if title_maps is None:
            title_maps = {
                "meta": self._load_session_titles(),
                "agy": load_agy_custom_titles(),
                "claude": load_claude_custom_titles(),
                "codex": load_codex_index_titles(),
            }
        existing_map = self.threads.native_index()
        rows = self.conn.execute(
            """
            SELECT agent, session_id, device, MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS cnt
            FROM events
            GROUP BY agent, session_id
            """
        ).fetchall()
        created = 0
        for r in rows:
            ag, sid, cnt = r["agent"], r["session_id"], int(r["cnt"])
            is_agy_named = (ag == "antigravity" and (sid in title_maps["agy"] or (ag, sid) in title_maps["meta"]))
            if cnt < MAJOR_THREAD_MIN_MSGS and not is_agy_named:
                continue
            if (ag, sid) in existing_map:
                # Fix ugly XML-tag auto-title on unlocked single-session threads if needed
                tid = existing_map[(ag, sid)]
                try:
                    t = self.threads.get(tid)
                    if not t.name_locked and (
                        t.name.startswith("<")
                        or t.name.casefold().startswith("this session is being continued")
                        or t.name.casefold() in ("claude",)
                    ):
                        better = self._clean_fallback_title(ag, sid, title_maps=title_maps)
                        if better and better != t.name:
                            t.name = better
                            self.threads.save(t, touch=False)
                except ThreadError:
                    pass
                continue
            title = self._clean_fallback_title(ag, sid, title_maps=title_maps)
            wss = self.extract_session_workspaces(ag, sid)
            self.threads.new(
                name=title,
                workspaces=wss,
                created_at=r["first_ts"],
                updated_at=r["last_ts"],
                native_sessions={ag: [{"id": sid, "device": r["device"], "bound_at": r["first_ts"]}]},
                last_agent=ag,
            )
            created += 1
        return created

    def _thread_note_stem(self, thread: Thread, date_prefix: Optional[str] = None) -> str:
        dp = date_prefix or format_local_date(thread.updated_at)
        return f"{dp} {_safe_filename(thread.name)} [{thread.id}]"

    def refresh_thread_note(
        self,
        thread: Thread,
        children_map: Optional[Dict[str, List[Thread]]] = None,
        all_threads_by_id: Optional[Dict[str, Thread]] = None,
    ) -> Optional[str]:
        """Render one unified Markdown note in `vault/threads/` ONLY for composite/forked Threads."""
        if children_map is None:
            children_map = self.threads.children_map()
        threads_dir = self.vault_dir / "threads"
        threads_dir.mkdir(parents=True, exist_ok=True)

        def _cleanup_old(keep: Optional[Path] = None):
            for existing in threads_dir.glob("*.md"):
                if keep is not None and existing == keep:
                    continue
                if f"[{thread.id}].md" in existing.name:
                    try:
                        existing.unlink()
                    except OSError:
                        pass

        if not self._is_composite_thread(thread, children_map, agy_titles=load_agy_custom_titles()):
            _cleanup_old(None)
            return None

        rows = self._fetch_thread_events(thread)
        if not rows:
            _cleanup_old(None)
            return None

        first = rows[0]
        last = rows[-1]
        date_prefix = format_local_date(last["ts"], fallback=format_local_date(thread.updated_at))
        stem = self._thread_note_stem(thread, date_prefix=date_prefix)
        note_path = threads_dir / f"{stem}.md"
        _cleanup_old(note_path)

        # Aggregate workspaces across all bound sessions
        workspaces: List[str] = list(thread.workspaces)
        for ag, sid in thread.all_native_pairs():
            for w in self.extract_session_workspaces(ag, sid):
                if w not in workspaces:
                    workspaces.append(w)
        if workspaces != thread.workspaces:
            self.threads.add_workspaces(thread.id, workspaces)

        # Build stage timeline summary
        stages: List[str] = []
        stage_agent = None
        stage_start = None
        for r in rows:
            if r["agent"] != stage_agent:
                stage_agent = r["agent"]
                stage_start = format_local_date(r["ts"])
                stages.append(f"`{stage_agent}` ({stage_start})")

        # Build parent/child wikilinks
        by_id = all_threads_by_id or {t.id: t for t in self.threads.list(include_archived=True)}
        parent_link = ""
        if thread.parent_thread_id and thread.parent_thread_id in by_id:
            pt = by_id[thread.parent_thread_id]
            p_rows = self._fetch_thread_events(pt, limit=1)
            p_dp = format_local_date(p_rows[-1]["ts"]) if p_rows else format_local_date(pt.updated_at)
            parent_link = f"[[{self._thread_note_stem(pt, p_dp)}|{pt.name}]]"

        child_links: List[str] = []
        for ch in children_map.get(thread.id, []):
            c_rows = self._fetch_thread_events(ch, limit=1)
            c_dp = format_local_date(c_rows[-1]["ts"]) if c_rows else format_local_date(ch.updated_at)
            child_links.append(f"[[{self._thread_note_stem(ch, c_dp)}|{ch.name}]]")

        yaml_title = thread.name.replace('"', '\\"')
        agents_ordered = list(dict.fromkeys(r["agent"] for r in rows))
        lines = [
            "---",
            f'title: "{yaml_title}"',
            f"thread_id: {thread.id}",
            f"agents: [{', '.join(agents_ordered)}]",
            f"sessions_count: {thread.session_count()}",
        ]
        if workspaces:
            lines.append("workspaces:")
            for w in workspaces:
                lines.append(f'  - "{w}"')
        if parent_link:
            lines.append(f'parent_thread: "{parent_link}"')
        if child_links:
            lines.append("child_threads:")
            for cl in child_links:
                lines.append(f'  - "{cl}"')
        lines += [
            f"started_at: {format_local_iso(first['ts'])}",
            f"updated_at: {format_local_iso(last['ts'])}",
            f"messages: {len(rows)}",
            "---",
            "",
            f"# {thread.name}",
            "",
            f"> **Thread ID**：`{thread.id}` · **跨越 Agent**：`{' → '.join(agents_ordered)}` · **总消息**：{len(rows)} 条",
        ]
        if workspaces:
            ws_str = " · ".join(f"`{w}`" for w in workspaces)
            lines.append(f"> **涉及工作空间**：{ws_str}")
        if stages:
            lines.append(f"> **阶段时间轴**：{' → '.join(stages)}")
        if parent_link:
            lines.append(f"> **分叉自父主题**：{parent_link}")
        if child_links:
            lines.append(f"> **衍生分支主题**：{' · '.join(child_links)}")
        lines.extend(["", "---", ""])
        max_c = MAX_WEB_SHARE_CHARS if any(a.endswith("-web") for a in agents_ordered) else MAX_TEXT_CHARS
        lines.extend(self._render_turns_markdown(rows, max_chars=max_c, show_agent_switches=True))
        _atomic_write(note_path, "\n".join(lines).rstrip() + "\n")
        return stem

    def refresh_thread_handoff(self, thread: Thread) -> Path:
        rows = self._fetch_thread_events(thread, limit=MAX_LATEST_EVENTS)
        now = format_local_now()
        agents = list(dict.fromkeys(r["agent"] for r in rows)) or thread.agents_list()
        lines = [
            f"# Thread Handoff — {thread.name}",
            "",
            f"- Thread ID: `{thread.id}`",
            f"- Thread Name: `{thread.name}`",
            f"- Agents: `{', '.join(agents)}`",
            f"- Workspaces: `{', '.join(thread.workspaces) if thread.workspaces else '(none)'}`",
            f"- Last Synced: `{now}`",
            "",
            "---",
            "",
        ]
        lines.extend(self._render_turns_markdown(rows, show_agent_switches=True))
        return self.threads.write_handoff_markdown(thread.id, "\n".join(lines).rstrip() + "\n")

    def refresh_latest_context(self):
        """Render global ~/.local/share/agent-sync/latest-context.md (Thread-aware, anti-cross-talk)."""
        recent_sessions = self.list_recent_sessions(limit=12)
        now = format_local_now()
        lines = [
            "# Latest Cross-Agent Context (Global Handoff)",
            "",
            f"- Last Synced: `{now}`",
            "",
        ]
        if not recent_sessions:
            lines.append("(No synced conversations yet.)")
            _atomic_write(self.latest_context_path, "\n".join(lines) + "\n")
            return

        agy_titles = load_agy_custom_titles()
        claude_titles = load_claude_custom_titles()
        codex_titles = load_codex_index_titles()
        meta_titles = self._load_session_titles()

        top = next(
            (s for s in recent_sessions if not self._is_handoff_stub_session(s["agent"], s["session_id"])),
            recent_sessions[0],
        )
        active_thread = self.threads.find_by_native(top["agent"], top["session_id"])

        def _title_for_sess(s: dict) -> str:
            t = self.threads.find_by_native(s["agent"], s["session_id"])
            if t:
                return t.name
            ag, sid = s["agent"], s["session_id"]
            return (
                (agy_titles.get(sid) if ag == "antigravity" else None)
                or (claude_titles.get(sid) if ag.startswith("claude") else None)
                or (codex_titles.get(sid) if ag == "codex" else None)
                or meta_titles.get((ag, sid))
                or sid[:12]
            )

        if active_thread:
            active_wss = active_thread.workspaces or self.extract_session_workspaces(top["agent"], top["session_id"])
            lines.extend([
                "## Most Recent Active Thread",
                f"- Thread ID: `{active_thread.id}`",
                f"- Thread Name: `{active_thread.name}`",
                f"- Agents: `{', '.join(active_thread.agents_list())}`",
                f"- Workspaces: `{', '.join(active_wss) if active_wss else '(none)'}`",
                f"- Last Activity: `{format_local_display(top['last_ts'])}`",
                "",
            ])
        else:
            active_wss = self.extract_session_workspaces(top["agent"], top["session_id"])
            lines.extend([
                "## Most Recent Active Session",
                f"- Agent: `{top['agent']}` @ `{top['device']}`",
                f"- Title: `{_title_for_sess(top)}`",
                f"- Session ID: `{top['session_id']}`",
                f"- Workspaces: `{', '.join(active_wss) if active_wss else '(none)'}`",
                f"- Last Activity: `{format_local_display(top['last_ts'])}`",
                "",
            ])

        # Recent 5 distinct Threads / sessions index (prevents parallel task cross-talk)
        lines.append("## Recent Active Threads / Sessions (Top 5)")
        shown_keys = set()
        shown_count = 0
        for s in recent_sessions:
            t = self.threads.find_by_native(s["agent"], s["session_id"])
            k = ("t", t.id) if t else ("s", s["agent"], s["session_id"])
            if k in shown_keys:
                continue
            shown_keys.add(k)
            ts_short = format_local_display(s["last_ts"])[:16]
            if t:
                lines.append(
                    f"- `{ts_short}` | Thread `{t.id}` | **{t.name}** | agents: `{', '.join(t.agents_list())}`"
                )
            else:
                lines.append(
                    f"- `{ts_short}` | `{s['agent']}`:`{s['session_id'][:10]}` | **{_title_for_sess(s)}** ({s['msg_count']} msgs)"
                )
            shown_count += 1
            if shown_count >= 5:
                break

        lines.extend(["", "---", "", "## Recent Turns (Latest Active Thread)", ""])
        if active_thread:
            rows = self._fetch_thread_events(active_thread, limit=MAX_LATEST_EVENTS)
            self.refresh_thread_handoff(active_thread)
        else:
            rows = list(reversed(self.conn.execute(
                """
                SELECT ts, device, agent, session_id, role, text
                FROM events
                WHERE agent = ? AND session_id = ?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (top["agent"], top["session_id"], MAX_LATEST_EVENTS),
            ).fetchall()))

        lines.extend(self._render_turns_markdown(rows, show_agent_switches=bool(active_thread)))
        _atomic_write(self.latest_context_path, "\n".join(lines).rstrip() + "\n")

    def refresh_project_context(self, project_key: str):
        """Mirror `.agent-sync/live-context.md` & `MEMORY.md` ONLY inside bound local repo paths.
        Does NOT create auto-categorized `vault/projects/` directories in Obsidian Vault.
        """
        if not project_key or project_key == "global":
            return
        proj_paths = self.project_paths_for(project_key)
        if not proj_paths:
            return
        rows = list(reversed(self.conn.execute(
            """
            SELECT ts, device, agent, session_id, role, text
            FROM events
            WHERE project_key = ?
            ORDER BY ts DESC
            LIMIT ?
            """,
            (project_key, MAX_LIVE_EVENTS),
        ).fetchall()))
        now = format_local_now()
        lines = [
            "# Live Cross-Agent & Cross-Device Context",
            "",
            f"- Project Key: `{project_key}`",
            f"- Last Synced: `{now}`",
            f"- Entries Shown: {len(rows)}",
            "",
            "---",
            "",
        ]
        lines.extend(self._render_turns_markdown(rows))
        content = "\n".join(lines).rstrip() + "\n"

        mem_file = self.memory_file_for(project_key)
        if not mem_file.exists():
            mem_file.write_text(
                f"# Long-Term Memory — `{project_key}`\n\n"
                "Record stable architectural decisions, gotchas, commands, and conventions for this workspace.\n",
                encoding="utf-8",
            )
        mem_text = mem_file.read_text(encoding="utf-8")

        for proj_path in proj_paths:
            sync_dir = proj_path / ".agent-sync"
            try:
                _atomic_write(sync_dir / "live-context.md", content)
                _atomic_write(sync_dir / "MEMORY.md", mem_text)
            except OSError:
                continue

    def _load_session_titles(self) -> Dict[Tuple[str, str], str]:
        out: Dict[Tuple[str, str], str] = {}
        for dev_dir in self.events_dir.iterdir():
            if not dev_dir.is_dir() or dev_dir.name.startswith(".") or dev_dir.name in ("memory", "threads"):
                continue
            meta = dev_dir / "meta" / "sessions.jsonl"
            if not meta.is_file():
                continue
            for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                    a, sid, title = rec.get("agent"), rec.get("session_id"), rec.get("title")
                    if a and sid and title:
                        out[(a, sid)] = str(title).strip()
                except ValueError:
                    continue
        return out

    def refresh_session_note(
        self,
        agent: str,
        session_id: str,
        fork_parents: Optional[Dict[str, str]] = None,
        title_maps: Optional[dict] = None,
        thread_link_map: Optional[Dict[Tuple[str, str], str]] = None,
    ):
        """Render one Obsidian Markdown archive note in `vault/sessions/<agent>/`."""
        raw_rows = self.conn.execute(
            """
            SELECT ts, device, agent, session_id, project_key, role, text
            FROM events
            WHERE agent = ? AND session_id = ?
            ORDER BY ts ASC
            """,
            (agent, session_id),
        ).fetchall()
        if not raw_rows:
            return
        rows = []
        seen_turns = set()
        for r in raw_rows:
            if agent.startswith("claude") and is_claude_noise_text(r["text"]):
                continue
            sig = (r["ts"], r["role"], r["text"][:200])
            if sig in seen_turns:
                continue
            seen_turns.add(sig)
            rows.append(r)
        if not rows:
            return
        first = rows[0]
        last = rows[-1]
        date_prefix = format_local_date(first["ts"])
        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", session_id)[:24]
        short_sid = re.sub(r"[^A-Za-z0-9]+", "", session_id)[-8:] or safe_sid[:8]

        if title_maps is None:
            title_maps = {
                "meta": self._load_session_titles(),
                "agy": load_agy_custom_titles(),
                "claude": load_claude_custom_titles(),
                "codex": load_codex_index_titles(),
            }
        title = ""
        if agent == "antigravity":
            title = title_maps["agy"].get(session_id, "")
        elif agent.startswith("claude"):
            title = title_maps["claude"].get(session_id, "")
        elif agent == "codex":
            title = title_maps["codex"].get(session_id, "")
        if not title:
            title = title_maps["meta"].get((agent, session_id), "")
        if not title:
            for r in rows:
                if r["role"] == "user":
                    first_line = next((ln.strip() for ln in r["text"].splitlines() if ln.strip()), "")
                    first_line = re.sub(r"^/[a-z_-]+\s+", "", first_line).strip()
                    if first_line and first_line not in ("接力", "继续", "继续刚才的"):
                        title = first_line[:48]
                        break
        if not title:
            title = session_id[:12]

        safe_title = _safe_filename(title)
        forked_from = ""
        if agent == "codex":
            if fork_parents is None:
                from .parsers import codex_fork_parents
                fork_parents = codex_fork_parents()
            forked_from = fork_parents.get(session_id, "")
        branch_tag = "[分支] " if forked_from else ""
        agent_dir = self.vault_dir / "sessions" / agent
        note_path = agent_dir / f"{date_prefix} {branch_tag}{safe_title} [{short_sid}].md"
        if agent_dir.is_dir():
            for existing in agent_dir.glob("*.md"):
                if existing == note_path:
                    continue
                if f"[{short_sid}].md" in existing.name or f"_{safe_sid}.md" in existing.name:
                    try:
                        existing.unlink()
                    except OSError:
                        pass

        workspaces = self.extract_session_workspaces(agent, session_id)
        thread_stem = (thread_link_map or {}).get((agent, session_id), "")

        yaml_title = title.replace('"', '\\"')
        lines = [
            "---",
            f'title: "{yaml_title}"',
            f"agent: {agent}",
            f"device: {first['device']}",
            f"session_id: {session_id}",
        ]
        if workspaces:
            lines.append("workspaces:")
            for w in workspaces:
                lines.append(f'  - "{w}"')
        if thread_stem:
            lines.append(f'thread: "[[{thread_stem}]]"')
        if forked_from:
            lines.append(f"forked_from: {forked_from}")
        lines += [
            f"started_at: {format_local_iso(first['ts'])}",
            f"updated_at: {format_local_iso(last['ts'])}",
            f"messages: {len(rows)}",
            "---",
            "",
            f"# {branch_tag}{title}",
            "",
            f"- Agent: `{agent}` @ `{first['device']}` | Date: `{date_prefix}`"
            + (f" | Forked from: `{forked_from}`" if forked_from else ""),
        ]
        if workspaces:
            lines.append("- **涉及工作空间**：" + " · ".join(f"`{w}`" for w in workspaces))
        if thread_stem:
            lines.append(f"- **所属长期主题**：[[{thread_stem}]]")
        lines.append("")
        max_c = MAX_WEB_SHARE_CHARS if agent.endswith("-web") else MAX_TEXT_CHARS
        lines.extend(self._render_turns_markdown(rows, max_chars=max_c))
        _atomic_write(note_path, "\n".join(lines).rstrip() + "\n")

    def refresh_vault_index(self, rendered_threads: Optional[List[Tuple[Thread, str, int]]] = None):
        """Render clean top-level `vault/INDEX.md`."""
        now = format_local_now()
        children_map = self.threads.children_map()
        if rendered_threads is None:
            agy_titles = load_agy_custom_titles()
            rendered_threads = []
            for t in self.threads.list(include_archived=False):
                if not self._is_composite_thread(t, children_map, agy_titles=agy_titles):
                    continue
                rows = self._fetch_thread_events(t)
                if not rows:
                    continue
                dp = format_local_date(rows[-1]["ts"])
                rendered_threads.append((t, self._thread_note_stem(t, dp), len(rows)))

        lines = [
            "# Agent Knowledge Vault 总览",
            "",
            f"- 更新时间：`{now}`",
            "- 全部会话时间轴（不分 Agent）：[[TIMELINE|按时间排布的全部会话 TIMELINE.md]]",
            "- 长期记忆：[[memory/MEMORY|全局长期记忆 MEMORY.md]]",
        ]
        if (self.vault_dir / "stitch-candidates.md").is_file():
            lines.append("- 待确认归并清单：[[stitch-candidates|跨 Agent 归并候选清单]]")
        lines.extend([
            "",
            f"## 长期维护主题与重大项目（共 {len(rendered_threads)} 篇）",
            "",
        ])
        if not rendered_threads:
            lines.append("（尚未执行跨 Agent 合并；可先查看 `stitch-candidates.md` 预览清单并按需合并。）")
            lines.append("")
        else:
            lines.extend([
                "| 最近日期 | 长期主题 | 跨越 Agent | 涉及工作空间 | 消息数 |",
                "|---|---|---|---|---:|",
            ])
            for t, stem, msg_count in sorted(rendered_threads, key=lambda x: x[1], reverse=True):
                dp = stem[:10]
                agents = ", ".join(f"`{a}`" for a in t.agents_list())
                wss = " · ".join(f"`{w}`" for w in t.workspaces[:4]) if t.workspaces else "—"
                lines.append(f"| `{dp}` | [[threads/{stem}\\|{t.name}]] | {agents} | {wss} | {msg_count} |")
            lines.append("")

        lines.extend([
            "## 目录说明",
            "- `TIMELINE.md`：不分 Agent、按时间倒序排布的全部会话总时间轴。",
            f"- `threads/`：长期维护主题（包含跨 Agent 延续、分支双链、所有 ≥{MAJOR_THREAD_MIN_MSGS} 条消息的历史项目、AGY 手改名主题及手动 `pin` 主题）。",
            "- `sessions/`：按 Agent 原样留底的单场会话原始记录（含简短问答）。",
            "- `memory/`：跨设备同步的长期记忆 `MEMORY.md`。",
            "",
        ])
        _atomic_write(self.vault_dir / "INDEX.md", "\n".join(lines))

    def refresh_timeline(
        self,
        title_maps: Optional[dict] = None,
        thread_link_map: Optional[Dict[Tuple[str, str], str]] = None,
    ):
        """Render agent-agnostic reverse-chronological timeline of ALL sessions in `vault/TIMELINE.md`."""
        now = format_local_now()
        if title_maps is None:
            title_maps = {
                "meta": self._load_session_titles(),
                "agy": load_agy_custom_titles(),
                "claude": load_claude_custom_titles(),
                "codex": load_codex_index_titles(),
            }
        if thread_link_map is None:
            thread_link_map = {}
            children_map = self.threads.children_map()
            agy_titles = title_maps["agy"]
            for t in self.threads.list(include_archived=False):
                if not self._is_composite_thread(t, children_map, agy_titles=agy_titles):
                    continue
                rows = self._fetch_thread_events(t, limit=1)
                if not rows:
                    continue
                stem = self._thread_note_stem(t, format_local_date(rows[-1]["ts"]))
                for pair in t.all_native_pairs():
                    thread_link_map[pair] = f"threads/{stem}"

        # Map short_sid -> actual markdown file stem in vault/sessions/<agent>/
        session_file_map: Dict[Tuple[str, str], str] = {}
        sessions_root = self.vault_dir / "sessions"
        if sessions_root.is_dir():
            for ag_dir in sessions_root.iterdir():
                if not ag_dir.is_dir():
                    continue
                for md in ag_dir.glob("*.md"):
                    m = re.search(r"\[([A-Za-z0-9_-]{4,24})\]$", md.stem)
                    if m:
                        session_file_map[(ag_dir.name, m.group(1))] = md.stem

        rows = self.conn.execute(
            """
            SELECT agent, session_id, MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS msg_count
            FROM events
            GROUP BY agent, session_id
            ORDER BY last_ts DESC
            """
        ).fetchall()

        by_month: Dict[str, List[dict]] = {}
        for r in rows:
            ag, sid = r["agent"], r["session_id"]
            month = format_local_month(r["last_ts"])
            safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", sid)[:24]
            short_sid = re.sub(r"[^A-Za-z0-9]+", "", sid)[-8:] or safe_sid[:8]
            title = self._clean_fallback_title(ag, sid, title_maps=title_maps)
            file_stem = session_file_map.get((ag, short_sid))
            sess_link = f"[[sessions/{ag}/{file_stem}\\|{title}]]" if file_stem else title
            t_path = thread_link_map.get((ag, sid), "")
            if t_path:
                t_obj = self.threads.find_by_native(ag, sid)
                t_label = t_obj.name if t_obj else t_path
                t_link = f"[[{t_path}\\|{t_label}]]"
            else:
                t_link = "—"
            by_month.setdefault(month, []).append({
                "last_date": format_local_date(r["last_ts"]),
                "first_date": format_local_date(r["first_ts"]),
                "agent": ag,
                "sess_link": sess_link,
                "thread_link": t_link,
                "msg_count": int(r["msg_count"]),
            })

        lines = [
            "# 全部会话时间轴（不分 Agent）",
            "",
            f"- 更新时间：`{now}` · 共 **{len(rows)}** 场会话",
            "- 返回总览：[[INDEX|长期主题总览 INDEX.md]]",
            "",
        ]
        for month in sorted(by_month.keys(), reverse=True):
            items = by_month[month]
            lines.extend([
                f"## {month}（{len(items)} 场）",
                "",
                "| 最近日期 | 会话 | Agent | 所属长期主题 | 消息数 |",
                "|---|---|---|---|---:|",
            ])
            for it in items:
                d_str = it["last_date"] if it["last_date"] == it["first_date"] else f"{it['first_date']} ~ {it['last_date']}"
                lines.append(
                    f"| `{d_str}` | {it['sess_link']} | `{it['agent']}` | {it['thread_link']} | {it['msg_count']} |"
                )
            lines.append("")
        _atomic_write(self.vault_dir / "TIMELINE.md", "\n".join(lines).rstrip() + "\n")

    def rebuild_vault(self) -> int:
        from .parsers import codex_fork_parents
        fork_parents = codex_fork_parents()

        # Clean up legacy auto-categorized vault/projects/, vault/global/, vault/README.md, vault/latest-context.md
        for obsolete_dir in (self.vault_dir / "projects", self.vault_dir / "global"):
            if obsolete_dir.is_symlink():
                obsolete_dir.unlink()
            elif obsolete_dir.is_dir():
                shutil.rmtree(obsolete_dir, ignore_errors=True)
        for obsolete_file in (self.vault_dir / "README.md", self.vault_dir / "latest-context.md"):
            if obsolete_file.is_symlink() or obsolete_file.is_file():
                try:
                    obsolete_file.unlink()
                except OSError:
                    pass
        self._init_vault_skeleton()

        title_maps = {
            "meta": self._load_session_titles(),
            "agy": load_agy_custom_titles(),
            "claude": load_claude_custom_titles(),
            "codex": load_codex_index_titles(),
        }
        # Ensure all major historical projects (>=80 msgs) and AGY hand-named sessions have Threads
        self.ensure_major_threads(title_maps=title_maps)

        # 1. Render long-term Threads first and build session -> thread_stem link map
        all_threads = self.threads.list(include_archived=False)
        by_id = {t.id: t for t in self.threads.list(include_archived=True)}
        children_map = self.threads.children_map()
        thread_link_map: Dict[Tuple[str, str], str] = {}
        rendered_threads: List[Tuple[Thread, str, int]] = []
        valid_thread_files: Set[str] = set()

        for t in all_threads:
            stem = self.refresh_thread_note(t, children_map=children_map, all_threads_by_id=by_id)
            if stem:
                valid_thread_files.add(f"{stem}.md")
                rows = self._fetch_thread_events(t)
                rendered_threads.append((t, stem, len(rows)))
                for pair in t.all_native_pairs():
                    thread_link_map[pair] = f"threads/{stem}"

        # Clean stale notes in vault/threads/
        threads_vdir = self.vault_dir / "threads"
        if threads_vdir.is_dir():
            for md in threads_vdir.glob("*.md"):
                if md.name not in valid_thread_files:
                    try:
                        md.unlink()
                    except OSError:
                        pass

        # 2. Render all individual session archive notes
        sessions = self.conn.execute(
            "SELECT DISTINCT agent, session_id FROM events"
        ).fetchall()
        for row in sessions:
            self.refresh_session_note(
                row["agent"],
                row["session_id"],
                fork_parents=fork_parents,
                title_maps=title_maps,
                thread_link_map=thread_link_map,
            )

        # 3. Refresh INDEX.md, TIMELINE.md, bound repo .agent-sync/, and global latest-context.md
        self.refresh_vault_index(rendered_threads=rendered_threads)
        self.refresh_timeline(title_maps=title_maps, thread_link_map=thread_link_map)
        projects = self.conn.execute(
            "SELECT DISTINCT project_key FROM events WHERE project_key != 'global'"
        ).fetchall()
        for row in projects:
            self.refresh_project_context(row["project_key"])
        self.refresh_latest_context()
        return len(sessions)

    def list_recent_sessions(self, limit: int = 10) -> List[dict]:
        rows = self.conn.execute(
            """
            SELECT agent, session_id, device, project_key,
                   MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS msg_count
            FROM events
            GROUP BY agent, session_id
            ORDER BY last_ts DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _is_handoff_stub_session(self, agent: str, session_id: str) -> bool:
        """True if a brand-new session only contains a bare handoff prompt like '接力'."""
        rows = self.conn.execute(
            "SELECT role, text FROM events WHERE agent = ? AND session_id = ? ORDER BY ts ASC LIMIT 4",
            (agent, session_id),
        ).fetchall()
        if not rows or len(rows) > 2:
            return False
        user_texts = [r["text"].strip() for r in rows if r["role"] == "user"]
        if not user_texts:
            return False
        for ut in user_texts:
            low = re.sub(r"\s+", " ", ut).strip().casefold()
            if not (low in ("接力", "继续", "继续刚才的") or low.startswith("接力 ") or low.startswith("接力:")):
                return False
        return True

    def build_handoff_pack(
        self,
        project_key: Optional[str] = None,
        limit: int = 16,
        thread_id: Optional[str] = None,
        thread_query: Optional[str] = None,
    ) -> str:
        """Build a concise, ready-to-paste handoff prompt for any agent window."""
        chosen_thread: Optional[Thread] = None
        if thread_id:
            try:
                chosen_thread = self.threads.get(thread_id)
            except ThreadError:
                pass
        elif thread_query:
            try:
                chosen_thread = self.threads.get(thread_query)
            except ThreadError:
                pass

        rows = []
        scope = ""
        if chosen_thread is not None:
            rows = self._fetch_thread_events(chosen_thread, limit=limit)
            scope = f"Thread {chosen_thread.id} ({chosen_thread.name})"
        elif project_key:
            rows = self.tail(limit=limit, project_key=project_key)
            scope = project_key
            # Try finding associated thread of the latest session in this project
            if rows:
                chosen_thread = self.threads.find_by_native(rows[-1]["agent"], rows[-1]["session_id"])
        else:
            recent = self.list_recent_sessions(limit=10)
            if not recent:
                return "(No synced conversation history yet.)"
            top = next(
                (s for s in recent if not self._is_handoff_stub_session(s["agent"], s["session_id"])),
                recent[0],
            )
            chosen_thread = self.threads.find_by_native(top["agent"], top["session_id"])
            if chosen_thread is not None:
                rows = self._fetch_thread_events(chosen_thread, limit=limit)
                scope = f"Thread {chosen_thread.id} ({chosen_thread.name})"
            else:
                scope = f"{top['agent']}:{top['session_id'][:12]}"
                rows = list(reversed(self.conn.execute(
                    """
                    SELECT ts, device, agent, project_key, session_id, role, text
                    FROM events
                    WHERE agent = ? AND session_id = ?
                    ORDER BY ts DESC
                    LIMIT ?
                    """,
                    (top["agent"], top["session_id"], limit),
                ).fetchall()))

        lines = [
            "请接力以下跨 Agent 同步的最近上下文：先按时间正序列出最近 4~6 条聊天记录（格式：`- [MM-DD HH:MM] <agent>（我/助手）：<核心内容摘要>`），再用 2~3 行总结当前进度与下一步，然后直接继续后续工作：",
            "",
            f"- Scope: `{scope}`",
        ]
        if chosen_thread is not None:
            lines.append(f"- Thread ID: `{chosen_thread.id}`")
            lines.append(f"- Thread Name: `{chosen_thread.name}`")
            if chosen_thread.workspaces:
                lines.append(f"- Workspaces: `{', '.join(chosen_thread.workspaces)}`")
        if project_key and project_key != "global":
            mem = self.memory_file_for(project_key)
            if mem.exists():
                mem_body = mem.read_text(encoding="utf-8").strip()
                if len(mem_body.splitlines()) > 3:
                    lines.extend(["", "## Project Long-Term Memory", "", mem_body[:2000]])
        lines.extend(["", "## Recent Conversation Timeline", ""])
        lines.extend(self._render_turns_markdown(rows, max_chars=900, show_agent_switches=bool(chosen_thread)))
        return "\n".join(lines).rstrip() + "\n"

    def tail(self, limit: int = 20, project_key: Optional[str] = None, agent: Optional[str] = None) -> List[sqlite3.Row]:
        clauses = []
        params: list = []
        if project_key:
            clauses.append("project_key = ?")
            params.append(project_key)
        if agent:
            clauses.append("agent = ?")
            params.append(agent)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT ts, device, agent, project_key, session_id, role, text FROM events {where} ORDER BY ts DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        return list(reversed(rows))

    def search(self, query: str, limit: int = 20, project_key: Optional[str] = None) -> List[sqlite3.Row]:
        if project_key:
            return self.conn.execute(
                """
                SELECT e.ts, e.device, e.agent, e.project_key, e.session_id, e.role, e.text
                FROM events_fts f
                JOIN events e ON e.event_id = f.event_id
                WHERE events_fts MATCH ? AND e.project_key = ?
                ORDER BY e.ts DESC
                LIMIT ?
                """,
                (query, project_key, limit),
            ).fetchall()
        return self.conn.execute(
            """
            SELECT e.ts, e.device, e.agent, e.project_key, e.session_id, e.role, e.text
            FROM events_fts f
            JOIN events e ON e.event_id = f.event_id
            WHERE events_fts MATCH ?
            ORDER BY e.ts DESC
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()

    def stats(self) -> dict:
        total = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        by_agent = {
            r["agent"]: r["cnt"]
            for r in self.conn.execute("SELECT agent, COUNT(*) AS cnt FROM events GROUP BY agent").fetchall()
        }
        by_device = {
            r["device"]: r["cnt"]
            for r in self.conn.execute("SELECT device, COUNT(*) AS cnt FROM events GROUP BY device").fetchall()
        }
        projects = [
            dict(r)
            for r in self.conn.execute(
                "SELECT project_key, local_path, updated_at FROM project_registry ORDER BY updated_at DESC"
            ).fetchall()
        ]
        children_map = self.threads.children_map()
        all_threads = self.threads.list(include_archived=False)
        composite_threads = [t for t in all_threads if self._is_composite_thread(t, children_map)]
        return {
            "device_id": self.device_id,
            "data_dir": str(self.data_dir),
            "vault_dir": str(self.vault_dir),
            "latest_context": str(self.latest_context_path),
            "total_events": total,
            "by_agent": by_agent,
            "by_device": by_device,
            "threads_total": len(all_threads),
            "threads_composite": len(composite_threads),
            "projects": projects,
        }
