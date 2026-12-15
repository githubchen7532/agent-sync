"""Tests for public AI web share URL classification, safety checks, and idempotent import."""
from pathlib import Path
import tempfile
import unittest

from agent_sync.store import SyncStore
from agent_sync.web_share import (
    SharedConversation,
    SharedTurn,
    WebShareError,
    _check_blocked,
    classify_share_url,
    extract_canonical_share_id,
    render_shared_markdown,
)


class TestWebShareImport(unittest.TestCase):
    def test_classify_supported_and_invalid_urls(self):
        self.assertEqual(
            classify_share_url("https://share.gemini.google/5AngqFnHM6Va"),
            ("gemini-web", "5AngqFnHM6Va"),
        )
        self.assertEqual(
            classify_share_url("https://gemini.google.com/share/06b49ece455b4e91?skid=abc"),
            ("gemini-web", "06b49ece455b4e91"),
        )
        self.assertEqual(
            classify_share_url("https://chatgpt.com/share/6789abcd-1234-5678-90ab-cdef12345678"),
            ("chatgpt-web", "6789abcd-1234-5678-90ab-cdef12345678"),
        )
        self.assertEqual(
            classify_share_url("https://claude.ai/share/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
            ("claude-web", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
        )
        with self.assertRaises(WebShareError):
            classify_share_url("https://example.com/share/12345")
        with self.assertRaises(WebShareError):
            classify_share_url("not-a-url")

    def test_extract_canonical_share_id_and_block_guards(self):
        cid = extract_canonical_share_id(
            "gemini-web",
            "https://gemini.google.com/share/06b49ece455b4e91bd21f1d42c7e77c3?skid=xyz",
            "5AngqFnHM6Va",
        )
        self.assertEqual(cid, "06b49ece455b4e91bd21f1d42c7e77c3")

        with self.assertRaises(WebShareError):
            _check_blocked("https://accounts.google.com/ServiceLogin?continue=...", "Sign in", "")
        with self.assertRaises(WebShareError):
            _check_blocked("https://claude.ai/share/abc", "Just a moment...", "Verify you are human")

    def test_idempotent_import_incremental_append_and_thread_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SyncStore(data_dir=Path(tmp), device_id="TestWin")
            try:
                conv1 = SharedConversation(
                    agent="gemini-web",
                    share_id="06b49ece455b4e91bd21f1d42c7e77c3",
                    source_url="https://share.gemini.google/5AngqFnHM6Va",
                    final_url="https://gemini.google.com/share/06b49ece455b4e91bd21f1d42c7e77c3",
                    title="A*算法启发函数应用解析",
                    turns=[
                        SharedTurn(role="user", text="EGO-Planner 里 A* 启发函数怎么写的？"),
                        SharedTurn(role="assistant", text="使用的是 3D 26 邻域对角距离，加上 Tie-Breaker。"),
                    ],
                )
                r1 = store.import_web_share(conv1, thread_ref="规划算法研究", pin=True)
                self.assertEqual(r1["added"], 2)
                self.assertEqual(r1["skipped"], 0)
                self.assertIsNotNone(r1["thread_id"])
                self.assertTrue(Path(r1["session_note"]).is_file())
                note_text = Path(r1["session_note"]).read_text(encoding="utf-8")
                self.assertIn("A*算法启发函数应用解析", note_text)
                self.assertIn("3D 26 邻域对角距离", note_text)

                # Re-importing identical share must skip 100% of duplicates
                r2 = store.import_web_share(conv1, thread_ref=r1["thread_id"])
                self.assertEqual(r2["added"], 0)
                self.assertEqual(r2["skipped"], 2)
                self.assertEqual(r2["thread_id"], r1["thread_id"])

                # Incremental append when user continues the shared conversation
                conv2 = SharedConversation(
                    agent=conv1.agent,
                    share_id=conv1.share_id,
                    source_url=conv1.source_url,
                    final_url=conv1.final_url,
                    title=conv1.title,
                    turns=conv1.turns + [
                        SharedTurn(role="user", text="那步长和地图分辨率怎么解耦？"),
                        SharedTurn(role="assistant", text="按 step_size 离散化节点池，避障查询仍查高分辨率栅格。"),
                    ],
                )
                r3 = store.import_web_share(conv2)
                self.assertEqual(r3["added"], 2)
                self.assertEqual(r3["skipped"], 2)

                # Standalone markdown dump renders cleanly
                md = render_shared_markdown(conv2)
                self.assertIn("# A*算法启发函数应用解析", md)
                self.assertIn("## Turn 4 — Assistant", md)

                # Purging the session must also delete its emptied vault/threads/*.md note
                tid = r1["thread_id"]
                thread_mds_before = [p for p in (store.vault_dir / "threads").glob("*.md") if f"[{tid}].md" in p.name]
                self.assertEqual(len(thread_mds_before), 1)
                purge_res = store.purge_sessions([(conv1.agent, conv1.share_id)])
                self.assertEqual(purge_res["removed_threads"], 1)
                thread_mds_after = [p for p in (store.vault_dir / "threads").glob("*.md") if f"[{tid}].md" in p.name]
                self.assertEqual(thread_mds_after, [])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
