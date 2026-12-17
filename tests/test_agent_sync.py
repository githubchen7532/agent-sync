import json
from pathlib import Path
import tempfile
import unittest

from agent_sync.mcp_server import handle_request
from agent_sync.parsers import parse_file_incremental
from agent_sync.redactor import redact_text
from agent_sync.store import SyncStore


class TestAgentSync(unittest.TestCase):
    def test_redactor(self):
        sample = (
            "key=sk-ant-api03-abcdefghijklmnopqrstuvwxyz123456 "
            "gh=ghp_1234567890abcdefghijklmnopqrstuv "
            "url=https://user:supersecret@example.com/repo.git"
        )
        redacted = redact_text(sample)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", redacted)
        self.assertNotIn("1234567890abcdefghij", redacted)
        self.assertNotIn("supersecret", redacted)
        self.assertIn("[REDACTED_API_KEY]", redacted)
        self.assertIn("[REDACTED_GH_TOKEN]", redacted)
        self.assertIn("https://user:[REDACTED]@example.com/repo.git", redacted)

    def test_parsers_store_vault_pack_and_mcp(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            project_dir = root / "demo-project"
            project_dir.mkdir()
            data_dir = root / "agent-sync-data"

            claude_log = root / "claude.jsonl"
            claude_log.write_text(
                "\n".join([
                    json.dumps({
                        "type": "user",
                        "sessionId": "c1",
                        "cwd": str(project_dir),
                        "timestamp": "2026-11-27T01:00:00Z",
                        "message": {"role": "user", "content": "Fix navigation obstacle map"},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "sessionId": "c1",
                        "cwd": str(project_dir),
                        "timestamp": "2026-11-27T01:00:05Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "thinking", "thinking": "secret chain of thought"},
                            {"type": "text", "text": "Updated voxel costmap threshold to 0.35."},
                        ]},
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            codex_log = root / "codex.jsonl"
            codex_log.write_text(
                "\n".join([
                    json.dumps({
                        "timestamp": "2026-11-27T01:01:00Z",
                        "type": "session_meta",
                        "payload": {"cwd": str(project_dir)},
                    }),
                    json.dumps({
                        "timestamp": "2026-11-27T01:01:01Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "<environment_context>ignore me</environment_context>"},
                                {"type": "input_text", "text": "Now add unit test for voxel costmap"},
                            ],
                        },
                    }),
                    json.dumps({
                        "timestamp": "2026-11-27T01:01:05Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "Added test_costmap.py and verified."}],
                        },
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            agy_log = root / "transcript.jsonl"
            agy_log.write_text(
                "\n".join([
                    json.dumps({
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "created_at": "2026-11-27T01:02:00Z",
                        "content": "<USER_REQUEST>\nCheck deployment logs\n</USER_REQUEST>",
                    }),
                    json.dumps({
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-11-27T01:02:05Z",
                        "content": "Deployment logs look clean.",
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            store = SyncStore(data_dir=data_dir, device_id="DevA")
            try:
                cwds = {}
                c_msgs, _, _ = parse_file_incremental("claude-host", claude_log, "c1", "host", 0, 0, cwds)
                x_msgs, _, _ = parse_file_incremental("codex", codex_log, "x1", "", 0, 0, cwds)
                a_msgs, _, _ = parse_file_incremental("antigravity", agy_log, "a1", "", 0, 0, cwds)
                self.assertEqual(len(c_msgs), 2)
                self.assertEqual(len(x_msgs), 2)
                self.assertEqual(len(a_msgs), 2)
                self.assertNotIn("secret chain of thought", c_msgs[1].text)
                self.assertNotIn("environment_context", x_msgs[0].text)

                added, projs, sess = store.append_local_messages(c_msgs + x_msgs + a_msgs)
                self.assertEqual(added, 6)
                self.assertEqual(projs, ["dir:demo-project"])
                self.assertEqual(len(sess), 3)

                # Deduplication check
                added_again, _, _ = store.append_local_messages(c_msgs)
                self.assertEqual(added_again, 0)

                # Long-term memory & Obsidian vault rebuild
                store.append_memory("Always keep voxel costmap threshold at 0.35.", project_key="dir:demo-project")
                rebuilt = store.rebuild_vault()
                self.assertEqual(rebuilt, 3)
                self.assertTrue((data_dir / "latest-context.md").is_file())
                self.assertTrue((project_dir / ".agent-sync/MEMORY.md").is_file())
                self.assertIn("0.35", (project_dir / ".agent-sync/MEMORY.md").read_text(encoding="utf-8"))
                self.assertTrue(any((data_dir / "vault/sessions/claude-host").glob("*.md")))

                # Handoff pack
                pack = store.build_handoff_pack(project_key="dir:demo-project")
                self.assertIn("Always keep voxel costmap threshold at 0.35.", pack)
                self.assertIn("Added test_costmap.py and verified.", pack)

                # MCP server protocol check
                init_resp = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, store)
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agent-sync")
                list_resp = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, store)
                self.assertEqual(len(list_resp["result"]["tools"]), 4)
                search_resp = handle_request(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_history", "arguments": {"query": "costmap"}}},
                    store,
                    sync_before_read=False,
                )
                self.assertIn("costmap", search_resp["result"]["content"][0]["text"])
            finally:
                store.close()

    def test_antigravity_cli_and_desktop_discovery_and_titles(self):
        import os
        from unittest import mock
        from agent_sync import parsers, stitcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli_brain = root / ".gemini/antigravity-cli/brain"
            app_brain = root / ".gemini/antigravity/brain"
            cli_ann = root / ".gemini/antigravity-cli/annotations"
            app_ann = root / ".gemini/antigravity/annotations"
            for d in (
                cli_brain / "conv-cli-only/.system_generated/logs",
                cli_brain / "conv-shared/.system_generated/logs",
                app_brain / "conv-shared/.system_generated/logs",
                app_brain / "conv-app-only/.system_generated/logs",
                cli_ann,
                app_ann,
            ):
                d.mkdir(parents=True, exist_ok=True)

            sample_line = (
                json.dumps(
                    {
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "created_at": "2026-12-01T00:00:00Z",
                        "content": "<USER_REQUEST>hello desktop</USER_REQUEST>",
                    }
                )
                + "\n"
            )
            (cli_brain / "conv-cli-only/.system_generated/logs/transcript.jsonl").write_text(sample_line, encoding="utf-8")
            (cli_brain / "conv-shared/.system_generated/logs/transcript.jsonl").write_text(sample_line, encoding="utf-8")
            (app_brain / "conv-shared/.system_generated/logs/transcript.jsonl").write_text(sample_line, encoding="utf-8")
            (app_brain / "conv-app-only/.system_generated/logs/transcript.jsonl").write_text(sample_line, encoding="utf-8")

            p_cli = cli_ann / "conv-shared.pbtxt"
            p_app = app_ann / "conv-shared.pbtxt"
            p_cli.write_text('title:"Old CLI Title"\n', encoding="utf-8")
            p_app.write_text('title:"New Desktop Title"\n', encoding="utf-8")
            os.utime(p_cli, (1000, 1000))
            os.utime(p_app, (2000, 2000))
            (app_ann / "conv-app-only.pbtxt").write_text('title:"Desktop Only"\n', encoding="utf-8")

            with mock.patch.object(parsers, "ANTIGRAVITY_BRAIN_DIR", cli_brain), \
                 mock.patch.object(parsers, "ANTIGRAVITY_DESKTOP_BRAIN_DIR", app_brain), \
                 mock.patch.object(parsers, "HOST_CLAUDE_PROJECTS", root / "none"), \
                 mock.patch.object(parsers, "ISO_ROOT", root / "none2"), \
                 mock.patch.object(parsers, "CODEX_SESSIONS_DIR", root / "none3"), \
                 mock.patch.object(parsers, "CODEX_ARCHIVED_DIR", root / "none4"):
                sources = parsers.discover_sources()
                sids = sorted(sid for _k, _p, sid, _m in sources)
                self.assertEqual(sids, ["conv-app-only", "conv-cli-only", "conv-shared", "conv-shared"])

                # Deduplication when same transcript exists in both CLI & Desktop brain dirs
                data_dir = root / "data"
                store = SyncStore(data_dir=data_dir, device_id="dev-test")
                try:
                    cwds = {}
                    total_added = 0
                    for kind, path, sid, mode in sources:
                        msgs, _, _ = parse_file_incremental(kind, path, sid, mode, 0, 0, cwds)
                        added, _, _ = store.append_local_messages(msgs)
                        total_added += added
                    self.assertEqual(total_added, 3)
                finally:
                    store.close()

            with mock.patch.object(stitcher, "AGY_META_JSON", root / "none.json"), \
                 mock.patch.object(stitcher, "AGY_DESKTOP_META_JSON", root / "none2.json"), \
                 mock.patch.object(stitcher, "AGY_ANNOTATIONS_DIR", cli_ann), \
                 mock.patch.object(stitcher, "AGY_DESKTOP_ANNOTATIONS_DIR", app_ann):
                titles = stitcher.load_agy_custom_titles()
                self.assertEqual(titles["conv-shared"], "New Desktop Title")
                self.assertEqual(titles["conv-app-only"], "Desktop Only")

    def test_migrate_agy_cli_to_desktop_and_restore(self):
        import importlib.util
        import sqlite3

        script_path = Path(__file__).resolve().parent.parent / "scripts/migrate_agy_cli_to_desktop.py"
        spec = importlib.util.spec_from_file_location("migrate_agy_cli_to_desktop", script_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli_dir = root / "antigravity-cli"
            app_dir = root / "antigravity"
            backup_root = root / "backups"
            for d in (
                cli_dir / "conversations",
                cli_dir / "annotations",
                cli_dir / "brain/c-real/.system_generated/logs",
                app_dir / "conversations",
                app_dir / "annotations",
                app_dir / "brain/c-desk",
            ):
                d.mkdir(parents=True, exist_ok=True)

            schema = (
                "CREATE TABLE conversation_summaries ("
                "conversation_id text PRIMARY KEY, title text NOT NULL DEFAULT '', "
                "preview text NOT NULL DEFAULT '', step_count integer NOT NULL DEFAULT 0, "
                "last_modified_time datetime NOT NULL DEFAULT '', workspace_uris text NOT NULL DEFAULT '', "
                "status text NOT NULL DEFAULT '', source text NOT NULL DEFAULT '', "
                "project_id text NOT NULL DEFAULT '', app_data_dir text NOT NULL DEFAULT '', "
                "raw_summary blob)"
            )
            # CLI conversation DB with CLI source enum + protobuf field 25 = 1
            cli_meta_blob = mod._encode_wire([
                (3, 2, b"meta-uuid"),
                (6, 2, b"c-real"),
                (18, 2, b"default-cli-project"),
                (25, 0, 1),
            ])
            cli_raw_summary = mod._encode_wire([
                (1, 2, b"hello"),
                (2, 0, 42),
                (17, 2, cli_meta_blob),
                (20, 0, 17),
                (22, 0, 4),
                (28, 0, 1),
            ])

            # CLI summary DB: 1 real conversation + 1 empty conversation
            con_cli = sqlite3.connect(str(cli_dir / "conversation_summaries.db"))
            con_cli.execute(schema)
            con_cli.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("c-real", "Old Title", "hello", 42, "2026-12-01 00:00:00+00:00", '["file:///work"]', "IDLE", "", "default-cli-project", "antigravity-cli", cli_raw_summary),
            )
            con_cli.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("c-empty", "", "", 0, "0001-01-01 00:00:00+00:00", '["file:///work"]', "IDLE", "", "default-cli-project", "antigravity-cli", b""),
            )
            con_cli.commit()
            con_cli.close()

            c_db = sqlite3.connect(str(cli_dir / "conversations/c-real.db"))
            c_db.execute("CREATE TABLE trajectory_meta (trajectory_id text PRIMARY KEY, cascade_id text, trajectory_type integer, source integer)")
            c_db.execute("CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob)")
            c_db.execute("INSERT INTO trajectory_meta VALUES ('t1', 'c-real', 4, 9)")
            c_db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (cli_meta_blob,))
            c_db.commit()
            c_db.close()
            (cli_dir / "conversations/c-empty.db").write_bytes(b"")
            (cli_dir / "annotations/c-real.pbtxt").write_text('title:"Hand Edited Title"\n', encoding="utf-8")
            (cli_dir / "brain/c-real/.system_generated/logs/transcript.jsonl").write_text("{}\n", encoding="utf-8")
            (cli_dir / "brain/c-real/notes.md").write_text("# artifact\n", encoding="utf-8")

            # Desktop summary DB: 1 Desktop conv + mirrored CLI rows with CORTEX_TRAJECTORY_SOURCE_CLI
            con_app = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
            con_app.execute(schema)
            con_app.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("c-desk", "Desktop Chat", "Desktop Chat", 10, "2026-12-01 01:00:00+00:00", "", "IDLE", "", "outside-of-project", "antigravity", b""),
            )
            con_app.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("c-real", "", "hello", 42, "2026-12-01 00:00:00+00:00", '["file:///work"]', "IDLE", "CORTEX_TRAJECTORY_SOURCE_CLI", "default-cli-project", "antigravity", cli_raw_summary),
            )
            con_app.commit()
            con_app.close()
            (app_dir / "conversations/c-desk.db").write_bytes(b"desk")
            (app_dir / "annotations/c-desk.pbtxt").write_text('title:"Desktop Chat"\n', encoding="utf-8")
            (app_dir / "agyhub_summaries_proto.pb").write_bytes(b"cache")

            new_cid = mod.desktop_uuid_for_cli("c-real")

            # Dry run changes nothing
            dry = mod.migrate(cli_dir, app_dir, backup_root, dry_run=True)
            self.assertEqual(dry["count"], 1)
            self.assertEqual(dry["conversations"][0]["desktop_id"], new_cid)
            self.assertEqual(dry["conversations"][0]["title"], "Hand Edited Title")
            self.assertFalse((app_dir / f"conversations/{new_cid}.db").exists())

            # Real migration
            res = mod.migrate(cli_dir, app_dir, backup_root, dry_run=False)
            self.assertEqual(res["count"], 1)
            self.assertTrue((app_dir / f"conversations/{new_cid}.db").is_file())
            self.assertTrue((app_dir / f"brain/{new_cid}/notes.md").is_file())
            self.assertFalse((app_dir / f"brain/{new_cid}/.system_generated/logs/transcript.jsonl").exists())
            self.assertTrue((app_dir / f"annotations/{new_cid}.pbtxt").is_file())
            self.assertFalse((app_dir / "agyhub_summaries_proto.pb").exists())

            # Verify trajectory_meta + trajectory_metadata_blob rewritten for Desktop
            migrated_db = sqlite3.connect(str(app_dir / f"conversations/{new_cid}.db"))
            self.assertEqual(migrated_db.execute("SELECT cascade_id, source FROM trajectory_meta").fetchone(), (new_cid, 1))
            patched_blob = migrated_db.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()[0]
            migrated_db.close()
            meta_fields = mod._decode_wire(patched_blob)
            self.assertNotIn(25, [f[0] for f in meta_fields])
            self.assertIn((6, 2, new_cid.encode("utf-8")), meta_fields)
            self.assertIn((18, 2, b"outside-of-project"), meta_fields)

            # Verify Desktop summary row + raw_summary protobuf rewritten
            con_app = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
            row = con_app.execute(
                "SELECT title, source, app_data_dir, project_id, raw_summary FROM conversation_summaries WHERE conversation_id=?",
                (new_cid,),
            ).fetchone()
            con_app.close()
            self.assertEqual(row[:4], ("Hand Edited Title", "", "antigravity", "outside-of-project"))
            raw_fields = mod._decode_wire(row[4])
            self.assertNotIn(20, [f[0] for f in raw_fields])
            self.assertIn((28, 0, 4), raw_fields)
            ann_blobs = [f[2] for f in raw_fields if f[0] == 15]
            self.assertTrue(ann_blobs and b"Hand Edited Title" in ann_blobs[0])

            # Rollback restores exact prior state
            restored = mod.restore_backup(app_dir, Path(res["backup_dir"]))
            self.assertEqual(restored["removed_conversations"], 1)
            self.assertFalse((app_dir / f"conversations/{new_cid}.db").exists())
            self.assertFalse((app_dir / f"brain/{new_cid}").exists())
            self.assertTrue((app_dir / "conversations/c-desk.db").is_file())
            self.assertTrue((app_dir / "agyhub_summaries_proto.pb").is_file())
            con_app = sqlite3.connect(str(app_dir / "conversation_summaries.db"))
            restored_ids = {r[0] for r in con_app.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            con_app.close()
            self.assertNotIn(new_cid, restored_ids)
            self.assertIn("c-desk", restored_ids)

    def test_local_timezone_rendering_in_vault(self):
        from datetime import timezone, timedelta
        from unittest import mock
        from agent_sync.parsers import RawMessage
        from agent_sync import store as store_mod

        tz_beijing = timezone(timedelta(hours=8))
        with mock.patch.object(store_mod, "_local_tz", return_value=tz_beijing):
            self.assertEqual(store_mod.format_local_date("2026-11-30T19:07:00Z"), "2026-12-01")
            self.assertEqual(store_mod.format_local_month("2026-11-30T19:07:00Z"), "2026-12")
            self.assertEqual(store_mod.format_local_iso("2026-11-30T19:07:00Z"), "2026-12-01T03:07:00")
            self.assertEqual(store_mod.format_local_display("2026-11-30T19:07:00Z"), "2026-12-01 03:07:00")

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                s = SyncStore(data_dir=root / "data", device_id="dev-tz")
                try:
                    msg = RawMessage(
                        agent="antigravity",
                        session_id="sess-midnight-12345678",
                        ts="2026-11-30T19:07:05Z",
                        role="user",
                        text="凌晨三点测试时区显示",
                        cwd=None,
                    )
                    s.append_local_messages([msg])
                    s.rebuild_vault()
                    files = list((s.vault_dir / "sessions/antigravity").glob("*.md"))
                    self.assertEqual(len(files), 1)
                    self.assertTrue(files[0].name.startswith("2026-12-01 "))
                    content = files[0].read_text(encoding="utf-8")
                    self.assertIn("started_at: 2026-12-01T03:07:05", content)
                    self.assertIn("updated_at: 2026-12-01T03:07:05", content)
                    self.assertIn("### [2026-12-01 03:07:05]", content)
                    timeline = (s.vault_dir / "TIMELINE.md").read_text(encoding="utf-8")
                    self.assertIn("## 2026-12（1 场）", timeline)
                    self.assertIn("| `2026-12-01` |", timeline)
                finally:
                    s.close()

    def test_sync_git_auto_resolves_concurrent_handoff_conflict(self):
        import subprocess
        from agent_sync.git_sync import set_remote, sync_git

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)

            dev_a = root / "devA_events"
            dev_b = root / "devB_events"
            set_remote(dev_a, str(bare))
            (dev_a / "Ubuntu").mkdir(parents=True, exist_ok=True)
            (dev_a / "Ubuntu/2026-12.jsonl").write_text('{"event_id":"e1"}\n', encoding="utf-8")
            (dev_a / "threads/t-1").mkdir(parents=True, exist_ok=True)
            (dev_a / "threads/t-1/handoff.md").write_text("from Ubuntu v1\n", encoding="utf-8")
            ok, msg = sync_git(dev_a, "Ubuntu")
            self.assertTrue(ok, msg)

            set_remote(dev_b, str(bare))
            ok, msg = sync_git(dev_b, "WinPC")
            self.assertTrue(ok, msg)

            # Concurrent conflicting edits to derived handoff.md + separate device JSONL appends
            (dev_a / "Ubuntu/2026-12.jsonl").write_text('{"event_id":"e1"}\n{"event_id":"e2"}\n', encoding="utf-8")
            (dev_a / "threads/t-1/handoff.md").write_text("from Ubuntu v2\n", encoding="utf-8")
            ok, msg = sync_git(dev_a, "Ubuntu")
            self.assertTrue(ok, msg)

            (dev_b / "WinPC").mkdir(parents=True, exist_ok=True)
            (dev_b / "WinPC/2026-12.jsonl").write_text('{"event_id":"w1"}\n', encoding="utf-8")
            (dev_b / "threads/t-1/handoff.md").write_text("from WinPC v2\n", encoding="utf-8")
            ok, msg = sync_git(dev_b, "WinPC")
            self.assertTrue(ok, msg)

            # Ubuntu pulls WinPC's event cleanly
            ok, msg = sync_git(dev_a, "Ubuntu")
            self.assertTrue(ok, msg)
            self.assertTrue((dev_a / "WinPC/2026-12.jsonl").is_file())
            self.assertIn("w1", (dev_a / "WinPC/2026-12.jsonl").read_text(encoding="utf-8"))

    def test_claude_noise_filter_and_same_agent_fork_dedup(self):
        from agent_sync.parsers import is_claude_noise_text, parse_claude_line
        from agent_sync.store import deduplicate_thread_rows

        self.assertTrue(is_claude_noise_text("<local-command-caveat>The command below...</local-command-caveat>"))
        self.assertTrue(is_claude_noise_text("<system-reminder>\nThe user named this session \"vio\"."))
        self.assertTrue(is_claude_noise_text("<task-notification><task-id>abc</task-id>"))
        self.assertTrue(is_claude_noise_text("No response requested."))
        self.assertFalse(is_claude_noise_text("正常对话内容"))

        cwds = {}
        self.assertIsNone(
            parse_claude_line(
                {"type": "user", "message": {"content": "<system-reminder>renamed</system-reminder>"}, "timestamp": "2026-12-15T03:00:00Z"},
                "claude-host", "s1", "host", "f.jsonl", 1, 0.0, cwds,
            )
        )

        rows = [
            {"agent": "claude-host", "session_id": "s1", "ts": "2026-12-15T02:50:00Z", "role": "user", "text": "回到昨天的起飞降落"},
            # Same-agent fork copy with identical timestamp/role/text in new session_id -> should dedup
            {"agent": "claude-host", "session_id": "s2", "ts": "2026-12-15T02:50:00Z", "role": "user", "text": "回到昨天的起飞降落"},
            # Same text at a different timestamp -> must keep
            {"agent": "claude-host", "session_id": "s2", "ts": "2026-12-15T03:10:00Z", "role": "user", "text": "回到昨天的起飞降落"},
            # Claude internal noise already stored in older events -> should be filtered out
            {"agent": "claude-host", "session_id": "s2", "ts": "2026-12-15T03:11:00Z", "role": "user", "text": "<system-reminder>The user named this session</system-reminder>"},
            {"agent": "claude-host", "session_id": "s2", "ts": "2026-12-15T03:11:01Z", "role": "assistant", "text": "No response requested."},
        ]
        deduped = deduplicate_thread_rows(rows)
        self.assertEqual(len(deduped), 2)
        self.assertEqual([r["ts"] for r in deduped], ["2026-12-15T02:50:00Z", "2026-12-15T03:10:00Z"])

    def test_claude_fork_handoff_tag_creates_child_thread_and_respects_detached(self):
        from agent_sync.parsers import RawMessage

        with tempfile.TemporaryDirectory() as tmp:
            s = SyncStore(Path(tmp), device_id="Ubuntu")
            try:
                parent = s.threads.new(name="vovio", name_locked=True)
                # Parent Claude session binds to `vovio` via genuine handoff_tag at ts1
                ts1 = "2026-12-12T02:21:31Z"
                s.append_local_messages([
                    RawMessage("claude-host", "parent-sid", ts1, "assistant", f"已接力 vovio\n\n〔thread: {parent.id}〕", "/tmp"),
                ])
                self.assertEqual(s.threads.find_by_native("claude-host", "parent-sid").id, parent.id)

                # Forked Claude session copies the exact same old handoff_tag at ts1 -> must spawn a child Thread
                s.append_local_messages([
                    RawMessage("claude-host", "fork-sid-1", ts1, "assistant", f"已接力 vovio\n\n〔thread: {parent.id}〕", "/tmp"),
                    RawMessage("claude-host", "fork-sid-1", "2026-12-15T06:00:00Z", "user", "开始讨论新分支", "/tmp"),
                ])
                fork_thread = s.threads.find_by_native("claude-host", "fork-sid-1")
                self.assertIsNotNone(fork_thread)
                self.assertNotEqual(fork_thread.id, parent.id)
                self.assertEqual(fork_thread.parent_thread_id, parent.id)

                # Re-running process_thread_tags must NEVER pull the child thread back into parent
                s.process_thread_tags([("claude-host", "fork-sid-1")])
                self.assertEqual(s.threads.find_by_native("claude-host", "fork-sid-1").id, fork_thread.id)
            finally:
                s.close()


if __name__ == "__main__":
    unittest.main()
