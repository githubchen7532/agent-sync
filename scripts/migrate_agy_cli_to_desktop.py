#!/usr/bin/env python3
"""Safely migrate Antigravity CLI (`agy`) conversations into Antigravity Desktop (2.0).

Features:
- Refuses to run while Antigravity Desktop or `agy` CLI processes are active
  (prevents SQLite WAL corruption).
- Creates a full timestamped backup of Desktop's index, cache, and annotations
  before modifying anything.
- Uses SQLite online backup API so `-wal` journals are cleanly checkpointed.
- Supports `--dry-run` preview and `--restore` one-click rollback.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from typing import Dict, List, Optional, Tuple

PBTXT_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')
DEFAULT_CLI_DIR = Path.home() / ".gemini/antigravity-cli"
DEFAULT_APP_DIR = Path.home() / ".gemini/antigravity"
DEFAULT_BACKUP_ROOT = Path.home() / ".local/share/agent-sync/backups"


def _unescape_pbtxt(raw: str) -> str:
    try:
        return bytes(raw, "utf-8").decode("unicode_escape").encode("latin1").decode("utf-8")
    except Exception:
        return raw.replace('\\"', '"').replace("\\\\", "\\")


def _escape_pbtxt(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def read_pbtxt_title(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = PBTXT_TITLE_RE.search(raw)
    return _unescape_pbtxt(m.group(1)).strip() if m else ""


def find_running_antigravity_processes() -> List[Tuple[int, str]]:
    """Return active (pid, cmdline) tuples for Antigravity Desktop / CLI / language_server."""
    my_pid = os.getpid()
    parent_pid = os.getppid()
    hits: List[Tuple[int, str]] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return hits

    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in (my_pid, parent_pid):
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        if not parts:
            continue
        cmd = " ".join(parts)
        if "migrate_agy_cli_to_desktop" in cmd:
            continue
        exe_base = Path(parts[0]).name.lower()
        low_cmd = cmd.lower()
        is_agy_proc = (
            exe_base in ("agy", "antigravity", "antigravity-cli")
            or exe_base.startswith("language_server_")
            or "/.gemini/antigravity" in low_cmd
            or "/.gemini/antigravity-cli" in low_cmd
            or "/antigravity/" in low_cmd
        )
        if is_agy_proc:
            hits.append((pid, cmd[:140]))
    return hits


def copy_sqlite_clean(src: Path, dst: Path) -> None:
    """Copy a SQLite DB cleanly via the SQLite backup API (checkpoints WAL)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.migrating"
    if tmp.exists():
        tmp.unlink()
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(str(tmp))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    os.replace(tmp, dst)
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass


def normalize_trajectory_source(conv_db: Path, source_value: int = 1) -> None:
    """Align `trajectory_meta.source` inside a copied conversation DB to Desktop format."""
    conn = sqlite3.connect(str(conv_db))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(trajectory_meta)").fetchall()]
        if "source" in cols:
            conn.execute("UPDATE trajectory_meta SET source = ?", (source_value,))
            conn.commit()
    finally:
        conn.close()


def discover_cli_candidates(
    cli_dir: Path,
    app_dir: Path,
    include_empty: bool = False,
    overwrite_existing: bool = False,
) -> List[dict]:
    """Collect CLI conversations eligible for migration."""
    cli_summaries = cli_dir / "conversation_summaries.db"
    if not cli_summaries.is_file():
        raise FileNotFoundError(f"CLI summary database not found: {cli_summaries}")

    conn = sqlite3.connect(f"file:{cli_summaries}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM conversation_summaries ORDER BY last_modified_time DESC"
        ).fetchall()
    finally:
        conn.close()

    candidates: List[dict] = []
    for row in rows:
        rec = dict(row)
        cid = str(rec["conversation_id"])
        steps = int(rec.get("step_count") or 0)
        src_db = cli_dir / "conversations" / f"{cid}.db"
        dst_db = app_dir / "conversations" / f"{cid}.db"
        if not src_db.is_file():
            continue
        if not include_empty and steps <= 0:
            continue
        if dst_db.is_file() and not overwrite_existing:
            continue

        ann_path = cli_dir / "annotations" / f"{cid}.pbtxt"
        ann_title = read_pbtxt_title(ann_path)
        db_title = str(rec.get("title") or "").strip()
        preview = str(rec.get("preview") or "").strip()
        best_title = ann_title or db_title or preview[:60] or cid[:8]

        candidates.append(
            {
                "conversation_id": cid,
                "title": best_title,
                "step_count": steps,
                "last_modified_time": str(rec.get("last_modified_time") or ""),
                "src_db": src_db,
                "src_ann": ann_path if ann_path.is_file() else None,
                "src_brain": (cli_dir / "brain" / cid) if (cli_dir / "brain" / cid).is_dir() else None,
                "row": rec,
            }
        )
    return candidates


def create_backup(app_dir: Path, backup_root: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    bdir = backup_root / f"agy-desktop-{stamp}"
    bdir.mkdir(parents=True, exist_ok=True)

    for fname in (
        "conversation_summaries.db",
        "conversation_summaries.db-wal",
        "conversation_summaries.db-shm",
        "agyhub_summaries_proto.pb",
    ):
        src = app_dir / fname
        if src.is_file():
            shutil.copy2(src, bdir / fname)

    ann_dir = app_dir / "annotations"
    if ann_dir.is_dir():
        shutil.copytree(ann_dir, bdir / "annotations", dirs_exist_ok=True)

    return bdir


def migrate(
    cli_dir: Path,
    app_dir: Path,
    backup_root: Path,
    project_id: Optional[str] = None,
    include_empty: bool = False,
    overwrite_existing: bool = False,
    prune_empty_cli_rows: bool = True,
    dry_run: bool = False,
) -> dict:
    app_summaries = app_dir / "conversation_summaries.db"
    if not app_summaries.is_file():
        raise FileNotFoundError(f"Desktop summary database not found: {app_summaries}")

    candidates = discover_cli_candidates(
        cli_dir=cli_dir,
        app_dir=app_dir,
        include_empty=include_empty,
        overwrite_existing=overwrite_existing,
    )

    if dry_run:
        return {
            "dry_run": True,
            "count": len(candidates),
            "conversations": [
                {
                    "id": c["conversation_id"],
                    "title": c["title"],
                    "steps": c["step_count"],
                    "last_modified_time": c["last_modified_time"],
                }
                for c in candidates
            ],
        }

    backup_dir = create_backup(app_dir, backup_root)
    added_conv_ids: List[str] = []
    added_brain_ids: List[str] = []
    overwritten_conv_backups = backup_dir / "overwritten_conversations"

    # 1. Copy conversation DBs, brain directories, and annotations
    for cand in candidates:
        cid = cand["conversation_id"]
        dst_db = app_dir / "conversations" / f"{cid}.db"
        if dst_db.is_file():
            overwritten_conv_backups.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst_db, overwritten_conv_backups / f"{cid}.db")
        else:
            added_conv_ids.append(cid)

        copy_sqlite_clean(cand["src_db"], dst_db)
        normalize_trajectory_source(dst_db, source_value=1)

        if cand["src_brain"] is not None:
            dst_brain = app_dir / "brain" / cid
            if not dst_brain.exists():
                shutil.copytree(cand["src_brain"], dst_brain)
                added_brain_ids.append(cid)

        dst_ann = app_dir / "annotations" / f"{cid}.pbtxt"
        dst_ann.parent.mkdir(parents=True, exist_ok=True)
        if cand["src_ann"] is not None:
            shutil.copy2(cand["src_ann"], dst_ann)
        elif not dst_ann.exists():
            dst_ann.write_text(f'title:"{_escape_pbtxt(cand["title"])}"\n', encoding="utf-8")

    # 2. Upsert migrated rows into Desktop's conversation_summaries.db
    conn = sqlite3.connect(str(app_summaries))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(f"`{c}`" for c in cols)
        sql = f"INSERT OR REPLACE INTO conversation_summaries ({col_list}) VALUES ({placeholders})"

        for cand in candidates:
            rec = dict(cand["row"])
            rec["title"] = cand["title"]
            if not str(rec.get("preview") or "").strip():
                rec["preview"] = cand["title"]
            rec["source"] = ""
            rec["app_data_dir"] = "antigravity"
            if project_id:
                rec["project_id"] = project_id
            elif not str(rec.get("project_id") or "").strip():
                rec["project_id"] = "default-cli-project"
            values = [rec.get(c, "") for c in cols]
            conn.execute(sql, values)

        pruned = 0
        if prune_empty_cli_rows:
            cur = conn.execute(
                "DELETE FROM conversation_summaries WHERE source = 'CORTEX_TRAJECTORY_SOURCE_CLI' AND step_count <= 0"
            )
            pruned = cur.rowcount

        conn.commit()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
    finally:
        conn.close()

    # 3. Remove stale protobuf cache (already backed up) so Desktop reloads fresh sidebar list
    hub_cache = app_dir / "agyhub_summaries_proto.pb"
    if hub_cache.is_file():
        hub_cache.unlink()

    manifest = {
        "created_at": datetime.now().isoformat(),
        "cli_dir": str(cli_dir),
        "app_dir": str(app_dir),
        "migrated_ids": [c["conversation_id"] for c in candidates],
        "added_conversation_ids": added_conv_ids,
        "added_brain_ids": added_brain_ids,
        "pruned_empty_cli_rows": pruned,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "dry_run": False,
        "count": len(candidates),
        "pruned_empty_cli_rows": pruned,
        "backup_dir": str(backup_dir),
        "conversations": [
            {"id": c["conversation_id"], "title": c["title"], "steps": c["step_count"]}
            for c in candidates
        ],
    }


def find_latest_backup(backup_root: Path) -> Path:
    if not backup_root.is_dir():
        raise FileNotFoundError(f"Backup directory does not exist: {backup_root}")
    dirs = sorted(
        (p for p in backup_root.iterdir() if p.is_dir() and p.name.startswith("agy-desktop-")),
        key=lambda p: p.name,
        reverse=True,
    )
    if not dirs:
        raise FileNotFoundError(f"No agy-desktop-* backups found in {backup_root}")
    return dirs[0]


def restore_backup(app_dir: Path, backup_dir: Path) -> dict:
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Invalid backup (missing manifest.json): {backup_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Remove newly added conversations & brains
    for cid in manifest.get("added_conversation_ids", []):
        for suffix in ("", "-wal", "-shm"):
            p = app_dir / "conversations" / f"{cid}.db{suffix}"
            if p.is_file():
                p.unlink()
    for cid in manifest.get("added_brain_ids", []):
        b = app_dir / "brain" / cid
        if b.is_dir():
            shutil.rmtree(b)

    # Restore overwritten conversation DBs if any
    ow_dir = backup_dir / "overwritten_conversations"
    if ow_dir.is_dir():
        for src in ow_dir.glob("*.db"):
            shutil.copy2(src, app_dir / "conversations" / src.name)

    # Restore annotations directory
    ann_backup = backup_dir / "annotations"
    ann_dst = app_dir / "annotations"
    if ann_backup.is_dir():
        if ann_dst.is_dir():
            shutil.rmtree(ann_dst)
        shutil.copytree(ann_backup, ann_dst)

    # Restore summaries DB + WAL + cache
    for fname in (
        "conversation_summaries.db",
        "conversation_summaries.db-wal",
        "conversation_summaries.db-shm",
        "agyhub_summaries_proto.pb",
    ):
        src = backup_dir / fname
        dst = app_dir / fname
        if src.is_file():
            shutil.copy2(src, dst)
        elif dst.is_file():
            dst.unlink()

    return {"restored_from": str(backup_dir), "removed_conversations": len(manifest.get("added_conversation_ids", []))}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely migrate Antigravity CLI conversations into Antigravity Desktop sidebar."
    )
    parser.add_argument("--cli-dir", type=Path, default=DEFAULT_CLI_DIR, help="Antigravity CLI data dir")
    parser.add_argument("--app-dir", type=Path, default=DEFAULT_APP_DIR, help="Antigravity Desktop data dir")
    parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT, help="Backup root dir")
    parser.add_argument(
        "--project-id",
        default=None,
        help="Target Desktop project_id (default: keep CLI's default-cli-project; use 'outside-of-project' to show directly under Conversations)",
    )
    parser.add_argument("--include-empty", action="store_true", help="Also migrate 0-step empty sessions")
    parser.add_argument("--overwrite-existing", action="store_true", help="Overwrite if conversation already exists in Desktop")
    parser.add_argument("--dry-run", action="store_true", help="Preview what would be migrated without modifying anything")
    parser.add_argument("--restore", nargs="?", const="LATEST", default=None, help="Restore from backup (latest if omitted)")
    parser.add_argument("--force", action="store_true", help="Skip live-process check (NOT recommended)")
    args = parser.parse_args(argv)

    if not args.dry_run and not args.force:
        running = find_running_antigravity_processes()
        if running:
            print("ERROR: Detected running Antigravity Desktop / CLI processes!", file=sys.stderr)
            print("Please fully quit Antigravity Desktop and all `agy` terminals first:\n", file=sys.stderr)
            for pid, cmd in running[:10]:
                print(f"  PID {pid}: {cmd}", file=sys.stderr)
            print("\nTip: use --dry-run to preview safely while running.", file=sys.stderr)
            return 2

    if args.restore is not None:
        bdir = find_latest_backup(args.backup_root) if args.restore == "LATEST" else Path(args.restore)
        res = restore_backup(args.app_dir, bdir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    res = migrate(
        cli_dir=args.cli_dir,
        app_dir=args.app_dir,
        backup_root=args.backup_root,
        project_id=args.project_id,
        include_empty=args.include_empty,
        overwrite_existing=args.overwrite_existing,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
