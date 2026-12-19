"""MT-Laser 云端告警与业务通知推送器（支持企业微信 / 钉钉 / 飞书 / 通用 JSON Webhook）。

安全与稳定性设计：
  - Webhook URL 持久化于服务端 SQLite `kv_config`，接口回显严格脱敏，严禁明文下发给前端或写入代码仓库；
  - 内置同类告警冷却防刷屏机制（默认 60 秒，可配置）；
  - 全异步发送与超时隔离，推送失败仅记审计日志，绝不阻塞主业务或控制指令。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from aiohttp import ClientSession, ClientTimeout

VALID_PROVIDERS = ("wecom", "dingtalk", "feishu", "generic")

DEFAULT_WEBHOOK_CONFIG: dict[str, Any] = {
    "enabled": False,
    "provider": "wecom",
    "url": "",
    "cooldown_s": 60,
    "notify_order": True,
    "notify_alarm": True,
}


def mask_webhook_url(url: str) -> str:
    """对 Webhook URL 中的敏感凭据（query key/token 或路径末段）进行脱敏掩码。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        p = urlparse(raw)
        if not p.scheme or not p.netloc:
            return raw[:8] + "****" if len(raw) > 8 else "****"

        def _mask_val(val: str) -> str:
            if len(val) <= 6:
                return "****"
            return f"{val[:4]}****{val[-3:]}"

        q_pairs = parse_qsl(p.query, keep_blank_values=True)
        masked_q = ""
        if q_pairs:
            masked_q = "&".join(f"{k}={_mask_val(v)}" for k, v in q_pairs)
        path_parts = [seg for seg in p.path.split("/") if seg]
        if path_parts and not q_pairs:
            path_parts[-1] = _mask_val(path_parts[-1])
        masked_path = "/" + "/".join(path_parts) if path_parts else ""
        return urlunparse((p.scheme, p.netloc, masked_path, "", masked_q, ""))
    except Exception:
        return "****"


def build_webhook_payload(provider: str, event: dict[str, Any]) -> dict[str, Any]:
    """按目标通知渠道构造标准 Webhook JSON 载荷。"""
    prov = str(provider or "generic").lower().strip()
    sev = str(event.get("severity") or "info").upper()
    sev_cn = {"CRITICAL": "严重告警", "WARN": "预警提醒", "INFO": "业务通知"}.get(sev, sev)
    dev_id = str(event.get("device_id") or "云端控制台")
    title = str(event.get("title") or event.get("event_type") or "MT-Laser 通知")
    detail = str(event.get("detail") or "")
    tstr = str(event.get("time_str") or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()))
    ev_type = str(event.get("event_type") or "event")

    md_text = (
        f"### 【MT-Laser {sev_cn}】{title}\n"
        f"- **设备**：`{dev_id}`\n"
        f"- **事件**：`{ev_type}`\n"
        f"- **时间**：{tstr}\n"
    )
    if detail:
        md_text += f"- **详情**：{detail}\n"
    if event.get("has_snapshot"):
        md_text += "- **现场抓拍**：已自动存盘（请登录控制台告警中心查看）\n"

    if prov == "wecom":
        return {"msgtype": "markdown", "markdown": {"content": md_text}}
    if prov == "dingtalk":
        return {"msgtype": "markdown", "markdown": {"title": f"MT-Laser {sev_cn}: {title}", "text": md_text}}
    if prov == "feishu":
        plain = f"【MT-Laser {sev_cn}】{title}\n设备：{dev_id}\n事件：{ev_type}\n时间：{tstr}"
        if detail:
            plain += f"\n详情：{detail}"
        return {"msg_type": "text", "content": {"text": plain}}
    return {
        "source": "mt-laser-iot",
        "event_id": event.get("id"),
        "device_id": dev_id,
        "severity": str(event.get("severity") or "info").lower(),
        "event_type": ev_type,
        "title": title,
        "detail": detail,
        "time_str": tstr,
        "ts": event.get("ts") or time.time(),
        "has_snapshot": bool(event.get("has_snapshot")),
        "snapshot_url": str(event.get("snapshot_url") or ""),
    }


class AlertNotifier:
    """云端异步 Webhook 告警推送器（含 60 秒同类冷却防刷屏）。"""

    def __init__(self, db, *, clock: Callable[[], float] | None = None):
        self.db = db
        self._clock = clock or time.monotonic
        self._lock = threading.RLock()
        self._last_sent_mono: dict[str, float] = {}

    def get_config(self) -> dict[str, Any]:
        saved = self.db.get_kv("webhook_config") or {}
        cfg = dict(DEFAULT_WEBHOOK_CONFIG)
        if isinstance(saved, dict):
            cfg["enabled"] = bool(saved.get("enabled", False))
            prov = str(saved.get("provider") or "wecom").lower().strip()
            cfg["provider"] = prov if prov in VALID_PROVIDERS else "generic"
            cfg["url"] = str(saved.get("url") or "").strip()
            try:
                cfg["cooldown_s"] = max(5, min(3600, int(saved.get("cooldown_s", 60))))
            except (TypeError, ValueError):
                cfg["cooldown_s"] = 60
            cfg["notify_order"] = bool(saved.get("notify_order", True))
            cfg["notify_alarm"] = bool(saved.get("notify_alarm", True))
        return cfg

    def get_public_config(self) -> dict[str, Any]:
        """返回面向前端展示的脱敏配置（严禁暴露明文 Webhook URL）。"""
        cfg = self.get_config()
        return {
            "enabled": cfg["enabled"],
            "provider": cfg["provider"],
            "has_url": bool(cfg["url"]),
            "url_masked": mask_webhook_url(cfg["url"]),
            "cooldown_s": cfg["cooldown_s"],
            "notify_order": cfg["notify_order"],
            "notify_alarm": cfg["notify_alarm"],
        }

    def save_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_config()
        if "enabled" in patch:
            cur["enabled"] = bool(patch["enabled"])
        if "provider" in patch:
            prov = str(patch["provider"] or "generic").lower().strip()
            if prov not in VALID_PROVIDERS:
                raise ValueError(f"不支持的 Webhook 渠道类型：{prov}")
            cur["provider"] = prov
        if patch.get("clear_url"):
            cur["url"] = ""
        elif "url" in patch and patch["url"] is not None:
            new_url = str(patch["url"]).strip()
            if new_url:
                if not (new_url.startswith("http://") or new_url.startswith("https://")):
                    raise ValueError("Webhook 地址必须以 http:// 或 https:// 开头")
                cur["url"] = new_url
        if "cooldown_s" in patch and patch["cooldown_s"] is not None:
            cur["cooldown_s"] = max(5, min(3600, int(patch["cooldown_s"])))
        if "notify_order" in patch:
            cur["notify_order"] = bool(patch["notify_order"])
        if "notify_alarm" in patch:
            cur["notify_alarm"] = bool(patch["notify_alarm"])
        self.db.set_kv("webhook_config", cur)
        return self.get_public_config()

    def _check_and_mark_cooldown(self, key: str, cooldown_s: int) -> bool:
        now = float(self._clock())
        with self._lock:
            prev = self._last_sent_mono.get(key)
            if prev is not None and (now - prev) < float(cooldown_s):
                return False
            self._last_sent_mono[key] = now
            return True

    async def notify(
        self,
        event: dict[str, Any],
        *,
        category: str = "alarm",
        cooldown_key: str | None = None,
        force: bool = False,
        http_client: ClientSession | None = None,
    ) -> dict[str, Any]:
        """异步发送 Webhook 通知，返回发送结果摘要。"""
        cfg = self.get_config()
        if not cfg["url"]:
            return {"sent": False, "skipped": "no_url"}
        if not force:
            if not cfg["enabled"]:
                return {"sent": False, "skipped": "disabled"}
            if category == "order" and not cfg["notify_order"]:
                return {"sent": False, "skipped": "order_disabled"}
            if category == "alarm" and not cfg["notify_alarm"]:
                return {"sent": False, "skipped": "alarm_disabled"}
            ck = cooldown_key or f"{event.get('device_id', '')}:{event.get('event_type', 'event')}"
            if not self._check_and_mark_cooldown(ck, int(cfg["cooldown_s"])):
                return {"sent": False, "skipped": "cooldown"}

        payload = build_webhook_payload(cfg["provider"], event)
        own_session = http_client is None
        sess = http_client or ClientSession()
        try:
            async with sess.post(cfg["url"], json=payload, timeout=ClientTimeout(total=5.0)) as resp:
                body_txt = (await resp.text())[:200]
                ok = 200 <= resp.status < 300
                if not ok:
                    self.db.append_log("WARN", "webhook", f"Webhook 推送返回 HTTP {resp.status}: {body_txt}")
                return {"sent": ok, "status": resp.status, "response": body_txt}
        except Exception as exc:
            self.db.append_log("WARN", "webhook", f"Webhook 推送失败：{exc}")
            return {"sent": False, "error": str(exc)}
        finally:
            if own_session:
                await sess.close()
