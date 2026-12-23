"""Ultra-compact streaming line DSL and deterministic safety checks.

Action DSL (3-6 tokens per line, coordinates normalized to 0..1000):
    c X Y             left click at normalized coords
    dc X Y            double click
    rc X Y            right click
    m X Y             move pointer
    d X1 Y1 X2 Y2     drag
    s X Y DY          scroll at X,Y by DY steps (>0 down, <0 up)
    z X Y             3x local zoom-in around X,Y (returns global-coordinate zoomed view)
    scr N             switch active monitor (1, 2, next, left, right, primary, secondary)
    t "text"          type single-line literal text
    p "text"          clipboard paste (fast O(1) for long text or multi-row TSV with \t and \n)
    k ctrl+c          press key or shortcut chord
    o "app_or_url"    open local app or http(s) URL directly
    w 200             wait ms (max 2000)
    llm [mode] "req"  start background streaming LLM draft (mode: text|code|screen|think)
    flush ["path"]    stream-paste active LLM draft into focused editor, or write directly to path
    read ["text"]     read active LLM summary/intro aloud (or read literal text aloud without pasting)
    say "reply"       show short message without ending
    confirm <act> "q" pause before an irreversible commit and ask user to approve/reject
    done "summary"    task finished (with visible evidence)
    ignore            silently ignore bystander chatter / background video / unrelated noise
    ask "question"    pause and ask user (missing info or risky confirmation)
    stop "reason"     abort task
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DANGEROUS_KEY_CHORDS = frozenset(
    {
        "ctrl+alt+delete",
        "shift+delete",
        "cmd+option+esc",
        "cmd+alt+esc",
    }
)

# Deterministic OS file-deletion / trash-emptying shortcuts that ALWAYS require confirmation
CONFIRM_REQUIRED_CHORDS = frozenset(
    {
        "cmd+backspace",
        "cmd+delete",
        "cmd+option+backspace",
        "cmd+option+delete",
        "cmd+alt+backspace",
        "cmd+alt+delete",
        "cmd+shift+backspace",
        "cmd+shift+delete",
        "ctrl+shift+delete",
    }
)

DANGEROUS_TEXT_RE = re.compile(
    r"(rm\s+-rf|format\s+[a-z]:|del\s+/s|shutdown\s+/|powershell\s+-enc)", re.I
)
DANGEROUS_OPEN_CHARS_RE = re.compile(r"[&|;><^`$\r\n]")
DANGEROUS_OPEN_APPS = frozenset(
    {
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "wscript",
        "wscript.exe",
        "cscript",
        "cscript.exe",
        "mshta",
        "mshta.exe",
        "regedit",
        "regedit.exe",
        "diskpart",
        "diskpart.exe",
    }
)

TERMINAL_OPS = frozenset({"done", "ask", "stop", "ignore"})
POINTER_OPS = frozenset({"c", "dc", "rc", "m", "d", "s"})

_KEY_ALIASES: dict[str, str] = {
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "pgdown": "pagedown",
    "del": "delete",
    "bksp": "backspace",
    "spacebar": "space",
    "ins": "insert",
    "minus": "-",
    "dash": "-",
    "hyphen": "-",
    "equal": "=",
    "equals": "=",
    "plus": "=",
    "comma": ",",
    "period": ".",
    "dot": ".",
    "slash": "/",
    "backslash": "\\",
    "semicolon": ";",
    "quote": "'",
    "apostrophe": "'",
    "bracketleft": "[",
    "lbracket": "[",
    "bracketright": "]",
    "rbracket": "]",
    "backtick": "`",
    "grave": "`",
}

_INLINE_NEXT_OPS = frozenset(
    {
        "c", "dc", "rc", "m", "d", "s", "z", "scr", "t", "p", "k", "o", "w",
        "llm", "flush", "read", "say", "confirm", "done", "ask", "stop", "ignore",
        "click", "double_click", "right_click", "move", "drag", "scroll", "zoom",
        "type", "paste", "key", "press", "open", "wait", "finish", "clarify",
    }
)


def _normalize_key_chord(raw: str) -> str:
    """Normalize key aliases (e.g. arrowup -> up, cmd+minus -> cmd+-) and collapse spaces around '+'."""
    compact = re.sub(r"\s*\+\s*", "+", _unquote(raw).strip().lower()).replace(" ", "")
    if not compact:
        return ""
    if compact == "+":
        return "="
    if compact.endswith("++"):
        compact = compact[:-1] + "plus"
    parts = [_KEY_ALIASES.get(p, p) for p in compact.split("+") if p]
    return "+".join(parts)


@dataclass(frozen=True)
class Action:
    op: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    @property
    def is_terminal(self) -> bool:
        return self.op in TERMINAL_OPS

    def summary(self) -> str:
        if self.raw:
            return self.raw
        return f"{self.op} {self.args}"


def _clamp_coord(value: str | int | float) -> int:
    n = round(float(value))
    if not (0 <= n <= 1000):
        raise ValueError(f"坐标超出 0..1000: {n}")
    return n


def _unquote(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    if s.startswith('"') and '"' not in s[1:]:
        return s[1:]
    return s


def _unquote_multiline(text: str) -> str:
    """Decode `p "..."` payloads that may contain literal newlines, escapes, or truncated closing quotes."""
    s = text.strip()
    if not s:
        return ""
    if s[0] == '"':
        if len(s) >= 2 and s[-1] == '"' and "\n" not in s and "\r" not in s:
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                pass
        inner = s[1:-1] if (len(s) >= 2 and s[-1] == '"') else s[1:]
        return (
            inner.replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
    if s[0] == "'":
        return s[1:-1] if (len(s) >= 2 and s[-1] == "'") else s[1:]
    return s


def _has_unclosed_paste(buf: str) -> bool:
    """Return True if buf begins a `p "..."` or `t "..."` whose closing quote hasn't arrived yet."""
    s = buf.lstrip()
    s = re.sub(r"^(?:[-*•>]\s+|\d+[.)]\s+)", "", s).lstrip()
    m = re.match(r"^(?:p|paste|t|type)\s+\"", s, re.I)
    if not m:
        return False
    i = m.end()
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            i += 2
            continue
        if ch == '"':
            return False
        i += 1
    return True


def _first_quoted(text: str) -> str:
    """Extract only the first quoted string if present, preventing trailing inline commands from leaking."""
    s = text.strip()
    if s.startswith('"'):
        i = 1
        out: list[str] = []
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({"n": " ", "t": " ", '"': '"', "\\": "\\"}.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                return "".join(out)
            out.append(ch)
            i += 1
        return "".join(out)
    if s.startswith("'"):
        end = s.find("'", 1)
        return s[1:end] if end != -1 else s[1:]
    return _unquote(s)


def parse_line(raw_line: str) -> Action | None:
    """Parse one complete DSL line into an Action, or None if blank/comment/fence."""
    line = raw_line.strip()
    if not line or line.startswith("#") or line.startswith("```"):
        return None
    # Strip optional list prefixes like "1. " or "- "
    line = re.sub(r"^(?:[-*•>]\s+|\d+[.)]\s+)", "", line).strip()
    if not line:
        return None

    parts = line.split(None, 1)
    op = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    aliases = {
        "click": "c",
        "double_click": "dc",
        "double": "dc",
        "right_click": "rc",
        "move": "m",
        "drag": "d",
        "scroll": "s",
        "zoom": "z",
        "screen": "scr",
        "monitor": "scr",
        "display": "scr",
        "type": "t",
        "paste": "p",
        "key": "k",
        "press": "k",
        "open": "o",
        "wait": "w",
        "gen": "llm",
        "ds": "llm",
        "writer": "llm",
        "llm_paste": "flush",
        "write_file": "flush",
        "speak": "read",
        "read_aloud": "read",
        "aloud": "read",
        "finish": "done",
        "clarify": "ask",
        "noop": "ignore",
        "pass": "ignore",
        "skip": "ignore",
    }
    op = aliases.get(op, op)

    try:
        if op in ("c", "dc", "rc", "m", "z"):
            nums = re.findall(r"-?\d+(?:\.\d+)?", rest)
            if len(nums) != 2:
                return None
            return Action(op, {"x": _clamp_coord(nums[0]), "y": _clamp_coord(nums[1])}, line)

        if op == "d":
            nums = re.findall(r"-?\d+(?:\.\d+)?", rest)
            if len(nums) != 4:
                return None
            return Action(
                "d",
                {
                    "x1": _clamp_coord(nums[0]),
                    "y1": _clamp_coord(nums[1]),
                    "x2": _clamp_coord(nums[2]),
                    "y2": _clamp_coord(nums[3]),
                },
                line,
            )

        if op == "s":
            nums = re.findall(r"-?\d+(?:\.\d+)?", rest)
            if len(nums) == 1:
                dy = max(-20, min(20, round(float(nums[0]))))
                return Action("s", {"x": 500, "y": 500, "dy": dy}, line)
            if len(nums) == 3:
                dy = max(-20, min(20, round(float(nums[2]))))
                return Action(
                    "s",
                    {"x": _clamp_coord(nums[0]), "y": _clamp_coord(nums[1]), "dy": dy},
                    line,
                )
            return None

        if op == "t":
            if "\n" in rest or "\r" in rest or "\\n" in rest:
                text = _unquote_multiline(rest)
                if not text:
                    return None
                if "\n" in text:
                    preview = text.replace("\n", "\\n")[:60]
                    return Action("p", {"text": text[:4000]}, f'p "{preview}"')
                return Action("t", {"text": text[:1000]}, line)
            text = _unquote(rest)
            if not text:
                return None
            return Action("t", {"text": text[:1000]}, line)

        if op == "p":
            text = _unquote_multiline(rest)
            if not text:
                return None
            preview = text.replace("\n", "\\n")[:60]
            return Action("p", {"text": text[:4000]}, f'p "{preview}"')

        if op == "k":
            chord = _normalize_key_chord(rest)
            if not chord:
                return None
            return Action("k", {"keys": chord}, f"k {chord}")

        if op == "o":
            app = _unquote(rest).strip()
            if not app or len(app) > 80:
                return None
            return Action("o", {"app": app}, line)

        if op == "w":
            nums = re.findall(r"\d+", rest)
            ms = int(nums[0]) if nums else 200
            return Action("w", {"ms": max(20, min(2000, ms))}, line)

        if op == "scr":
            target = _unquote(rest).strip().lower() if rest else "next"
            if target in ("1", "2", "3", "4", "next", "other", "toggle", "primary", "main", "secondary", "sub", "left", "right"):
                return Action("scr", {"target": target}, f"scr {target}")
            nums = re.findall(r"\d+", target)
            if nums:
                return Action("scr", {"target": nums[0]}, f"scr {nums[0]}")
            return None

        if op == "ignore":
            return Action("ignore", {"text": _first_quoted(rest) if rest else ""}, "ignore")

        if op == "llm":
            return _parse_llm(rest, line)

        if op == "flush":
            path = _unquote(rest).strip() if rest else ""
            if path and len(path) > 260:
                return None
            return Action("flush", {"path": path}, line)

        if op == "read":
            text = _unquote_multiline(rest).strip() if rest else ""
            preview = text.replace("\n", " ")[:40]
            raw = f'read "{preview}"' if text else "read"
            return Action("read", {"text": text[:1200]}, raw)

        if op in ("say", "done", "ask", "stop"):
            return Action(op, {"text": _first_quoted(rest)}, line)

        if op == "confirm":
            return _parse_confirm(rest, line)
    except ValueError:
        return None
    return None


def parse_line_multi(raw_line: str) -> list[Action]:
    """Parse a DSL line, gracefully splitting accidental single-line glued commands.

    Examples:
      `k up k up`          -> [Action('k', {'keys': 'up'}), Action('k', {'keys': 'up'})]
      `k enter c 58 400`   -> [Action('k', {'keys': 'enter'}), Action('c', {'x': 58, 'y': 400})]
      `c 39 408 k up`      -> [Action('c', {'x': 39, 'y': 408}), Action('k', {'keys': 'up'})]
    Quoted text ops (`t`, `p`, `o`, `llm`, `say`, `done`, `ask`, `stop`, `read`, `confirm`) are never split.
    """
    line = raw_line.strip()
    if not line or line.startswith("#") or line.startswith("```"):
        return []
    line = re.sub(r"^(?:[-*•>]\s+|\d+[.)]\s+)", "", line).strip()
    if not line:
        return []

    parts = line.split(None, 1)
    op = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if op in ("k", "key", "press") and rest:
        collapsed = re.sub(r"\s*\+\s*", "+", rest)
        toks = collapsed.split()
        if len(toks) >= 2 and toks[1].lower() in _INLINE_NEXT_OPS:
            first = parse_line(f"k {toks[0]}")
            tail = parse_line_multi(" ".join(toks[1:]))
            return ([first] if first else []) + tail

    if op in ("c", "dc", "rc", "m", "z", "click", "double_click", "right_click", "move", "zoom") and rest:
        m = re.match(r"^(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+([a-z_]+(?:\s+.*)?)$", rest, re.I)
        if m and m.group(3).split(None, 1)[0].lower() in _INLINE_NEXT_OPS:
            first = parse_line(f"{op} {m.group(1)} {m.group(2)}")
            tail = parse_line_multi(m.group(3))
            return ([first] if first else []) + tail

    if op in ("w", "wait") and rest:
        m = re.match(r"^(\d+)\s+([a-z_]+(?:\s+.*)?)$", rest, re.I)
        if m and m.group(2).split(None, 1)[0].lower() in _INLINE_NEXT_OPS:
            first = parse_line(f"w {m.group(1)}")
            tail = parse_line_multi(m.group(2))
            return ([first] if first else []) + tail

    single = parse_line(line)
    return [single] if single else []


def _parse_llm(rest: str, raw_line: str) -> Action | None:
    """Parse `llm [text|code|screen|think] "prompt"` into a background LLM generation Action."""
    s = rest.strip()
    if not s:
        return None
    mode = "text"
    m = re.match(r"^(text|code|screen|think)\s+(.+)$", s, re.I)
    if m:
        mode = m.group(1).lower()
        s = m.group(2).strip()
    prompt = _unquote(s).strip()
    if not prompt:
        return None
    preview = prompt.replace("\n", " ")[:60]
    return Action("llm", {"mode": mode, "prompt": prompt[:2000]}, f'llm {mode} "{preview}"')


def _parse_confirm(rest: str, raw_line: str) -> Action | None:
    """Parse `confirm <inner_action> "<short prompt>"` into a gated confirm Action."""
    s = rest.strip()
    if not s:
        return None
    # Extract trailing quoted prompt if present: confirm c 820 760 "确认发送邮件？"
    m = re.search(r'\s+(["\'])(.*?)\1\s*$', s)
    if m:
        inner_raw = s[: m.start()].strip()
        prompt = m.group(2).strip()
    else:
        inner_raw = s
        prompt = "确认执行此操作？"
    inner = parse_line(inner_raw)
    if inner is None or inner.op in ("confirm", "say", "w") or inner.is_terminal:
        return None
    if not prompt:
        prompt = f"确认执行 {inner.summary()}？"
    return Action("confirm", {"action": inner, "text": prompt[:40]}, raw_line)


def parse_tool_call(name: str, arguments: str) -> list[Action]:
    """Compatibility adapter if the model emits a JSON function_call instead of line DSL."""
    try:
        args = json.loads(arguments)
    except json.JSONDecodeError:
        return []
    if not isinstance(args, dict):
        return []
    if name == "act" and isinstance(args.get("lines"), list):
        out = []
        for item in args["lines"]:
            if isinstance(item, str):
                act = parse_line(item)
                if act:
                    out.append(act)
        return out
    if name == "click_point" and "x" in args and "y" in args:
        return [Action("c", {"x": _clamp_coord(args["x"]), "y": _clamp_coord(args["y"])}, f"c {args['x']} {args['y']}")]
    if name == "write_text" and isinstance(args.get("text"), str):
        return [Action("t", {"text": args["text"]}, f't "{args["text"]}"')]
    if name == "press" and isinstance(args.get("keys"), str):
        return [Action("k", {"keys": args["keys"].lower()}, f"k {args['keys']}")]
    if name == "scroll":
        dy = int(args.get("steps", args.get("dy", 3)))
        x = _clamp_coord(args.get("x", 500))
        y = _clamp_coord(args.get("y", 500))
        return [Action("s", {"x": x, "y": y, "dy": dy}, f"s {x} {y} {dy}")]
    if name == "finish":
        return [Action("done", {"text": str(args.get("summary", "已完成"))}, "done")]
    if name in ("stop", "clarify"):
        op = "stop" if name == "stop" else "ask"
        return [Action(op, {"text": str(args.get("reason", args.get("question", "")))}, op)]
    return []


class StreamDSLParser:
    """Incrementally parses streaming text deltas and emits Actions on every newline."""

    def __init__(self, max_actions: int = 4):
        self.max_actions = max_actions
        self._buf = ""
        self.emitted = 0
        self.halted = False

    def feed(self, delta: str) -> list[Action]:
        if self.halted or not delta:
            return []
        self._buf += delta
        actions: list[Action] = []
        while "\n" in self._buf:
            if _has_unclosed_paste(self._buf):
                break
            # If a multi-line `p "..."` or `t "..."` just closed, split at the newline AFTER the closing quote.
            s_lead = re.sub(r"^(?:[-*•>]\s+|\d+[.)]\s+)", "", self._buf.lstrip()).lstrip()
            if re.match(r"^(?:p|paste|t|type)\s+\"", s_lead, re.I):
                start_q = self._buf.find('"')
                idx = start_q + 1
                while idx < len(self._buf):
                    if self._buf[idx] == "\\" and idx + 1 < len(self._buf):
                        idx += 2
                        continue
                    if self._buf[idx] == '"':
                        break
                    idx += 1
                nl = self._buf.find("\n", idx + 1)
                if nl == -1:
                    break
                line, self._buf = self._buf[:nl], self._buf[nl + 1 :]
            else:
                line, self._buf = self._buf.split("\n", 1)
            for act in self._consume(line):
                actions.append(act)
                if self.halted:
                    break
            if self.halted:
                break
        return actions

    def flush(self) -> list[Action]:
        if self.halted or not self._buf.strip():
            self._buf = ""
            return []
        line = self._buf
        self._buf = ""
        return self._consume(line)

    def _consume(self, line: str) -> list[Action]:
        out: list[Action] = []
        for act in parse_line_multi(line):
            self.emitted += 1
            out.append(act)
            if act.is_terminal or act.op in ("confirm", "flush", "read", "scr") or self.emitted >= self.max_actions:
                self.halted = True
                break
        return out


_FORBIDDEN_WRITE_PARTS = frozenset({".ssh", ".gnupg", ".aws", ".git"})
_FORBIDDEN_WRITE_NAMES = frozenset({".env", ".env.local", ".env.production", "authorized_keys", "id_rsa", "id_ed25519"})
_FORBIDDEN_UNIX_PREFIXES = ("/etc/", "/system/", "/library/", "/usr/", "/bin/", "/sbin/", "/private/etc/")
_FORBIDDEN_WIN_PREFIXES = ("c:\\windows\\", "c:\\program files\\", "c:\\program files (x86)\\")


def validate_write_path(raw_path: str) -> tuple[Path | None, str | None]:
    """Resolve and validate a target path for `flush "<path>"` direct file writing."""
    s = (raw_path or "").strip()
    if not s:
        return None, "文件路径为空"
    try:
        expanded = Path(os.path.expandvars(os.path.expanduser(s)))
        resolved = expanded.resolve(strict=False)
    except Exception as exc:
        return None, f"无效文件路径: {exc}"
    if resolved.exists() and resolved.is_dir():
        return None, f"目标路径是目录而非文件: {resolved}"
    low_str = str(resolved).lower()
    if any(low_str.startswith(p) for p in _FORBIDDEN_UNIX_PREFIXES) or any(
        low_str.startswith(p) for p in _FORBIDDEN_WIN_PREFIXES
    ):
        return None, f"禁止写入系统受保护路径: {resolved}"
    parts_low = {p.lower() for p in resolved.parts}
    if parts_low & _FORBIDDEN_WRITE_PARTS:
        return None, f"禁止写入敏感目录: {resolved}"
    if resolved.name.lower() in _FORBIDDEN_WRITE_NAMES:
        return None, f"禁止写入敏感配置文件: {resolved.name}"
    return resolved, None


def safety_check(action: Action) -> str | None:
    """Return a refusal reason if the action is unsafe to execute automatically."""
    if action.op == "confirm":
        inner = action.args.get("action")
        return safety_check(inner) if isinstance(inner, Action) else None
    if action.op == "k":
        chord = action.args.get("keys", "").lower()
        if chord in DANGEROUS_KEY_CHORDS:
            return f"高危快捷键已拦截: {chord}"
    if action.op in ("t", "p"):
        text = action.args.get("text", "")
        if DANGEROUS_TEXT_RE.search(text):
            return "检测到高危系统命令文本，已拦截"
    if action.op == "o":
        target = (action.args.get("app") or "").strip()
        if not target:
            return "打开目标为空"
        parsed = urlsplit(target)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            if "\r" in target or "\n" in target:
                return "网址含非法换行符，已拦截"
        else:
            if DANGEROUS_OPEN_CHARS_RE.search(target):
                return f"应用启动参数含危险命令字符，已拦截: {target[:40]}"
            base_name = Path(target.split()[0].strip("\"'")).name.lower()
            if base_name in DANGEROUS_OPEN_APPS:
                return f"禁止通过 o 直接启动系统命令解释器或注册表工具: {base_name}"
    if action.op == "flush":
        path = (action.args.get("path") or "").strip()
        if path:
            _, err = validate_write_path(path)
            if err:
                return err
    return None


def confirm_required(action: Action) -> str | None:
    """Return a confirmation prompt if an unwrapped action is a deterministic destructive shortcut."""
    if action.op != "k":
        return None
    chord = action.args.get("keys", "").lower()
    if chord not in CONFIRM_REQUIRED_CHORDS:
        return None
    if chord == "ctrl+shift+delete":
        return "确认清除浏览数据？"
    if "shift" in chord:
        return "确认清空废纸篓？"
    if "option" in chord or "alt" in chord:
        return "确认永久删除该文件？"
    return "确认删除所选文件？"


_CONFIRM_APPROVE_WORDS = frozenset(
    {
        "确认", "确定", "确实", "是的", "是", "对", "好", "好的", "可以", "行", "同意",
        "发吧", "发送", "执行", "继续", "点吧", "点", "确认发送", "确认执行",
        "yes", "ok", "okay", "confirm", "approve", "go", "do it", "send",
    }
)
_CONFIRM_REJECT_WORDS = frozenset(
    {
        "取消", "不要", "别", "别发", "不发", "算了", "停", "停下", "停止",
        "拒绝", "不用", "不行", "不对", "等等", "别点",
        "no", "cancel", "stop", "reject", "abort", "wait", "don't",
    }
)


_USER_REJECTION_RE = re.compile(
    r"(并没有|没运行|没有运行|没打开|没有打开|没反应|没有反应|没生效|没有生效|没成功|没有成功|"
    r"没点到|点偏了|点错了|没关掉|没关闭|没保存|没写进去|没粘贴|没变化|没动|还是没|没起作用|失败了|"
    r"不对|错了|didn't\s+(?:work|run|open)|did\s+not\s+(?:work|run|open)|not\s+(?:running|open|working)|"
    r"nothing\s+happened|wrong\s+place|missed\s+it|failed)",
    re.I,
)


def is_user_rejection(text: str) -> bool:
    """Detect short user utterances reporting that the previous AI action did not take effect."""
    raw = (text or "").strip()
    if not raw or len(raw) > 40:
        return False
    return bool(_USER_REJECTION_RE.search(raw))


def match_confirm_decision(text: str) -> str | None:
    """Match short voice confirmation decisions ONLY while a pending confirm gate is armed.

    Returns 'approve', 'reject', or None (treat as a new user modification instruction).
    """
    raw = (text or "").strip()
    if not raw or len(raw) > 20:
        return None
    low = raw.lower().rstrip("。.!！?？,，~～")
    if low in _CONFIRM_APPROVE_WORDS:
        return "approve"
    if low in _CONFIRM_REJECT_WORDS:
        return "reject"
    return None
