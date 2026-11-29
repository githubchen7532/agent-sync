"""Real-time polling daemon for cross-agent & cross-device sync."""
import signal
import sys
import time
from typing import Iterable, Tuple

from .git_sync import sync_git
from .parsers import discover_sources, parse_file_incremental
from .store import SyncStore

POLL_INTERVAL = 1.5
GIT_DEBOUNCE_SECONDS = 15.0
GIT_PULL_INTERVAL = 30.0


def _refresh_after_ingest(store: SyncStore, touched_projects: Iterable[str], touched_sessions: Iterable[Tuple[str, str]]):
    sessions_list = list(touched_sessions)
    tagged_tids = set(store.process_thread_tags(sessions_list))

    # Find any threads owning touched sessions
    for agent, sid in sessions_list:
        t = store.threads.find_by_native(agent, sid)
        if t is not None:
            tagged_tids.add(t.id)

    children_map = store.threads.children_map()
    by_id = {t.id: t for t in store.threads.list(include_archived=True)}
    thread_link_map = {}
    for tid in tagged_tids:
        t = by_id.get(tid)
        if t is not None:
            stem = store.refresh_thread_note(t, children_map=children_map, all_threads_by_id=by_id)
            if stem:
                for pair in t.all_native_pairs():
                    thread_link_map[pair] = f"threads/{stem}"

    for pk in touched_projects:
        store.refresh_project_context(pk)
    for agent, sid in sessions_list:
        store.refresh_session_note(agent, sid, thread_link_map=thread_link_map)
    if tagged_tids:
        store.refresh_vault_index()
    if sessions_list:
        store.refresh_timeline()


def run_once(store: SyncStore, do_git: bool = True) -> dict:
    session_cwds = store.load_session_cwds()
    local_added = 0
    touched_projects = set()
    touched_sessions = set()

    for kind, path, session_id, mode in discover_sources():
        offset, line_no = store.get_cursor(path)
        messages, new_offset, new_line_no = parse_file_incremental(
            kind, path, session_id, mode, offset, line_no, session_cwds
        )
        if messages:
            added, projs, sess = store.append_local_messages(messages)
            local_added += added
            touched_projects.update(projs)
            touched_sessions.update(sess)
        if new_offset != offset or new_line_no != line_no:
            store.set_cursor(path, new_offset, new_line_no)

    git_ok, git_msg = (True, "skipped")
    remote_added = 0
    if do_git:
        git_ok, git_msg = sync_git(store.events_dir, store.device_id)
        remote_added, rprojs, rsess = store.ingest_event_files()
        touched_projects.update(rprojs)
        touched_sessions.update(rsess)
    else:
        remote_added, rprojs, rsess = store.ingest_event_files()
        touched_projects.update(rprojs)
        touched_sessions.update(rsess)

    if touched_projects or touched_sessions:
        _refresh_after_ingest(store, touched_projects, touched_sessions)
    if local_added > 0 or remote_added > 0 or not store.latest_context_path.exists():
        store.refresh_latest_context()

    return {
        "local_added": local_added,
        "remote_added": remote_added,
        "touched_projects": sorted(touched_projects),
        "git_ok": git_ok,
        "git_msg": git_msg,
    }


def serve_forever(store: SyncStore):
    running = True

    def _stop(_signum, _frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    pending_dirty_since = None
    last_git_sync = 0.0

    res = run_once(store, do_git=True)
    last_git_sync = time.monotonic()
    print(f"[agent-sync] started device={store.device_id} initial={res}", flush=True)

    while running:
        time.sleep(POLL_INTERVAL)
        if not running:
            break
        now = time.monotonic()
        res = run_once(store, do_git=False)
        if res["local_added"] > 0 and pending_dirty_since is None:
            pending_dirty_since = now

        should_git = (
            (pending_dirty_since is not None and (now - pending_dirty_since) >= GIT_DEBOUNCE_SECONDS)
            or (now - last_git_sync) >= GIT_PULL_INTERVAL
        )
        if should_git:
            git_ok, git_msg = sync_git(store.events_dir, store.device_id)
            remote_added, rprojs, rsess = store.ingest_event_files()
            if rprojs or rsess:
                _refresh_after_ingest(store, rprojs, rsess)
            if remote_added > 0:
                store.refresh_latest_context()
            last_git_sync = now
            if git_ok:
                pending_dirty_since = None
            else:
                print(f"[agent-sync] git sync warning: {git_msg}", file=sys.stderr, flush=True)
            if remote_added > 0:
                print(f"[agent-sync] pulled {remote_added} remote events", flush=True)
