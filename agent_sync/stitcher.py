"""Cross-agent continuation discovery, title resolution, and preview/apply engine.

Strictly preview-first: ``scan_stitch_candidates()`` is 100% read-only on event logs
and existing Thread bindings. Merges happen only when the user explicitly applies them.
"""
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Dict, Iterable, List, Optional, Set, Tuple

from .threads import Thread, ThreadStore, clean_name, extract_thread_tag

HOME = Path.home().resolve()
AGY_META_JSON = HOME / ".gemini/antigravity-cli/cache/conversation_metadata.json"
AGY_DESKTOP_META_JSON = HOME / ".gemini/antigravity/cache/conversation_metadata.json"
AGY_ANNOTATIONS_DIR = HOME / ".gemini/antigravity-cli/annotations"
AGY_DESKTOP_ANNOTATIONS_DIR = HOME / ".gemini/antigravity/annotations"
CODEX_IMPORTS_JSON = HOME / ".codex/external_agent_session_imports.json"
CODEX_INDEX_JSONL = HOME / ".codex/session_index.jsonl"
HOST_CLAUDE_PROJECTS = HOME / ".claude/projects"

CODEX_THREAD_LINK_RE = re.compile(r"codex://threads/([0-9a-f-]{16,40})", re.IGNORECASE)
SHORT_HEX_ID_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{8})(?![0-9a-fA-F])")
FILE_REF_RE = re.compile(
    r"([A-Za-z0-9_\u4e00-\u9fff.-]+\.(?:md|pdf|py|cpp|hpp|h|cc|yaml|yml|launch|tex|docx|xlsx|pptx|sh|ps1|ts|tsx))",
    re.IGNORECASE,
)
AGY_PBTXT_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')

TRIVIAL_OPENINGS = {
    "接力",
    "继续",
    "继续刚才的",
    "继续吧",
    "开始",
    "hello",
    "hi",
    "hey",
    "test",
    "好的",
    "ok",
    "okay",
    "yes",
    "no",
    "改",
    "帮我看看",
    "看一下",
}

GENERIC_FILENAMES = {
    "readme.md",
    "agents.md",
    "claude.md",
    "gemini.md",
    "memory.md",
    "skill.md",
    "index.md",
    "live-context.md",
    "latest-context.md",
    "handoff.md",
    "walkthrough.md",
    "stitch-candidates.md",
    "changelog.md",
    "license.md",
    "todo.md",
    "cmakelists.txt",
    "package.json",
    "setup.py",
    "__init__.py",
    "main.py",
    "test.py",
    "cli.py",
    "store.py",
    "daemon.py",
    "parsers.py",
    "threads.py",
    "stitcher.py",
    "mcp_server.py",
    "redactor.py",
    "git_sync.py",
    "guard.py",
    "session.py",
    "session.conf",
    "config.yaml",
    "config.yml",
    "params.yaml",
    "docker-compose.yml",
}

GENERIC_TITLES = {
    "clarify requested task",
    "接力",
    "继续",
    "继续刚才的",
    "untitled",
    "new chat",
}

CONTINUATION_CUES = ("继续", "接着", "接力", "延续", "上一次", "刚才")


def _parse_iso_ts(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _norm_text(text: str) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    return s.casefold()


def _substantive_opening(user_texts: List[str]) -> str:
    for txt in user_texts[:5]:
        first_line = next((ln.strip() for ln in txt.splitlines() if ln.strip()), "")
        norm = _norm_text(first_line)
        if not norm or norm in TRIVIAL_OPENINGS:
            continue
        # Strip slash command prefixes like "/plan "
        norm = re.sub(r"^/[a-z_-]+\s+", "", norm).strip()
        if len(norm) >= 12 and norm not in TRIVIAL_OPENINGS:
            return norm
    return ""


def _unescape_pbtxt_str(raw: str) -> str:
    try:
        return bytes(raw, "utf-8").decode("unicode_escape").encode("latin1").decode("utf-8")
    except Exception:
        return raw.replace('\\"', '"').replace("\\\\", "\\")


def load_agy_custom_titles(
    meta_json: Optional[Path] = None,
    annotations_dir: Optional[Path] = None,
) -> Dict[str, str]:
    """Read user-customized Antigravity CLI & Desktop conversation titles (read-only).

    When the same conversation exists in both CLI and Desktop annotations dirs,
    the more recently modified ``.pbtxt`` file wins.
    """
    titles: Dict[str, str] = {}
    meta_paths = [meta_json] if meta_json is not None else [AGY_META_JSON, AGY_DESKTOP_META_JSON]
    for mp in meta_paths:
        if mp.is_file():
            try:
                data = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
                convs = data.get("conversations") if isinstance(data, dict) else {}
                if isinstance(convs, dict):
                    for cid, entry in convs.items():
                        if not isinstance(entry, dict):
                            continue
                        summary = entry.get("summary") or {}
                        title = str(summary.get("Title") or "").strip()
                        if title:
                            titles[str(cid)] = title
            except (OSError, ValueError):
                pass

    ann_dirs = (
        [annotations_dir]
        if annotations_dir is not None
        else [AGY_ANNOTATIONS_DIR, AGY_DESKTOP_ANNOTATIONS_DIR]
    )
    ann_candidates: Dict[str, Tuple[float, str]] = {}
    for adir in ann_dirs:
        if not adir.is_dir():
            continue
        for p in adir.glob("*.pbtxt"):
            try:
                mtime = p.stat().st_mtime
                raw = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            m = AGY_PBTXT_TITLE_RE.search(raw)
            if m:
                t = _unescape_pbtxt_str(m.group(1)).strip()
                if t:
                    prev = ann_candidates.get(p.stem)
                    if prev is None or mtime >= prev[0]:
                        ann_candidates[p.stem] = (mtime, t)
    for cid, (_mtime, t) in ann_candidates.items():
        titles[cid] = t
    return titles


def load_codex_index_titles(index_path: Path = CODEX_INDEX_JSONL) -> Dict[str, str]:
    titles: Dict[str, str] = {}
    if not index_path.is_file():
        return titles
    try:
        for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            tid = str(rec.get("id") or "").strip()
            name = str(rec.get("thread_name") or "").strip()
            if tid and name:
                titles[tid] = name
    except OSError:
        pass
    return titles


def load_claude_custom_titles(projects_dir: Path = HOST_CLAUDE_PROJECTS) -> Dict[str, str]:
    titles: Dict[str, str] = {}
    if not projects_dir.is_dir():
        return titles
    for path in projects_dir.rglob("*.jsonl"):
        if not path.is_file() or "subagents" in path.parts:
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "custom-title" not in line and "customTitle" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("type") == "custom-title":
                        ct = str(obj.get("customTitle") or "").strip()
                        sid = str(obj.get("sessionId") or path.stem).strip()
                        if sid and ct:
                            titles[sid] = ct
        except OSError:
            continue
    return titles


def load_external_agent_imports(imports_path: Path = CODEX_IMPORTS_JSON) -> List[Tuple[str, str]]:
    """Return list of (claude_session_stem, codex_thread_id) from Codex external imports."""
    pairs: List[Tuple[str, str]] = []
    if not imports_path.is_file():
        return pairs
    try:
        data = json.loads(imports_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return pairs

    records = []
    if isinstance(data, list):
        records = data
    elif isinstance(data, dict):
        if isinstance(data.get("records"), list):
            records = data["records"]
        elif isinstance(data.get("imports"), list):
            records = data["imports"]
        elif isinstance(data.get("entries"), list):
            records = data["entries"]
        else:
            for k, v in data.items():
                if isinstance(v, dict):
                    rec = dict(v)
                    rec.setdefault("source_path", k)
                    records.append(rec)
                elif isinstance(v, str):
                    records.append({"source_path": k, "imported_thread_id": v})

    seen = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        src = str(rec.get("source_path") or rec.get("source") or rec.get("claude_session_id") or "").strip()
        dst = str(
            rec.get("imported_thread_id")
            or rec.get("thread_id")
            or rec.get("codex_thread_id")
            or rec.get("target_thread_id")
            or ""
        ).strip()
        if not src or not dst:
            continue
        src_stem = Path(src).stem if ("/" in src or "\\" in src or src.endswith(".jsonl")) else src
        if src_stem and dst and (src_stem, dst) not in seen:
            seen.add((src_stem, dst))
            pairs.append((src_stem, dst))
    return pairs


def sync_codex_thread_name(codex_session_id: str, thread_name: str, index_path: Path = CODEX_INDEX_JSONL) -> bool:
    """Safely append a unified thread_name to ~/.codex/session_index.jsonl if different."""
    if not codex_session_id or not thread_name or not index_path.parent.is_dir():
        return False
    existing = load_codex_index_titles(index_path)
    cleaned = clean_name(thread_name)
    if existing.get(codex_session_id) == cleaned:
        return False
    rec = {
        "id": codex_session_id,
        "thread_name": cleaned,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
    }
    try:
        with index_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def best_title_for_sessions(
    session_infos: Dict[Tuple[str, str], dict],
    pairs: Iterable[Tuple[str, str]],
    existing_thread: Optional[Thread] = None,
    agy_titles: Optional[Dict[str, str]] = None,
    claude_titles: Optional[Dict[str, str]] = None,
    codex_titles: Optional[Dict[str, str]] = None,
) -> str:
    """Choose unified title strictly following priority:
    1. Manually locked thread name (`name_locked=True`)
    2. Hand-edited AGY CLI title
    3. Claude `/rename` customTitle or Codex `thread_name`
    4. First substantive user prompt
    """
    if existing_thread and existing_thread.name_locked and existing_thread.name:
        return existing_thread.name

    pair_list = list(pairs)
    agy_map = agy_titles or {}
    claude_map = claude_titles or {}
    codex_map = codex_titles or {}

    # Priority 2: AGY CLI hand-edited title (local annotations/cache OR synced meta/sessions.jsonl)
    agy_candidates = []
    for agent, sid in pair_list:
        if agent == "antigravity":
            info = session_infos.get((agent, sid), {})
            cand = (agy_map.get(sid) or str(info.get("meta_title") or "")).strip()
            if cand and cand.casefold() not in GENERIC_TITLES:
                agy_candidates.append((info.get("last_ts", ""), cand))
    if agy_candidates:
        agy_candidates.sort(key=lambda x: x[0], reverse=True)
        return clean_name(agy_candidates[0][1])

    # Priority 3: Claude customTitle, then Codex thread_name
    for agent, sid in pair_list:
        if agent.startswith("claude") and sid in claude_map:
            cand = claude_map[sid].strip()
            if cand and cand.casefold() not in GENERIC_TITLES:
                return clean_name(cand)
    for agent, sid in pair_list:
        if agent == "codex" and sid in codex_map:
            cand = codex_map[sid].strip()
            if cand and cand.casefold() not in GENERIC_TITLES:
                return clean_name(cand)

    # Priority 4: Existing unlocked thread name if meaningful, else earliest substantive prompt
    ordered = sorted(pair_list, key=lambda p: session_infos.get(p, {}).get("first_ts", ""))
    for p in ordered:
        info = session_infos.get(p, {})
        meta_title = str(info.get("meta_title") or "").strip()
        if meta_title and meta_title.casefold() not in GENERIC_TITLES:
            return clean_name(meta_title)
    for p in ordered:
        info = session_infos.get(p, {})
        opening = str(info.get("first_user_line") or "").strip()
        if opening and opening.casefold() not in TRIVIAL_OPENINGS:
            return clean_name(opening[:48])

    if existing_thread and existing_thread.name:
        return existing_thread.name
    if ordered:
        return ordered[0][1][:16]
    return "Untitled Thread"


class _UnionFind:
    def __init__(self):
        self.parent: Dict[Tuple[str, str], Tuple[str, str]] = {}

    def find(self, x: Tuple[str, str]) -> Tuple[str, str]:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: Tuple[str, str], b: Tuple[str, str]):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _collect_session_summaries(
    store,
    agy_titles: Dict[str, str],
    claude_titles: Dict[str, str],
    codex_titles: Dict[str, str],
) -> Dict[Tuple[str, str], dict]:
    meta_titles = store._load_session_titles()
    rows = store.conn.execute(
        """
        SELECT agent, session_id, device, MIN(ts) AS first_ts, MAX(ts) AS last_ts, COUNT(*) AS msg_count
        FROM events
        GROUP BY agent, session_id
        ORDER BY first_ts ASC
        """
    ).fetchall()

    infos: Dict[Tuple[str, str], dict] = {}
    for r in rows:
        key = (r["agent"], r["session_id"])
        user_rows = store.conn.execute(
            """
            SELECT ts, text FROM events
            WHERE agent = ? AND session_id = ? AND role = 'user'
            ORDER BY ts ASC
            LIMIT 8
            """,
            key,
        ).fetchall()
        user_texts = [ur["text"] for ur in user_rows]
        first_user_line = ""
        for ut in user_texts:
            ln = next((x.strip() for x in ut.splitlines() if x.strip()), "")
            ln_clean = re.sub(r"^/[a-z_-]+\s+", "", ln).strip()
            if ln_clean and ln_clean.casefold() not in TRIVIAL_OPENINGS:
                first_user_line = ln_clean[:60]
                break

        # Collect distinctive filenames mentioned in user prompts (avoid noisy assistant/tool dumps)
        files_mentioned: Set[str] = set()
        for ut in user_texts:
            for fm in FILE_REF_RE.findall(ut):
                low = fm.casefold()
                if low not in GENERIC_FILENAMES and len(fm) >= 6:
                    files_mentioned.add(fm)

        # Pick display title for this individual session
        disp = (
            (agy_titles.get(r["session_id"]) if r["agent"] == "antigravity" else None)
            or (claude_titles.get(r["session_id"]) if r["agent"].startswith("claude") else None)
            or (codex_titles.get(r["session_id"]) if r["agent"] == "codex" else None)
            or meta_titles.get(key)
            or first_user_line
            or r["session_id"][:12]
        )

        infos[key] = {
            "agent": r["agent"],
            "session_id": r["session_id"],
            "device": r["device"],
            "first_ts": r["first_ts"],
            "last_ts": r["last_ts"],
            "msg_count": int(r["msg_count"]),
            "user_texts": user_texts,
            "first_user_line": first_user_line,
            "opening_key": _substantive_opening(user_texts)[:36],
            "files_mentioned": files_mentioned,
            "meta_title": meta_titles.get(key, ""),
            "display_title": clean_name(disp[:60]),
        }
    return infos


def _match_topic_keywords(query_text: str, candidate_info: dict) -> Tuple[int, List[str]]:
    """Match distinctive Chinese/English topic keywords between an AGY continuation prompt and a session.
    Returns (weighted_score, matched_keywords).
    """
    q = query_text.casefold()
    title_hay = candidate_info.get("display_title", "").casefold()
    body_hay = " ".join([
        candidate_info.get("first_user_line", ""),
        " ".join(candidate_info.get("user_texts", [])[:3])[:800],
    ]).casefold()
    stop_en = {
        "claude", "codex", "antigravity", "chat", "session", "continue", "continuing",
        "thread", "agent", "help", "please", "with", "that", "this", "from", "about",
        "dataset", "file", "code",
    }
    stop_zh = {
        "帮我", "继续", "对话", "会话", "那个", "关于", "里面", "那条", "一下", "我们", "之前", "历史", "接力",
        "现在", "可以", "什么", "怎么", "一下", "一个", "这个", "数据", "文件", "问题",
    }
    bad_zh_chars = set("的了个是在和中里那这有把给让我你要他她它都也就会吧呢吗啊哦")
    hits: List[str] = []
    score = 0
    # English tokens >= 4 chars (e.g., pytorch, planner, benchmark)
    for tok in set(re.findall(r"[a-z][a-z0-9_-]{3,}", q)):
        if tok in stop_en:
            continue
        if tok in title_hay:
            hits.append(tok)
            score += 5
        elif tok in body_hay:
            hits.append(tok)
            score += 3
    # Chinese 2-4 char distinctive phrases (excluding function characters like 的/了/个)
    for zh_seg in re.findall(r"[\u4e00-\u9fff]{2,}", q):
        for n in (4, 3, 2):
            if len(zh_seg) < n:
                continue
            for i in range(len(zh_seg) - n + 1):
                sub = zh_seg[i : i + n]
                if sub in stop_zh or any(ch in bad_zh_chars for ch in sub):
                    continue
                if any(sub in h for h in hits):
                    continue
                if sub in title_hay:
                    hits.append(sub)
                    score += 4
                elif sub in body_hay:
                    hits.append(sub)
                    score += 2
                if len(hits) >= 4:
                    return score, hits
    return score, hits


def scan_stitch_candidates(
    store,
    thread_store: Optional[ThreadStore] = None,
    imports_path: Path = CODEX_IMPORTS_JSON,
    fork_parents: Optional[Dict[str, str]] = None,
    agy_titles: Optional[Dict[str, str]] = None,
    claude_titles: Optional[Dict[str, str]] = None,
    codex_titles: Optional[Dict[str, str]] = None,
) -> dict:
    """Read-only scan discovering Tier 1 (high), Tier 2 (medium), and Fork relations."""
    if agy_titles is None:
        agy_titles = load_agy_custom_titles()
    if claude_titles is None:
        claude_titles = load_claude_custom_titles()
    if codex_titles is None:
        codex_titles = load_codex_index_titles()
    if fork_parents is None:
        from .parsers import codex_fork_parents
        fork_parents = codex_fork_parents()

    infos = _collect_session_summaries(store, agy_titles, claude_titles, codex_titles)
    existing_native_to_tid = thread_store.native_index() if thread_store else {}

    # Lookup helpers
    by_sid_all: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    by_prefix8: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for agent, sid in infos:
        by_sid_all[sid].append((agent, sid))
        if len(sid) >= 8:
            by_prefix8[sid[:8].casefold()].append((agent, sid))

    # --- Tier 1 high-confidence edges ---------------------------------------
    uf = _UnionFind()
    tier1_edges: List[dict] = []
    seen_t1_edge = set()

    def _add_t1(a: Tuple[str, str], b: Tuple[str, str], reason: str):
        if a == b or a not in infos or b not in infos:
            return
        edge_key = (min(a, b), max(a, b), reason)
        if edge_key in seen_t1_edge:
            return
        seen_t1_edge.add(edge_key)
        uf.union(a, b)
        tier1_edges.append({"a": a, "b": b, "reason": reason})

    # Rule 1a: ~/.codex/external_agent_session_imports.json
    for claude_stem, codex_tid in load_external_agent_imports(imports_path):
        c_key = None
        for ag in ("claude-host", "claude-cli-iso", "claude-desktop-iso"):
            if (ag, claude_stem) in infos:
                c_key = (ag, claude_stem)
                break
        x_key = ("codex", codex_tid) if ("codex", codex_tid) in infos else None
        if c_key and x_key:
            _add_t1(c_key, x_key, "codex_external_import")

    # Rule 1b: Identical substantive opening message across >= 2 distinct agents
    by_opening: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for key, info in infos.items():
        ok = info["opening_key"]
        if ok:
            by_opening[ok].append(key)
    for ok, members in by_opening.items():
        agents = {m[0] for m in members}
        if len(agents) >= 2 and len(members) <= 6:
            members_sorted = sorted(members, key=lambda k: infos[k]["first_ts"])
            anchor = members_sorted[0]
            for other in members_sorted[1:]:
                _add_t1(anchor, other, f"identical_opening:{ok[:24]}")

    # Rule 1c: Explicit continuation link in early USER turns ONLY (never assistant/tool output!)
    for key, info in infos.items():
        early_turns = info["user_texts"][:8] if key[0] == "antigravity" else info["user_texts"][:3]
        for turn_idx, ut in enumerate(early_turns):
            if turn_idx < 3:
                # codex://threads/<uuid>
                for m in CODEX_THREAD_LINK_RE.findall(ut):
                    target = ("codex", m)
                    if target in infos and target != key:
                        _add_t1(key, target, f"explicit_codex_link:{m[:8]}")
                # 〔thread: t-...〕
                tag_tid = extract_thread_tag(ut)
                if tag_tid and thread_store:
                    try:
                        t = thread_store.get(tag_tid)
                        for pair in t.all_native_pairs():
                            if pair in infos and pair != key:
                                _add_t1(key, pair, f"explicit_thread_tag:{tag_tid}")
                                break
                    except Exception:
                        pass
            # AGY CLI early-turn explicit 8-char hex session ID reference with continuation cue
            if key[0] == "antigravity" and any(c in ut for c in CONTINUATION_CUES):
                for hx in set(SHORT_HEX_ID_RE.findall(ut)):
                    cands = [c for c in by_prefix8.get(hx.casefold(), []) if c[0] != "antigravity"]
                    if len(cands) == 1:
                        _add_t1(key, cands[0], f"explicit_session_ref:{hx}")

    # Collect Tier 1 connected components
    comp_members: Dict[Tuple[str, str], List[Tuple[str, str]]] = defaultdict(list)
    for e in tier1_edges:
        for node in (e["a"], e["b"]):
            root = uf.find(node)
            if node not in comp_members[root]:
                comp_members[root].append(node)

    tier1_groups: List[dict] = []
    node_to_t1_gid: Dict[Tuple[str, str], str] = {}
    sorted_comps = sorted(
        comp_members.values(),
        key=lambda ms: max(infos[m]["last_ts"] for m in ms),
        reverse=True,
    )
    for idx, members in enumerate(sorted_comps, start=1):
        # Skip if already completely merged into one single Thread
        tids = {existing_native_to_tid.get(m) for m in members}
        already_merged = len(tids) == 1 and None not in tids
        members_sorted = sorted(members, key=lambda m: infos[m]["first_ts"])
        reasons = sorted({
            e["reason"] for e in tier1_edges if e["a"] in members and e["b"] in members
        })
        gid = f"G{idx}"
        for m in members_sorted:
            node_to_t1_gid[m] = gid
        suggested_title = best_title_for_sessions(
            infos,
            members_sorted,
            agy_titles=agy_titles,
            claude_titles=claude_titles,
            codex_titles=codex_titles,
        )
        tier1_groups.append({
            "group_id": gid,
            "tier": 1,
            "confidence": "high",
            "already_merged": already_merged,
            "suggested_title": suggested_title,
            "reasons": reasons,
            "sessions": [
                {
                    "agent": m[0],
                    "session_id": m[1],
                    "first_ts": infos[m]["first_ts"],
                    "last_ts": infos[m]["last_ts"],
                    "msg_count": infos[m]["msg_count"],
                    "title": infos[m]["display_title"],
                }
                for m in members_sorted
            ],
        })

    # --- Fork relations (separate Threads linked via parent_thread_id) ------
    fork_links: List[dict] = []
    for child_sid, parent_sid in sorted(fork_parents.items()):
        child_key = ("codex", child_sid)
        parent_key = ("codex", parent_sid)
        if child_key in infos and parent_key in infos and child_key != parent_key:
            fork_links.append({
                "fork_id": f"F{len(fork_links) + 1}",
                "child": {
                    "agent": "codex",
                    "session_id": child_sid,
                    "title": infos[child_key]["display_title"],
                    "first_ts": infos[child_key]["first_ts"],
                },
                "parent": {
                    "agent": "codex",
                    "session_id": parent_sid,
                    "title": infos[parent_key]["display_title"],
                    "first_ts": infos[parent_key]["first_ts"],
                },
            })

    # --- Tier 2 medium-confidence candidates (require user review) ----------
    tier2_pairs: Dict[Tuple[Tuple[str, str], Tuple[str, str]], List[str]] = defaultdict(list)

    # Rule 2a: Shared distinctive business filename across >= 2 agents within 14 days
    file_to_sessions: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for key, info in infos.items():
        # Guard against debugging sessions listing dozens of files
        if len(info["files_mentioned"]) > 15:
            continue
        for fname in info["files_mentioned"]:
            file_to_sessions[fname.casefold()].append(key)

    for fname_low, members in file_to_sessions.items():
        if len(members) < 2 or len(members) > 5:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                if a[0] == b[0]:
                    continue
                if node_to_t1_gid.get(a) and node_to_t1_gid.get(a) == node_to_t1_gid.get(b):
                    continue
                ta = _parse_iso_ts(infos[a]["last_ts"])
                tb = _parse_iso_ts(infos[b]["first_ts"])
                ta0 = _parse_iso_ts(infos[a]["first_ts"])
                tb1 = _parse_iso_ts(infos[b]["last_ts"])
                if ta and tb and ta0 and tb1:
                    gap_days = min(abs((tb - ta).total_seconds()), abs((ta0 - tb1).total_seconds())) / 86400.0
                    if gap_days > 14.0:
                        continue
                pair_key = (min(a, b), max(a, b))
                tier2_pairs[pair_key].append(f"shared_file:{fname_low}")

    # Rule 2b: AGY CLI opening explicitly asks to continue a Claude/Codex conversation
    for key, info in infos.items():
        if key[0] != "antigravity" or not info["user_texts"]:
            continue
        # Check first 3 user turns in case Turn 1 was a greeting
        cue_text = ""
        for ut in info["user_texts"][:3]:
            low_ut = ut.casefold()
            if any(c in ut for c in CONTINUATION_CUES) and ("claude" in low_ut or "codex" in low_ut):
                cue_text = ut
                break
        if not cue_text:
            continue
        low_cue = cue_text.casefold()
        want_claude_only = "claude" in low_cue and "codex" not in low_cue
        want_codex_only = "codex" in low_cue and "claude" not in low_cue
        scored = []
        for other_key, oinfo in infos.items():
            if other_key[0] == "antigravity":
                continue
            if want_claude_only and not other_key[0].startswith("claude"):
                continue
            if want_codex_only and other_key[0] != "codex":
                continue
            if node_to_t1_gid.get(key) and node_to_t1_gid.get(key) == node_to_t1_gid.get(other_key):
                continue
            if oinfo["first_ts"] > info["last_ts"]:
                continue
            kw_score, kw_hits = _match_topic_keywords(cue_text + " " + info["display_title"], oinfo)
            if kw_score >= 2 and kw_hits:
                scored.append((kw_score, oinfo["last_ts"], other_key, kw_hits))
        if scored:
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            _, _, best_other, best_kws = scored[0]
            pair_key = (min(key, best_other), max(key, best_other))
            tier2_pairs[pair_key].append(f"agy_continue_cue:{','.join(best_kws[:3])}")

    # Group Tier 2 pairs into clean candidate groups (expanding to any connected Tier 1 group)
    t1_by_gid = {g["group_id"]: g for g in tier1_groups}
    tier2_groups: List[dict] = []
    seen_t2_sets = set()
    for (a, b), reasons in sorted(
        tier2_pairs.items(),
        key=lambda kv: max(infos[kv[0][0]]["last_ts"], infos[kv[0][1]]["last_ts"]),
        reverse=True,
    ):
        members_set = {a, b}
        linked_t1 = []
        for node in (a, b):
            gid = node_to_t1_gid.get(node)
            if gid and gid in t1_by_gid:
                linked_t1.append(gid)
                for s in t1_by_gid[gid]["sessions"]:
                    members_set.add((s["agent"], s["session_id"]))
        frozen = frozenset(members_set)
        if frozen in seen_t2_sets:
            continue
        seen_t2_sets.add(frozen)
        members_sorted = sorted(members_set, key=lambda m: infos[m]["first_ts"])
        tids = {existing_native_to_tid.get(m) for m in members_sorted}
        already_merged = len(tids) == 1 and None not in tids
        suggested_title = best_title_for_sessions(
            infos,
            members_sorted,
            agy_titles=agy_titles,
            claude_titles=claude_titles,
            codex_titles=codex_titles,
        )
        tier2_groups.append({
            "group_id": f"M{len(tier2_groups) + 1}",
            "tier": 2,
            "confidence": "medium",
            "already_merged": already_merged,
            "extends_tier1": sorted(set(linked_t1)),
            "suggested_title": suggested_title,
            "reasons": sorted(set(reasons)),
            "sessions": [
                {
                    "agent": m[0],
                    "session_id": m[1],
                    "first_ts": infos[m]["first_ts"],
                    "last_ts": infos[m]["last_ts"],
                    "msg_count": infos[m]["msg_count"],
                    "title": infos[m]["display_title"],
                }
                for m in members_sorted
            ],
        })

    return {
        "scanned_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_sessions": len(infos),
        "tier1_groups": tier1_groups,
        "tier2_groups": tier2_groups,
        "fork_links": fork_links,
    }


def render_candidates_markdown(scan_result: dict) -> str:
    t1 = scan_result.get("tier1_groups", [])
    t2 = scan_result.get("tier2_groups", [])
    forks = scan_result.get("fork_links", [])
    lines = [
        "# 跨 Agent 会话归并候选清单（只读预览）",
        "",
        f"- 扫描时间 (UTC): `{scan_result.get('scanned_at', '')}`",
        f"- 当前总会话数: `{scan_result.get('total_sessions', 0)}`",
        f"- Tier 1 高置信度候选组: `{len(t1)}` 组（硬证据：Codex 导入记录 / 相同首句 / 显式链接）",
        f"- Tier 2 中置信度候选组: `{len(t2)}` 组（共享业务文件 / AGY 延续指令，需人工确认）",
        f"- 独立分支关系（不合并正文，仅建双链）: `{len(forks)}` 条",
        "",
        "> **安全提示**：本清单为纯只读预览，尚未修改任何会话。确认无误后可执行：",
        "> - 仅合并指定组：`agent-sync stitch apply --groups G1,G2,M1`",
        "> - 一键应用全部 Tier 1 + 分支双链：`agent-sync stitch apply --auto-high --apply-forks`",
        "> - 任何时候不满意均可无损拆回：`agent-sync threads unmerge <thread_id> <agent> <session_id>`",
        "",
        "---",
        "",
        "## Tier 1：高置信度跨 Agent 延续组",
        "",
    ]
    if not t1:
        lines.append("（暂无高置信度候选组）")
        lines.append("")
    for g in t1:
        status = " *(已合并)*" if g.get("already_merged") else ""
        lines.append(f"### `{g['group_id']}` — {g['suggested_title']}{status}")
        lines.append(f"- 合并依据：`{', '.join(g['reasons'])}`")
        for s in g["sessions"]:
            lines.append(
                f"  - `{s['agent']}` | `{s['first_ts'][:10]}` ~ `{s['last_ts'][:10]}` | `{s['session_id'][:12]}` ({s['msg_count']} msgs) — {s['title']}"
            )
        lines.append("")

    lines.extend([
        "---",
        "",
        "## Tier 2：中置信度候选组（建议人工挑着合）",
        "",
    ])
    if not t2:
        lines.append("（暂无中置信度候选组）")
        lines.append("")
    for g in t2:
        status = " *(已合并)*" if g.get("already_merged") else ""
        ext = f" · 衔接 {', '.join(g['extends_tier1'])}" if g.get("extends_tier1") else ""
        lines.append(f"### `{g['group_id']}` — {g['suggested_title']}{status}{ext}")
        lines.append(f"- 线索：`{', '.join(g['reasons'])}`")
        for s in g["sessions"]:
            lines.append(
                f"  - `{s['agent']}` | `{s['first_ts'][:10]}` ~ `{s['last_ts'][:10]}` | `{s['session_id'][:12]}` ({s['msg_count']} msgs) — {s['title']}"
            )
        lines.append("")

    lines.extend([
        "---",
        "",
        "## 分支关系（保留独立 Thread，仅建立父/子双链）",
        "",
    ])
    if not forks:
        lines.append("（暂无分支关系）")
        lines.append("")
    for f in forks:
        c = f["child"]
        p = f["parent"]
        lines.append(
            f"- `{f['fork_id']}`：`codex:{c['session_id'][:12]}`（{c['title']}）↳ 分叉自 `codex:{p['session_id'][:12]}`（{p['title']}）"
        )
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def apply_stitch_groups(
    store,
    thread_store: ThreadStore,
    scan_result: dict,
    group_ids: Optional[Iterable[str]] = None,
    auto_high: bool = False,
    apply_forks: bool = False,
) -> dict:
    """Apply user-selected candidate groups (and optional fork links) into ThreadStore."""
    wanted = {g.strip().upper() for g in (group_ids or []) if g and g.strip()}
    all_groups = list(scan_result.get("tier1_groups", [])) + list(scan_result.get("tier2_groups", []))
    selected = []
    for g in all_groups:
        gid = g["group_id"].upper()
        if (auto_high and g.get("tier") == 1) or (gid in wanted):
            selected.append(g)

    merged_threads: List[str] = []
    applied_groups: List[str] = []

    def _ensure_thread_for_session(agent: str, sid: str, title: str, first_ts: str, last_ts: str) -> Thread:
        existing = thread_store.find_by_native(agent, sid)
        if existing is not None:
            return existing
        wss = store.extract_session_workspaces(agent, sid)
        return thread_store.new(
            name=title or sid[:12],
            workspaces=wss,
            created_at=first_ts,
            updated_at=last_ts,
            native_sessions={agent: [{"id": sid, "device": store.device_id, "bound_at": first_ts}]},
            last_agent=agent,
        )

    for g in selected:
        sessions = g.get("sessions") or []
        if len(sessions) < 2:
            continue
        threads_in_group: List[Thread] = []
        seen_tids = set()
        for s in sessions:
            t = _ensure_thread_for_session(
                s["agent"], s["session_id"], s["title"], s["first_ts"], s["last_ts"]
            )
            if t.id not in seen_tids:
                seen_tids.add(t.id)
                threads_in_group.append(t)

        # Prefer keeping an already name_locked thread, else the earliest-created thread
        threads_in_group.sort(key=lambda t: (0 if t.name_locked else 1, t.created_at))
        target = threads_in_group[0]
        sources = [t.id for t in threads_in_group[1:]]
        reason = "; ".join(g.get("reasons") or ["stitch"])
        confidence = g.get("confidence") or "high"
        suggested = g.get("suggested_title")

        if sources:
            target = thread_store.merge(
                target.id,
                sources,
                reason=reason,
                confidence=confidence,
                preferred_name=suggested,
            )
        elif suggested and not target.name_locked and target.name != suggested:
            target.name = clean_name(suggested)
            thread_store.save(target, touch=False)

        # Refresh aggregated workspaces across all sessions in this thread
        all_ws: List[str] = []
        for ag, sid in target.all_native_pairs():
            for w in store.extract_session_workspaces(ag, sid):
                if w not in all_ws:
                    all_ws.append(w)
        if all_ws:
            thread_store.add_workspaces(target.id, all_ws)

        merged_threads.append(target.id)
        applied_groups.append(g["group_id"])

    forks_linked = 0
    if apply_forks:
        for f in scan_result.get("fork_links", []):
            c = f["child"]
            p = f["parent"]
            ct = _ensure_thread_for_session(c["agent"], c["session_id"], c["title"], c["first_ts"], c["first_ts"])
            pt = _ensure_thread_for_session(p["agent"], p["session_id"], p["title"], p["first_ts"], p["first_ts"])
            if ct.id != pt.id and ct.parent_thread_id != pt.id:
                try:
                    thread_store.set_parent(ct.id, pt.id)
                    forks_linked += 1
                except Exception:
                    pass

    return {
        "applied_groups": applied_groups,
        "merged_threads": sorted(set(merged_threads)),
        "forks_linked": forks_linked,
    }
