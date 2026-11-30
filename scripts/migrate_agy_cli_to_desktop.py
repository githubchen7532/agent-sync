#!/usr/bin/env python3
"""Safely fork-import Antigravity CLI (`agy`) conversations into Antigravity Desktop (2.0).

Why fork-import with deterministic Desktop UUIDs?
- Antigravity Desktop's language server actively scans `~/.gemini/antigravity-cli/`
  and overwrites any `conversation_summaries.db` row whose UUID exists in CLI with
  `source = CORTEX_TRAJECTORY_SOURCE_CLI`, which Desktop's sidebar hides.
- Each CLI conversation DB also carries protobuf metadata flags marking it as CLI
  (trajectory_metadata_blob field 25 = 1; raw_summary field 20 = 17, field 28 = 1).

This tool solves both safely:
- Assigns each CLI conversation a deterministic Desktop UUID (`uuid5`) so re-runs
  are idempotent and Desktop's CLI scanner never overwrites imported entries.
- Rewrites the copied conversation DB's `trajectory_meta` and `trajectory_metadata_blob`
  (and `conversation_summaries.raw_summary`) to native Desktop format.
- Preserves all original CLI files untouched.
- Refuses to run while Antigravity Desktop or `agy` CLI processes are active.
- Automatically creates a full timestamped backup with one-click `--restore` rollback.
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
import uuid

PBTXT_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')
DEFAULT_CLI_DIR = Path.home() / ".gemini/antigravity-cli"
DEFAULT_APP_DIR = Path.home() / ".gemini/antigravity"
DEFAULT_BACKUP_ROOT = Path.home() / ".local/share/agent-sync/backups"
IMPORT_UUID_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


def desktop_uuid_for_cli(cli_cid: str) -> str:
    """Return a deterministic Desktop UUID for a migrated CLI conversation."""
    return str(uuid.uuid5(IMPORT_UUID_NAMESPACE, f"agy-cli-to-desktop:{cli_cid}"))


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


# --- Minimal protobuf wire-format helpers (stdlib-only) ---

def _encode_varint(val: int) -> bytes:
    if val < 0:
        val &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _decode_wire(buf: bytes) -> List[Tuple[int, int, object]]:
    """Decode protobuf wire fields into [(field_num, wire_type, value), ...]."""
    out: List[Tuple[int, int, object]] = []
    i = 0
    n = len(buf)
    while i < n:
        tag, shift = 0, 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        field_num = tag >> 3
        wt = tag & 0x07
        if wt == 0:
            v, shift = 0, 0
            while i < n:
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            out.append((field_num, 0, v))
        elif wt == 1:
            out.append((field_num, 1, buf[i : i + 8]))
            i += 8
        elif wt == 2:
            ln, shift = 0, 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            out.append((field_num, 2, buf[i : i + ln]))
            i += ln
        elif wt == 5:
            out.append((field_num, 5, buf[i : i + 4]))
            i += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wt} at offset {i}")
    return out


def _encode_wire(fields: List[Tuple[int, int, object]]) -> bytes:
    out = bytearray()
    for field_num, wt, val in fields:
        out.extend(_encode_varint((field_num << 3) | wt))
        if wt == 0:
            out.extend(_encode_varint(int(val)))
        elif wt == 2:
            raw = val if isinstance(val, (bytes, bytearray)) else str(val).encode("utf-8")
            out.extend(_encode_varint(len(raw)))
            out.extend(raw)
        elif wt in (1, 5):
            out.extend(bytes(val))
        else:
            raise ValueError(f"Unsupported protobuf wire type {wt}")
    return bytes(out)


def patch_trajectory_metadata_blob(blob: bytes, new_cid: str, project_id: str) -> bytes:
    """Rewrite trajectory_metadata_blob for Desktop: new cascade_id, project_id, strip CLI flag 25."""
    fields = _decode_wire(blob) if blob else []
    new_fields: List[Tuple[int, int, object]] = []
    has_cid = False
    has_proj = False
    for fnum, wt, val in fields:
        if fnum == 25:
            # Strip CLI trajectory source marker
            continue
        if fnum == 6 and wt == 2:
            new_fields.append((6, 2, new_cid.encode("utf-8")))
            has_cid = True
            continue
        if fnum == 18 and wt == 2:
            new_fields.append((18, 2, project_id.encode("utf-8")))
            has_proj = True
            continue
        new_fields.append((fnum, wt, val))
    if not has_cid:
        new_fields.append((6, 2, new_cid.encode("utf-8")))
    if not has_proj:
        new_fields.append((18, 2, project_id.encode("utf-8")))
    return _encode_wire(new_fields)


def patch_raw_summary(
    raw: bytes,
    new_cid: str,
    title: str,
    project_id: str,
    patched_meta_blob: Optional[bytes] = None,
) -> bytes:
    """Rewrite conversation_summaries.raw_summary to native Desktop format.

    - Embeds annotation title in field 15 (sub-field 1)
    - Rewrites embedded trajectory_metadata (field 17) with new_cid, project_id, no field 25
    - Drops field 20 (CORTEX_TRAJECTORY_SOURCE_CLI = 17)
    - Sets field 28 = 4 (Desktop hub surface)
    """
    fields = _decode_wire(raw) if raw else []
    new_fields: List[Tuple[int, int, object]] = []
    ann_submsg = _encode_wire([(1, 2, title.encode("utf-8"))]) if title else b""
    has_15 = False
    has_17 = False
    has_28 = False

    for fnum, wt, val in fields:
        if fnum == 20:
            # Strip CORTEX_TRAJECTORY_SOURCE_CLI enum
            continue
        if fnum == 15 and wt == 2:
            if ann_submsg:
                new_fields.append((15, 2, ann_submsg))
                has_15 = True
            continue
        if fnum == 17 and wt == 2:
            inner = patch_trajectory_metadata_blob(bytes(val), new_cid, project_id)
            new_fields.append((17, 2, inner))
            has_17 = True
            continue
        if fnum == 28 and wt == 0:
            new_fields.append((28, 0, 4))
            has_28 = True
            continue
        new_fields.append((fnum, wt, val))

    if ann_submsg and not has_15:
        new_fields.append((15, 2, ann_submsg))
    if not has_17 and patched_meta_blob:
        new_fields.append((17, 2, patched_meta_blob))
    if not has_28:
        new_fields.append((28, 0, 4))
    return _encode_wire(new_fields)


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


def patch_copied_conversation_db(conv_db: Path, old_cid: str, new_cid: str, project_id: str) -> bytes:
    """Update trajectory_meta and trajectory_metadata_blob inside the copied Desktop DB."""
    patched_blob = b""
    conn = sqlite3.connect(str(conv_db))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(trajectory_meta)").fetchall()]
        if "cascade_id" in cols and "source" in cols:
            conn.execute(
                "UPDATE trajectory_meta SET cascade_id = ?, source = 1 WHERE cascade_id = ?",
                (new_cid, old_cid),
            )
        elif "source" in cols:
            conn.execute("UPDATE trajectory_meta SET source = 1")

        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "trajectory_metadata_blob" in tables:
            row = conn.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
            if row and row[0]:
                patched_blob = patch_trajectory_metadata_blob(bytes(row[0]), new_cid, project_id)
                conn.execute(
                    "UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'",
                    (patched_blob,),
                )
        conn.commit()
    finally:
        conn.close()
    return patched_blob


def copy_brain_without_duplicate_transcript(src_brain: Path, dst_brain: Path) -> None:
    """Copy brain artifacts while excluding transcript*.jsonl so agent-sync doesn't double-ingest."""
    def _ignore(directory: str, names: List[str]) -> List[str]:
        if directory.endswith(os.path.join(".system_generated", "logs")):
            return [n for n in names if n.startswith("transcript") and n.endswith(".jsonl")]
        return []

    shutil.copytree(src_brain, dst_brain, ignore=_ignore)


def discover_cli_candidates(
    cli_dir: Path,
    app_dir: Path,
    include_empty: bool = False,
    overwrite_existing: bool = False,
) -> List[dict]:
    """Collect CLI conversations eligible for fork-import into Desktop."""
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
        old_cid = str(rec["conversation_id"])
        new_cid = desktop_uuid_for_cli(old_cid)
        steps = int(rec.get("step_count") or 0)
        src_db = cli_dir / "conversations" / f"{old_cid}.db"
        dst_db = app_dir / "conversations" / f"{new_cid}.db"
        if not src_db.is_file():
            continue
        if not include_empty and steps <= 0:
            continue
        if dst_db.is_file() and not overwrite_existing:
            continue

        ann_path = cli_dir / "annotations" / f"{old_cid}.pbtxt"
        ann_title = read_pbtxt_title(ann_path)
        db_title = str(rec.get("title") or "").strip()
        preview = str(rec.get("preview") or "").strip()
        best_title = ann_title or db_title or preview[:60] or old_cid[:8]

        candidates.append(
            {
                "cli_id": old_cid,
                "desktop_id": new_cid,
                "title": best_title,
                "step_count": steps,
                "last_modified_time": str(rec.get("last_modified_time") or ""),
                "src_db": src_db,
                "src_ann": ann_path if ann_path.is_file() else None,
                "src_brain": (cli_dir / "brain" / old_cid) if (cli_dir / "brain" / old_cid).is_dir() else None,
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
    project_id: str = "outside-of-project",
    include_empty: bool = False,
    overwrite_existing: bool = False,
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
            "project_id": project_id,
            "count": len(candidates),
            "conversations": [
                {
                    "cli_id": c["cli_id"],
                    "desktop_id": c["desktop_id"],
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
    patched_blobs: Dict[str, bytes] = {}

    # 1. Fork-copy conversation DBs, brain artifacts, and annotations under deterministic Desktop UUIDs
    for cand in candidates:
        old_cid = cand["cli_id"]
        new_cid = cand["desktop_id"]
        dst_db = app_dir / "conversations" / f"{new_cid}.db"
        if dst_db.is_file():
            overwritten_conv_backups.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst_db, overwritten_conv_backups / f"{new_cid}.db")
        else:
            added_conv_ids.append(new_cid)

        copy_sqlite_clean(cand["src_db"], dst_db)
        patched_blobs[new_cid] = patch_copied_conversation_db(dst_db, old_cid, new_cid, project_id)

        if cand["src_brain"] is not None:
            dst_brain = app_dir / "brain" / new_cid
            if not dst_brain.exists():
                copy_brain_without_duplicate_transcript(cand["src_brain"], dst_brain)
                added_brain_ids.append(new_cid)

        dst_ann = app_dir / "annotations" / f"{new_cid}.pbtxt"
        dst_ann.parent.mkdir(parents=True, exist_ok=True)
        dst_ann.write_text(f'title:"{_escape_pbtxt(cand["title"])}"\n', encoding="utf-8")

    # 2. Insert native Desktop rows into Desktop's conversation_summaries.db
    conn = sqlite3.connect(str(app_summaries))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(f"`{c}`" for c in cols)
        sql = f"INSERT OR REPLACE INTO conversation_summaries ({col_list}) VALUES ({placeholders})"

        for cand in candidates:
            new_cid = cand["desktop_id"]
            rec = dict(cand["row"])
            rec["conversation_id"] = new_cid
            rec["title"] = cand["title"]
            rec["preview"] = cand["title"] or str(rec.get("preview") or "")
            rec["source"] = ""
            rec["app_data_dir"] = "antigravity"
            rec["project_id"] = project_id
            raw_in = bytes(rec.get("raw_summary") or b"")
            rec["raw_summary"] = patch_raw_summary(
                raw_in,
                new_cid=new_cid,
                title=cand["title"],
                project_id=project_id,
                patched_meta_blob=patched_blobs.get(new_cid),
            )
            values = [rec.get(c, "") for c in cols]
            conn.execute(sql, values)

        conn.commit()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
    finally:
        conn.close()

    # 3. Remove stale protobuf cache (backed up) so Desktop loads fresh sidebar list
    hub_cache = app_dir / "agyhub_summaries_proto.pb"
    if hub_cache.is_file():
        hub_cache.unlink()

    manifest = {
        "created_at": datetime.now().isoformat(),
        "cli_dir": str(cli_dir),
        "app_dir": str(app_dir),
        "project_id": project_id,
        "migrated_map": {c["cli_id"]: c["desktop_id"] for c in candidates},
        "added_conversation_ids": added_conv_ids,
        "added_brain_ids": added_brain_ids,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {
        "dry_run": False,
        "project_id": project_id,
        "count": len(candidates),
        "backup_dir": str(backup_dir),
        "conversations": [
            {
                "cli_id": c["cli_id"],
                "desktop_id": c["desktop_id"],
                "title": c["title"],
                "steps": c["step_count"],
            }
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

    for cid in manifest.get("added_conversation_ids", []):
        for suffix in ("", "-wal", "-shm"):
            p = app_dir / "conversations" / f"{cid}.db{suffix}"
            if p.is_file():
                p.unlink()
    for cid in manifest.get("added_brain_ids", []):
        b = app_dir / "brain" / cid
        if b.is_dir():
            shutil.rmtree(b)

    ow_dir = backup_dir / "overwritten_conversations"
    if ow_dir.is_dir():
        for src in ow_dir.glob("*.db"):
            shutil.copy2(src, app_dir / "conversations" / src.name)

    ann_backup = backup_dir / "annotations"
    ann_dst = app_dir / "annotations"
    if ann_backup.is_dir():
        if ann_dst.is_dir():
            shutil.rmtree(ann_dst)
        shutil.copytree(ann_backup, ann_dst)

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
        description="Safely fork-import Antigravity CLI conversations into Antigravity Desktop sidebar."
    )
    parser.add_argument("--cli-dir", type=Path, default=DEFAULT_CLI_DIR, help="Antigravity CLI data dir")
    parser.add_argument("--app-dir", type=Path, default=DEFAULT_APP_DIR, help="Antigravity Desktop data dir")
    parser.add_argument("--backup-root", type=Path, default=DEFAULT_BACKUP_ROOT, help="Backup root dir")
    parser.add_argument(
        "--project-id",
        default="outside-of-project",
        help="Target Desktop project_id (default: outside-of-project so conversations appear immediately under Conversations)",
    )
    parser.add_argument("--include-empty", action="store_true", help="Also import 0-step empty sessions")
    parser.add_argument("--overwrite-existing", action="store_true", help="Refresh previously imported Desktop copies")
    parser.add_argument("--dry-run", action="store_true", help="Preview without modifying anything")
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
