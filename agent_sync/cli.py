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
from .store import SyncStore, canonical_project_key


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
        # Prefer PowerShell Set-Clipboard for clean UTF-8 Chinese text on Windows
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
    # Fallback via GTK3 (installed on Linux desktop)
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
    sub.add_parser("rebuild-vault", help="Rebuild all Obsidian session notes from local index")

    p_sync = sub.add_parser("sync-now", help="Run one sync cycle immediately")
    p_sync.add_argument("--no-git", action="store_true", help="Skip Git remote pull/push")

    p_status = sub.add_parser("status", help="Show sync status and statistics")
    p_status.add_argument("--json", action="store_true")

    p_tail = sub.add_parser("tail", help="Show recent synced messages")
    p_tail.add_argument("-n", "--limit", type=int, default=20)
    p_tail.add_argument("--project", help="Local project path or project_key")
    p_tail.add_argument("--agent", help="Filter by agent (claude-cli-iso, claude-desktop-iso, claude-host, codex, antigravity)")

    p_search = sub.add_parser("search", help="Full-text search across all synced sessions")
    p_search.add_argument("query", help="FTS5 search query")
    p_search.add_argument("-n", "--limit", type=int, default=20)
    p_search.add_argument("--project", help="Local project path or project_key")

    p_pack = sub.add_parser("pack", help="Build a handoff context pack and copy it to the clipboard")
    p_pack.add_argument("--project", help="Local project path or project_key (defaults to latest active session)")
    p_pack.add_argument("-n", "--limit", type=int, default=16)
    p_pack.add_argument("--stdout", action="store_true", help="Print the pack to stdout instead of only copying")

    p_rem = sub.add_parser("remember", help="Append a durable note to long-term MEMORY.md")
    p_rem.add_argument("note", help="Fact, decision, or preference to remember")
    p_rem.add_argument("--project", help="Local project path or project_key (defaults to global)")

    p_handoff = sub.add_parser("handoff", help="Sync immediately and launch isolated Claude or Codex with handoff prompt")
    p_handoff.add_argument("target", choices=("claude", "codex"))
    p_handoff.add_argument("--workspace", type=Path, help="Project directory (recommended for claude)")
    p_handoff.add_argument("--write", action="store_true", help="Enable --workspace-write for isolated Claude")

    p_bind = sub.add_parser("bind-project", help="Register a local project path and refresh its live-context.md")
    p_bind.add_argument("path", type=Path)

    p_remote = sub.add_parser("init-remote", help="Attach a private Git repository for cross-device sync")
    p_remote.add_argument("url", help="Private Git repository URL (HTTPS or SSH)")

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
                print(f"Device ID      : {info['device_id']}")
                print(f"Service State  : {info['service_state']}")
                print(f"Git Remote     : {info['git_remote'] or '(not configured)'}")
                print(f"Obsidian Vault : {info['vault_dir']}")
                print(f"Latest Context : {info['latest_context']}")
                print(f"Total Events   : {info['total_events']}")
                print(f"By Agent       : {info['by_agent']}")
                print(f"By Device      : {info['by_device']}")
                print(f"Projects ({len(info['projects'])}):")
                for pr in info["projects"][:15]:
                    print(f"  - {pr['project_key']} -> {pr['local_path']}")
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
            pack = store.build_handoff_pack(project_key=pk, limit=args.limit)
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
            if args.target == "claude":
                iso_bin = Path.home() / ".local/bin/claude-cli-iso"
                if os.name != "nt" and iso_bin.is_file():
                    cmd = [str(iso_bin)]
                    if args.workspace:
                        ws = args.workspace.expanduser().resolve()
                        pk, lp = canonical_project_key(str(ws))
                        if lp and pk != "global":
                            store.register_project(pk, lp)
                            store.refresh_project_context(pk)
                        cmd += ["--workspace", str(ws)]
                        if args.write:
                            cmd += ["--workspace-write"]
                        cmd += ["--", "接力：请先读取 /work/.agent-sync/live-context.md 和 /work/.agent-sync/MEMORY.md（如存在），用3行确认当前进度，然后准备继续。"]
                    else:
                        pack = store.build_handoff_pack(limit=12)
                        cmd += ["--", pack]
                    store.close()
                    os.execvp(cmd[0], cmd)
                else:
                    ws = args.workspace.expanduser().resolve() if args.workspace else Path.cwd()
                    pk, lp = canonical_project_key(str(ws))
                    if lp and pk != "global":
                        store.register_project(pk, lp)
                        store.refresh_project_context(pk)
                    store.close()
                    os.chdir(ws)
                    prompt = "接力：请先读取当前项目的 .agent-sync/live-context.md（若不存在则读取 ~/.local/share/agent-sync/latest-context.md）和 MEMORY.md，用3行确认当前进度，然后准备继续。"
                    return subprocess.call(["claude", prompt])
            else:
                ws = args.workspace.expanduser().resolve() if args.workspace else Path.cwd()
                pk, lp = canonical_project_key(str(ws))
                if lp and pk != "global":
                    store.register_project(pk, lp)
                    store.refresh_project_context(pk)
                store.close()
                os.chdir(ws)
                prompt = "接力：请先读取当前项目的 .agent-sync/live-context.md（若不存在则读取 ~/.local/share/agent-sync/latest-context.md）和 MEMORY.md，用3行确认当前进度，然后准备继续。"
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
            remote_added, rprojs, rsess = store.ingest_event_files()
            for pk in rprojs:
                store.refresh_project_context(pk)
            for agent, sid in rsess:
                store.refresh_session_note(agent, sid)
            store.refresh_latest_context()
            print(f"Remote configured & synced: {args.url} (pulled {remote_added} remote events)")
            return 0
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
