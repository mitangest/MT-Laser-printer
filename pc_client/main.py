"""MT-Laser Studio PC 桌面切片与远程监控客户端启动入口。"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 兼容直接执行 `python pc_client/main.py`、模块执行 `python -m pc_client.main` 及 PyInstaller 打包运行
if not getattr(sys, "frozen", False):
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from pc_client import ensure_shared_mt_job
from pc_client.ui.main_window import PcMainWindow
from pc_client.ui.theme import WEB_CONSOLE_STYLE


def _configure_cjk_font(app: QApplication) -> None:
    """为 Windows / Linux 配置清晰中文字体，避免界面中文缺字。"""
    if sys.platform.startswith("win"):
        app.setFont(QFont("Microsoft YaHei UI", 9))
    elif sys.platform == "darwin":
        app.setFont(QFont("PingFang SC", 10))
    else:
        app.setFont(QFont("Noto Sans CJK SC", 10))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MT-Laser Studio PC 桌面切片与远程打印客户端")
    parser.add_argument("--host", default="10.42.0.101", help="RDK X5 局域网 IP 地址（默认 10.42.0.101）")
    parser.add_argument("--port", type=int, default=8090, help="RDK X5 局域网服务端口（默认 8090）")
    parser.add_argument(
        "--offscreen-smoke",
        action="store_true",
        help="无头离屏冒烟验证模式：初始化主窗口、校验 40W 预设与越界拦截后立即退出",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.offscreen_smoke:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    # 预先确认共享 .mtjob 协议库可加载
    ensure_shared_mt_job()

    app = QApplication(sys.argv[:1])
    app.setApplicationName("MT-Laser Studio")
    _configure_cjk_font(app)
    app.setStyleSheet(WEB_CONSOLE_STYLE)

    win = PcMainWindow(host=args.host, port=args.port)
    if args.offscreen_smoke:
        win.load_test_grid()
        app.processEvents()
        assert not win.timelapse_chk.isChecked(), "本次延时摄影默认必须关闭"
        assert win.canvas.last_validation is not None
        win.close()
        app.processEvents()
        return 0

    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
