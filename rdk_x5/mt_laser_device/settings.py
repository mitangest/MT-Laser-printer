"""Persistent device settings kept in the user's config directory."""
from __future__ import annotations

import json
import math
from pathlib import Path

DEFAULTS = {"sleep_minutes": 5, "camera_tier": "T2", "rgb_sleep_off": True, "thresholds": {}}
SLEEP_CHOICES = (0, 1, 5, 10, 30)
PATH = Path.home() / ".config" / "mt-laser-device" / "settings.json"


def _clean_thresholds(raw):
    if not isinstance(raw, dict):
        return {}
    cleaned = {}
    for k, v in raw.items():
        if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if not math.isfinite(v):
            continue
        ku = k.upper()
        if isinstance(v, float):
            cleaned[ku] = round(float(v), 4 if ku == "SKEW" else (2 if ku == "RBL" else 1))
        else:
            cleaned[ku] = int(v)
    return cleaned


def load(path=None):
    """Read the settings file; unreadable or invalid values fall back to defaults."""
    target = Path(path) if path else PATH
    values = {"sleep_minutes": DEFAULTS["sleep_minutes"],
              "camera_tier": DEFAULTS["camera_tier"],
              "rgb_sleep_off": DEFAULTS["rgb_sleep_off"],
              "thresholds": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return values
    if not isinstance(data, dict):
        return values
    for key, default in DEFAULTS.items():
        if key == "thresholds":
            values["thresholds"] = _clean_thresholds(data.get("thresholds"))
            continue
        value = data.get(key, default)
        if isinstance(default, bool):
            if not isinstance(value, bool):
                continue
        elif isinstance(value, bool) or not isinstance(value, type(default)):
            continue
        values[key] = value
    if values["sleep_minutes"] not in SLEEP_CHOICES:
        values["sleep_minutes"] = DEFAULTS["sleep_minutes"]
    if values["camera_tier"] not in ("T1", "T2", "T3"):
        values["camera_tier"] = DEFAULTS["camera_tier"]
    return values


def save(values, path=None):
    target = Path(path) if path else PATH
    payload = {key: values.get(key, default) for key, default in DEFAULTS.items()}
    payload["thresholds"] = _clean_thresholds(payload.get("thresholds"))
    if payload["sleep_minutes"] not in SLEEP_CHOICES:
        payload["sleep_minutes"] = DEFAULTS["sleep_minutes"]
    if payload["camera_tier"] not in ("T1", "T2", "T3"):
        payload["camera_tier"] = DEFAULTS["camera_tier"]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        return False
    return True
