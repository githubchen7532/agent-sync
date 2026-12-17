"""Incremental JSONL parsers for isolated Claude Code, Codex, and Antigravity."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Dict, Iterable, List, Optional, Tuple

HOME = Path.home()
ISO_ROOT = HOME / ".local/share/claude-desktop-isolation"
HOST_CLAUDE_PROJECTS = HOME / ".claude/projects"
CLAUDE_GUARD_DIR = HOME / ".claude-guard"
CODEX_SESSIONS_DIR = HOME / ".codex/sessions"
CODEX_ARCHIVED_DIR = HOME / ".codex/archived_sessions"
ANTIGRAVITY_BRAIN_DIR = HOME / ".gemini/antigravity-cli/brain"
ANTIGRAVITY_DESKTOP_BRAIN_DIR = HOME / ".gemini/antigravity/brain"

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
PATH_HINT_RE = re.compile(r"/home/[^/\s\"'`]+/([^/\s\"'`.][^/\s\"'`]*)")
WIN_PATH_HINT_RE = re.compile(r"([A-Za-z]:\\(?:[^\\\s\"'`<>|]+\\){0,3}[^\\\s\"'`<>|]+)")

CODEX_SYSTEM_PREFIXES = (
    "<environment_context>",
    "<INSTRUCTIONS>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "# AGENTS.md instructions",
    "<user_instructions>",
    "<skill>",
)


@dataclass
class RawMessage:
    agent: str
    session_id: str
    ts: str
    role: str
    text: str
    cwd: Optional[str] = None
    source_file: str = ""
    line_no: int = 0


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_ts(value: Optional[str], fallback_mtime: Optional[float] = None) -> str:
    if isinstance(value, str) and value.strip():
        s = value.strip()
        if s.endswith("Z"):
            return s
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    if fallback_mtime is not None:
        return datetime.fromtimestamp(fallback_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return utc_now_iso()


def read_active_iso_workspace(mode: str) -> Optional[str]:
    marker = CLAUDE_GUARD_DIR / f"active-workspace.{mode}"
    try:
        val = marker.read_text(encoding="utf-8").strip()
        if val and Path(val).is_dir():
            return str(Path(val).resolve())
    except OSError:
        pass
    return None


CLAUDE_NOISE_PREFIXES = (
    "<command-name>",
    "<local-command-stdout>",
    "<local-command-caveat>",
    "<system-reminder>",
    "<task-notification>",
)

CLAUDE_NOISE_EXACT = {
    "No response requested.",
}


def is_claude_noise_text(text: str) -> bool:
    stripped = (text or "").lstrip()
    if not stripped:
        return True
    if stripped.strip() in CLAUDE_NOISE_EXACT:
        return True
    return any(stripped.startswith(prefix) for prefix in CLAUDE_NOISE_PREFIXES)


def _extract_claude_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text", "")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return "\n".join(parts).strip()
    return ""


def parse_claude_line(
    obj: dict,
    agent_name: str,
    session_id: str,
    mode: str,
    source_file: str,
    line_no: int,
    mtime: float,
    session_cwds: Dict[str, str],
) -> Optional[RawMessage]:
    t = obj.get("type")
    if t not in ("user", "assistant"):
        return None
    if obj.get("isSidechain") or obj.get("isCompactSummary") or obj.get("isVisibleInTranscriptOnly"):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    text = _extract_claude_text(msg.get("content"))
    if not text:
        return None
    # Skip local command XML and internal Claude system-reminder / notification noise
    if is_claude_noise_text(text):
        return None
    sid = str(obj.get("sessionId") or session_id)
    cwd = obj.get("cwd")
    if cwd == "/work" or (isinstance(cwd, str) and cwd.startswith("/work/")):
        mapped = session_cwds.get(sid) or read_active_iso_workspace(mode)
        if mapped:
            cwd = mapped
    if isinstance(cwd, str) and cwd and cwd != "/work":
        session_cwds[sid] = cwd
    return RawMessage(
        agent=agent_name,
        session_id=sid,
        ts=normalize_ts(obj.get("timestamp"), mtime),
        role="user" if t == "user" else "assistant",
        text=text,
        cwd=session_cwds.get(sid) or (cwd if cwd != "/work" else None),
        source_file=source_file,
        line_no=line_no,
    )


def _is_codex_system_text(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in CODEX_SYSTEM_PREFIXES)


def parse_codex_line(
    obj: dict,
    session_id: str,
    source_file: str,
    line_no: int,
    mtime: float,
    session_cwds: Dict[str, str],
) -> Optional[RawMessage]:
    t = obj.get("type")
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return None
    if t in ("session_meta", "turn_context"):
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd:
            session_cwds[session_id] = cwd
        return None
    if t != "response_item" or payload.get("type") != "message":
        return None
    role = payload.get("role")
    if role not in ("user", "assistant"):
        return None
    content = payload.get("content")
    parts = []
    if isinstance(content, list):
        want_type = "input_text" if role == "user" else "output_text"
        for block in content:
            if isinstance(block, dict) and block.get("type") in (want_type, "text"):
                txt = block.get("text", "")
                if isinstance(txt, str) and txt.strip():
                    if role == "user" and _is_codex_system_text(txt):
                        continue
                    parts.append(txt.strip())
    elif isinstance(content, str) and content.strip():
        if not (role == "user" and _is_codex_system_text(content)):
            parts.append(content.strip())
    text = "\n".join(parts).strip()
    if not text:
        return None
    return RawMessage(
        agent="codex",
        session_id=session_id,
        ts=normalize_ts(obj.get("timestamp"), mtime),
        role=role,
        text=text,
        cwd=session_cwds.get(session_id),
        source_file=source_file,
        line_no=line_no,
    )


def _infer_project_from_text(text: str) -> Optional[str]:
    home_str = str(HOME.resolve())
    for match in PATH_HINT_RE.finditer(text):
        candidate = Path(home_str) / match.group(1)
        if candidate.is_dir() and (candidate / ".git").exists():
            return str(candidate)
    if Path(".").drive:
        for match in WIN_PATH_HINT_RE.finditer(text):
            p = Path(match.group(1))
            for candidate in (p, *p.parents):
                if candidate.parent == candidate:
                    break
                try:
                    if candidate.is_dir() and (candidate / ".git").exists():
                        return str(candidate)
                except OSError:
                    break
    return None


def parse_antigravity_line(
    obj: dict,
    session_id: str,
    source_file: str,
    line_no: int,
    mtime: float,
    session_cwds: Dict[str, str],
) -> Optional[RawMessage]:
    t = obj.get("type")
    if t == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
        raw = obj.get("content", "")
        if not isinstance(raw, str) or not raw.strip():
            return None
        matches = USER_REQ_RE.findall(raw)
        text = "\n".join(m.strip() for m in matches if m.strip()) if matches else raw.strip()
        if not text:
            return None
        inferred = _infer_project_from_text(text)
        if inferred:
            session_cwds[session_id] = inferred
        return RawMessage(
            agent="antigravity",
            session_id=session_id,
            ts=normalize_ts(obj.get("created_at"), mtime),
            role="user",
            text=text,
            cwd=session_cwds.get(session_id),
            source_file=source_file,
            line_no=line_no,
        )
    if t == "PLANNER_RESPONSE":
        # Check tool_calls for workspace path hints even when there is no visible reply yet
        tool_calls = obj.get("tool_calls")
        if isinstance(tool_calls, list) and session_id not in session_cwds:
            inferred = _infer_project_from_text(json.dumps(tool_calls, ensure_ascii=False))
            if inferred:
                session_cwds[session_id] = inferred
        text = obj.get("content", "")
        if not isinstance(text, str) or not text.strip():
            return None
        if session_id not in session_cwds:
            inferred = _infer_project_from_text(text)
            if inferred:
                session_cwds[session_id] = inferred
        return RawMessage(
            agent="antigravity",
            session_id=session_id,
            ts=normalize_ts(obj.get("created_at"), mtime),
            role="assistant",
            text=text.strip(),
            cwd=session_cwds.get(session_id),
            source_file=source_file,
            line_no=line_no,
        )
    return None


_CODEX_META_CACHE: Dict[str, Tuple[float, int, str, Optional[str], bool]] = {}


def peek_codex_meta(path: Path) -> Tuple[str, Optional[str], bool]:
    """Return (thread_id, forked_from_id, is_subagent) from the first line of a Codex rollout."""
    fallback = path.name[:-len(".jsonl.zst")] if path.name.endswith(".jsonl.zst") else path.stem
    try:
        st = path.stat()
    except OSError:
        return fallback, None, False
    key = str(path)
    cached = _CODEX_META_CACHE.get(key)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2], cached[3], cached[4]

    first = ""
    try:
        if path.suffix == ".zst":
            for line in _iter_zst_lines(path):
                first = line
                break
        else:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                first = fh.readline()
    except OSError:
        return fallback, None, False

    thread_id = fallback
    forked_from: Optional[str] = None
    is_subagent = False
    try:
        obj = json.loads(first)
        if isinstance(obj, dict) and obj.get("type") == "session_meta":
            pl = obj.get("payload")
            if isinstance(pl, dict):
                src = pl.get("source")
                if isinstance(src, dict) and "subagent" in src:
                    is_subagent = True
                tid = pl.get("id") or pl.get("session_id")
                if isinstance(tid, str) and tid.strip():
                    thread_id = tid.strip()
                ff = pl.get("forked_from_id")
                if isinstance(ff, str) and ff.strip():
                    forked_from = ff.strip()
    except ValueError:
        pass

    _CODEX_META_CACHE[key] = (st.st_mtime, st.st_size, thread_id, forked_from, is_subagent)
    return thread_id, forked_from, is_subagent


def codex_fork_parents() -> Dict[str, str]:
    """Return {thread_id: forked_from_id} for all user-forked Codex threads."""
    out: Dict[str, str] = {}
    for codex_dir in (CODEX_SESSIONS_DIR, CODEX_ARCHIVED_DIR):
        if not codex_dir.is_dir():
            continue
        for pat in ("*.jsonl", "*.jsonl.zst"):
            for path in codex_dir.rglob(pat):
                if not path.is_file():
                    continue
                tid, ff, is_sub = peek_codex_meta(path)
                if not is_sub and ff:
                    out[tid] = ff
    return out


def discover_sources() -> List[Tuple[str, Path, str, str]]:
    """Return list of (kind, file_path, session_id, extra_mode)."""
    sources: List[Tuple[str, Path, str, str]] = []

    # 1. Isolated Claude Code CLI & Desktop
    for mode, profile_dir, agent_label in (
        ("cli", ISO_ROOT / "cli-profile/.claude/projects", "claude-cli-iso"),
        ("desktop", ISO_ROOT / "profile/.claude/projects", "claude-desktop-iso"),
    ):
        if profile_dir.is_dir():
            for path in profile_dir.rglob("*.jsonl"):
                if path.is_file() and "subagents" not in path.parts:
                    sources.append((agent_label, path, path.stem, mode))

    # 1b. Host legacy Claude Code projects (read-only text extraction, never touches credentials)
    if HOST_CLAUDE_PROJECTS.is_dir():
        for path in HOST_CLAUDE_PROJECTS.rglob("*.jsonl"):
            if path.is_file() and "subagents" not in path.parts:
                sources.append(("claude-host", path, path.stem, "host"))

    # 2. Codex sessions (live, archived, and zstd-compressed historical rollouts;
    # skip internal subagents, merge paginated windows by real thread_id)
    for codex_dir in (CODEX_SESSIONS_DIR, CODEX_ARCHIVED_DIR):
        if codex_dir.is_dir():
            for pat in ("*.jsonl", "*.jsonl.zst"):
                for path in codex_dir.rglob(pat):
                    if not path.is_file():
                        continue
                    tid, ff, is_sub = peek_codex_meta(path)
                    if is_sub:
                        continue
                    sources.append(("codex", path, tid, ff or ""))

    # 3. Antigravity transcripts (CLI + Desktop App)
    for brain_dir in (ANTIGRAVITY_BRAIN_DIR, ANTIGRAVITY_DESKTOP_BRAIN_DIR):
        if brain_dir.is_dir():
            for conv_dir in brain_dir.iterdir():
                if not conv_dir.is_dir():
                    continue
                tpath = conv_dir / ".system_generated/logs/transcript.jsonl"
                if tpath.is_file():
                    sources.append(("antigravity", tpath, conv_dir.name, ""))

    return sources


def _iter_zst_lines(path: Path):
    try:
        import io
        import zstandard as zstd

        dctx = zstd.ZstdDecompressor()
        with path.open("rb") as fh, dctx.stream_reader(fh) as reader:
            text_stream = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
            for line in text_stream:
                yield line
        return
    except Exception:
        pass
    import shutil
    import subprocess

    zstdcat = shutil.which("zstdcat")
    if not zstdcat:
        return
    proc = subprocess.Popen([zstdcat, str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            yield raw.decode("utf-8", errors="replace")
    finally:
        proc.stdout.close()
        proc.wait()


def parse_file_incremental(
    kind: str,
    path: Path,
    session_id: str,
    mode: str,
    offset: int,
    line_no: int,
    session_cwds: Dict[str, str],
) -> Tuple[List[RawMessage], int, int]:
    """Read complete lines appended after byte `offset`."""
    messages: List[RawMessage] = []
    try:
        st = path.stat()
    except OSError:
        return messages, offset, line_no
    if st.st_size < offset:
        offset = 0
        line_no = 0
    if st.st_size == offset:
        return messages, offset, line_no

    if path.suffix == ".zst":
        zst_line = 0
        for line in _iter_zst_lines(path):
            zst_line += 1
            if zst_line <= line_no:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if kind == "codex":
                msg = parse_codex_line(obj, session_id, str(path), zst_line, st.st_mtime, session_cwds)
                if msg is not None:
                    messages.append(msg)
        return messages, st.st_size, zst_line

    with path.open("rb") as fh:
        fh.seek(offset)
        while True:
            raw = fh.readline()
            if not raw or not raw.endswith(b"\n"):
                # Wait for partial line to finish flushing
                break
            offset = fh.tell()
            line_no += 1
            try:
                obj = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            msg: Optional[RawMessage] = None
            if kind in ("claude-cli-iso", "claude-desktop-iso", "claude-host"):
                msg = parse_claude_line(obj, kind, session_id, mode, str(path), line_no, st.st_mtime, session_cwds)
            elif kind == "codex":
                msg = parse_codex_line(obj, session_id, str(path), line_no, st.st_mtime, session_cwds)
            elif kind == "antigravity":
                msg = parse_antigravity_line(obj, session_id, str(path), line_no, st.st_mtime, session_cwds)
            if msg is not None:
                messages.append(msg)
    return messages, offset, line_no
