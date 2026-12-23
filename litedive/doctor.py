"""Preflight environment doctor (fast 1s checks + optional PySide6 setup guide).

Checks essentials before starting voice control:
1. Realtime API credentials (LITEDIVE_REALTIME_URL + LITEDIVE_REALTIME_API_KEY / MODEL)
2. Independent LLM co-processor configuration (optional: LITEDIVE_LLM_BASE_URL / API_KEY / MODEL)
3. Screen recording permission / native GPU capture (macOS ScreenCaptureKit / Windows DXGI dxcam)
4. Accessibility / input control permission (macOS AXIsProcessTrusted / Windows SendInput)
5. Default microphone availability (sounddevice input query)
6. Local OS TTS voice readiness (macOS `say` / Windows PowerShell SAPI)

Silent when everything passes; pops up a clean dark PySide6 guide when a critical item is missing
or when launched explicitly via `python -m litedive doctor` / HUD right-click menu.
"""

from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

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
    """Run all lightweight environment checks (<200ms total, never triggers blocking prompts)."""
    results: list[CheckResult] = []

    # 1. GPU Gateway endpoint & API Key
    try:
        cfg.validate()
        host = urlsplit(cfg.endpoint).netloc or cfg.local_url
        if not cfg.local_api_key:
            results.append(
                CheckResult(
                    "credentials",
                    "GPU 网关与 API Key",
                    "error",
                    f"网关已填 ({host})，但缺少专属 API Key（请在下方填入管理员发放的 LITEDIVE_API_KEY）",
                )
            )
        else:
            masked = (
                f"{cfg.local_api_key[:6]}...{cfg.local_api_key[-4:]}"
                if len(cfg.local_api_key) > 12
                else "***"
            )
            results.append(CheckResult("credentials", "GPU 网关与 API Key", "ok", f"已配置 ({host} · {masked})"))
    except Exception as exc:
        results.append(CheckResult("credentials", "GPU 网关与 API Key", "error", str(exc)))

    # 2. Slow-brain writing/coding engine (auto-wired to the same gateway)
    if not cfg.llm_enabled:
        results.append(CheckResult("llm", "流式写作/代码引擎", "warn", "已关闭"))
    elif cfg.llm_config.is_configured:
        llm_host = urlsplit(cfg.llm_endpoint).netloc or "本地网关"
        results.append(CheckResult("llm", "流式写作/代码引擎", "ok", f"已就绪 ({llm_host} · {cfg.llm_model})"))
    else:
        results.append(CheckResult("llm", "流式写作/代码引擎", "warn", "未配置网关地址"))

    # 3. Screen recording permission & native capture backend
    if sys.platform == "darwin":
        ok_scr = _mac_screen_recording_ok()
        sck_ok = True
        sck_err = ""
        try:
            import ScreenCaptureKit  # noqa: F401
        except Exception as exc:
            sck_ok = False
            sck_err = str(exc)
        if ok_scr is False:
            results.append(
                CheckResult(
                    "screen",
                    "屏幕录制权限 (ScreenCaptureKit)",
                    "error",
                    "未授权（请为当前终端/Python 勾选屏幕录制并重启终端）",
                    action_label="打开系统设置",
                    action_target="screen",
                )
            )
        elif not sck_ok:
            results.append(
                CheckResult(
                    "screen",
                    "屏幕采集 (ScreenCaptureKit)",
                    "error",
                    f"缺少依赖 pyobjc-framework-ScreenCaptureKit ({sck_err})，请运行 pip install -r requirements.txt",
                )
            )
        elif ok_scr is True:
            results.append(CheckResult("screen", "屏幕采集 (ScreenCaptureKit)", "ok", "已授权且就绪"))
        else:
            results.append(CheckResult("screen", "屏幕采集 (ScreenCaptureKit)", "warn", "无法检测权限，请确保已授权"))
    else:
        try:
            from .screen import NativeScreen

            scr = NativeScreen()
            try:
                cnt = scr.monitor_count()
            finally:
                scr.close()
            results.append(
                CheckResult("screen", f"屏幕采集 ({scr.backend_name})", "ok", f"正常（检测到 {cnt} 块显示器）")
            )
        except Exception as exc:
            results.append(CheckResult("screen", "屏幕采集 (DXGI / dxcam)", "error", f"采集失败: {exc}"))

    # 4. Accessibility / input control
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

    # 5. Microphone input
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

    # 6. Local OS TTS
    if sys.platform == "darwin":
        if shutil.which("say"):
            results.append(CheckResult("tts", "语音播报", "ok", "macOS 原生 say 就绪"))
        else:
            results.append(CheckResult("tts", "语音播报", "warn", "未找到系统 say，可在控制台关闭语音播报"))
    elif sys.platform == "win32":
        if shutil.which("powershell"):
            results.append(CheckResult("tts", "语音播报", "ok", "Windows 原生 SAPI 就绪"))
        else:
            results.append(CheckResult("tts", "语音播报", "warn", "未找到 PowerShell，可在控制台关闭语音播报"))
    else:
        results.append(CheckResult("tts", "语音播报", "warn", "当前平台无原生 TTS，可在控制台关闭语音播报"))

    return results


def has_critical_issues(results: list[CheckResult]) -> bool:
    return any(r.status == "error" for r in results)


def format_doctor_report(results: list[CheckResult]) -> str:
    icons = {"ok": "✓", "warn": "!", "error": "✗"}
    lines = ["LiteDive 启动环境体检报告："]
    for r in results:
        lines.append(f"  [{icons.get(r.status, '?')}] {r.title:<12} : {r.detail}")
    if has_critical_issues(results):
        lines.append("提示：存在未通过项，请按上述指引补齐后再开始语音操控。")
    else:
        lines.append("全部关键检查通过，可以流畅使用 LiteDive！")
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
    dlg.setWindowTitle("LiteDive 环境体检与快速配置")
    dlg.setFixedWidth(540)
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

    title_lbl = QLabel("LiteDive 启动环境体检")
    title_lbl.setFont(QFont(font_family, 15, QFont.Weight.Bold))
    sub_lbl = QLabel("自动检测 GPU 网关地址、系统权限、麦克风与语音播报，绿色即就绪。")
    sub_lbl.setStyleSheet("color: #94A3B8; font-size: 12px;")
    root_layout.addWidget(title_lbl)
    root_layout.addWidget(sub_lbl)

    checks_container = QVBoxLayout()
    checks_container.setSpacing(8)
    root_layout.addLayout(checks_container)

    # Quick .env gateway & API Key setup card
    env_card = QFrame()
    env_card.setObjectName("Card")
    env_lay = QVBoxLayout(env_card)
    env_lay.setContentsMargins(12, 10, 12, 10)
    env_lay.setSpacing(8)
    env_title = QLabel(f"网关与专属 API Key 配置（保存至 {env_path}）")
    env_title.setStyleSheet("font-weight: bold; font-size: 12px; color: #CBD5E1;")
    env_title.setWordWrap(True)
    env_lay.addWidget(env_title)

    cfg0 = Config.load(root=root_dir)

    local_url_input = QLineEdit()
    local_url_input.setPlaceholderText("LITEDIVE_LOCAL_URL（例如 https://your-gateway:8443）")
    if cfg0.local_url:
        local_url_input.setText(cfg0.local_url)

    key_row = QHBoxLayout()
    key_row.setSpacing(6)
    local_key_input = QLineEdit()
    local_key_input.setPlaceholderText("LITEDIVE_API_KEY（管理员在 /admin 看板发放的 ldk_... 密钥）")
    local_key_input.setEchoMode(QLineEdit.EchoMode.Password)
    if cfg0.local_api_key:
        local_key_input.setText(cfg0.local_api_key)
    eye_btn = QPushButton("显示")
    eye_btn.setFixedWidth(52)

    def _toggle_key_vis() -> None:
        if local_key_input.echoMode() == QLineEdit.EchoMode.Password:
            local_key_input.setEchoMode(QLineEdit.EchoMode.Normal)
            eye_btn.setText("隐藏")
        else:
            local_key_input.setEchoMode(QLineEdit.EchoMode.Password)
            eye_btn.setText("显示")

    eye_btn.clicked.connect(_toggle_key_vis)
    key_row.addWidget(local_key_input, 1)
    key_row.addWidget(eye_btn)

    save_row = QHBoxLayout()
    save_hint = QLabel("")
    save_hint.setStyleSheet("color: #34D399; font-size: 11px;")
    save_btn = QPushButton("保存配置并重检")
    save_row.addWidget(save_hint, 1)
    save_row.addWidget(save_btn)

    env_lay.addWidget(local_url_input)
    env_lay.addLayout(key_row)
    env_lay.addLayout(save_row)
    root_layout.addWidget(env_card)

    # Bottom action bar
    btn_row = QHBoxLayout()
    recheck_btn = QPushButton("重新检测")
    close_btn = QPushButton("退出" if allow_continue else "关闭")
    continue_btn = QPushButton("继续启动 LiteDive")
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
        url_val = local_url_input.text().strip()
        key_val = local_key_input.text().strip()
        updates: dict[str, str] = {}
        if url_val:
            updates["LITEDIVE_LOCAL_URL"] = url_val
        if key_val:
            updates["LITEDIVE_API_KEY"] = key_val
        if not updates:
            save_hint.setStyleSheet("color: #F87171; font-size: 11px;")
            save_hint.setText("请填写网关地址和专属 API Key")
            return
        save_dotenv_values(updates, env_path=env_path)
        save_hint.setStyleSheet("color: #34D399; font-size: 11px;")
        save_hint.setText(f"已保存至 {env_path}")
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
