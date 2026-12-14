"""MT-Laser-printer PC 桌面切片与远程监控客户端包。"""
from __future__ import annotations

import sys
from pathlib import Path

__version__ = "1.0.0"


def ensure_shared_mt_job():
    """确保能够导入与 RDK X5 共享的零 Qt 依赖 `mt_job` 契约模块。"""
    try:
        from mt_laser_device import mt_job
        return mt_job
    except ImportError:
        pass
    repo_rdk = Path(__file__).resolve().parents[1] / "rdk_x5"
    if repo_rdk.is_dir() and str(repo_rdk) not in sys.path:
        sys.path.insert(0, str(repo_rdk))
    from mt_laser_device import mt_job
    return mt_job
