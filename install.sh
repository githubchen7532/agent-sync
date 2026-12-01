#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EVENTS_REPO="${1:-}"
PYTHON_BIN="$(command -v python3 || true)"

if [ -z "$PYTHON_BIN" ]; then
  echo "Error: python3 not found. Please install Python 3.8+ first." >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "Error: git not found. Please install git first." >&2
  exit 1
fi

if [ -z "$EVENTS_REPO" ] && [ -t 0 ]; then
  read -r -p "Private events Git repo URL (leave empty for local-only): " EVENTS_REPO || true
fi

echo "[1/6] Installing ~/.local/bin/agent-sync shim ..."
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/agent-sync" <<EOF
#!/usr/bin/env bash
set -euo pipefail
PYTHONPATH="$REPO_ROOT\${PYTHONPATH:+:\$PYTHONPATH}" exec "$PYTHON_BIN" -m agent_sync.cli "\$@"
EOF
chmod +x "$HOME/.local/bin/agent-sync"

if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo "  Note: add ~/.local/bin to PATH (e.g. export PATH=\"\$HOME/.local/bin:\$PATH\")."
fi

echo "[2/6] Configuring global gitignore for .agent-sync/ ..."
mkdir -p "$HOME/.config/git"
IGNORE_FILE="$HOME/.config/git/ignore"
touch "$IGNORE_FILE"
if ! grep -qxF ".agent-sync/" "$IGNORE_FILE"; then
  printf "\n# Cross-agent real-time context sync\n.agent-sync/\n" >> "$IGNORE_FILE"
fi
git config --global core.excludesfile "$IGNORE_FILE"

echo "[3/6] Initializing store & syncing events ..."
if [ -n "$EVENTS_REPO" ]; then
  "$HOME/.local/bin/agent-sync" init-remote "$EVENTS_REPO"
else
  "$HOME/.local/bin/agent-sync" sync-now --no-git
  "$HOME/.local/bin/agent-sync" rebuild-vault
fi

echo "[4/6] Configuring handoff ('接力') rules & MCP ..."
RULE_BLOCK=$'\n# 跨 Agent 接力与长期记忆约定（agent-sync）\n\n- 当用户发送「接力」「继续刚才的」「接力 <主题名或Thread ID>」或要求衔接其他 Agent（Codex / Claude Code / Antigravity / 另一台设备）的进度时：\n  1. 若已连接 `agent-sync` / `agent_sync` MCP，优先调用 `get_latest_context`（指定主题时传 `thread_query` 或 `thread_id`，否则不传参数读取最新活跃 Thread）；\n  2. 或直接读取 `~/.local/share/agent-sync/latest-context.md`（指定主题时可在 `vault/INDEX.md` 查找 `Thread ID` 后读取 `events/threads/<thread_id>/handoff.md`）与 `~/.local/share/agent-sync/events/memory/global/MEMORY.md`；\n  3. 先按时间正序列出该主题/会话最近 4~6 条聊天记录（格式：`- [MM-DD HH:MM] <agent>（我/助手）：<核心内容摘要>`，保留关键结论或待办），再用 2~3 行总结当前进度与下一步；若上下文含 `Thread ID: t-...`，在首条确认回复末尾附上一行 `〔thread: t-...〕`（后台自动归入同一长期主题），再直接继续后续工作。\n- 查找跨 Agent 历史时可调用 `search_history`（或运行 `agent-sync search`）；沉淀长期记忆时调用 `append_memory`（或运行 `agent-sync remember`）。\n'

ensure_rule() {
  local target="$1"
  mkdir -p "$(dirname "$target")"
  touch "$target"
  if ! grep -q "agent-sync" "$target"; then
    printf "%s" "$RULE_BLOCK" >> "$target"
    echo "  Updated rule: $target"
  fi
}

ensure_rule "$HOME/.claude/CLAUDE.md"
ensure_rule "$HOME/.codex/AGENTS.md"
ensure_rule "$HOME/.gemini/config/GEMINI.md"

AGY_MCP="$HOME/.gemini/config/mcp_config.json"
"$PYTHON_BIN" - "$AGY_MCP" "$HOME/.local/bin/agent-sync" <<'PYEOF'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
shim = sys.argv[2]
p.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() and p.read_text(encoding="utf-8").strip() else {}
data.setdefault("mcpServers", {})["agent-sync"] = {"command": shim, "args": ["mcp"]}
p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PYEOF
echo "  Updated Antigravity MCP: $AGY_MCP"

CODEX_TOML="$HOME/.codex/config.toml"
mkdir -p "$(dirname "$CODEX_TOML")"
touch "$CODEX_TOML"
if ! grep -q "\[mcp_servers\.agent_sync\]" "$CODEX_TOML"; then
  cat >> "$CODEX_TOML" <<EOF

[mcp_servers.agent_sync]
command = "$HOME/.local/bin/agent-sync"
args = ["mcp"]
startup_timeout_sec = 30
EOF
  echo "  Updated Codex MCP: $CODEX_TOML"
fi

echo "[5/6] Setting up background daemon ..."
if command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  cp "$REPO_ROOT/agent-sync.service" "$HOME/.config/systemd/user/agent-sync.service"
  systemctl --user daemon-reload
  systemctl --user enable --now agent-sync.service
  echo "  Enabled systemd user service: agent-sync.service"
else
  echo "  systemctl --user unavailable; run 'agent-sync run &' manually when needed."
fi

echo "[6/6] Status:"
"$HOME/.local/bin/agent-sync" status
echo ""
echo "Done! Open Obsidian vault at: $HOME/.local/share/agent-sync/vault"
