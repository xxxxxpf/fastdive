"""Ultra-compact streaming line DSL, L0 zero-model instant router, and safety checks.

Action DSL (3-6 tokens per line, coordinates normalized to 0..1000):
    c X Y             left click at normalized coords
    dc X Y            double click
    rc X Y            right click
    m X Y             move pointer
    d X1 Y1 X2 Y2     drag
    s X Y DY          scroll at X,Y by DY steps (>0 down, <0 up)
    z X Y             3x local zoom-in around X,Y (returns global-coordinate zoomed view)
    t "text"          type single-line literal text
    p "text"          clipboard paste (fast O(1) for long text or multi-row TSV with \t and \n)
    k ctrl+c          press key or shortcut chord
    o "app_or_url"    open local app or http(s) URL directly
    w 200             wait ms (max 2000)
    say "reply"       show short message without ending
    confirm <act> "q" pause before an irreversible commit and ask user to approve/reject
    done "summary"    task finished (with visible evidence)
    ask "question"    pause and ask user (missing info or risky confirmation)
    stop "reason"     abort task
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from typing import Any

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
    }
)

DANGEROUS_TEXT_RE = re.compile(
    r"(rm\s+-rf|format\s+[a-z]:|del\s+/s|shutdown\s+/|powershell\s+-enc)", re.I
)

TERMINAL_OPS = frozenset({"done", "ask", "stop"})
POINTER_OPS = frozenset({"c", "dc", "rc", "m", "d", "s"})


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
    """Return True if buf begins a `p "..."` / `paste "..."` whose closing quote hasn't arrived yet."""
    s = buf.lstrip()
    s = re.sub(r"^(?:[-*•>]\s+|\d+[.)]\s+)", "", s).lstrip()
    m = re.match(r"^(?:p|paste)\s+\"", s, re.I)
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
        "type": "t",
        "paste": "p",
        "key": "k",
        "press": "k",
        "open": "o",
        "wait": "w",
        "finish": "done",
        "clarify": "ask",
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
            chord = _unquote(rest).lower().replace(" ", "")
            if not chord:
                return None
            return Action("k", {"keys": chord}, line)

        if op == "o":
            app = _unquote(rest).strip()
            if not app or len(app) > 80:
                return None
            return Action("o", {"app": app}, line)

        if op == "w":
            nums = re.findall(r"\d+", rest)
            ms = int(nums[0]) if nums else 200
            return Action("w", {"ms": max(20, min(2000, ms))}, line)

        if op in ("say", "done", "ask", "stop"):
            return Action(op, {"text": _first_quoted(rest)}, line)

        if op == "confirm":
            return _parse_confirm(rest, line)
    except ValueError:
        return None
    return None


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
            # If a multi-line `p "..."` just closed, split at the newline AFTER the closing quote.
            s_lead = re.sub(r"^(?:[-*•>]\s+|\d+[.)]\s+)", "", self._buf.lstrip()).lstrip()
            if re.match(r"^(?:p|paste)\s+\"", s_lead, re.I):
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
            act = self._consume(line)
            if act:
                actions.append(act)
                if self.halted:
                    break
        return actions

    def flush(self) -> list[Action]:
        if self.halted or not self._buf.strip():
            self._buf = ""
            return []
        line = self._buf
        self._buf = ""
        act = self._consume(line)
        return [act] if act else []

    def _consume(self, line: str) -> Action | None:
        act = parse_line(line)
        if not act:
            return None
        self.emitted += 1
        if act.is_terminal or act.op == "confirm" or self.emitted >= self.max_actions:
            self.halted = True
        return act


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
    return None


def confirm_required(action: Action) -> str | None:
    """Return a confirmation prompt if an unwrapped action is a deterministic destructive shortcut."""
    if action.op != "k":
        return None
    chord = action.args.get("keys", "").lower()
    if chord not in CONFIRM_REQUIRED_CHORDS:
        return None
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


def match_instant(text: str, platform: str | None = None) -> list[Action] | None:
    """L0 zero-model instant router (<1ms) for unambiguous high-frequency commands."""
    raw = (text or "").strip()
    if not raw or len(raw) > 40:
        return None
    low = raw.lower().rstrip("。.!！?？")
    # Multi-step sentences always go to the model
    if any(sep in low for sep in ("然后", "接着", "并且", "再", " and ", " then ", "，", ",")):
        return None

    is_mac = (platform or sys.platform) == "darwin"
    mod = "cmd" if is_mac else "ctrl"

    if low in ("停", "停下", "停止", "别动", "取消", "stop", "cancel"):
        return [Action("stop", {"text": "用户要求停止"}, "stop")]
    if low in ("撤销", "撤回", "undo"):
        return [Action("k", {"keys": f"{mod}+z"}, f"k {mod}+z")]
    if low in ("复制", "copy"):
        return [Action("k", {"keys": f"{mod}+c"}, f"k {mod}+c")]
    if low in ("粘贴", "paste"):
        return [Action("k", {"keys": f"{mod}+v"}, f"k {mod}+v")]
    if low in ("全选", "select all"):
        return [Action("k", {"keys": f"{mod}+a"}, f"k {mod}+a")]
    if low in ("刷新", "刷新页面", "reload", "refresh"):
        return [Action("k", {"keys": f"{mod}+r"}, f"k {mod}+r")]
    if low in ("新标签", "新建标签页", "new tab"):
        return [Action("k", {"keys": f"{mod}+t"}, f"k {mod}+t")]
    if low in ("下一个标签", "切到下一个标签", "next tab"):
        return [Action("k", {"keys": "ctrl+tab"}, "k ctrl+tab")]
    if low in ("上一个标签", "previous tab", "prev tab"):
        return [Action("k", {"keys": "ctrl+shift+tab"}, "k ctrl+shift+tab")]
    if low in ("返回", "后退", "go back", "back"):
        chord = "cmd+[" if is_mac else "alt+left"
        return [Action("k", {"keys": chord}, f"k {chord}")]
    if low in ("前进", "go forward", "forward"):
        chord = "cmd+]" if is_mac else "alt+right"
        return [Action("k", {"keys": chord}, f"k {chord}")]
    if low in (
        "往下滚", "向下滚", "向下滚动", "下滑", "往下滑", "向下滑", "向下滑动", "往下滑动",
        "scroll down", "page down",
    ):
        return [Action("s", {"x": 500, "y": 500, "dy": 5}, "s 500 500 5")]
    if low in (
        "下滑一点", "往下滑一点", "向下滑一点", "往下滚一点", "向下滚一点", "稍微往下滑", "稍微向下滑",
    ):
        return [Action("s", {"x": 500, "y": 500, "dy": 2}, "s 500 500 2")]
    if low in (
        "往上滚", "向上滚", "向上滚动", "上滑", "往上滑", "向上滑", "向上滑动", "往上滑动",
        "scroll up", "page up",
    ):
        return [Action("s", {"x": 500, "y": 500, "dy": -5}, "s 500 500 -5")]
    if low in (
        "上滑一点", "往上滑一点", "向上滑一点", "往上滚一点", "向上滚一点", "稍微往上滑", "稍微向上滑",
    ):
        return [Action("s", {"x": 500, "y": 500, "dy": -2}, "s 500 500 -2")]
    return None
