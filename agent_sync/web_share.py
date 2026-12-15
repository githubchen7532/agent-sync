"""Import public AI web share links (Gemini, ChatGPT, Claude) via anonymous headless browser.

Security & privacy design:
- Uses a fresh, empty temporary profile directory with ``--incognito`` and ``--headless=new``.
- Never reads or touches any existing browser user profile, cookies, or login credentials.
- Never attempts to bypass login walls, CAPTCHAs, or anti-bot challenges; fails cleanly instead.
- Zero third-party Python dependencies (pure stdlib CDP over RFC 6455 WebSocket).
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request


class WebShareError(RuntimeError):
    """Raised when a public web share URL cannot be fetched or parsed."""


@dataclass
class SharedTurn:
    role: str  # "user" or "assistant"
    text: str


@dataclass
class SharedConversation:
    agent: str  # "gemini-web", "chatgpt-web", "claude-web"
    share_id: str
    source_url: str
    final_url: str
    title: str
    turns: List[SharedTurn] = field(default_factory=list)


_BLOCKED_URL_PATTERNS = (
    "accounts.google.com",
    "ServiceLogin",
    "challenge/pwd",
    "auth0.com",
    "auth.openai.com",
    "/cdn-cgi/challenge-platform",
)

_CAPTCHA_TEXT_MARKERS = (
    "verify you are human",
    "just a moment...",
    "checking if the site connection is secure",
    "attention required! | cloudflare",
    "unusual traffic from your computer network",
)


def classify_share_url(url: str) -> Tuple[str, str]:
    """Return ``(agent_name, tentative_share_id)`` for a supported public share URL."""
    raw = (url or "").strip()
    if not raw or not re.match(r"^https?://", raw, re.IGNORECASE):
        raise WebShareError(f"unsupported or invalid URL: {url!r}")
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host in ("share.gemini.google", "gemini.google.com", "g.co"):
        if host == "g.co" and not path.startswith("/gemini/share/"):
            raise WebShareError(f"unsupported g.co URL (expected /gemini/share/...): {url}")
        m = re.search(r"/share/([A-Za-z0-9_-]{6,128})", path)
        sid = m.group(1) if m else path.strip("/").split("/")[-1]
        if not sid:
            sid = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        return "gemini-web", sid

    if host in ("chatgpt.com", "chat.openai.com"):
        m = re.search(r"/share/([A-Za-z0-9_-]{6,128})", path)
        if not m:
            raise WebShareError(f"expected ChatGPT public share URL (/share/<id>): {url}")
        return "chatgpt-web", m.group(1)

    if host == "claude.ai":
        m = re.search(r"/share/([A-Za-z0-9_-]{6,128})", path)
        if not m:
            raise WebShareError(f"expected Claude public share URL (/share/<id>): {url}")
        return "claude-web", m.group(1)

    raise WebShareError(
        f"unsupported share host {host!r}; supported: share.gemini.google, gemini.google.com/share, chatgpt.com/share, claude.ai/share"
    )


def extract_canonical_share_id(agent: str, final_url: str, fallback_id: str) -> str:
    """Prefer the canonical share ID from the post-redirect URL (e.g. gemini.google.com/share/<id>)."""
    parsed = urllib.parse.urlparse(final_url or "")
    m = re.search(r"/share/([A-Za-z0-9_-]{6,128})", parsed.path or "")
    if m:
        return m.group(1)
    return fallback_id


def find_chromium_browser(explicit_path: Optional[str] = None) -> str:
    """Locate a local Chromium-based browser (Edge / Chrome / Chromium)."""
    candidates: List[str] = []
    if explicit_path:
        candidates.append(explicit_path)
    env_browser = os.environ.get("AGENT_SYNC_BROWSER", "").strip()
    if env_browser:
        candidates.append(env_browser)

    if os.name == "nt":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates.extend([
            os.path.join(pfx86, r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(pfx86, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(local_app, r"Google\Chrome\Application\chrome.exe") if local_app else "",
            os.path.join(local_app, r"Chromium\Application\chrome.exe") if local_app else "",
        ])
        for cmd in ("msedge", "chrome", "chromium"):
            found = shutil.which(cmd)
            if found:
                candidates.append(found)
    else:
        candidates.extend([
            "/opt/microsoft/msedge/msedge",
            "/usr/bin/microsoft-edge",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ])
        for cmd in ("microsoft-edge", "microsoft-edge-stable", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(cmd)
            if found:
                candidates.append(found)

    for c in candidates:
        if c and Path(c).is_file():
            return str(Path(c))
    raise WebShareError(
        "no Chromium/Edge/Chrome browser found for headless rendering; set AGENT_SYNC_BROWSER to browser executable path"
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _SimpleWSClient:
    """Minimal stdlib RFC 6455 WebSocket client for local Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        parsed = urllib.parse.urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()

        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))

        header_bytes = self._read_until(b"\r\n\r\n")
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in status_line:
            self.close()
            raise WebShareError(f"CDP WebSocket handshake failed: {status_line}")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebShareError("CDP WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_until(self, marker: bytes) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebShareError("CDP WebSocket closed during handshake")
            self._buf.extend(chunk)

    def send_text(self, text: str):
        payload = text.encode("utf-8")
        self._send_frame(0x1, payload)

    def _send_frame(self, opcode: int, payload: bytes):
        mask = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str:
        chunks: List[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b""
            data = self._read_exact(length)
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # close
                raise WebShareError("CDP WebSocket closed by browser")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                chunks.append(data)
                if fin:
                    return b"".join(chunks).decode("utf-8", errors="replace")


class _CDPPageSession:
    def __init__(self, ws_url: str, timeout: float = 30.0):
        self.ws = _SimpleWSClient(ws_url, timeout=timeout)
        self._next_id = 1

    def close(self):
        self.ws.close()

    def call(self, method: str, params: Optional[dict] = None) -> dict:
        call_id = self._next_id
        self._next_id += 1
        req = {"id": call_id, "method": method}
        if params:
            req["params"] = params
        self.ws.send_text(json.dumps(req))
        while True:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") == call_id:
                if "error" in msg:
                    raise WebShareError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}

    def eval_json(self, js_expr: str) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": js_expr,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in res:
            raise WebShareError(f"Page JS error: {res['exceptionDetails']}")
        val = (res.get("result") or {}).get("value")
        return val


# Pure read-only DOM -> Markdown extractor executed inside the anonymous headless page.
_EXTRACT_JS_TEMPLATE = r"""
(() => {
  const AGENT = __AGENT_JSON__;
  const url = window.location.href || '';
  const bodyTextSample = (document.body ? document.body.innerText : '').slice(0, 1500);

  function cleanText(s) {
    return (s || '')
      .replace(/\u200b|\u200e|\u200f|\ufeff/g, '')
      .replace(/\r\n/g, '\n')
      .replace(/\r/g, '\n');
  }

  function isHiddenOrNoise(el) {
    if (!el || el.nodeType !== 1) return false;
    const tag = el.tagName.toLowerCase();
    if (['script', 'style', 'noscript', 'svg', 'button', 'mat-icon', 'mat-ripple', 'source-footnote'].includes(tag)) {
      return true;
    }
    if (el.getAttribute('aria-hidden') === 'true' && !el.classList.contains('katex') && !el.querySelector('annotation')) {
      return true;
    }
    const cls = (typeof el.className === 'string' ? el.className : '') || '';
    if (/\b(code-block-decoration|buttons-container|response-footer|copy-button|tts-button|feedback-buttons|avatar|sr-only|cdk-visually-hidden|visually-hidden)\b/i.test(cls)) {
      return true;
    }
    return false;
  }

  function extractCodeBlock(el) {
    let lang = '';
    const langEl = el.querySelector('.code-block-decoration span, .code-block-decoration, [class*="language-"]');
    if (langEl) {
      const m = ((langEl.className || '') + ' ' + (langEl.textContent || '')).match(/\blanguage-([a-z0-9_+-]+)\b/i);
      if (m) {
        lang = m[1].toLowerCase();
      } else {
        const rawLang = cleanText(langEl.textContent).trim().split(/\s+/)[0] || '';
        if (/^[a-zA-Z0-9_+#.-]{1,20}$/.test(rawLang) && !/^(copy|复制|代码)$/i.test(rawLang)) {
          lang = rawLang.toLowerCase();
        }
      }
    }
    const codeEl = el.querySelector('pre code') || el.querySelector('code') || el.querySelector('pre') || el;
    const code = cleanText(codeEl.textContent).replace(/^\n+|\n+$/g, '');
    if (!code) return '';
    const fence = code.includes('```') ? '~~~~' : '```';
    return `\n\n${fence}${lang}\n${code}\n${fence}\n\n`;
  }

  function extractTable(tableEl) {
    const rows = Array.from(tableEl.querySelectorAll('tr')).map(tr =>
      Array.from(tr.querySelectorAll('th, td')).map(cell =>
        cleanText(nodeToMd(cell)).replace(/\n+/g, ' ').replace(/\|/g, '\\|').trim()
      )
    ).filter(r => r.length > 0);
    if (!rows.length) return '';
    const cols = Math.max(...rows.map(r => r.length));
    const norm = rows.map(r => r.concat(Array(Math.max(0, cols - r.length)).fill('')));
    const header = '| ' + norm[0].join(' | ') + ' |';
    const sep = '| ' + Array(cols).fill('---').join(' | ') + ' |';
    const body = norm.slice(1).map(r => '| ' + r.join(' | ') + ' |');
    return '\n\n' + [header, sep, ...body].join('\n') + '\n\n';
  }

  function nodeToMd(node, listDepth = 0) {
    if (!node) return '';
    if (node.nodeType === 3) {
      return cleanText(node.nodeValue);
    }
    if (node.nodeType !== 1) return '';

    const el = node;
    const tag = el.tagName.toLowerCase();

    // LaTeX math (Gemini uses data-math or KaTeX annotation)
    if (el.hasAttribute('data-math')) {
      const tex = cleanText(el.getAttribute('data-math')).trim();
      if (tex) {
        const isBlock = el.classList.contains('math-block') || tag === 'div' || el.classList.contains('katex-display');
        return isBlock ? `\n\n$$\n${tex}\n$$\n\n` : `$${tex}$`;
      }
    }
    if (el.classList.contains('katex-display') || el.classList.contains('katex')) {
      const ann = el.querySelector('annotation[encoding="application/x-tex"], annotation');
      if (ann) {
        const tex = cleanText(ann.textContent).trim();
        if (tex) {
          const isBlock = el.classList.contains('katex-display') || (el.parentElement && el.parentElement.classList.contains('math-block'));
          return isBlock ? `\n\n$$\n${tex}\n$$\n\n` : `$${tex}$`;
        }
      }
    }

    if (isHiddenOrNoise(el)) return '';

    if (tag === 'code-block' || (tag === 'pre' && el.closest('code-block') === null)) {
      return extractCodeBlock(el);
    }
    if (tag === 'table') {
      return extractTable(el);
    }
    if (tag === 'br') return '\n';
    if (tag === 'hr') return '\n\n---\n\n';

    if (tag === 'img') {
      const alt = cleanText(el.getAttribute('alt') || 'image').trim();
      const src = el.getAttribute('src') || '';
      if (src && /^https?:\/\//i.test(src)) {
        return `![${alt}](${src})`;
      }
      return '';
    }

    const childrenMd = () => Array.from(el.childNodes).map(c => nodeToMd(c, listDepth)).join('');

    if (/^h[1-6]$/.test(tag)) {
      const lvl = parseInt(tag[1], 10);
      const txt = childrenMd().trim();
      return txt ? `\n\n${'#'.repeat(lvl)} ${txt}\n\n` : '';
    }
    if (tag === 'p') {
      const txt = childrenMd().trim();
      return txt ? `\n\n${txt}\n\n` : '';
    }
    if (tag === 'blockquote') {
      const txt = childrenMd().trim();
      if (!txt) return '';
      return '\n\n' + txt.split('\n').map(l => '> ' + l).join('\n') + '\n\n';
    }
    if (tag === 'strong' || tag === 'b') {
      const txt = childrenMd().trim();
      return txt ? `**${txt}**` : '';
    }
    if (tag === 'em' || tag === 'i') {
      const txt = childrenMd().trim();
      return txt ? `*${txt}*` : '';
    }
    if (tag === 'code') {
      const txt = cleanText(el.textContent);
      if (!txt) return '';
      return txt.includes('`') ? `\`\` ${txt} \`\`` : `\`${txt}\``;
    }
    if (tag === 'a') {
      const href = el.getAttribute('href') || '';
      const txt = childrenMd().trim();
      if (href && /^https?:\/\//i.test(href) && txt && txt !== href) {
        return `[${txt}](${href})`;
      }
      return txt || href;
    }
    if (tag === 'ul' || tag === 'ol') {
      const items = Array.from(el.children).filter(c => c.tagName && c.tagName.toLowerCase() === 'li');
      const indent = '  '.repeat(listDepth);
      const lines = items.map((li, idx) => {
        const prefix = tag === 'ol' ? `${idx + 1}. ` : '- ';
        const inner = Array.from(li.childNodes).map(c => nodeToMd(c, listDepth + 1)).join('').trim();
        const indented = inner.replace(/\n+/g, m => (m.length > 1 ? '\n' + indent + '  ' : '\n' + indent + '  '));
        return `${indent}${prefix}${indented}`;
      }).filter(Boolean);
      return lines.length ? `\n${lines.join('\n')}\n` : '';
    }
    if (tag === 'div' || tag === 'section' || tag === 'article' || tag === 'message-content') {
      const txt = childrenMd();
      return txt;
    }
    return childrenMd();
  }

  function finalizeMd(raw) {
    return cleanText(raw)
      .replace(/[ \t]+\n/g, '\n')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  let title = '';
  const turns = [];

  if (AGENT === 'gemini-web') {
    const h1 = document.querySelector('h1');
    if (h1) {
      const t = cleanText(h1.innerText).trim();
      if (t && !/^gemini(\s|$|-)/i.test(t)) {
        title = t;
      }
    }
    const nodes = document.querySelectorAll('user-query, model-response, response-container');
    const seen = new Set();
    for (const n of nodes) {
      const tag = n.tagName.toLowerCase();
      if (tag === 'response-container' && n.closest('model-response')) continue;
      if (seen.has(n)) continue;
      seen.add(n);
      if (tag === 'user-query') {
        const lineEls = Array.from(n.querySelectorAll('.query-text-line'));
        let txt = '';
        if (lineEls.length) {
          txt = finalizeMd(lineEls.map(el => nodeToMd(el) || el.innerText).join('\n'));
        } else {
          const contentEl = n.querySelector('.query-text, .user-query-text, .query-content') || n;
          txt = finalizeMd(nodeToMd(contentEl) || contentEl.innerText);
        }
        if (txt) turns.push({ role: 'user', text: txt });
      } else {
        const contentEl = n.querySelector('message-content, .markdown, .model-response-text') || n;
        const txt = finalizeMd(nodeToMd(contentEl) || contentEl.innerText);
        if (txt) turns.push({ role: 'assistant', text: txt });
      }
    }
  } else if (AGENT === 'chatgpt-web') {
    const h1 = document.querySelector('h1');
    if (h1) title = cleanText(h1.innerText).trim();
    const nodes = document.querySelectorAll('[data-message-author-role]');
    for (const n of nodes) {
      const rawRole = (n.getAttribute('data-message-author-role') || '').toLowerCase();
      if (rawRole !== 'user' && rawRole !== 'assistant') continue;
      const contentEl = n.querySelector('.markdown, .whitespace-pre-wrap') || n;
      const txt = finalizeMd(nodeToMd(contentEl) || contentEl.innerText);
      if (txt) turns.push({ role: rawRole, text: txt });
    }
  } else if (AGENT === 'claude-web') {
    const h1 = document.querySelector('h1');
    if (h1) title = cleanText(h1.innerText).trim();
    const nodes = document.querySelectorAll('[data-testid="user-message"], [data-testid="assistant-message"], .font-user-message, .font-claude-message');
    for (const n of nodes) {
      const tid = (n.getAttribute('data-testid') || '') + ' ' + (typeof n.className === 'string' ? n.className : '');
      const role = /user/i.test(tid) ? 'user' : 'assistant';
      const txt = finalizeMd(nodeToMd(n) || n.innerText);
      if (txt) turns.push({ role, text: txt });
    }
  }

  return {
    url,
    docTitle: cleanText(document.title || '').trim(),
    title,
    turns,
    readyState: document.readyState,
    bodyTextSample,
  };
})()
"""


def _check_blocked(final_url: str, doc_title: str, body_sample: str) -> None:
    url_low = (final_url or "").lower()
    for pat in _BLOCKED_URL_PATTERNS:
        if pat.lower() in url_low:
            raise WebShareError(
                f"share URL redirected to login or protection page ({final_url}); only public non-login share links are supported"
            )
    combined = f"{doc_title}\n{body_sample}".lower()
    for marker in _CAPTCHA_TEXT_MARKERS:
        if marker in combined:
            raise WebShareError(
                f"target page presented an anti-bot/CAPTCHA gate ({marker!r}); refusing to bypass"
            )


def _fetch_cdp_page_ws(port: int, deadline: float) -> str:
    list_url = f"http://127.0.0.1:{port}/json/list"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(list_url, timeout=2.0) as resp:
                targets = json.loads(resp.read().decode("utf-8", errors="replace"))
            for t in targets:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return str(t["webSocketDebuggerUrl"])
        except (OSError, ValueError, urllib.error.URLError):
            time.sleep(0.2)
    raise WebShareError("timed out waiting for headless browser DevTools endpoint")


def fetch_shared_conversation(
    url: str,
    timeout: float = 45.0,
    browser_path: Optional[str] = None,
) -> SharedConversation:
    """Render a public AI share URL in a temporary anonymous headless browser and extract its turns."""
    agent, tentative_id = classify_share_url(url)
    browser_bin = find_chromium_browser(explicit_path=browser_path)
    port = _pick_free_port()
    tmp_dir = Path(tempfile.mkdtemp(prefix="agent-sync-webshare-"))

    cmd = [
        browser_bin,
        "--headless=new",
        "--incognito",
        f"--user-data-dir={tmp_dir}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-sync",
        "--metrics-recording-only",
        "--lang=zh-CN",
        "about:blank",
    ]
    popen_kw: Dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = subprocess.Popen(cmd, **popen_kw)
    session: Optional[_CDPPageSession] = None
    try:
        deadline = time.monotonic() + max(15.0, float(timeout))
        ws_url = _fetch_cdp_page_ws(port, min(deadline, time.monotonic() + 15.0))
        session = _CDPPageSession(ws_url, timeout=min(30.0, timeout))
        session.call("Page.enable")
        session.call("Runtime.enable")
        session.call("Page.navigate", {"url": url})

        js = _EXTRACT_JS_TEMPLATE.replace("__AGENT_JSON__", json.dumps(agent))
        last_snapshot: Optional[dict] = None
        last_sig = None
        stable_polls = 0

        while time.monotonic() < deadline:
            time.sleep(1.0)
            try:
                snap = session.eval_json(js)
            except WebShareError:
                continue
            if not isinstance(snap, dict):
                continue
            last_snapshot = snap
            _check_blocked(snap.get("url", ""), snap.get("docTitle", ""), snap.get("bodyTextSample", ""))

            turns = snap.get("turns") or []
            if turns:
                sig = (len(turns), sum(len(t.get("text", "")) for t in turns))
                if sig == last_sig:
                    stable_polls += 1
                    if stable_polls >= 2:
                        break
                else:
                    last_sig = sig
                    stable_polls = 0

        if not last_snapshot or not (last_snapshot.get("turns") or []):
            final_u = (last_snapshot or {}).get("url") or url
            raise WebShareError(
                f"no conversation turns found on page ({final_u}); the link may be expired, private, or layout changed"
            )

        final_url = str(last_snapshot.get("url") or url)
        share_id = extract_canonical_share_id(agent, final_url, tentative_id)
        title = str(last_snapshot.get("title") or "").strip()
        if not title:
            doc_title = str(last_snapshot.get("docTitle") or "").strip()
            if doc_title and not re.match(r"^(gemini|chatgpt|claude)(\s|$|-)", doc_title, re.IGNORECASE):
                title = doc_title
        turns_out = []
        for t in last_snapshot["turns"]:
            role = str(t.get("role") or "")
            txt = str(t.get("text") or "").strip()
            if role not in ("user", "assistant") or not txt:
                continue
            if role == "user":
                # Strip Gemini screen-reader prefix duplication ("你说 X\n\nX" / "You said X\n\nX")
                m_dup = re.match(r"^(?:你说|You said)\s+(.+?)\n\n\1$", txt, re.S)
                if m_dup:
                    txt = m_dup.group(1).strip()
                else:
                    txt = re.sub(r"^(?:你说|You said)\s+", "", txt)
            turns_out.append(SharedTurn(role=role, text=txt))
        if not title and turns_out:
            first_user = next((t.text for t in turns_out if t.role == "user"), turns_out[0].text)
            title = next((ln.strip() for ln in first_user.splitlines() if ln.strip()), share_id[:12])[:60]

        return SharedConversation(
            agent=agent,
            share_id=share_id,
            source_url=url,
            final_url=final_url,
            title=title or share_id[:12],
            turns=turns_out,
        )
    finally:
        if session is not None:
            session.close()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def render_shared_markdown(conv: SharedConversation) -> str:
    """Render a fetched SharedConversation as standalone readable Markdown."""
    lines = [
        f"# {conv.title}",
        "",
        f"- Source: {conv.final_url}",
        f"- Agent: `{conv.agent}` | Share ID: `{conv.share_id}` | Turns: `{len(conv.turns)}`",
        "",
        "---",
        "",
    ]
    for idx, turn in enumerate(conv.turns, 1):
        who = "User" if turn.role == "user" else "Assistant"
        lines.append(f"## Turn {idx} — {who}")
        lines.append("")
        lines.append(turn.text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
