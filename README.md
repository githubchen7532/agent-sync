# agent-sync

跨 Agent（隔离 Claude Code / 宿主机 Claude / Codex / Antigravity）与跨设备（Linux / Windows / macOS）实时会话同步 + Obsidian 长期知识库工具。

## 目录结构
- `~/.local/share/agent-sync/events/`（私有 Git 同步仓库，按设备分目录，零冲突）：
  - `<device_id>/YYYY-MM.jsonl`：每台设备只追加写自己的事件日志
  - `memory/global/MEMORY.md`、`memory/projects/<project>/MEMORY.md`：长期记忆（跨设备同步）
- `~/.local/share/agent-sync/vault/`：**Obsidian 知识库目录**（直接用 Obsidian 打开即可浏览所有按会话归档的 Markdown、长期记忆和最新上下文）
- `~/.local/share/agent-sync/latest-context.md`：全机最新活跃对话兜底文件（任意目录下发「接力」自动读取）
- `<项目>/.agent-sync/{live-context.md,MEMORY.md}`：单项目实时接力上下文与长期记忆（已全局 gitignore，隔离 Claude 挂载 `--workspace` 后可直接读）

## Windows 另一台电脑一键接入
```powershell
git clone https://github.com/githubchen7532/agent-sync.git
cd agent-sync
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1
```
*(自动连上私有事件仓库 `agent-sync-events`、配好 Windows 下的 Claude / Codex / Antigravity「接力」规则与 MCP、并注册开机静默后台同步。)*

## Linux 开启后台秒级自动同步
```bash
cp /home/universe/agent-sync/agent-sync.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agent-sync.service
```

## 常用命令
```bash
agent-sync status                       # 查看同步状态、事件数、Vault 路径
agent-sync sync-now                     # 立刻同步一次（本地 + GitHub 私有库）
agent-sync pack                         # 打包最近对话并复制到剪贴板（任意窗口 Ctrl+V 秒接）
agent-sync pack --project <项目路径>     # 只打包指定项目的接力上下文
agent-sync handoff claude --workspace <项目路径> --write  # 一键带上下文拉起 Claude
agent-sync handoff codex                # 一键带上下文拉起 Codex
agent-sync remember "一条长期经验"       # 写入全局长期记忆（加 --project 写入项目记忆）
agent-sync search "关键词"               # 跨所有 Agent 和设备全文搜索
agent-sync tail -n 20                   # 查看最近 20 条跨 Agent 对话
agent-sync rebuild-vault                # 重建所有会话的 Obsidian Markdown 归档
```
