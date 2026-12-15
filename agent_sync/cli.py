"""CLI entrypoint for agent-sync."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from .daemon import run_once, serve_forever
from .git_sync import get_remote_url, set_remote, sync_git
from .mcp_server import serve_stdio
from .stitcher import apply_stitch_groups, render_candidates_markdown, scan_stitch_candidates
from .store import SyncStore, _atomic_write, canonical_project_key
from .threads import ThreadError
from .web_share import WebShareError, fetch_shared_conversation, render_shared_markdown


def _resolve_project_filter(raw: str) -> str:
    if not raw:
        return ""
    if raw.startswith(("git:", "dir:")) or raw == "global":
        return raw
    p = Path(raw).expanduser()
    if p.exists():
        pk, _ = canonical_project_key(str(p))
        return pk
    return raw


def _copy_clipboard(text: str) -> bool:
    if os.name == "nt":
        for ps in ("powershell.exe", "pwsh.exe"):
            if shutil.which(ps):
                try:
                    subprocess.run(
                        [ps, "-NoProfile", "-Command", "[Console]::InputEncoding=[Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                        input=text.encode("utf-8"),
                        check=True,
                        timeout=8,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    return True
                except Exception:
                    pass
        if shutil.which("clip"):
            try:
                subprocess.run(
                    ["clip"],
                    input=text.encode("utf-16"),
                    check=True,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return True
            except Exception:
                pass
        return False

    for cmd in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"], ["wl-copy"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text, text=True, check=True, timeout=5)
                return True
            except Exception:
                pass
    if os.environ.get("DISPLAY"):
        try:
            import gi
            gi.require_version("Gtk", "3.0")
            from gi.repository import Gdk, Gtk

            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(text, -1)
            cb.store()
            while Gtk.events_pending():
                Gtk.main_iteration()
            return True
        except Exception:
            pass
    return False


def _service_state() -> str:
    if os.name == "nt":
        if shutil.which("schtasks"):
            res = subprocess.run(
                ["schtasks", "/Query", "/TN", "AgentSyncDaemon"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0:
                return "scheduled (Windows Task Scheduler)"
        return "not-scheduled"
    if shutil.which("systemctl"):
        svc = subprocess.run(
            ["systemctl", "--user", "is-active", "agent-sync.service"],
            capture_output=True,
            text=True,
        )
        return (svc.stdout or svc.stderr).strip() or "inactive"
    return "unknown"


def _print_rows(rows):
    if not rows:
        print("(no matching events)")
        return
    for r in rows:
        role = "User" if r["role"] == "user" else "Assistant"
        snippet = r["text"].replace("\n", " ")
        if len(snippet) > 220:
            snippet = snippet[:220] + "..."
        print(f"[{r['ts']}] ({r['device']} / {r['agent']} / {r['project_key']}) {role}: {snippet}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-sync", description="Cross-agent & cross-device session sync")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("run", help="Run the real-time sync daemon in foreground")
    sub.add_parser("mcp", help="Run stdio MCP server for Codex / Antigravity")
    sub.add_parser("rebuild-vault", help="Rebuild all Obsidian notes, composite threads, and INDEX.md")

    p_sync = sub.add_parser("sync-now", help="Run one sync cycle immediately")
    p_sync.add_argument("--no-git", action="store_true", help="Skip Git remote pull/push")

    p_status = sub.add_parser("status", help="Show sync status and statistics")
    p_status.add_argument("--json", action="store_true")

    p_tail = sub.add_parser("tail", help="Show recent synced messages")
    p_tail.add_argument("-n", "--limit", type=int, default=20)
    p_tail.add_argument("--project", help="Local project path or project_key")
    p_tail.add_argument("--agent", help="Filter by agent (claude-host, codex, antigravity, claude-cli-iso)")

    p_search = sub.add_parser("search", help="Full-text search across all synced sessions")
    p_search.add_argument("query", help="FTS5 search query")
    p_search.add_argument("-n", "--limit", type=int, default=20)
    p_search.add_argument("--project", help="Local project path or project_key")

    p_pack = sub.add_parser("pack", help="Build a handoff context pack and copy it to the clipboard")
    p_pack.add_argument("--thread", help="Thread ID or title keyword to pack")
    p_pack.add_argument("--project", help="Local project path or project_key")
    p_pack.add_argument("-n", "--limit", type=int, default=16)
    p_pack.add_argument("--stdout", action="store_true", help="Print the pack to stdout instead of only copying")

    p_rem = sub.add_parser("remember", help="Append a durable note to long-term MEMORY.md")
    p_rem.add_argument("note", help="Fact, decision, or preference to remember")
    p_rem.add_argument("--project", help="Local project path or project_key (defaults to global)")

    p_handoff = sub.add_parser("handoff", help="Sync immediately and launch host Claude or Codex with handoff prompt")
    p_handoff.add_argument("target", choices=("claude", "codex"))
    p_handoff.add_argument("--workspace", type=Path, help="Optional working directory")

    p_bind = sub.add_parser("bind-project", help="Register a local workspace path and refresh its .agent-sync/live-context.md")
    p_bind.add_argument("path", type=Path)

    p_remote = sub.add_parser("init-remote", help="Attach a private Git repository for cross-device sync")
    p_remote.add_argument("url", help="Private Git repository URL (HTTPS or SSH)")

    p_import_url = sub.add_parser(
        "import-url",
        help="Import a public AI web share URL (Gemini / ChatGPT / Claude) into agent-sync & Obsidian",
    )
    p_import_url.add_argument("url", help="Public share URL (e.g. https://share.gemini.google/...)")
    p_import_url.add_argument("--thread", help="Bind imported conversation to an existing (or new) Thread ID / name")
    p_import_url.add_argument("--title", help="Optional custom title override")
    p_import_url.add_argument("--pin", action="store_true", help="Pin into long-term vault/threads/")
    p_import_url.add_argument("--no-git", action="store_true", help="Skip Git remote pull/push after import")
    p_import_url.add_argument("--browser", help="Optional explicit Chromium/Edge/Chrome executable path")
    p_import_url.add_argument("--timeout", type=float, default=45.0, help="Page render timeout in seconds (default: 45)")
    p_import_url.add_argument("--dump-markdown", type=Path, help="Also save the clean fetched conversation Markdown to a file")
    p_import_url.add_argument("--json", action="store_true", help="Output result as JSON")

    # Cross-agent stitching commands (preview-first!)
    p_stitch = sub.add_parser("stitch", help="Discover and manage cross-agent continuation candidates")
    stitch_sub = p_stitch.add_subparsers(dest="stitch_cmd", required=True)
    p_scan = stitch_sub.add_parser("scan", help="Read-only scan producing vault/stitch-candidates.md preview")
    p_scan.add_argument("--json", action="store_true", help="Print scan summary JSON")
    p_apply = stitch_sub.add_parser("apply", help="Apply user-approved stitch candidate groups")
    p_apply.add_argument("--groups", help="Comma-separated candidate group IDs (e.g. G1,G2,M1)")
    p_apply.add_argument("--auto-high", action="store_true", help="Apply all Tier 1 high-confidence groups")
    p_apply.add_argument("--apply-forks", action="store_true", help="Link Codex forked branches via parent_thread_id")

    # Thread management commands
    p_threads = sub.add_parser("threads", help="Manage long-lived cross-agent Threads")
    th_sub = p_threads.add_subparsers(dest="threads_cmd", required=True)
    p_tlist = th_sub.add_parser("list", help="List cross-agent Threads (use --all to include single-session)")
    p_tlist.add_argument("--all", action="store_true")
    p_tmerge = th_sub.add_parser("merge", help="Merge source thread(s) into target thread")
    p_tmerge.add_argument("target", help="Target thread ID or name")
    p_tmerge.add_argument("sources", nargs="+", help="One or more source thread IDs or names")
    p_tunmerge = th_sub.add_parser("unmerge", help="Losslessly split a native session out of a thread")
    p_tunmerge.add_argument("thread", help="Thread ID or name")
    p_tunmerge.add_argument("agent", help="Agent name (e.g. codex, claude-host, antigravity)")
    p_tunmerge.add_argument("session_id", help="Native session ID")
    p_tunmerge.add_argument("--name", help="Optional title for the detached thread")
    p_trename = th_sub.add_parser("rename", help="Rename a Thread and lock its title")
    p_trename.add_argument("thread", help="Thread ID or name")
    p_trename.add_argument("name", help="New unified title")
    p_tpin = th_sub.add_parser("pin", help="Pin a Thread (or session_id) into long-term vault/threads/")
    p_tpin.add_argument("ref", help="Thread ID, name, or native session_id prefix")
    p_tpin.add_argument("--name", help="Optional custom title when pinning")
    p_tunpin = th_sub.add_parser("unpin", help="Unpin a Thread")
    p_tunpin.add_argument("thread", help="Thread ID or name")

    args = parser.parse_args(argv)
    store = SyncStore()
    try:
        if args.cmd == "run":
            serve_forever(store)
            return 0
        if args.cmd == "mcp":
            serve_stdio(store)
            return 0
        if args.cmd == "rebuild-vault":
            count = store.rebuild_vault()
            print(f"Rebuilt Obsidian vault at {store.vault_dir} ({count} sessions)")
            return 0
        if args.cmd == "sync-now":
            res = run_once(store, do_git=not args.no_git)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["git_ok"] else 1
        if args.cmd == "status":
            info = store.stats()
            info["git_remote"] = get_remote_url(store.events_dir)
            info["service_state"] = _service_state()
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                print(f"Device ID         : {info['device_id']}")
                print(f"Service State     : {info['service_state']}")
                print(f"Git Remote        : {info['git_remote'] or '(not configured)'}")
                print(f"Obsidian Vault    : {info['vault_dir']}")
                print(f"Latest Context    : {info['latest_context']}")
                print(f"Total Events      : {info['total_events']}")
                print(f"By Agent          : {info['by_agent']}")
                print(f"By Device         : {info['by_device']}")
                print(f"Composite Threads : {info['threads_composite']} (total tracked: {info['threads_total']})")
            return 0
        if args.cmd == "tail":
            pk = _resolve_project_filter(args.project) if args.project else None
            _print_rows(store.tail(limit=args.limit, project_key=pk, agent=args.agent))
            return 0
        if args.cmd == "search":
            pk = _resolve_project_filter(args.project) if args.project else None
            _print_rows(store.search(args.query, limit=args.limit, project_key=pk))
            return 0
        if args.cmd == "pack":
            run_once(store, do_git=False)
            pk = _resolve_project_filter(args.project) if args.project else None
            pack = store.build_handoff_pack(
                project_key=pk,
                limit=args.limit,
                thread_query=args.thread,
            )
            if args.stdout:
                print(pack, end="")
            else:
                copied = _copy_clipboard(pack)
                if copied:
                    print(f"Copied handoff pack ({len(pack)} chars) to clipboard. Paste (Ctrl+V) in any agent window.")
                else:
                    print(pack, end="")
            return 0
        if args.cmd == "remember":
            pk = _resolve_project_filter(args.project) if args.project else None
            path = store.append_memory(args.note, project_key=pk)
            print(f"Saved long-term memory -> {path}")
            return 0
        if args.cmd == "handoff":
            run_once(store, do_git=False)
            ws = args.workspace.expanduser().resolve() if args.workspace else Path.cwd()
            store.close()
            os.chdir(ws)
            prompt = "接力"
            if args.target == "claude":
                return subprocess.call(["claude", prompt])
            if os.name == "nt":
                return subprocess.call(["codex", prompt])
            os.execvp("codex", ["codex", prompt])
        if args.cmd == "bind-project":
            pk, local_path = canonical_project_key(str(args.path))
            if not local_path or pk == "global":
                print("Error: specify a valid project directory (not $HOME or system path).", file=sys.stderr)
                return 1
            store.register_project(pk, local_path)
            store.refresh_project_context(pk)
            print(f"Bound {pk} -> {local_path}/.agent-sync/live-context.md")
            return 0
        if args.cmd == "init-remote":
            ok, msg = set_remote(store.events_dir, args.url)
            if not ok:
                print(f"Error: {msg}", file=sys.stderr)
                return 1
            ok, msg = sync_git(store.events_dir, store.device_id)
            if not ok:
                print(f"Warning: remote saved, initial sync reported: {msg}", file=sys.stderr)
                return 1
            remote_added, _, _ = store.ingest_event_files()
            store.rebuild_vault()
            print(f"Remote configured & synced: {args.url} (pulled {remote_added} remote events)")
            return 0
        if args.cmd == "import-url":
            try:
                conv = fetch_shared_conversation(
                    args.url,
                    timeout=args.timeout,
                    browser_path=args.browser,
                )
                if args.dump_markdown:
                    _atomic_write(args.dump_markdown.expanduser(), render_shared_markdown(conv))
                res = store.import_web_share(
                    conv,
                    thread_ref=args.thread,
                    custom_title=args.title,
                    pin=args.pin,
                )
            except (WebShareError, ThreadError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            git_ok, git_msg = (True, "skipped")
            if not args.no_git:
                git_ok, git_msg = sync_git(store.events_dir, store.device_id)
            res["git_ok"] = git_ok
            res["git_msg"] = git_msg
            if args.dump_markdown:
                res["dumped_markdown"] = str(args.dump_markdown.expanduser())
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"Imported [{res['agent']}] {res['title']} ({res['share_id']})")
                print(f"  Turns fetched : {res['total_turns']} (added: {res['added']}, skipped duplicates: {res['skipped']})")
                if res.get("thread_id"):
                    print(f"  Thread        : {res['thread_id']} ({res['thread_name']})")
                if res.get("session_note"):
                    print(f"  Obsidian Note : {res['session_note']}")
                if res.get("dumped_markdown"):
                    print(f"  Markdown Dump : {res['dumped_markdown']}")
                print(f"  Git Sync      : {git_ok} ({git_msg})")
            return 0 if git_ok else 1
        if args.cmd == "stitch":
            cand_json_path = store.data_dir / "stitch-candidates.json"
            cand_md_path = store.vault_dir / "stitch-candidates.md"
            if args.stitch_cmd == "scan":
                res = scan_stitch_candidates(store, thread_store=store.threads)
                _atomic_write(cand_json_path, json.dumps(res, ensure_ascii=False, indent=2) + "\n")
                _atomic_write(cand_md_path, render_candidates_markdown(res))
                store.refresh_vault_index()
                if args.json:
                    print(json.dumps({
                        "total_sessions": res["total_sessions"],
                        "tier1_count": len(res["tier1_groups"]),
                        "tier2_count": len(res["tier2_groups"]),
                        "fork_count": len(res["fork_links"]),
                        "report_path": str(cand_md_path),
                    }, ensure_ascii=False, indent=2))
                else:
                    print(f"Read-only scan complete ({res['total_sessions']} sessions):")
                    print(f"  Tier 1 (high confidence): {len(res['tier1_groups'])} groups")
                    print(f"  Tier 2 (medium/review)  : {len(res['tier2_groups'])} groups")
                    print(f"  Fork links (wikilink)   : {len(res['fork_links'])} links")
                    print(f"  Preview report          : {cand_md_path}")
                return 0
            if args.stitch_cmd == "apply":
                if not args.groups and not args.auto_high and not args.apply_forks:
                    print("Specify --groups G1,G2, --auto-high, or --apply-forks (run `agent-sync stitch scan` first).", file=sys.stderr)
                    return 1
                if cand_json_path.is_file():
                    scan_res = json.loads(cand_json_path.read_text(encoding="utf-8"))
                else:
                    scan_res = scan_stitch_candidates(store, thread_store=store.threads)
                gids = [g.strip() for g in (args.groups or "").split(",") if g.strip()]
                out = apply_stitch_groups(
                    store,
                    store.threads,
                    scan_res,
                    group_ids=gids,
                    auto_high=args.auto_high,
                    apply_forks=args.apply_forks,
                )
                store.rebuild_vault()
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return 0
        if args.cmd == "threads":
            try:
                if args.threads_cmd == "list":
                    children_map = store.threads.children_map()
                    threads = store.threads.list(include_archived=False)
                    if not args.all:
                        threads = [t for t in threads if store._is_composite_thread(t, children_map)]
                    if not threads:
                        print("(no composite threads yet; pass --all to view single-session threads)")
                        return 0
                    for t in threads:
                        agents = ",".join(t.agents_list())
                        wss = ", ".join(t.workspaces[:3]) if t.workspaces else "—"
                        parent = f" ↳ {t.parent_thread_id}" if t.parent_thread_id else ""
                        print(f"{t.id} | {t.updated_at[:10]} | [{agents}] ({t.session_count()}) | {t.name}{parent} | ws: {wss}")
                    return 0
                if args.threads_cmd == "merge":
                    t = store.threads.merge(args.target, args.sources, reason="manual", confidence="manual")
                    store.rebuild_vault()
                    print(f"Merged into {t.id} ({t.name}) — now binds {t.session_count()} sessions.")
                    return 0
                if args.threads_cmd == "unmerge":
                    t, detached = store.threads.unmerge(args.thread, args.agent, args.session_id, new_name=args.name)
                    store.rebuild_vault()
                    print(f"Split {args.agent}:{args.session_id} out of {t.id} into new thread {detached.id} ({detached.name}).")
                    return 0
                if args.threads_cmd == "rename":
                    t = store.threads.rename(args.thread, args.name, lock=True)
                    store.rebuild_vault()
                    print(f"Renamed {t.id} -> {t.name} (locked)")
                    return 0
                if args.threads_cmd == "pin":
                    try:
                        t = store.threads.get(args.ref)
                    except ThreadError:
                        # Allow pinning directly by native session_id prefix!
                        row = store.conn.execute(
                            "SELECT agent, session_id, device, MIN(ts) AS first_ts, MAX(ts) AS last_ts FROM events WHERE session_id LIKE ? GROUP BY agent, session_id LIMIT 1",
                            (f"{args.ref}%",),
                        ).fetchone()
                        if row is None:
                            raise
                        existing = store.threads.find_by_native(row["agent"], row["session_id"])
                        if existing is not None:
                            t = existing
                        else:
                            title = args.name or store._clean_fallback_title(row["agent"], row["session_id"])
                            wss = store.extract_session_workspaces(row["agent"], row["session_id"])
                            t = store.threads.new(
                                name=title,
                                workspaces=wss,
                                created_at=row["first_ts"],
                                updated_at=row["last_ts"],
                                native_sessions={row["agent"]: [{"id": row["session_id"], "device": row["device"], "bound_at": row["first_ts"]}]},
                                last_agent=row["agent"],
                                name_locked=bool(args.name),
                            )
                    t = store.threads.set_pinned(t.id, True)
                    if args.name:
                        t = store.threads.rename(t.id, args.name, lock=True)
                    store.rebuild_vault()
                    print(f"Pinned {t.id} ({t.name}) into vault/threads/")
                    return 0
                if args.threads_cmd == "unpin":
                    t = store.threads.set_pinned(args.thread, False)
                    store.rebuild_vault()
                    print(f"Unpinned {t.id} ({t.name})")
                    return 0
            except ThreadError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
