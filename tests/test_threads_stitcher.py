import json
from pathlib import Path
import tempfile
import unittest

from agent_sync.mcp_server import handle_request
from agent_sync.parsers import RawMessage
from agent_sync.stitcher import (
    apply_stitch_groups,
    render_candidates_markdown,
    scan_stitch_candidates,
)
from agent_sync.store import SyncStore, deduplicate_thread_rows


class TestThreadsAndStitcher(unittest.TestCase):
    def _seed_store(self, root: Path):
        data_dir = root / "data"
        ws_a = root / "repo-alpha"
        ws_b = root / "repo-beta"
        ws_a.mkdir()
        ws_b.mkdir()
        store = SyncStore(data_dir=data_dir, device_id="TestBox")
        return store, ws_a, ws_b

    def test_imports_dedup_and_agy_title_priority(self):
        """Verify Codex external import stitching, cross-agent overlap dedup, and AGY CLI title priority."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, ws_b = self._seed_store(root)
            try:
                msgs = [
                    # Claude original conversation
                    RawMessage("claude-host", "c49520db-1111-2222-3333-444455556666", "2026-11-20T01:00:00Z", "user", "帮我排查远程桌面卡顿和帧率下降的原因", str(ws_a), "c.jsonl", 1),
                    RawMessage("claude-host", "c49520db-1111-2222-3333-444455556666", "2026-11-20T01:00:10Z", "assistant", "我先检查一下编码器和网络延迟配置，发现比特率上限偏低。", str(ws_a), "c.jsonl", 2),
                    # Codex imported the same 2 turns + continued with a new turn
                    RawMessage("codex", "01a12222-aaaa-bbbb-cccc-111122223333", "2026-11-20T02:00:00Z", "user", "帮我排查远程桌面卡顿和帧率下降的原因", str(ws_a), "x.jsonl", 1),
                    RawMessage("codex", "01a12222-aaaa-bbbb-cccc-111122223333", "2026-11-20T02:00:10Z", "assistant", "我先检查一下编码器和网络延迟配置，发现比特率上限偏低。", str(ws_a), "x.jsonl", 2),
                    RawMessage("codex", "01a12222-aaaa-bbbb-cccc-111122223333", "2026-11-20T02:05:00Z", "user", "把 H.265 码率上限调高到 25Mbps 试试", str(ws_b), "x.jsonl", 3),
                    RawMessage("codex", "01a12222-aaaa-bbbb-cccc-111122223333", "2026-11-20T02:05:15Z", "assistant", "已调高 H.265 码率上限，帧率稳定在 60fps。", str(ws_b), "x.jsonl", 4),
                    # AGY CLI continuation with explicit 8-char hex ref (adjacent to Chinese!) and hand-edited title
                    RawMessage("antigravity", "3f4f4df1-3333-4444-5555-666677778888", "2026-11-21T01:00:00Z", "user", "接着c49520db远程桌面这个会话，再配个开机自启", str(ws_b), "a.jsonl", 1),
                    RawMessage("antigravity", "3f4f4df1-3333-4444-5555-666677778888", "2026-11-21T01:00:10Z", "assistant", "已经配置好 systemd 开机自启。", str(ws_b), "a.jsonl", 2),
                    # Unrelated standalone session (must NOT appear in vault/threads/)
                    RawMessage("codex", "01a19999-xxxx-yyyy-zzzz-000000000000", "2026-11-22T01:00:00Z", "user", "写一个快速排序算法示例", str(ws_a), "s.jsonl", 1),
                    RawMessage("codex", "01a19999-xxxx-yyyy-zzzz-000000000000", "2026-11-22T01:00:10Z", "assistant", "这是 Python 快速排序实现。", str(ws_a), "s.jsonl", 2),
                ]
                store.append_local_messages(msgs)

                imports_json = root / "external_agent_session_imports.json"
                imports_json.write_text(
                    json.dumps([{"source_path": "/home/u/.claude/projects/p/c49520db-1111-2222-3333-444455556666.jsonl", "imported_thread_id": "01a12222-aaaa-bbbb-cccc-111122223333"}]),
                    encoding="utf-8",
                )

                agy_titles = {"3f4f4df1-3333-4444-5555-666677778888": "远程控制"}
                scan = scan_stitch_candidates(
                    store,
                    thread_store=store.threads,
                    imports_path=imports_json,
                    fork_parents={},
                    agy_titles=agy_titles,
                    claude_titles={},
                    codex_titles={"01a12222-aaaa-bbbb-cccc-111122223333": "冗长的Codex自动标题"},
                )

                # Preview-first: scan must NOT create any threads yet
                self.assertEqual(len(store.threads.list()), 0)
                self.assertEqual(len(scan["tier1_groups"]), 1)
                g1 = scan["tier1_groups"][0]
                self.assertEqual(g1["group_id"], "G1")
                # Hand-edited AGY CLI title takes priority over Codex auto title!
                self.assertEqual(g1["suggested_title"], "远程控制")
                self.assertEqual(len(g1["sessions"]), 3)

                md = render_candidates_markdown(scan)
                self.assertIn("`G1` — 远程控制", md)

                # Apply G1 and rebuild vault
                applied = apply_stitch_groups(store, store.threads, scan, group_ids=["G1"])
                self.assertEqual(applied["applied_groups"], ["G1"])
                store.rebuild_vault()

                # Only composite thread rendered in vault/threads/ (solo session NOT duplicated!)
                thread_notes = list((store.vault_dir / "threads").glob("*.md"))
                self.assertEqual(len(thread_notes), 1)
                self.assertIn("远程控制", thread_notes[0].name)

                # No auto-categorized vault/projects/ directory!
                self.assertFalse((store.vault_dir / "projects").exists())
                self.assertTrue((store.vault_dir / "INDEX.md").is_file())
                self.assertTrue((store.vault_dir / "memory/MEMORY.md").exists())

                # Verify cross-agent overlap deduplication + agent switch dividers
                body = thread_notes[0].read_text(encoding="utf-8")
                self.assertEqual(body.count("帮我排查远程桌面卡顿和帧率下降的原因"), 1)
                self.assertIn("切换 Agent", body)
                self.assertIn("已调高 H.265 码率上限", body)
                self.assertIn("已经配置好 systemd 开机自启", body)

                # Verify MCP thread_query handoff
                resp = handle_request(
                    {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "get_latest_context", "arguments": {"thread_query": "远程控制"}}},
                    store,
                    sync_before_read=False,
                )
                pack_text = resp["result"]["content"][0]["text"]
                self.assertIn("Thread Name: `远程控制`", pack_text)
                self.assertIn("已经配置好 systemd 开机自启", pack_text)
            finally:
                store.close()

    def test_explicit_codex_link_and_handoff_tag_autobind(self):
        """Verify codex://threads/<uuid> Tier 1 discovery and 〔thread: t-...〕 auto-binding."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, _ = self._seed_store(root)
            try:
                codex_uuid = "01a124b6-aaaa-bbbb-cccc-111122223333"
                msgs = [
                    RawMessage("codex", codex_uuid, "2026-11-20T01:00:00Z", "user", "优化 EGO-Planner 轨迹重规划耗时", str(ws_a), "x.jsonl", 1),
                    RawMessage("codex", codex_uuid, "2026-11-20T01:01:00Z", "assistant", "已将重规划耗时降至 12ms。", str(ws_a), "x.jsonl", 2),
                    RawMessage("claude-host", "c-link-4444", "2026-11-20T03:00:00Z", "user", f"请参考 codex://threads/{codex_uuid} 继续优化碰撞检测", str(ws_a), "c.jsonl", 1),
                    RawMessage("claude-host", "c-link-4444", "2026-11-20T03:01:00Z", "assistant", "碰撞检测模块已重构。", str(ws_a), "c.jsonl", 2),
                ]
                store.append_local_messages(msgs)

                scan = scan_stitch_candidates(
                    store,
                    thread_store=store.threads,
                    imports_path=root / "none.json",
                    fork_parents={},
                    agy_titles={},
                    claude_titles={},
                    codex_titles={},
                )
                self.assertEqual(len(scan["tier1_groups"]), 1)
                applied = apply_stitch_groups(store, store.threads, scan, auto_high=True)
                tid = applied["merged_threads"][0]

                # Now simulate a future handoff into normal Claude Code carrying 〔thread: t-...〕
                new_msgs = [
                    RawMessage("claude-host", "c-future-5555", "2026-11-25T01:00:00Z", "user", "接力", str(ws_a), "c2.jsonl", 1),
                    RawMessage("claude-host", "c-future-5555", "2026-11-25T01:00:05Z", "assistant", f"收到进度，继续碰撞检测测试。\n\n〔thread: {tid}〕", str(ws_a), "c2.jsonl", 2),
                ]
                store.append_local_messages(new_msgs)
                touched = store.process_thread_tags([("claude-host", "c-future-5555")])
                self.assertEqual(touched, [tid])
                t = store.threads.get(tid)
                self.assertEqual(t.session_count(), 3)
            finally:
                store.close()

    def test_fork_parent_link_without_body_merge(self):
        """Verify Codex forked_from_id creates parent_thread_id wikilink WITHOUT merging bodies."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, _ = self._seed_store(root)
            try:
                msgs = [
                    RawMessage("codex", "codex-root-0001", "2026-11-20T01:00:00Z", "user", "主路线：方案 A 实现路径规划", str(ws_a), "r.jsonl", 1),
                    RawMessage("codex", "codex-root-0001", "2026-11-20T01:01:00Z", "assistant", "主路线方案 A 完成。", str(ws_a), "r.jsonl", 2),
                    RawMessage("codex", "codex-fork-0002", "2026-11-20T02:00:00Z", "user", "分支路线：改用方案 B 探索强化学习", str(ws_a), "f.jsonl", 1),
                    RawMessage("codex", "codex-fork-0002", "2026-11-20T02:01:00Z", "assistant", "分支路线方案 B 原型完成。", str(ws_a), "f.jsonl", 2),
                ]
                store.append_local_messages(msgs)

                scan = scan_stitch_candidates(
                    store,
                    thread_store=store.threads,
                    imports_path=root / "none.json",
                    fork_parents={"codex-fork-0002": "codex-root-0001"},
                    agy_titles={},
                    claude_titles={},
                    codex_titles={},
                )
                self.assertEqual(len(scan["tier1_groups"]), 0)
                self.assertEqual(len(scan["fork_links"]), 1)

                res = apply_stitch_groups(store, store.threads, scan, apply_forks=True)
                self.assertEqual(res["forks_linked"], 1)
                root_t = store.threads.find_by_native("codex", "codex-root-0001")
                fork_t = store.threads.find_by_native("codex", "codex-fork-0002")
                self.assertIsNotNone(root_t)
                self.assertIsNotNone(fork_t)
                self.assertNotEqual(root_t.id, fork_t.id)
                self.assertEqual(fork_t.parent_thread_id, root_t.id)

                store.rebuild_vault()
                fork_files = [p for p in (store.vault_dir / "threads").glob("*.md") if f"[{fork_t.id}].md" in p.name]
                self.assertEqual(len(fork_files), 1)
                fork_text = fork_files[0].read_text(encoding="utf-8")
                self.assertIn("分叉自父主题", fork_text)
                self.assertNotIn("主路线方案 A 完成", fork_text)
            finally:
                store.close()

    def test_merge_and_unmerge_lossless_roundtrip(self):
        """Verify merge + unmerge keeps all raw events intact and restores cleanly."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, _ = self._seed_store(root)
            try:
                msgs = [
                    RawMessage("claude-host", "c-a", "2026-11-20T01:00:00Z", "user", "话题一的内容很具体", str(ws_a), "a.jsonl", 1),
                    RawMessage("codex", "x-b", "2026-11-20T02:00:00Z", "user", "话题二的内容也很具体", str(ws_a), "b.jsonl", 1),
                ]
                store.append_local_messages(msgs)
                before_events = store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

                t1 = store.threads.new("话题一", native_sessions={"claude-host": [{"id": "c-a", "device": "TestBox", "bound_at": "2026-11-20T01:00:00Z"}]})
                t2 = store.threads.new("话题二", native_sessions={"codex": [{"id": "x-b", "device": "TestBox", "bound_at": "2026-11-20T02:00:00Z"}]})

                merged = store.threads.merge(t1.id, [t2.id])
                self.assertEqual(merged.session_count(), 2)
                self.assertEqual(len(store.threads.list()), 1)

                remaining, detached = store.threads.unmerge(merged.id, "codex", "x-b", new_name="恢复话题二")
                self.assertEqual(remaining.session_count(), 1)
                self.assertEqual(detached.session_count(), 1)
                self.assertEqual(detached.name, "恢复话题二")
                self.assertEqual(len(store.threads.list()), 2)

                after_events = store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                self.assertEqual(before_events, after_events)
            finally:
                store.close()

    def test_negative_debug_uuid_in_assistant_output_never_merges(self):
        """Debugging sessions printing other session UUIDs in assistant output must NEVER trigger Tier 1 merge."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, _ = self._seed_store(root)
            try:
                victim_uuid = "01a19999-dead-beef-0000-111122223333"
                msgs = [
                    RawMessage("codex", victim_uuid, "2026-11-20T01:00:00Z", "user", "帮我推导卡尔曼滤波状态方程", str(ws_a), "v.jsonl", 1),
                    RawMessage("codex", victim_uuid, "2026-11-20T01:01:00Z", "assistant", "卡尔曼增益推导如下。", str(ws_a), "v.jsonl", 2),
                    RawMessage("claude-host", "c-debug-0001", "2026-11-21T01:00:00Z", "user", "帮我调试日志同步脚本", str(ws_a), "d.jsonl", 1),
                    # Assistant prints codex://threads/<victim_uuid> in tool/debug output!
                    RawMessage("claude-host", "c-debug-0001", "2026-11-21T01:01:00Z", "assistant", f"扫描到日志 codex://threads/{victim_uuid} 和另外 20 个文件", str(ws_a), "d.jsonl", 2),
                ]
                store.append_local_messages(msgs)

                scan = scan_stitch_candidates(
                    store,
                    thread_store=store.threads,
                    imports_path=root / "none.json",
                    fork_parents={},
                    agy_titles={},
                    claude_titles={},
                    codex_titles={},
                )
                self.assertEqual(len(scan["tier1_groups"]), 0)
                self.assertEqual(len(scan["tier2_groups"]), 0)
            finally:
                store.close()

    def test_major_single_agent_and_pinned_threads_promoted(self):
        """Major single-agent projects (>=80 msgs) and pinned threads appear in vault/threads/."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, _ = self._seed_store(root)
            try:
                msgs = [
                    RawMessage("claude-host", "rl-project-001", f"2026-05-01T00:{i // 60:02d}:{i % 60:02d}Z", "user" if i % 2 == 0 else "assistant", f"RL-Sim 强化学习训练第 {i} 轮记录", str(ws_a), "n.jsonl", i + 1)
                    for i in range(85)
                ]
                msgs += [
                    RawMessage("claude-host", "tiny-chat-002", "2026-05-02T01:00:00Z", "user", "现在美国几点钟", str(ws_a), "t.jsonl", 1),
                    RawMessage("claude-host", "tiny-chat-002", "2026-05-02T01:00:05Z", "assistant", "美东时间下午一点。", str(ws_a), "t.jsonl", 2),
                ]
                store.append_local_messages(msgs)
                store.rebuild_vault()

                thread_notes = list((store.vault_dir / "threads").glob("*.md"))
                self.assertEqual(len(thread_notes), 1)
                self.assertIn("RL-Sim", thread_notes[0].name)

                # Pinning tiny-chat-002 explicitly promotes it too
                tiny_t = store.threads.new(
                    "重要小笔记",
                    native_sessions={"claude-host": [{"id": "tiny-chat-002", "device": "TestBox", "bound_at": "2026-05-02T01:00:00Z"}]},
                    last_agent="claude-host",
                )
                store.threads.set_pinned(tiny_t.id, True)
                store.rebuild_vault()
                self.assertEqual(len(list((store.vault_dir / "threads").glob("*.md"))), 2)
                timeline = store.vault_dir / "TIMELINE.md"
                self.assertTrue(timeline.is_file())
                tl_text = timeline.read_text(encoding="utf-8")
                self.assertIn("2026-05", tl_text)
                self.assertIn("RL-Sim", tl_text)
                self.assertIn("现在美国几点钟", tl_text)

                # Brand-new session containing only "接力" must be skipped (no self-echo!)
                store.append_local_messages([
                    RawMessage("antigravity", "fresh-handoff-999", "2026-11-29T16:32:03Z", "user", "接力", str(ws_a), "h.jsonl", 1),
                ])
                pack = store.build_handoff_pack()
                self.assertNotIn("fresh-handoff-999", pack)
                self.assertIn("现在美国几点钟", pack)

                # Purge junk session and verify it cannot be re-ingested
                res = store.purge_sessions([("antigravity", "fresh-handoff-999")])
                self.assertEqual(res["purged_sessions"], 1)
                self.assertEqual(res["deleted_events"], 1)
                readded, _, _ = store.append_local_messages([
                    RawMessage("antigravity", "fresh-handoff-999", "2026-11-29T16:33:00Z", "user", "接力", str(ws_a), "h.jsonl", 2),
                ])
                self.assertEqual(readded, 0)
            finally:
                store.close()

    def test_handoff_recap_binds_thread_without_polluting_events(self):
        """Assistant 4-6 turn handoff recap must auto-bind Thread WITHOUT duplicating history into events/Obsidian."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store, ws_a, _ = self._seed_store(root)
            try:
                store.append_local_messages([
                    RawMessage("antigravity", "orig-1111", "2026-12-01T01:00:00Z", "user", "把 Obsidian 改成北京时间", str(ws_a), "a.jsonl", 1),
                    RawMessage("antigravity", "orig-1111", "2026-12-01T01:02:00Z", "assistant", "已改为本地时区并重刷 vault。", str(ws_a), "a.jsonl", 2),
                ])
                t = store.threads.new(
                    "AI工具链基建",
                    native_sessions={"antigravity": [{"id": "orig-1111", "device": "TestBox", "bound_at": "2026-12-01T01:00:00Z"}]},
                )

                recap_reply = (
                    "**最近聊天记录：**\n"
                    "- [12-01 09:00] antigravity（我）：把 Obsidian 改成北京时间\n"
                    "- [12-01 09:02] antigravity（助手）：已改为本地时区并重刷 vault。\n"
                    "- [12-01 09:05] antigravity（我）：确认删除会话不删远程\n"
                    "- [12-01 09:06] antigravity（助手）：已确认 append-only 留底。\n\n"
                    "当前进度已完成，接下来继续处理下一步。\n\n"
                    f"〔thread: {t.id}〕"
                )
                added, _, _ = store.append_local_messages([
                    RawMessage("codex", "handoff-2222", "2026-12-01T02:00:00Z", "user", "接力 AI工具链基建", str(ws_a), "b.jsonl", 1),
                    RawMessage("codex", "handoff-2222", "2026-12-01T02:00:05Z", "assistant", recap_reply, str(ws_a), "b.jsonl", 2),
                    RawMessage("codex", "handoff-2222", "2026-12-01T02:01:00Z", "user", "现在帮我写一个同步状态脚本", str(ws_a), "b.jsonl", 3),
                ])
                # Recap reply must NOT be written into events/index.db
                self.assertEqual(added, 2)
                # Thread binding MUST have happened automatically from the tag!
                updated_t = store.threads.get(t.id)
                self.assertEqual(updated_t.session_count(), 2)
                self.assertEqual(store.threads.find_by_native("codex", "handoff-2222").id, t.id)

                # Remote JSONL must not contain the duplicated recap lines
                jsonl_text = (store.events_dir / "TestBox/2026-12.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("最近聊天记录", jsonl_text)
                self.assertNotIn("[12-01 09:00]", jsonl_text)
                self.assertIn("现在帮我写一个同步状态脚本", jsonl_text)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
