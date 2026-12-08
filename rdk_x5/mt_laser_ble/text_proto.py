"""STM32F407 文本通信协议 v2.1.0 编解码与校验模块（严格正向映射，无 HOME/LX/LY）。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, Optional, Union

STM32_TEXT_MAX_PAYLOAD_LEN = 191

HOLD_DIRS = frozenset({"U", "D", "L", "R", "UL", "UR", "DL", "DR"})
Z_DIRS = frozenset({"U", "D", "F", "R"})
EN_MODES = frozenset({"0", "1", "ON", "OFF", "TOGGLE"})
TEL_MODES = frozenset({"ON", "OFF", "NOW"})
ZERO_MODES = frozenset({"XY", "X", "Y", "Z", "ALL", "CLEAR"})
GOTO_PRESETS = {
    "ZERO": "GOTO_ZERO",
    "CENTER": "GOTO_CENTER",
    "XMAX": "GOTO_XMAX",
    "YMAX": "GOTO_YMAX",
    "MAX": "GOTO_MAX",
}

STM32_FRAME_HOLD_STOP = b"$CMD,0,HOLD=STOP*50\r\n"
STM32_FRAME_Z_HOLD_STOP = b"$CMD,0,Z_HOLD=STOP*55\r\n"


class NakErrCode(IntEnum):
    NONE = 0
    BAD_CS = 1
    UNKNOWN_CMD = 2
    BAD_ARG = 3
    BUSY = 4
    REJECTED = 5


def nak_err_to_str(code: int) -> str:
    return {
        NakErrCode.NONE: "NONE",
        NakErrCode.BAD_CS: "BAD_CS",
        NakErrCode.UNKNOWN_CMD: "UNKNOWN_CMD",
        NakErrCode.BAD_ARG: "BAD_ARG",
        NakErrCode.BUSY: "BUSY",
        NakErrCode.REJECTED: "REJECTED",
    }.get(code, "UNKNOWN")


@dataclass(frozen=True)
class AckMessage:
    seq: int
    cmd: str
    extra: str = ""


@dataclass(frozen=True)
class NakMessage:
    seq: int
    cmd: str
    err_code: int
    reason: str = ""


@dataclass(frozen=True)
class EventMessage:
    event_code: str
    detail: str = ""


@dataclass(frozen=True)
class TelemetryMessage:
    """v2.1.0 14 字段遥测（已移除 LX/LY 硬件限位与实体按键字段）。"""

    x: float = 0.0
    y: float = 0.0
    vx: float = 0.0
    vy: float = 0.0
    spd: float = 0.0
    rpm: int = 0
    en: int = 0
    org: int = 0
    xh: int = 0
    yh: int = 0
    state: str = "IDLE"
    shape: int = 0
    zt: float = 0.0
    zs: str = "IDLE"
    rx_time_ms: int = 0

    def to_ws_dict(self) -> Dict[str, object]:
        return {
            "type": "tel",
            "x": round(self.x, 1),
            "y": round(self.y, 1),
            "vx": round(self.vx, 1),
            "vy": round(self.vy, 1),
            "spd": round(self.spd, 1),
            "rpm": self.rpm,
            "en": self.en,
            "org": self.org,
            "xh": self.xh,
            "yh": self.yh,
            "state": self.state,
            "shape": self.shape,
            "zt": round(self.zt, 1),
            "zs": self.zs,
            "ts": self.rx_time_ms,
        }


TextMessage = Union[AckMessage, NakMessage, EventMessage, TelemetryMessage]


def calc_xor(payload: str) -> int:
    cs = 0
    for b in payload.encode("ascii"):
        cs ^= b
    return cs & 0xFF


def pack_text_frame(payload: str) -> bytes:
    if not payload or len(payload) > STM32_TEXT_MAX_PAYLOAD_LEN:
        raise ValueError(f"非法 payload 长度: {len(payload)}")
    for ch in ("$", "*", "\r", "\n"):
        if ch in payload:
            raise ValueError(f"payload 含非法字符: {ch!r}")
    cs = calc_xor(payload)
    return f"${payload}*{cs:02X}\r\n".encode("ascii")


def pack_cmd_frame(seq: int, op_and_args: str) -> bytes:
    if not op_and_args:
        raise ValueError("op_and_args 不能为空")
    return pack_text_frame(f"CMD,{seq},{op_and_args}")


def parse_text_line(line: str, rx_time_ms: int = 0) -> Optional[TextMessage]:
    """解析 STM32 上行文本帧（$ACK / $NAK / $TEL / $EVT），严格校验两位十六进制 XOR。"""
    s = line.strip("\r\n")
    if len(s) < 5 or not s.startswith("$"):
        return None
    star_idx = s.rfind("*")
    if star_idx <= 1 or len(s) - star_idx != 3:
        return None

    payload = s[1:star_idx]
    cs_hex = s[star_idx + 1 :]
    if len(payload) > STM32_TEXT_MAX_PAYLOAD_LEN:
        return None

    try:
        rx_cs = int(cs_hex, 16)
    except ValueError:
        return None
    if calc_xor(payload) != rx_cs:
        return None

    if payload.startswith("ACK,"):
        parts = payload[4:].split(",", 2)
        if len(parts) < 2:
            return None
        try:
            seq = int(parts[0], 10)
        except ValueError:
            return None
        cmd = parts[1]
        if not cmd:
            return None
        extra = parts[2] if len(parts) == 3 else ""
        return AckMessage(seq=seq, cmd=cmd, extra=extra)

    if payload.startswith("NAK,"):
        parts = payload[4:].split(",", 3)
        if len(parts) < 3:
            return None
        try:
            seq = int(parts[0], 10)
            err_code = int(parts[2], 10)
        except ValueError:
            return None
        reason = parts[3] if len(parts) == 4 else ""
        return NakMessage(seq=seq, cmd=parts[1], err_code=err_code, reason=reason)

    if payload.startswith("EVT,"):
        body = payload[4:]
        if not body:
            return None
        if "," in body:
            code, detail = body.split(",", 1)
        else:
            code, detail = body, ""
        return EventMessage(event_code=code, detail=detail) if code else None

    if payload.startswith("TEL,"):
        kv: Dict[str, str] = {}
        for item in payload[4:].split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                kv[k] = v
        if len(kv) < 4:
            return None
        try:
            return TelemetryMessage(
                x=float(kv.get("X", "0")),
                y=float(kv.get("Y", "0")),
                vx=float(kv.get("VX", "0")),
                vy=float(kv.get("VY", "0")),
                spd=float(kv.get("SPD", "0")),
                rpm=int(kv.get("RPM", "0")),
                en=int(kv.get("EN", "0")),
                org=int(kv.get("ORG", "0")),
                xh=int(kv.get("XH", "0")),
                yh=int(kv.get("YH", "0")),
                state=kv.get("STATE", "IDLE"),
                shape=int(kv.get("SHAPE", "0")),
                zt=float(kv.get("ZT", "0")),
                zs=kv.get("ZS", "IDLE"),
                rx_time_ms=rx_time_ms,
            )
        except ValueError:
            return None

    return None


# ==================== 标准正向指令构造器（严禁对 X / Z 做二次取反） ====================


def build_hold_dir_op(direction: str, rpm: int = 0) -> str:
    d = direction.upper()
    if d not in HOLD_DIRS:
        raise ValueError(f"非法方向: {direction}")
    if rpm > 0:
        if not (8 <= rpm <= 220):
            raise ValueError("XY RPM 须在 [8..220]")
        return f"HOLD={d},{rpm}"
    return f"HOLD={d}"


def build_hold_vec_op(ux: float, uy: float, rpm: int = 0) -> str:
    if (ux * ux + uy * uy) <= 0.01:
        raise ValueError("摇杆向量模长过小")
    if rpm > 0:
        if not (8 <= rpm <= 220):
            raise ValueError("XY RPM 须在 [8..220]")
        return f"HOLD=V,{ux:.3f},{uy:.3f},{rpm}"
    return f"HOLD=V,{ux:.3f},{uy:.3f}"


def build_z_hold_op(direction: str, rpm: int = 0) -> str:
    d = direction.upper()
    if d not in Z_DIRS:
        raise ValueError(f"非法 Z 轴方向: {direction}")
    if rpm > 0:
        if not (8 <= rpm <= 300):
            raise ValueError("Z RPM 须在 [8..300]")
        return f"Z_HOLD={d},{rpm}"
    return f"Z_HOLD={d}"


def build_goto_op(x_mm: float, y_mm: float, rpm: int = 0) -> str:
    if rpm > 0:
        if not (8 <= rpm <= 220):
            raise ValueError("GOTO RPM 须在 [8..220]")
        return f"GOTO={x_mm:.1f},{y_mm:.1f},{rpm}"
    return f"GOTO={x_mm:.1f},{y_mm:.1f}"


def build_step_op(dx_mm: float, dy_mm: float, rpm: int = 0) -> str:
    if rpm > 0:
        if not (8 <= rpm <= 220):
            raise ValueError("STEP RPM 须在 [8..220]")
        return f"STEP={dx_mm:.1f},{dy_mm:.1f},{rpm}"
    return f"STEP={dx_mm:.1f},{dy_mm:.1f}"


def build_set_zero_op(mode: str) -> str:
    m = mode.upper()
    if m not in ZERO_MODES:
        raise ValueError(f"非法 SET_ZERO 模式: {mode}")
    return f"SET_ZERO={m}"
