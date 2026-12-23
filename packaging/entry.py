"""Standalone PyInstaller entrypoint for LiteDive desktop app (.app / .exe)."""

from __future__ import annotations

import multiprocessing
import os
import sys
import traceback


def _configure_frozen_tls() -> None:
    """Ensure wss:// and https:// find bundled CA certs on any macOS/Windows machine."""
    try:
        import certifi

        ca = certifi.where()
        if ca and os.path.isfile(ca):
            os.environ.setdefault("SSL_CERT_FILE", ca)
            os.environ.setdefault("REQUESTS_CA_BUNDLE", ca)
    except Exception:
        pass


def _show_fatal_dialog(err_text: str) -> None:
    try:
        from litedive.prefs import default_log_path
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication(sys.argv[:1])
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("LiteDive 启动异常")
        box.setText("LiteDive 运行遇到异常，已记录详细日志：")
        box.setInformativeText(f"{err_text}\n\n日志文件：{default_log_path()}")
        box.exec()
        _ = app
    except Exception:
        pass


if __name__ == "__main__":
    multiprocessing.freeze_support()
    _configure_frozen_tls()
    argv = [a for a in sys.argv[1:] if not a.startswith("-psn_")]
    from litedive.cli import main

    try:
        raise SystemExit(main(argv))
    except SystemExit:
        raise
    except Exception as exc:
        if "--internal-selftest" in argv or "--internal-hud" in argv:
            traceback.print_exc()
            raise SystemExit(1)
        _show_fatal_dialog(f"{type(exc).__name__}: {exc}")
        raise SystemExit(1)
