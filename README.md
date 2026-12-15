# agent-sync

零第三方运行时依赖的 **跨 Agent（Claude Code / Codex CLI / Antigravity CLI & Desktop）+ 跨设备（Linux / Windows / macOS）** 实时会话同步与 Obsidian 档案管理系统。

- **安全只读旁路**：后台仅以只读方式 tail 本机已落盘的会话日志，自动脱敏常见 API Key / Token / 带密码 URL；不拦截网络、不读取 OAuth 凭据、不修改各家原始工具文件。
- **跨 Agent 长期主题（Thread）**：自动发现跨 Agent 延续会话（支持 Codex 导入映射、首句匹配、`codex://threads/` 链接、`〔thread: t-...〕` 标记）与 Codex `forked_from_id` 分支双链；支持随时无损 `merge` / `unmerge` / `rename`。
- **Obsidian 开箱即用**：自动生成 `会话看板.base`（7 个交互式看板视图）、`INDEX.md`（长期主题总览）、`TIMELINE.md`（不分 Agent 的全部会话时间轴）、`threads/`、`sessions/` 及跨设备同步的 `memory/MEMORY.md`。

---

## 快速安装

> **前置准备**：在 GitHub / Gitee 等平台新建一个**私有仓库（Private Repo）**用于存放你自己的会话同步数据（例如 `https://github.com/<你的用户名>/agent-sync-events.git`）。**切勿使用公开仓库存放个人对话记录！**

### Linux / macOS
```bash
git clone https://github.com/githubchen7532/agent-sync.git
cd agent-sync
bash install.sh https://github.com/<你的用户名>/agent-sync-events.git
```

### Windows (PowerShell)
```powershell
git clone https://github.com/githubchen7532/agent-sync.git
cd agent-sync
powershell -ExecutionPolicy Bypass -File .\install-windows.ps1 -EventsRepo https://github.com/<你的用户名>/agent-sync-events.git
```

---

## 日常使用（三家 Agent 无缝接力）

1. **换工具接着聊刚才的事**：在新开的 Claude Code / Codex / Antigravity 窗口直接发 **`接力`**；
2. **指定接某条历史长期主题**：发 **`接力 <主题关键词或Thread ID>`**（多任务并行时防串台）；
3. **打开 Obsidian 知识档案**：用 Obsidian 打开 `~/.local/share/agent-sync/vault`（Windows 下为 `%USERPROFILE%\.local\share\agent-sync\vault`），推荐直接点开 **`会话看板.base`** 浏览。

### 生成的文件结构
```text
~/.local/share/agent-sync/
├── events/                    # 私有 Git 同步仓库（跨设备同步）
│   ├── <device_id>/YYYY-MM.jsonl   # 按设备分流、只追加的脱敏事件日志
│   ├── threads/t-*.json            # 长期主题映射与分支关系
│   ├── memory/global/MEMORY.md     # 长期记忆源文件
│   └── ignored_sessions.json       # 已清理会话忽略名单
├── vault/                     # 直接用 Obsidian 打开此目录
│   ├── 会话看板.base           # 7 视角交互式看板（长期主题 / 全时间轴 / 分组 / 分支等）
│   ├── INDEX.md               # 长期主题总览表
│   ├── TIMELINE.md            # 不分 Agent 的全部会话总时间轴
│   ├── threads/               # 跨 Agent 长期主题与重大历史项目（自动去重与分割线）
│   ├── sessions/              # 按原工具留底的单场会话原始记录
│   └── memory/MEMORY.md       # 软链到 events/memory/global/MEMORY.md
└── latest-context.md          # 最新活跃 Thread 上下文（兜底接力文件）
```

---

## 常用 CLI 命令
```bash
agent-sync status                                 # 查看后台状态、统计与设备
agent-sync sync-now                               # 立即执行一次本地采集 + Git 同步
agent-sync rebuild-vault                          # 从本地索引重建 Obsidian 视图与看板

# 跨 Agent 延续发现与合并（先预览、后确认，绝不盲合）
agent-sync stitch scan                            # 只读生成 vault/stitch-candidates.md 预览
agent-sync stitch apply --groups G1,G2            # 合并指定候选组（支持 --auto-high / --apply-forks）
agent-sync threads list                           # 列出长期主题（加 --all 显示全部）
agent-sync threads rename <ID> <新名字>            # 统一改名并锁定
agent-sync threads merge <主ID> <副ID>            # 手动合并任意主题
agent-sync threads unmerge <ID> <agent> <sid>     # 无损拆回原样
agent-sync threads pin <ID或会话前缀>              # 将短会话手动置顶进 threads/

# 检索与手动接力
agent-sync search "关键词"                        # 全文 FTS5 搜索历史对话
agent-sync tail -n 20                             # 查看最近 20 条跨 Agent 对话
agent-sync pack [--thread <主题>]                 # 复制接力上下文到剪贴板（用于网页版）
agent-sync remember "一条长期经验"                 # 写入跨设备长期记忆 MEMORY.md
agent-sync import-url <公开分享链接> [--thread <主题>] [--pin]  # 匿名无头浏览器导入 Gemini / ChatGPT / Claude 公开分享对话（按 share_id 自动去重）

# 可选：离线将 Antigravity CLI 历史会话导入 Antigravity Desktop 左侧栏（需先完全退出两者，自带备份与 --restore 回滚）
python3 scripts/migrate_agy_cli_to_desktop.py --dry-run
python3 scripts/migrate_agy_cli_to_desktop.py
python3 scripts/migrate_agy_cli_to_desktop.py --restore
```

## 运行测试
```bash
python3 -m unittest discover -s tests -v
```

## 隐私与安全说明
- **工具代码 vs 个人数据严格分离**：本仓库只包含同步工具代码；用户的聊天数据与记忆仅保存在用户自己指定的私有 `events` 仓库中。
- **自动脱敏**：写入本地事件日志前会使用 `agent_sync/redactor.py` 脱敏常见的 API Key、GitHub Token 及 URL 内嵌密码。
- **不侵入官方 CLI**：对正常版 Claude Code 仅使用官方原生 `CLAUDE.md` 纯文本指令读取本地 Markdown，不修改 `~/.claude` 内部状态或凭据文件。
