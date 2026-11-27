"""Conflict-free per-device JSONL event log + SQLite FTS5 + Obsidian Vault + Handoff projections."""
from datetime import datetime, timezone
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
from .parsers import RawMessage
from .redactor import redact_text

HOME = Path.home().resolve()
DATA_DIR = HOME / ".local/share/agent-sync"
EVENTS_DIR = DATA_DIR / "events"
DB_PATH = DATA_DIR / "index.db"
MAX_TEXT_CHARS = 4000
MAX_LIVE_EVENTS = 30
MAX_LATEST_EVENTS = 20
MAX_LIVE_ITEM_CHARS = 1200

EXCLUDED_PROJECT_DIRS = {
    HOME,
    Path("/"),
    Path("/tmp"),
    Path("/var"),
    Path("/etc"),
    Path("/usr"),
    Path("/opt"),
}

GIT_URL_RE = re.compile(
    r"^(?:git@([^:]+):|https?://(?:[^@]+@)?([^/]+)/|ssh://(?:[^@]+@)?([^/:]+)(?::\d+)?/)(.+?)(?:\.git)?/?$"
)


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
    for forbidden in (".ssh", ".gnupg", ".aws", ".config", ".local", ".claude", ".codex", ".gemini", ".cache"):
        fdir = HOME / forbidden
        if resolved == fdir or resolved.is_relative_to(fdir):
            return False
    return True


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


class SyncStore:
    def __init__(self, data_dir: Path = DATA_DIR, device_id: Optional[str] = None):
        self.data_dir = Path(data_dir)
        self.events_dir = self.data_dir / "events"
        self.memory_dir = self.events_dir / "memory"
        self.vault_dir = self.data_dir / "vault"
        self.latest_context_path = self.data_dir / "latest-context.md"
        self.db_path = self.data_dir / "index.db"
        self.device_id = device_id or get_device_id()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.events_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.memory_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.vault_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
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
        _ensure_symlink(self.vault_dir / "global/MEMORY.md", global_mem)
        _ensure_symlink(self.vault_dir / "latest-context.md", self.latest_context_path)
        readme = self.vault_dir / "README.md"
        if not readme.exists():
            readme.write_text(
                "# Agent Knowledge Vault (Obsidian Compatible)\n\n"
                "- `latest-context.md`: Most recent cross-agent conversation for instant handoff (`接力`).\n"
                "- `global/MEMORY.md`: Curated global long-term memory (synced across devices via Git).\n"
                "- `projects/<project>/MEMORY.md`: Per-project long-term memory (also mirrored to `<project>/.agent-sync/MEMORY.md`).\n"
                "- `projects/<project>/live-context.md`: Latest cross-agent turns for each project.\n"
                "- `sessions/<agent>/`: Full per-session Markdown archives.\n",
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

    def append_local_messages(self, messages: List[RawMessage]) -> Tuple[int, List[str], List[Tuple[str, str]]]:
        """Persist redacted local messages to this device's JSONL log and local SQLite."""
        added = 0
        touched_projects: Set[str] = set()
        touched_sessions: Set[Tuple[str, str]] = set()
        dev_dir = self.events_dir / self.device_id
        dev_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        by_month: Dict[str, List[dict]] = {}
        for msg in messages:
            cleaned = redact_text(msg.text).strip()
            if not cleaned:
                continue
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

    def ingest_event_files(self) -> Tuple[int, List[str], List[Tuple[str, str]]]:
        """Import any new events from all device directories (e.g. after git pull)."""
        added = 0
        touched_projects: Set[str] = set()
        touched_sessions: Set[Tuple[str, str]] = set()
        for dev_dir in sorted(self.events_dir.iterdir()):
            if not dev_dir.is_dir() or dev_dir.name.startswith(".") or dev_dir.name == "memory":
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
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with mem_file.open("a", encoding="utf-8") as fh:
            fh.write(f"\n- [{ts}] ({self.device_id}) {cleaned}\n")
        if project_key and project_key != "global":
            self.refresh_project_context(project_key)
        elif os.name == "nt":
            _ensure_symlink(self.vault_dir / "global/MEMORY.md", mem_file)
        return mem_file

    def _render_turns_markdown(self, rows, max_chars: int = MAX_LIVE_ITEM_CHARS) -> List[str]:
        lines: List[str] = []
        for r in rows:
            role_label = "User" if r["role"] == "user" else "Assistant"
            body = r["text"].strip()
            if len(body) > max_chars:
                body = body[:max_chars] + "\n... [truncated]"
            lines.append(f"### [{r['ts']}] `{r['agent']}` @ `{r['device']}` — **{role_label}**")
            lines.append("")
            lines.append(body)
            lines.append("")
        return lines

    def refresh_latest_context(self):
        """Render global ~/.local/share/agent-sync/latest-context.md for zero-directory handoff."""
        recent_sessions = self.list_recent_sessions(limit=5)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            "# Latest Cross-Agent Context (Global Handoff)",
            "",
            f"- Last Synced (UTC): `{now}`",
            "",
        ]
        if not recent_sessions:
            lines.append("(No synced conversations yet.)")
            _atomic_write(self.latest_context_path, "\n".join(lines) + "\n")
            return

        top = recent_sessions[0]
        lines.extend([
            "## Most Recent Active Session",
            f"- Agent: `{top['agent']}` @ `{top['device']}`",
            f"- Project: `{top['project_key']}`",
            f"- Session ID: `{top['session_id']}`",
            f"- Last Activity: `{top['last_ts']}`",
            "",
            "## Recent Sessions Index",
        ])
        for s in recent_sessions:
            lines.append(
                f"- `{s['last_ts']}` | `{s['agent']}` @ `{s['device']}` | `{s['project_key']}` | `{s['session_id'][:12]}` ({s['msg_count']} msgs)"
            )
        lines.extend(["", "---", "", "## Recent Turns (Latest Active Thread)", ""])

        # If top session belongs to a specific project, show latest cross-agent turns for that project;
        # otherwise show latest turns of the top session itself.
        if top["project_key"] != "global":
            rows = list(reversed(self.conn.execute(
                """
                SELECT ts, device, agent, session_id, role, text
                FROM events
                WHERE project_key = ?
                ORDER BY ts DESC
                LIMIT ?
                """,
                (top["project_key"], MAX_LATEST_EVENTS),
            ).fetchall()))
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

        lines.extend(self._render_turns_markdown(rows))
        _atomic_write(self.latest_context_path, "\n".join(lines).rstrip() + "\n")
        if os.name == "nt":
            _ensure_symlink(self.vault_dir / "latest-context.md", self.latest_context_path)

    def refresh_project_context(self, project_key: str):
        """Render `<project>/.agent-sync/live-context.md`, `MEMORY.md`, and vault project views."""
        if not project_key or project_key == "global":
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
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = [
            "# Live Cross-Agent & Cross-Device Context",
            "",
            f"- Project Key: `{project_key}`",
            f"- Last Synced (UTC): `{now}`",
            f"- Entries Shown: {len(rows)} (most recent across all synced agents & devices)",
            "",
            "---",
            "",
        ]
        lines.extend(self._render_turns_markdown(rows))
        content = "\n".join(lines).rstrip() + "\n"

        slug = project_slug(project_key)
        vault_proj = self.vault_dir / "projects" / slug
        _atomic_write(vault_proj / "live-context.md", content)

        mem_file = self.memory_file_for(project_key)
        if not mem_file.exists():
            mem_file.write_text(
                f"# Long-Term Memory — `{project_key}`\n\n"
                "Record stable architectural decisions, gotchas, commands, and conventions for this project.\n",
                encoding="utf-8",
            )
        _ensure_symlink(vault_proj / "MEMORY.md", mem_file)
        mem_text = mem_file.read_text(encoding="utf-8")

        for proj_path in self.project_paths_for(project_key):
            sync_dir = proj_path / ".agent-sync"
            try:
                _atomic_write(sync_dir / "live-context.md", content)
                _atomic_write(sync_dir / "MEMORY.md", mem_text)
            except OSError:
                continue

    def _load_session_titles(self) -> Dict[Tuple[str, str], str]:
        out: Dict[Tuple[str, str], str] = {}
        for dev_dir in self.events_dir.iterdir():
            if not dev_dir.is_dir() or dev_dir.name.startswith(".") or dev_dir.name == "memory":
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

    def refresh_session_note(self, agent: str, session_id: str, fork_parents: Optional[Dict[str, str]] = None):
        """Render one Obsidian Markdown archive note for (agent, session_id)."""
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
            sig = (r["ts"], r["role"], r["text"][:200])
            if sig in seen_turns:
                continue
            seen_turns.add(sig)
            rows.append(r)
        first = rows[0]
        last = rows[-1]
        date_prefix = first["ts"][:10] if len(first["ts"]) >= 10 else "unknown-date"
        safe_sid = re.sub(r"[^A-Za-z0-9._-]+", "-", session_id)[:24]
        short_sid = re.sub(r"[^A-Za-z0-9]+", "", session_id)[-8:] or safe_sid[:8]
        titles = self._load_session_titles()
        title = titles.get((agent, session_id), "")
        if not title:
            for r in rows:
                if r["role"] == "user":
                    first_line = next((ln.strip() for ln in r["text"].splitlines() if ln.strip()), "")
                    if first_line and first_line not in ("接力", "继续", "继续刚才的"):
                        title = first_line[:48]
                        break
        if not title:
            title = session_id[:12]
        safe_title = re.sub(r'[\\/:*?"<>|\r\n\t#\[\]^|]+', " ", title)
        safe_title = re.sub(r"\s+", " ", safe_title).strip(" ._-")[:48] or "untitled"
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
        yaml_title = title.replace('"', '\\"')
        lines = [
            "---",
            f'title: "{yaml_title}"',
            f"agent: {agent}",
            f"device: {first['device']}",
            f"project_key: {last['project_key']}",
            f"session_id: {session_id}",
        ]
        if forked_from:
            lines.append(f"forked_from: {forked_from}")
        lines += [
            f"started_at: {first['ts']}",
            f"updated_at: {last['ts']}",
            f"messages: {len(rows)}",
            "---",
            "",
            f"# {branch_tag}{title}",
            "",
            f"- Agent: `{agent}` @ `{first['device']}` | Project: `{last['project_key']}` | Date: `{date_prefix}`"
            + (f" | Forked from: `{forked_from}`" if forked_from else ""),
            "",
        ]
        lines.extend(self._render_turns_markdown(rows, max_chars=MAX_TEXT_CHARS))
        _atomic_write(note_path, "\n".join(lines).rstrip() + "\n")

    def rebuild_vault(self) -> int:
        from .parsers import codex_fork_parents
        fork_parents = codex_fork_parents()
        sessions = self.conn.execute(
            "SELECT DISTINCT agent, session_id FROM events"
        ).fetchall()
        for row in sessions:
            self.refresh_session_note(row["agent"], row["session_id"], fork_parents=fork_parents)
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

    def build_handoff_pack(self, project_key: Optional[str] = None, limit: int = 16) -> str:
        """Build a concise, ready-to-paste handoff prompt for any agent window."""
        if project_key:
            rows = self.tail(limit=limit, project_key=project_key)
            scope = project_key
        else:
            recent = self.list_recent_sessions(limit=1)
            if not recent:
                return "(No synced conversation history yet.)"
            top = recent[0]
            if top["project_key"] != "global":
                scope = top["project_key"]
                rows = self.tail(limit=limit, project_key=scope)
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
            "请接力以下跨 Agent 同步的最近上下文，先用 3 行确认当前进度，再直接继续后续工作：",
            "",
            f"- Scope: `{scope}`",
        ]
        if project_key and project_key != "global":
            mem = self.memory_file_for(project_key)
            if mem.exists():
                mem_body = mem.read_text(encoding="utf-8").strip()
                if len(mem_body.splitlines()) > 3:
                    lines.extend(["", "## Project Long-Term Memory", "", mem_body[:2000]])
        lines.extend(["", "## Recent Conversation Timeline", ""])
        lines.extend(self._render_turns_markdown(rows, max_chars=900))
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
        by_agent = dict(
            self.conn.execute("SELECT agent, COUNT(*) FROM events GROUP BY agent").fetchall()
        )
        by_device = dict(
            self.conn.execute("SELECT device, COUNT(*) FROM events GROUP BY device").fetchall()
        )
        projects = [
            dict(r)
            for r in self.conn.execute(
                "SELECT project_key, local_path, updated_at FROM project_registry ORDER BY updated_at DESC"
            ).fetchall()
        ]
        return {
            "device_id": self.device_id,
            "total_events": total,
            "by_agent": by_agent,
            "by_device": by_device,
            "projects": projects,
            "vault_dir": str(self.vault_dir),
            "latest_context": str(self.latest_context_path),
        }
