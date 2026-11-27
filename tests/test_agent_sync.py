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


if __name__ == "__main__":
    unittest.main()
