"""Preflight environment doctor (fast 1s checks + optional PySide6 setup guide).

Checks 5 essentials before starting voice control:
1. Bailian API credentials (DASHSCOPE_API_KEY + DASHSCOPE_WORKSPACE_ID / REALTIME_URL)
2. Screen recording permission (macOS CGPreflightScreenCaptureAccess / Windows mss probe)
3. Accessibility / input control permission (macOS AXIsProcessTrusted / Windows SendInput)
4. Default microphone availability (sounddevice input query)
5. Local OS TTS voice readiness (macOS `say` / Windows PowerShell SAPI)

Silent when everything passes; pops up a clean dark PySide6 guide when a critical item is missing
or when launched explicitly via `python -m fastdive.cli doctor` / HUD right-click menu.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .prefs import DEFAULT_ENV_PATH, save_dotenv_values


@dataclass(frozen=True)
class CheckResult:
    key: str
    title: str
    status: str  # "ok" | "warn" | "error"
    detail: str
    action_label: str = ""
    action_target: str = ""


def _mac_screen_recording_ok() -> bool | None:
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGPreflightScreenCaptureAccess.argtypes = []
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        return bool(cg.CGPreflightScreenCaptureAccess())
    except Exception:
        return None


def _mac_accessibility_ok() -> bool | None:
    if sys.platform != "darwin":
        return None
    try:
        asvc = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        asvc.AXIsProcessTrusted.argtypes = []
        asvc.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(asvc.AXIsProcessTrusted())
    except Exception:
        return None


def open_system_privacy_pane(kind: str) -> bool:
    """Open the corresponding OS privacy settings page directly."""
    try:
        if sys.platform == "darwin":
            urls = {
                "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
                "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
                "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
            }
            target = urls.get(kind)
            if target:
                subprocess.Popen(["open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
        elif sys.platform == "win32":
            import os

            urls = {
                "microphone": "ms-settings:privacy-microphone",
                "screen": "ms-settings:privacy",
                "accessibility": "ms-settings:easeofaccess",
            }
            target = urls.get(kind)
            if target:
                os.startfile(target)  # type: ignore[attr-defined]
                return True
    except Exception:
        pass
    return False


def run_preflight_checks(cfg: Config) -> list[CheckResult]:
    """Run all 5 lightweight environment checks (<200ms total, never triggers blocking prompts)."""
    results: list[CheckResult] = []

    # 1. Bailian API credentials
    try:
        cfg.validate()
        ws = cfg.workspace_id or "自定义 WSS"
        results.append(CheckResult("credentials", "百炼 API 凭证", "ok", f"已配置 ({ws})"))
    except Exception as exc:
        results.append(CheckResult("credentials", "百炼 API 凭证", "error", str(exc)))

    # 2. Screen recording permission / mss capture
    if sys.platform == "darwin":
        ok_scr = _mac_screen_recording_ok()
        if ok_scr is True:
            results.append(CheckResult("screen", "屏幕录制权限", "ok", "已授权"))
        elif ok_scr is False:
            results.append(
                CheckResult(
                    "screen",
                    "屏幕录制权限",
                    "error",
                    "未授权（请为当前终端/Python 勾选屏幕录制并重启终端）",
                    action_label="打开系统设置",
                    action_target="screen",
                )
            )
        else:
            results.append(CheckResult("screen", "屏幕录制权限", "warn", "无法检测，请确保已授权"))
    else:
        try:
            import mss

            with mss.mss() as sct:
                cnt = max(1, len(sct.monitors) - 1)
            results.append(CheckResult("screen", "屏幕采集 (mss)", "ok", f"正常（检测到 {cnt} 块显示器）"))
        except Exception as exc:
            results.append(CheckResult("screen", "屏幕采集 (mss)", "error", f"采集失败: {exc}"))

    # 3. Accessibility / input control
    if sys.platform == "darwin":
        ok_ax = _mac_accessibility_ok()
        if ok_ax is True:
            results.append(CheckResult("accessibility", "辅助功能权限", "ok", "已授权"))
        elif ok_ax is False:
            results.append(
                CheckResult(
                    "accessibility",
                    "辅助功能权限",
                    "error",
                    "未授权（键鼠操控与全局热键需要辅助功能权限）",
                    action_label="打开系统设置",
                    action_target="accessibility",
                )
            )
        else:
            results.append(CheckResult("accessibility", "辅助功能权限", "warn", "无法检测，请确保已授权"))
    else:
        results.append(CheckResult("accessibility", "键鼠控制 (Win32)", "ok", "就绪（操控管理员软件需管理员终端）"))

    # 4. Microphone input
    try:
        import sounddevice as sd

        info = sd.query_devices(kind="input")
        name = str(info.get("name") or "默认麦克风")
        rate = int(round(float(info.get("default_samplerate") or 16000)))
        results.append(CheckResult("microphone", "麦克风输入", "ok", f"{name} ({rate}Hz)"))
    except Exception as exc:
        results.append(
            CheckResult(
                "microphone",
                "麦克风输入",
                "error",
                f"未检测到可用麦克风: {exc}",
                action_label="打开麦克风设置",
                action_target="microphone",
            )
        )

    # 5. Local OS TTS
    if sys.platform == "darwin":
        if shutil.which("say"):
            results.append(CheckResult("tts", "本地语音播报", "ok", "macOS 原生 say 就绪（零费用）"))
        else:
            results.append(CheckResult("tts", "本地语音播报", "warn", "未找到 say，可切至云端语音"))
    elif sys.platform == "win32":
        if shutil.which("powershell"):
            results.append(CheckResult("tts", "本地语音播报", "ok", "Windows SAPI 就绪（零费用）"))
        else:
            results.append(CheckResult("tts", "本地语音播报", "warn", "未找到 PowerShell，可切至云端语音"))
    else:
        results.append(CheckResult("tts", "本地语音播报", "warn", "当前平台建议使用云端语音"))

    return results


def has_critical_issues(results: list[CheckResult]) -> bool:
    return any(r.status == "error" for r in results)


def format_doctor_report(results: list[CheckResult]) -> str:
    icons = {"ok": "✓", "warn": "!", "error": "✗"}
    lines = ["FastDive 启动环境体检报告："]
    for r in results:
        lines.append(f"  [{icons.get(r.status, '?')}] {r.title:<10} : {r.detail}")
    if has_critical_issues(results):
        lines.append("提示：存在未通过项，请按上述指引补齐后再开始语音操控。")
    else:
        lines.append("全部检查通过，可以流畅使用 FastDive！")
    return "\n".join(lines)


def show_doctor_dialog(*, root_dir: Path | None = None, allow_continue: bool = True) -> bool:
    """Show sleek dark PySide6 Preflight Doctor & quick .env setup dialog.

    Returns True if user chooses to continue / all checks pass, False if cancelled.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import (
        QApplication,
        QDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
    )

    env_path = (root_dir / ".env") if root_dir is not None else DEFAULT_ENV_PATH
    own_app = QApplication.instance() is None
    app = QApplication(sys.argv[:1]) if own_app else QApplication.instance()
    assert app is not None

    font_family = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"

    dlg = QDialog()
    dlg.setWindowTitle("FastDive 环境体检与快速配置")
    dlg.setFixedWidth(520)
    dlg.setStyleSheet(
        f"""
        QDialog {{
            background-color: #0B1018;
            color: #F8FAFC;
            font-family: "{font_family}";
        }}
        QLabel {{
            color: #E2E8F0;
            background: transparent;
        }}
        QFrame#Card {{
            background-color: #111827;
            border: 1px solid #1E293B;
            border-radius: 10px;
        }}
        QLineEdit {{
            background-color: #0F172A;
            color: #F8FAFC;
            border: 1px solid #334155;
            border-radius: 6px;
            padding: 6px 10px;
            font-size: 12px;
        }}
        QLineEdit:focus {{
            border-color: #34D399;
        }}
        QPushButton {{
            background-color: #1E293B;
            color: #E2E8F0;
            border: 1px solid #334155;
            border-radius: 7px;
            padding: 6px 12px;
            font-size: 12px;
        }}
        QPushButton:hover {{
            background-color: #334155;
        }}
        QPushButton#Primary {{
            background-color: #059669;
            border-color: #10B981;
            color: #FFFFFF;
            font-weight: bold;
        }}
        QPushButton#Primary:hover {{
            background-color: #10B981;
        }}
        QPushButton#WarnBtn {{
            background-color: #451A03;
            border-color: #B45309;
            color: #FDE68A;
        }}
        QPushButton#WarnBtn:hover {{
            background-color: #78350F;
        }}
        """
    )

    root_layout = QVBoxLayout(dlg)
    root_layout.setContentsMargins(20, 18, 20, 18)
    root_layout.setSpacing(12)

    title_lbl = QLabel("FastDive 启动环境体检")
    title_lbl.setFont(QFont(font_family, 15, QFont.Weight.Bold))
    sub_lbl = QLabel("自动检测百炼凭证、系统权限、麦克风与本地语音，绿色即就绪。")
    sub_lbl.setStyleSheet("color: #94A3B8; font-size: 12px;")
    root_layout.addWidget(title_lbl)
    root_layout.addWidget(sub_lbl)

    checks_container = QVBoxLayout()
    checks_container.setSpacing(8)
    root_layout.addLayout(checks_container)

    # Quick .env credential card
    env_card = QFrame()
    env_card.setObjectName("Card")
    env_lay = QVBoxLayout(env_card)
    env_lay.setContentsMargins(12, 10, 12, 10)
    env_lay.setSpacing(8)
    env_title = QLabel("百炼凭证快速写入（保存到 .env）")
    env_title.setStyleSheet("font-weight: bold; font-size: 12px; color: #CBD5E1;")
    env_lay.addWidget(env_title)

    cfg0 = Config.load(root=root_dir)
    key_input = QLineEdit()
    key_input.setPlaceholderText("DASHSCOPE_API_KEY (sk-...)")
    key_input.setEchoMode(QLineEdit.EchoMode.Password)
    if cfg0.api_key:
        key_input.setText(cfg0.api_key)

    ws_input = QLineEdit()
    ws_input.setPlaceholderText("DASHSCOPE_WORKSPACE_ID (例如 llm-xxxx)")
    if cfg0.workspace_id:
        ws_input.setText(cfg0.workspace_id)

    save_row = QHBoxLayout()
    save_hint = QLabel("")
    save_hint.setStyleSheet("color: #34D399; font-size: 11px;")
    save_btn = QPushButton("保存到 .env 并重检")
    save_row.addWidget(save_hint, 1)
    save_row.addWidget(save_btn)

    env_lay.addWidget(key_input)
    env_lay.addWidget(ws_input)
    env_lay.addLayout(save_row)
    root_layout.addWidget(env_card)

    # Bottom action bar
    btn_row = QHBoxLayout()
    recheck_btn = QPushButton("重新检测")
    close_btn = QPushButton("退出" if allow_continue else "关闭")
    continue_btn = QPushButton("继续启动 FastDive")
    continue_btn.setObjectName("Primary")
    btn_row.addWidget(recheck_btn)
    btn_row.addStretch(1)
    btn_row.addWidget(close_btn)
    if allow_continue:
        btn_row.addWidget(continue_btn)
    root_layout.addLayout(btn_row)

    result_box = {"ok": False}

    def render_checks() -> None:
        while checks_container.count():
            item = checks_container.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        cfg_now = Config.load(root=root_dir)
        results = run_preflight_checks(cfg_now)
        colors = {"ok": "#34D399", "warn": "#FBBF24", "error": "#F87171"}
        badges = {"ok": "✓", "warn": "!", "error": "✗"}
        for r in results:
            card = QFrame()
            card.setObjectName("Card")
            row = QHBoxLayout(card)
            row.setContentsMargins(12, 8, 12, 8)
            row.setSpacing(10)

            badge = QLabel(badges.get(r.status, "?"))
            badge.setFixedWidth(18)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setStyleSheet(f"color: {colors.get(r.status, '#94A3B8')}; font-weight: bold; font-size: 14px;")
            row.addWidget(badge)

            col_box = QVBoxLayout()
            col_box.setSpacing(2)
            t_lbl = QLabel(r.title)
            t_lbl.setStyleSheet("font-weight: bold; font-size: 12px; color: #F8FAFC;")
            d_lbl = QLabel(r.detail)
            d_lbl.setWordWrap(True)
            d_lbl.setStyleSheet("font-size: 11px; color: #94A3B8;")
            col_box.addWidget(t_lbl)
            col_box.addWidget(d_lbl)
            row.addLayout(col_box, 1)

            if r.action_label and r.action_target:
                act_btn = QPushButton(r.action_label)
                act_btn.setObjectName("WarnBtn")
                act_btn.clicked.connect(lambda _c=False, tgt=r.action_target: open_system_privacy_pane(tgt))
                row.addWidget(act_btn)
            checks_container.addWidget(card)

        env_card.setVisible(any(r.key == "credentials" and r.status != "ok" for r in results) or not allow_continue)
        dlg.adjustSize()

    def on_save_env() -> None:
        updates: dict[str, str] = {}
        if key_input.text().strip():
            updates["DASHSCOPE_API_KEY"] = key_input.text().strip()
        if ws_input.text().strip():
            updates["DASHSCOPE_WORKSPACE_ID"] = ws_input.text().strip()
        if not updates:
            save_hint.setStyleSheet("color: #F87171; font-size: 11px;")
            save_hint.setText("请至少填写 API Key 或 Workspace ID")
            return
        save_dotenv_values(updates, env_path=env_path)
        save_hint.setStyleSheet("color: #34D399; font-size: 11px;")
        save_hint.setText(f"已保存至 {env_path.name}")
        render_checks()

    def on_continue() -> None:
        result_box["ok"] = True
        dlg.accept()

    save_btn.clicked.connect(on_save_env)
    recheck_btn.clicked.connect(render_checks)
    close_btn.clicked.connect(dlg.reject)
    continue_btn.clicked.connect(on_continue)

    render_checks()
    dlg.exec()
    return result_box["ok"]


if __name__ == "__main__":
    show_doctor_dialog(allow_continue=False)
