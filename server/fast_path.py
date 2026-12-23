"""Ultra-low-latency (<0.2ms) deterministic Fast-Path router & ASR noise/echo filter.

Strictly whitelists unambiguous, short, self-contained voice commands so high-frequency
actions bypass the VLM completely (~55ms PTT / ~180ms free-voice).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Pure filler / single-syllable noise utterances that should never wake Qwen4
_NOISE_ONLY_RE = re.compile(
    r"^[\s\.,!?。，！？、…~～\-—]*(?:嗯+|啊+|呃+|哦+|诶+|哎+|噢+|嘿+|哈+|呵+|喂+|嘛|呢|呀|吧|uh+|um+|ah+|oh+|hm+)[\s\.,!?。，！？、…~～\-—]*$",
    re.I,
)

# Punctuation/whitespace normalizer for strict command matching
_STRIP_RE = re.compile(r"[\s\.,!?。，！？、~～\"'“”‘’`]+")

# Explicit cancellation / stop phrases
_STOP_PHRASES = frozenset(
    {
        "停下",
        "停一下",
        "别动",
        "别动了",
        "停止",
        "算了",
        "不用了",
        "取消",
        "取消任务",
        "暂停",
        "stop",
        "cancel",
    }
)

# Scroll commands -> DSL
_SCROLL_MAP: dict[str, str] = {
    "往下滑": "s 500 500 5",
    "向下滑": "s 500 500 5",
    "往下翻": "s 500 500 5",
    "向下翻": "s 500 500 5",
    "往下滚": "s 500 500 5",
    "下滑": "s 500 500 5",
    "向下滚动": "s 500 500 5",
    "往下滚动": "s 500 500 5",
    "再往下滑": "s 500 500 5",
    "再滑一点": "s 500 500 2",
    "往下滑一点": "s 500 500 2",
    "稍微往下滑": "s 500 500 2",
    "往上滑": "s 500 500 -5",
    "向上滑": "s 500 500 -5",
    "往上翻": "s 500 500 -5",
    "向上翻": "s 500 500 -5",
    "往上滚": "s 500 500 -5",
    "上滑": "s 500 500 -5",
    "向上滚动": "s 500 500 -5",
    "往上滚动": "s 500 500 -5",
    "往上滑一点": "s 500 500 -2",
    "稍微往上滑": "s 500 500 -2",
    "滑到底部": "k end",
    "滚到底部": "k end",
    "回到顶部": "k home",
    "滑到顶部": "k home",
    "滚到顶部": "k home",
}

# OS-agnostic shortcut commands (formatted with {mod} -> cmd on darwin, ctrl on win32)
_KEY_MAP: dict[str, str] = {
    "复制": "k {mod}+c",
    "复制一下": "k {mod}+c",
    "拷贝": "k {mod}+c",
    "粘贴": "k {mod}+v",
    "粘贴一下": "k {mod}+v",
    "剪切": "k {mod}+x",
    "撤销": "k {mod}+z",
    "撤回": "k {mod}+z",
    "重做": "k {mod}+shift+z",
    "全选": "k {mod}+a",
    "保存": "k {mod}+s",
    "保存一下": "k {mod}+s",
    "刷新": "k {mod}+r",
    "刷新页面": "k {mod}+r",
    "关闭标签页": "k {mod}+w",
    "关掉标签页": "k {mod}+w",
    "关闭当前标签页": "k {mod}+w",
    "关闭这个页面": "k {mod}+w",
    "关掉这个页面": "k {mod}+w",
    "关闭当前页面": "k {mod}+w",
    "关掉当前页面": "k {mod}+w",
    "关闭页面": "k {mod}+w",
    "关掉页面": "k {mod}+w",
    "关闭此页": "k {mod}+w",
    "再关闭这个页面": "k {mod}+w",
    "再关掉这个页面": "k {mod}+w",
    "再关一个": "k {mod}+w",
    "再关一个页面": "k {mod}+w",
    "关闭一个页面": "k {mod}+w",
    "关掉一个页面": "k {mod}+w",
    "关闭网页": "k {mod}+w",
    "关掉网页": "k {mod}+w",
    "恢复标签页": "k {mod}+shift+t",
    "重新打开标签页": "k {mod}+shift+t",
    "新建标签页": "k {mod}+t",
    "新开标签页": "k {mod}+t",
    "切回去": "k {switch_mod}+tab",
    "切换窗口": "k {switch_mod}+tab",
    "切回上一个窗口": "k {switch_mod}+tab",
    "回车": "k enter",
    "按回车": "k enter",
    "按esc": "k esc",
    "退出全屏": "k esc",
    "放大一点": "k {mod}+equal",
    "缩小一点": "k {mod}+minus",
}

# Monitor switch commands
_MONITOR_MAP: dict[str, str] = {
    "切到一号屏": "scr 1",
    "切换到一号屏": "scr 1",
    "切到1号屏": "scr 1",
    "切换到1号屏": "scr 1",
    "切到主屏": "scr primary",
    "切到二号屏": "scr 2",
    "切换到二号屏": "scr 2",
    "切到2号屏": "scr 2",
    "切换到2号屏": "scr 2",
    "切到副屏": "scr secondary",
    "下一块屏": "scr next",
    "切换屏幕": "scr next",
    "换一块屏": "scr next",
    "切到左屏": "scr left",
    "切到右屏": "scr right",
}

# Explicit unambiguous app launch map (spoken alias -> target name by OS)
_APP_LAUNCH_MAP: dict[str, tuple[str, str]] = {
    # alias: (macOS app name, Windows app name)
    "微信": ("WeChat", "WeChat"),
    "wechat": ("WeChat", "WeChat"),
    "计算器": ("Calculator", "calc"),
    "备忘录": ("Notes", "notepad"),
    "记事本": ("TextEdit", "notepad"),
    "终端": ("Terminal", "wt"),
    "浏览器": ("Google Chrome", "chrome"),
    "chrome": ("Google Chrome", "chrome"),
    "谷歌浏览器": ("Google Chrome", "chrome"),
    "safari": ("Safari", "msedge"),
    "safari浏览器": ("Safari", "msedge"),
    "edge": ("Microsoft Edge", "msedge"),
    "设置": ("System Settings", "ms-settings:"),
    "系统设置": ("System Settings", "ms-settings:"),
    "访达": ("Finder", "explorer"),
    "finder": ("Finder", "explorer"),
    "资源管理器": ("Finder", "explorer"),
    "vscode": ("Visual Studio Code", "code"),
    "日历": ("Calendar", "outlookcal:"),
    "邮件": ("Mail", "outlookmail:"),
    "飞书": ("Feishu", "Feishu"),
    "钉钉": ("DingTalk", "DingTalk"),
    "excel": ("Microsoft Excel", "excel"),
    "表格": ("Microsoft Excel", "excel"),
    "word": ("Microsoft Word", "winword"),
    "ppt": ("Microsoft PowerPoint", "powerpnt"),
    "powerpoint": ("Microsoft PowerPoint", "powerpnt"),
    "wps": ("wpsoffice", "wps"),
    "notion": ("Notion", "Notion"),
}

_OPEN_APP_RE = re.compile(r"^(?:帮我|请)?(?:打开|启动)([A-Za-z0-9\u4e00-\u9fff]+)$", re.I)


@dataclass(frozen=True)
class FastPathHit:
    dsl: str
    rule: str
    is_stop: bool = False


def normalize_utterance(text: str) -> str:
    return _STRIP_RE.sub("", (text or "").strip()).lower()


def is_ignorable_transcript(
    text: str,
    *,
    recent_tts_text: str = "",
) -> tuple[bool, str]:
    """Return (should_ignore, reason) for empty, noise-only, or TTS-echo transcripts."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True, "empty"
    if _NOISE_ONLY_RE.match(cleaned):
        return True, "filler_noise"
    norm = normalize_utterance(cleaned)
    if not norm:
        return True, "punctuation_only"
    # Echo check against recent LocalSpeaker output
    if recent_tts_text:
        tts_norm = normalize_utterance(recent_tts_text)
        if tts_norm and len(norm) >= 3 and (norm in tts_norm or tts_norm in norm):
            # High overlap ratio confirms speaker bleed-through into mic
            overlap = min(len(norm), len(tts_norm)) / max(len(norm), len(tts_norm))
            if overlap >= 0.65:
                return True, "tts_echo"
    return False, ""


def is_stop_utterance(text: str) -> bool:
    norm = normalize_utterance(text)
    return norm in _STOP_PHRASES


def match_fast_path(
    text: str,
    *,
    os_name: str = "darwin",
    allow_fast_path: bool = True,
) -> FastPathHit | None:
    """Match unambiguous deterministic short commands in <0.2ms."""
    if not allow_fast_path:
        return None
    norm = normalize_utterance(text)
    if not norm or len(norm) > 14:
        return None

    if norm in _STOP_PHRASES:
        return FastPathHit(dsl='stop "已停止"\n', rule="stop", is_stop=True)

    # Strip polite prefix only for exact short commands
    core = norm
    for pfx in ("帮我", "请帮我", "请你", "请", "给我"):
        if core.startswith(pfx) and len(core) > len(pfx) + 1:
            core = core[len(pfx) :]
            break

    if core in _SCROLL_MAP:
        return FastPathHit(dsl=_SCROLL_MAP[core] + "\ndone\n", rule=f"scroll:{core}")

    if core in _MONITOR_MAP:
        return FastPathHit(dsl=_MONITOR_MAP[core] + "\ndone\n", rule=f"monitor:{core}")

    mod = "cmd" if os_name == "darwin" else "ctrl"
    switch_mod = "cmd" if os_name == "darwin" else "alt"
    if core in _KEY_MAP:
        cmd = _KEY_MAP[core].format(mod=mod, switch_mod=switch_mod)
        return FastPathHit(dsl=cmd + "\ndone\n", rule=f"key:{core}")

    m = _OPEN_APP_RE.match(norm)
    if m:
        alias = m.group(1).lower()
        target_pair = _APP_LAUNCH_MAP.get(alias)
        if target_pair:
            app_name = target_pair[0] if os_name == "darwin" else target_pair[1]
            return FastPathHit(dsl=f'o "{app_name}"\ndone\n', rule=f"open:{alias}")

    return None
