"""常用坐标书签持久化存储（JSON 持久化至配置同目录，供局域网多终端共享）。"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

WORKBENCH_MAX_X = 280.0
WORKBENCH_MAX_Y = 180.0
MIN_GOTO_RPM = 8
MAX_GOTO_RPM = 220
MAX_PRESET_COUNT = 64


@dataclass
class PresetPoint:
    """单个工作台坐标书签。"""

    id: str
    name: str
    x: float
    y: float
    rpm: int = 80
    note: str = ""
    updated_at: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _default_presets() -> List[PresetPoint]:
    now = int(time.time())
    return [
        PresetPoint(
            id="preset-origin",
            name="左上软件原点",
            x=0.0,
            y=0.0,
            rpm=80,
            note="CoreXY 标准原点 (0, 0)",
            updated_at=now,
        ),
        PresetPoint(
            id="preset-center",
            name="工作台中心",
            x=140.0,
            y=90.0,
            rpm=80,
            note="280×180 mm 中心对位点",
            updated_at=now,
        ),
        PresetPoint(
            id="preset-safe-br",
            name="右下安全参考点",
            x=260.0,
            y=160.0,
            rpm=80,
            note="距右下边缘留 20 mm 余量",
            updated_at=now,
        ),
    ]


def validate_preset_payload(data: Dict[str, Any]) -> PresetPoint:
    """校验并规范化单个书签数据，严防越界坐标写入。"""
    if not isinstance(data, dict):
        raise ValueError("书签数据必须为 JSON 对象")

    name = str(data.get("name", "")).strip()
    if not name:
        raise ValueError("书签名称不能为空")
    if len(name) > 40:
        name = name[:40]

    try:
        x = round(float(data.get("x", 0.0)), 1)
        y = round(float(data.get("y", 0.0)), 1)
        rpm = int(data.get("rpm", 80))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"坐标或转速格式非法: {exc}") from exc

    if not (0.0 <= x <= WORKBENCH_MAX_X):
        raise ValueError(f"X 坐标 {x} 超出工作台范围 [0..{WORKBENCH_MAX_X}] mm")
    if not (0.0 <= y <= WORKBENCH_MAX_Y):
        raise ValueError(f"Y 坐标 {y} 超出工作台范围 [0..{WORKBENCH_MAX_Y}] mm")
    if not (MIN_GOTO_RPM <= rpm <= MAX_GOTO_RPM):
        raise ValueError(f"定位转速 RPM={rpm} 超出合法范围 [{MIN_GOTO_RPM}..{MAX_GOTO_RPM}]")

    raw_id = str(data.get("id", "")).strip()
    pid = raw_id[:48] if raw_id else f"pt-{uuid.uuid4().hex[:8]}"
    note = str(data.get("note", "")).strip()[:120]

    return PresetPoint(
        id=pid,
        name=name,
        x=x,
        y=y,
        rpm=rpm,
        note=note,
        updated_at=int(time.time()),
    )


class PresetStore:
    """基于本地 JSON 文件的坐标书签存储管理器。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._items: List[PresetPoint] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            self._items = _default_presets()
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                loaded: List[PresetPoint] = []
                for entry in raw[:MAX_PRESET_COUNT]:
                    try:
                        loaded.append(validate_preset_payload(entry))
                    except ValueError:
                        continue
                self._items = loaded
                return
        except Exception:
            pass
        self._items = _default_presets()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [p.to_dict() for p in self._items]
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def list_all(self) -> List[Dict[str, Any]]:
        return [p.to_dict() for p in self._items]

    def get(self, preset_id: str) -> Optional[PresetPoint]:
        for p in self._items:
            if p.id == preset_id:
                return p
        return None

    def upsert(self, data: Dict[str, Any]) -> PresetPoint:
        point = validate_preset_payload(data)
        for idx, existing in enumerate(self._items):
            if existing.id == point.id:
                self._items[idx] = point
                self._save()
                return point
        if len(self._items) >= MAX_PRESET_COUNT:
            raise ValueError(f"书签数量已达上限 ({MAX_PRESET_COUNT})，请先删除旧项")
        self._items.append(point)
        self._save()
        return point

    def delete(self, preset_id: str) -> bool:
        before = len(self._items)
        self._items = [p for p in self._items if p.id != preset_id]
        if len(self._items) != before:
            self._save()
            return True
        return False

    def import_items(self, items: List[Dict[str, Any]], replace: bool = False) -> List[Dict[str, Any]]:
        if not isinstance(items, list):
            raise ValueError("导入内容必须为书签数组")
        validated: List[PresetPoint] = []
        seen_ids: set[str] = set()
        for raw in items[:MAX_PRESET_COUNT]:
            pt = validate_preset_payload(raw)
            if pt.id in seen_ids:
                pt.id = f"pt-{uuid.uuid4().hex[:8]}"
            seen_ids.add(pt.id)
            validated.append(pt)

        if replace:
            self._items = validated
        else:
            existing_map = {p.id: idx for idx, p in enumerate(self._items)}
            for pt in validated:
                if pt.id in existing_map:
                    self._items[existing_map[pt.id]] = pt
                elif len(self._items) < MAX_PRESET_COUNT:
                    existing_map[pt.id] = len(self._items)
                    self._items.append(pt)
        self._save()
        return self.list_all()
