"""Cross-agent Thread layer: one long-lived logical conversation across multiple agents & workspaces.

Stored in ``events/threads/t-YYYYMMDD-xxxxxx.json`` (backward-compatible with existing files)
and synced across devices via the private Git repository.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
from typing import Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = 1
MAX_NAME_CHARS = 200
THREAD_ID_RE = re.compile(r"^t-\d{8}-[0-9a-f]{6}$")
THREAD_TAG_RE = re.compile(r"(?:〔|\[)\s*thread\s*:\s*(t-\d{8}-[0-9a-f]{6})\s*(?:〕|\])", re.IGNORECASE)
AGENT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class ThreadError(ValueError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def clean_name(name: str) -> str:
    cleaned = " ".join((name or "").split())
    if not cleaned:
        raise ThreadError("thread name cannot be empty")
    if len(cleaned) > MAX_NAME_CHARS:
        cleaned = cleaned[:MAX_NAME_CHARS].rstrip()
    return cleaned


def _atomic_write(target: Path, content: str):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp"
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def extract_thread_tag(text: str) -> Optional[str]:
    if not text:
        return None
    m = THREAD_TAG_RE.search(text)
    return m.group(1) if m else None


@dataclass
class Thread:
    id: str
    name: str
    created_at: str
    updated_at: str
    projects: List[str] = field(default_factory=list)
    workspaces: List[str] = field(default_factory=list)
    # agent -> [{"id": native session id, "device": ..., "bound_at": ...}], oldest first
    native_sessions: Dict[str, List[dict]] = field(default_factory=dict)
    last_agent: Optional[str] = None
    parent_thread_id: Optional[str] = None
    links: List[dict] = field(default_factory=list)
    name_locked: bool = False
    pinned: bool = False
    archived: bool = False
    schema: int = SCHEMA_VERSION

    def latest_native(self, agent: str, device: Optional[str] = None) -> Optional[str]:
        for entry in reversed(self.native_sessions.get(agent, [])):
            if device is None or entry.get("device") == device:
                return entry.get("id")
        return None

    def all_native_pairs(self) -> List[Tuple[str, str]]:
        pairs: List[Tuple[str, str]] = []
        seen = set()
        for agent, entries in self.native_sessions.items():
            for e in entries:
                sid = str(e.get("id") or "").strip()
                if sid and (agent, sid) not in seen:
                    seen.add((agent, sid))
                    pairs.append((agent, sid))
        return pairs

    def agents_list(self) -> List[str]:
        return [a for a, entries in self.native_sessions.items() if entries]

    def session_count(self) -> int:
        return len(self.all_native_pairs())

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: dict) -> "Thread":
        try:
            parent = data.get("parent_thread_id")
            if parent is not None:
                parent = str(parent).strip() or None
            return cls(
                id=str(data["id"]),
                name=str(data["name"]),
                created_at=str(data["created_at"]),
                updated_at=str(data.get("updated_at") or data["created_at"]),
                projects=[str(p) for p in data.get("projects") or []],
                workspaces=[str(w) for w in data.get("workspaces") or []],
                native_sessions={
                    str(a): [dict(e) for e in entries if isinstance(e, dict) and e.get("id")]
                    for a, entries in (data.get("native_sessions") or {}).items()
                    if isinstance(entries, list)
                },
                last_agent=data.get("last_agent"),
                parent_thread_id=parent,
                links=[dict(x) for x in (data.get("links") or []) if isinstance(x, dict)],
                name_locked=bool(data.get("name_locked", False)),
                pinned=bool(data.get("pinned", False)),
                archived=bool(data.get("archived", False)),
                schema=int(data.get("schema", SCHEMA_VERSION)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ThreadError(f"invalid thread data: {exc}") from exc


class ThreadStore:
    def __init__(self, threads_dir: Path, device_id: str = "device"):
        self.dir = Path(threads_dir)
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.device_id = device_id

    def meta_path(self, thread_id: str) -> Path:
        return self.dir / f"{thread_id}.json"

    def handoff_path(self, thread_id: str) -> Path:
        return self.dir / thread_id / "handoff.md"

    def _load(self, path: Path) -> Thread:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ThreadError(f"cannot read {path.name}: {exc}") from exc
        if not isinstance(data, dict):
            raise ThreadError(f"cannot read {path.name}: not an object")
        return Thread.from_dict(data)

    def save(self, thread: Thread, touch: bool = True) -> Thread:
        if not THREAD_ID_RE.match(thread.id):
            raise ThreadError(f"invalid thread id: {thread.id}")
        if touch:
            thread.updated_at = utc_now()
        _atomic_write(self.meta_path(thread.id), thread.to_json())
        return thread

    def ids(self) -> List[str]:
        return sorted(p.stem for p in self.dir.glob("t-*.json") if THREAD_ID_RE.match(p.stem))

    def resolve_id(self, ref: str) -> str:
        ref = (ref or "").strip()
        ids = self.ids()
        if ref in ids:
            return ref
        matches = [i for i in ids if i.startswith(ref) or i.endswith(ref)] if len(ref) >= 4 else []
        if not matches and ref:
            folded = clean_name(ref).casefold()
            all_threads = self.list(include_archived=True)
            matches = [t.id for t in all_threads if t.name.casefold() == folded]
            if not matches:
                matches = [t.id for t in all_threads if folded in t.name.casefold()]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ThreadError(f"no thread matches {ref!r}")
        raise ThreadError(f"{ref!r} matches several threads: {', '.join(matches[:8])}")

    def get(self, ref: str) -> Thread:
        return self._load(self.meta_path(self.resolve_id(ref)))

    def list(self, include_archived: bool = False) -> List[Thread]:
        out: List[Thread] = []
        for tid in self.ids():
            try:
                t = self._load(self.meta_path(tid))
            except ThreadError:
                continue
            if include_archived or not t.archived:
                out.append(t)
        out.sort(key=lambda t: t.updated_at, reverse=True)
        return out

    def _new_id(self, created_at: Optional[str] = None) -> str:
        day = (created_at or utc_now())[:10].replace("-", "")
        if not re.fullmatch(r"\d{8}", day):
            day = datetime.now(timezone.utc).strftime("%Y%m%d")
        while True:
            tid = f"t-{day}-{secrets.token_hex(3)}"
            if not self.meta_path(tid).exists():
                return tid

    def new(
        self,
        name: str,
        projects: Iterable[str] = (),
        workspaces: Iterable[str] = (),
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        native_sessions: Optional[Dict[str, List[dict]]] = None,
        last_agent: Optional[str] = None,
        parent_thread_id: Optional[str] = None,
        name_locked: bool = False,
    ) -> Thread:
        now = utc_now()
        created = created_at or now
        t = Thread(
            id=self._new_id(created),
            name=clean_name(name),
            created_at=created,
            updated_at=updated_at or created,
            projects=[k for k in dict.fromkeys(projects) if k],
            workspaces=[w for w in dict.fromkeys(workspaces) if w],
            native_sessions=native_sessions or {},
            last_agent=last_agent,
            parent_thread_id=parent_thread_id,
            name_locked=name_locked,
        )
        self.save(t, touch=False)
        return t

    def rename(self, ref: str, name: str, lock: bool = True) -> Thread:
        t = self.get(ref)
        t.name = clean_name(name)
        if lock:
            t.name_locked = True
        return self.save(t)

    def set_archived(self, ref: str, archived: bool = True) -> Thread:
        t = self.get(ref)
        t.archived = archived
        return self.save(t)

    def set_pinned(self, ref: str, pinned: bool = True) -> Thread:
        t = self.get(ref)
        t.pinned = pinned
        return self.save(t, touch=False)

    def add_workspaces(self, ref: str, workspaces: Iterable[str]) -> Thread:
        t = self.get(ref)
        changed = False
        for ws in workspaces:
            ws = (ws or "").strip()
            if ws and ws not in t.workspaces:
                t.workspaces.append(ws)
                changed = True
        if changed:
            self.save(t, touch=False)
        return t

    def native_index(self) -> Dict[Tuple[str, str], str]:
        out: Dict[Tuple[str, str], str] = {}
        for t in self.list(include_archived=True):
            for agent, sid in t.all_native_pairs():
                out[(agent, sid)] = t.id
        return out

    def find_by_native(self, agent: str, session_id: str) -> Optional[Thread]:
        for t in self.list(include_archived=True):
            if any(e.get("id") == session_id for e in t.native_sessions.get(agent, [])):
                return t
        return None

    def children_map(self) -> Dict[str, List[Thread]]:
        out: Dict[str, List[Thread]] = {}
        for t in self.list(include_archived=True):
            if t.parent_thread_id:
                out.setdefault(t.parent_thread_id, []).append(t)
        return out

    def bind_native(
        self,
        ref: str,
        agent: str,
        session_id: str,
        device: Optional[str] = None,
        reason: Optional[str] = None,
        confidence: Optional[str] = None,
        bound_at: Optional[str] = None,
        touch: bool = True,
    ) -> Thread:
        if not AGENT_RE.match(agent or ""):
            raise ThreadError(f"invalid agent name: {agent!r}")
        session_id = (session_id or "").strip()
        if not session_id:
            raise ThreadError("native session id cannot be empty")
        owner = self.find_by_native(agent, session_id)
        t = self.get(ref)
        if owner is not None and owner.id != t.id:
            raise ThreadError(f"{agent}:{session_id} is already bound to {owner.id} ({owner.name})")
        entries = t.native_sessions.setdefault(agent, [])
        ts = bound_at or utc_now()
        if not any(e.get("id") == session_id for e in entries):
            entries.append({"id": session_id, "device": device or self.device_id, "bound_at": ts})
        if reason:
            already = any(
                lk.get("agent") == agent and lk.get("session_id") == session_id and lk.get("reason") == reason
                for lk in t.links
            )
            if not already:
                t.links.append({
                    "agent": agent,
                    "session_id": session_id,
                    "reason": reason,
                    "confidence": confidence or "manual",
                    "linked_at": utc_now(),
                })
        t.last_agent = agent
        return self.save(t, touch=touch)

    def set_parent(self, child_ref: str, parent_ref: Optional[str]) -> Thread:
        child = self.get(child_ref)
        if parent_ref is None:
            child.parent_thread_id = None
            return self.save(child, touch=False)
        parent = self.get(parent_ref)
        if parent.id == child.id:
            raise ThreadError("a thread cannot be its own parent")
        # Cycle detection
        cur = parent
        seen = {child.id}
        while cur.parent_thread_id:
            if cur.parent_thread_id in seen:
                raise ThreadError("cyclic parent_thread_id detected")
            seen.add(cur.parent_thread_id)
            try:
                cur = self.get(cur.parent_thread_id)
            except ThreadError:
                break
        child.parent_thread_id = parent.id
        return self.save(child, touch=False)

    def merge(
        self,
        target_ref: str,
        source_refs: Iterable[str],
        reason: str = "manual",
        confidence: str = "manual",
        preferred_name: Optional[str] = None,
    ) -> Thread:
        """Merge one or more source threads into target_ref. Raw event logs are never modified."""
        target = self.get(target_ref)
        sources: List[Thread] = []
        seen_ids = {target.id}
        for sref in source_refs:
            src = self.get(sref)
            if src.id in seen_ids:
                continue
            seen_ids.add(src.id)
            sources.append(src)
        if not sources:
            return target

        now = utc_now()
        source_id_set = {s.id for s in sources}
        for src in sources:
            for agent, entries in src.native_sessions.items():
                dst_entries = target.native_sessions.setdefault(agent, [])
                existing_sids = {e.get("id") for e in dst_entries}
                for e in entries:
                    sid = e.get("id")
                    if sid and sid not in existing_sids:
                        dst_entries.append(dict(e))
                        existing_sids.add(sid)
                        target.links.append({
                            "agent": agent,
                            "session_id": sid,
                            "reason": reason,
                            "confidence": confidence,
                            "merged_from": src.id,
                            "linked_at": now,
                        })
            for pk in src.projects:
                if pk and pk not in target.projects:
                    target.projects.append(pk)
            for ws in src.workspaces:
                if ws and ws not in target.workspaces:
                    target.workspaces.append(ws)
            for lk in src.links:
                if lk not in target.links:
                    target.links.append(dict(lk))
            if src.created_at and src.created_at < target.created_at:
                target.created_at = src.created_at
            if src.updated_at and src.updated_at > target.updated_at:
                target.updated_at = src.updated_at
                if src.last_agent:
                    target.last_agent = src.last_agent
            if not target.parent_thread_id and src.parent_thread_id and src.parent_thread_id not in source_id_set and src.parent_thread_id != target.id:
                target.parent_thread_id = src.parent_thread_id
            if src.pinned:
                target.pinned = True

        if preferred_name and not target.name_locked:
            target.name = clean_name(preferred_name)

        self.save(target, touch=False)

        # Reparent any child threads pointing to merged-away source threads
        for other in self.list(include_archived=True):
            if other.id != target.id and other.parent_thread_id in source_id_set:
                other.parent_thread_id = target.id
                self.save(other, touch=False)

        # Remove merged source metadata files (raw events remain completely untouched)
        for src in sources:
            p = self.meta_path(src.id)
            if p.exists():
                p.unlink()
            hdir = self.dir / src.id
            if hdir.is_dir():
                for child in hdir.iterdir():
                    try:
                        child.unlink()
                    except OSError:
                        pass
                try:
                    hdir.rmdir()
                except OSError:
                    pass
        return target

    def unmerge(
        self,
        thread_ref: str,
        agent: str,
        session_id: str,
        new_name: Optional[str] = None,
    ) -> Tuple[Thread, Thread]:
        """Losslessly split (agent, session_id) out of thread_ref into its own Thread."""
        thread = self.get(thread_ref)
        entries = thread.native_sessions.get(agent, [])
        removed = None
        remaining = []
        for e in entries:
            if e.get("id") == session_id and removed is None:
                removed = dict(e)
            else:
                remaining.append(e)
        if removed is None:
            raise ThreadError(f"{agent}:{session_id} is not bound to {thread.id}")
        if thread.session_count() <= 1:
            raise ThreadError(f"{thread.id} only has one bound session; cannot unmerge")

        if remaining:
            thread.native_sessions[agent] = remaining
        else:
            thread.native_sessions.pop(agent, None)
        thread.links = [
            lk for lk in thread.links
            if not (lk.get("agent") == agent and lk.get("session_id") == session_id)
        ]
        if thread.last_agent == agent and agent not in thread.native_sessions:
            agents_left = thread.agents_list()
            thread.last_agent = agents_left[-1] if agents_left else None
        self.save(thread)

        created_at = str(removed.get("bound_at") or utc_now())
        detached_name = new_name or f"{thread.name} ({agent} {session_id[:8]})"
        detached = self.new(
            name=detached_name,
            created_at=created_at,
            updated_at=utc_now(),
            native_sessions={agent: [removed]},
            last_agent=agent,
        )
        return thread, detached

    def write_handoff_markdown(self, thread_id: str, content: str) -> Path:
        path = self.handoff_path(thread_id)
        _atomic_write(path, content)
        return path
