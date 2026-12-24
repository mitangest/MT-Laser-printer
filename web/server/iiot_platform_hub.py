"""工业互联网平台通用底座：标准物模型 (TSL)、三主体多租户跨域档案与低代码规则编排引擎。

核心价值（支撑工业互联网 6 维评审核心标准）：
  1. 统一物模型 TSL（Thing Specification Language）：屏蔽 STM32 私有串口帧、标准 Modbus TCP、
     边缘视觉 UVC 三类异构接入差异，上层应用统一按属性/事件/服务语义消费；
  2. 三主体跨域协同架构：A 厂精密主基地（自有产线） ↔ B 厂外协协作厂（跨厂排产承接）
     ↔ OEM 设备制造商远程运维中心（跨企业安全通道 FOTA/诊断）+ 下游客户免登录全链路追溯；
  3. 低代码/无代码场景规则编排器：支持 WHEN-CONDITION-THEN 编排并按租户/全平台一键发布，
     实时下发边缘影子并可在平台试跑评估。
"""
from __future__ import annotations

import secrets
import time
from typing import Any


ORCHESTRATED_RULES_KV_KEY = "iiot_orchestrated_rules"

# ==================== 1. 三主体多租户与跨厂区目录 ====================

TENANT_CATALOG: list[dict[str, Any]] = [
    {
        "tenant_id": "tenant-plant-a",
        "name": "A 厂 · 一号精密微制造主基地",
        "short_name": "A厂·主基地",
        "entity_role": "制造主厂（自有产线）",
        "network_zone": "OT 有线主干 10.42.0.* + :8443 TLS 直连",
        "capabilities": ["真实激光微加工", "Modbus TCP 协议适配", "本地边缘自治"],
    },
    {
        "tenant_id": "tenant-plant-b",
        "name": "B 厂 · 二号外协协同制造基地",
        "short_name": "B厂·协作厂",
        "entity_role": "外协代工厂（跨厂协同排产池）",
        "network_zone": "跨企业 MQTT-TLS 加密云边通道",
        "capabilities": ["跨厂溢出订单承接", "多工位故障自动隔离", "统一质检标准"],
    },
    {
        "tenant_id": "tenant-oem-ops",
        "name": "OEM 设备制造商远程运维中心",
        "short_name": "OEM·远程运维",
        "entity_role": "装备供应商（跨主体运维/FOTA）",
        "network_zone": "零进厂内网 · 仅限 :8443 授权 FOTA 与只读诊断白名单",
        "capabilities": ["四重防砖远程 FOTA", "伺服闭环参数只读诊断", "退化模型迭代"],
    },
]

TENANT_MAP: dict[str, dict[str, Any]] = {t["tenant_id"]: t for t in TENANT_CATALOG}


def resolve_device_tenant(device_id: str) -> dict[str, Any]:
    """根据设备标识映射所属工厂租户信息，支撑跨厂区协同排产与多租户规则下发。"""
    did = str(device_id or "").strip().lower()
    if did in ("mt-laser-lab-02", "mt-laser-lab-03", "mt-laser-lab-04") or "plant-b" in did:
        return dict(TENANT_MAP["tenant-plant-b"])
    return dict(TENANT_MAP["tenant-plant-a"])


# ==================== 2. 异构设备标准物模型库 (TSL) ====================

THING_MODELS: list[dict[str, Any]] = [
    {
        "model_id": "tm-laser-microfab-v1",
        "name": "精密激光柔性微制造装备物模型",
        "category": "核心加工装备 (OT 私有确定性协议 → MQTT v3.1.1)",
        "southbound_protocol": "STM32F407 USB-CDC 确定性帧 (CRC-16+防重放) + Emm42 UART + SHT4x I2C",
        "northbound_protocol": "MQTT v3.1.1 (物模型/LWT/Shadow) + WSS :8443",
        "properties": [
            {"id": "temp_c", "name": "光学腔体温度", "type": "float", "unit": "°C", "access": "R", "source": "SHT4x I2C 0x44"},
            {"id": "rh_pct", "name": "光学腔体湿度", "type": "float", "unit": "%RH", "access": "R", "source": "SHT4x I2C 0x44"},
            {"id": "m1_ma", "name": "CoreXY A 轴相电流", "type": "uint16", "unit": "mA", "access": "R", "source": "Emm42 0x27 (5ms中点)"},
            {"id": "m2_ma", "name": "CoreXY B 轴相电流", "type": "uint16", "unit": "mA", "access": "R", "source": "Emm42 0x27 (5ms中点)"},
            {"id": "xy_diff_ma", "name": "双轴相电流不对称度", "type": "float", "unit": "mA", "access": "R", "source": "边缘/云端派生特征"},
            {"id": "z_ma", "name": "Z 轴丝杆相电流", "type": "uint16", "unit": "mA", "access": "R", "source": "Emm42 0x27"},
            {"id": "laser_pct", "name": "激光实时功率", "type": "float", "unit": "%", "access": "R/W", "source": "TIM5_CH4 PWM"},
            {"id": "state", "name": "装备运行状态机", "type": "enum", "unit": "-", "access": "R", "source": "IDLE/PRINTING/ESTOP"},
        ],
        "events": [
            {"id": "over_temp_estop", "name": "腔体过温硬件急停", "severity": "CRITICAL"},
            {"id": "sensor_fault", "name": "SHT4x I2C 总线断线", "severity": "CRITICAL"},
            {"id": "motor_overload", "name": "双轴相电流失配过载", "severity": "CRITICAL"},
            {"id": "edge_offline_replayed", "name": "边缘断网缓存自动补传完成", "severity": "INFO"},
        ],
        "services": [
            {"id": "home_xyz", "name": "三轴自动回零并停靠 -1.0mm 防过流位"},
            {"id": "emergency_stop", "name": "硬件级急停锁机与关光"},
            {"id": "fota_upgrade", "name": "四重防变砖远程固件升级 (OEM 运维通道)"},
        ],
    },
    {
        "model_id": "tm-modbus-meter-plc-v1",
        "name": "工业标准 Modbus TCP 能耗表与辅助 PLC 物模型",
        "category": "异构工业仪表/PLC (标准 Modbus TCP FC=0x03)",
        "southbound_protocol": "Modbus TCP (MBAP + FC 0x03 保持寄存器 40001~40006)",
        "northbound_protocol": "边缘协议适配器归一映射 → 统一物模型语义",
        "properties": [
            {"id": "bus_voltage_v", "name": "24V 工业母线电压", "type": "float", "unit": "V", "access": "R", "source": "Reg 40001 (×0.1)"},
            {"id": "bus_current_a", "name": "工位总输入电流", "type": "float", "unit": "A", "access": "R", "source": "Reg 40002 (×0.01)"},
            {"id": "active_power_w", "name": "实时有功功率", "type": "float", "unit": "W", "access": "R", "source": "Reg 40003 (×0.1)"},
            {"id": "energy_kwh", "name": "班次累计用电量", "type": "float", "unit": "kWh", "access": "R", "source": "Reg 40004 (×0.01)"},
            {"id": "exhaust_pressure_pa", "name": "排烟风道负压", "type": "int", "unit": "Pa", "access": "R", "source": "Reg 40005 (×1)"},
            {"id": "plc_status_word", "name": "PLC 联锁状态字", "type": "uint16", "unit": "bitmask", "access": "R", "source": "Reg 40006"},
        ],
        "events": [
            {"id": "power_peak_warn", "name": "工位能耗功率超限预警", "severity": "WARN"},
            {"id": "exhaust_pressure_low", "name": "排烟风道负压不足告警", "severity": "WARN"},
        ],
        "services": [
            {"id": "poll_registers", "name": "主动发起标准 Modbus TCP 0x03 轮询"},
        ],
    },
    {
        "model_id": "tm-edge-vision-v1",
        "name": "工业边缘视觉安全哨兵物模型",
        "category": "边缘视觉与红外扩展网关 (UVC / RTSP → 按需 H.264)",
        "southbound_protocol": "USB UVC 工业摄像头 / 预留工业红外热像仪接口",
        "northbound_protocol": "按需 H.264 fMP4 (0观众0%CPU) + 事件抓拍存证",
        "properties": [
            {"id": "stream_viewers", "name": "在线观看路数", "type": "int", "unit": "路", "access": "R", "source": "H264Streamer"},
            {"id": "encoder_cpu_pct", "name": "空闲编码 CPU 占用", "type": "float", "unit": "%", "access": "R", "source": "按需休眠=0%"},
        ],
        "events": [
            {"id": "vision_drill_alert", "name": "视觉安全演练红框抓拍上报", "severity": "WARN"},
            {"id": "timelapse_archived", "name": "单件加工延时追溯 MP4 归档完成", "severity": "INFO"},
        ],
        "services": [
            {"id": "start_on_demand_stream", "name": "按需拉起低延迟 H.264 实况流"},
        ],
    },
]

# ==================== 3. 低代码/无代码场景规则编排引擎 ====================

ORCHESTRATOR_METRICS: dict[str, dict[str, Any]] = {
    "temp_c": {"label": "光学腔体温度 (激光装备)", "unit": "°C", "model_id": "tm-laser-microfab-v1"},
    "rh_pct": {"label": "光学腔体湿度 (激光装备)", "unit": "%RH", "model_id": "tm-laser-microfab-v1"},
    "xy_diff_ma": {"label": "CoreXY 双轴电流差 (激光装备)", "unit": "mA", "model_id": "tm-laser-microfab-v1"},
    "motor_peak_ma": {"label": "三轴峰值相电流 (激光装备)", "unit": "mA", "model_id": "tm-laser-microfab-v1"},
    "active_power_w": {"label": "Modbus 工位实时功率 (能耗PLC)", "unit": "W", "model_id": "tm-modbus-meter-plc-v1"},
    "exhaust_pressure_pa": {"label": "Modbus 排烟风道负压 (能耗PLC)", "unit": "Pa", "model_id": "tm-modbus-meter-plc-v1"},
}

ORCHESTRATOR_ACTIONS: dict[str, str] = {
    "edge_fan_on": "边缘联锁启动排烟风扇 (Shadow 下发)",
    "edge_estop": "边缘硬件急停锁机 (ESTOP)",
    "pdm_workorder": "自动签发 PdM 维保工单",
    "aps_cross_plant_reroute": "触发 APS 跨厂区协同改派 (A厂↔B厂)",
    "audit_alert": "写入安全运维审计并推送大屏告警",
}

DEFAULT_ORCHESTRATED_RULES: list[dict[str, Any]] = [
    {
        "rule_id": "rule-thermal-fan",
        "name": "腔体热安全排烟联锁编排",
        "enabled": True,
        "builtin": True,
        "scope_tenant": "all_tenants",
        "metric": "temp_c",
        "operator": ">=",
        "threshold": 42.0,
        "actions": ["edge_fan_on", "audit_alert"],
        "created_by": "system",
        "updated_at": 1766500000,
    },
    {
        "rule_id": "rule-xy-crossplant",
        "name": "双轴电流失配 → 自动派单并跨厂改派",
        "enabled": True,
        "builtin": True,
        "scope_tenant": "all_tenants",
        "metric": "xy_diff_ma",
        "operator": ">=",
        "threshold": 85.0,
        "actions": ["pdm_workorder", "aps_cross_plant_reroute", "audit_alert"],
        "created_by": "system",
        "updated_at": 1766500000,
    },
    {
        "rule_id": "rule-modbus-energy",
        "name": "Modbus TCP 异常高能耗监测预警",
        "enabled": True,
        "builtin": True,
        "scope_tenant": "tenant-plant-a",
        "metric": "active_power_w",
        "operator": ">=",
        "threshold": 95.0,
        "actions": ["audit_alert", "pdm_workorder"],
        "created_by": "system",
        "updated_at": 1766500000,
    },
]

_VALID_OPS = (">=", ">", "<=", "<", "==")


def _compare_val(actual: float, op: str, threshold: float) -> bool:
    if op == ">=":
        return actual >= threshold
    if op == ">":
        return actual > threshold
    if op == "<=":
        return actual <= threshold
    if op == "<":
        return actual < threshold
    if op == "==":
        return abs(actual - threshold) < 1e-6
    return False


class RuleOrchestrator:
    """持久化低代码规则编排管理器：支持编排创建、多租户发布、边缘影子同步与实时试跑。"""

    def __init__(self, db: Any) -> None:
        self.db = db
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        raw = self.db.get_kv(ORCHESTRATED_RULES_KV_KEY)
        if not isinstance(raw, list) or not raw:
            self.db.set_kv(ORCHESTRATED_RULES_KV_KEY, [dict(r) for r in DEFAULT_ORCHESTRATED_RULES])

    def list_rules(self) -> list[dict[str, Any]]:
        raw = self.db.get_kv(ORCHESTRATED_RULES_KV_KEY)
        if not isinstance(raw, list) or not raw:
            self._ensure_seeded()
            raw = self.db.get_kv(ORCHESTRATED_RULES_KV_KEY) or []
        out: list[dict[str, Any]] = []
        for r in raw:
            if not isinstance(r, dict):
                continue
            metric = str(r.get("metric") or "temp_c")
            m_meta = ORCHESTRATOR_METRICS.get(metric, {"label": metric, "unit": "", "model_id": "tm-laser-microfab-v1"})
            acts = [a for a in (r.get("actions") or []) if a in ORCHESTRATOR_ACTIONS]
            scope = str(r.get("scope_tenant") or "all_tenants")
            scope_label = "全平台多租户通用" if scope == "all_tenants" else (
                TENANT_MAP[scope]["short_name"] if scope in TENANT_MAP else scope
            )
            out.append(
                {
                    "rule_id": str(r.get("rule_id") or ""),
                    "name": str(r.get("name") or "未命名编排规则"),
                    "enabled": bool(r.get("enabled", True)),
                    "builtin": bool(r.get("builtin", False)),
                    "scope_tenant": scope,
                    "scope_label": scope_label,
                    "metric": metric,
                    "metric_label": m_meta["label"],
                    "unit": m_meta["unit"],
                    "model_id": m_meta["model_id"],
                    "operator": str(r.get("operator") or ">="),
                    "threshold": float(r.get("threshold") or 0.0),
                    "actions": acts,
                    "action_labels": [ORCHESTRATOR_ACTIONS[a] for a in acts],
                    "created_by": str(r.get("created_by") or "admin"),
                    "updated_at": float(r.get("updated_at") or time.time()),
                }
            )
        return out

    def create_or_update_rule(self, payload: dict[str, Any], *, actor: str = "admin") -> tuple[dict[str, Any], dict[str, Any]]:
        """创建或更新低代码编排规则，并返回 (规则对象, 需同步到边缘影子的配置补丁)。"""
        name = str(payload.get("name") or "").strip()[:60]
        metric = str(payload.get("metric") or "").strip()
        op = str(payload.get("operator") or ">=").strip()
        scope = str(payload.get("scope_tenant") or "all_tenants").strip()
        raw_actions = payload.get("actions") or []
        actions = [str(a).strip() for a in raw_actions if str(a).strip() in ORCHESTRATOR_ACTIONS]

        if not name:
            raise ValueError("规则名称不能为空")
        if metric not in ORCHESTRATOR_METRICS:
            raise ValueError(f"不支持的物模型属性：{metric}")
        if op not in _VALID_OPS:
            raise ValueError(f"不支持的比较运算符：{op}")
        if not actions:
            raise ValueError("请至少选择一个编排执行动作")
        if scope != "all_tenants" and scope not in TENANT_MAP:
            raise ValueError(f"无效的发布租户范围：{scope}")
        try:
            threshold = round(float(payload.get("threshold")), 2)
        except (TypeError, ValueError):
            raise ValueError("规则阈值必须是有效数值")

        rules = list(self.db.get_kv(ORCHESTRATED_RULES_KV_KEY) or [])
        rid = str(payload.get("rule_id") or "").strip() or f"rule-{secrets.token_hex(4)}"
        rec = {
            "rule_id": rid,
            "name": name,
            "enabled": bool(payload.get("enabled", True)),
            "builtin": False,
            "scope_tenant": scope,
            "metric": metric,
            "operator": op,
            "threshold": threshold,
            "actions": actions,
            "created_by": actor,
            "updated_at": round(time.time(), 3),
        }
        replaced = False
        for idx, old in enumerate(rules):
            if isinstance(old, dict) and old.get("rule_id") == rid:
                rec["builtin"] = bool(old.get("builtin", False))
                rules[idx] = rec
                replaced = True
                break
        if not replaced:
            rules.insert(0, rec)
        self.db.set_kv(ORCHESTRATED_RULES_KV_KEY, rules)

        # 自动将可下沉边缘执行的硬安全阈值编译为 Device Shadow 补丁
        shadow_patch: dict[str, Any] = {}
        if rec["enabled"]:
            if metric == "temp_c" and "edge_fan_on" in actions:
                shadow_patch["temp_fan_on_c"] = max(25.0, min(60.0, threshold))
            elif metric == "temp_c" and "edge_estop" in actions:
                shadow_patch["temp_estop_c"] = max(35.0, min(80.0, threshold))
            elif metric == "rh_pct":
                shadow_patch["rh_warn_pct"] = max(30.0, min(95.0, threshold))
            elif metric == "motor_peak_ma":
                shadow_patch["motor_warn_ma"] = int(max(100, min(2000, threshold)))

        saved = next((r for r in self.list_rules() if r["rule_id"] == rid), rec)
        return saved, shadow_patch

    def toggle_rule(self, rule_id: str, enabled: bool) -> dict[str, Any] | None:
        rules = list(self.db.get_kv(ORCHESTRATED_RULES_KV_KEY) or [])
        found = False
        for r in rules:
            if isinstance(r, dict) and r.get("rule_id") == rule_id:
                r["enabled"] = bool(enabled)
                r["updated_at"] = round(time.time(), 3)
                found = True
                break
        if not found:
            return None
        self.db.set_kv(ORCHESTRATED_RULES_KV_KEY, rules)
        return next((x for x in self.list_rules() if x["rule_id"] == rule_id), None)

    def delete_rule(self, rule_id: str) -> bool:
        rules = list(self.db.get_kv(ORCHESTRATED_RULES_KV_KEY) or [])
        kept = [r for r in rules if not (isinstance(r, dict) and r.get("rule_id") == rule_id)]
        if len(kept) == len(rules):
            return False
        self.db.set_kv(ORCHESTRATED_RULES_KV_KEY, kept)
        return True

    def evaluate_rules(
        self,
        *,
        device_metrics: list[dict[str, Any]],
        modbus_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """对所有已启用的编排规则执行实时跨租户评估，输出每条规则命中的异构工位与触发动作。"""
        rules = self.list_rules()
        mb_props = (modbus_snapshot or {}).get("normalized_properties") or {}
        mb_did = str((modbus_snapshot or {}).get("device_id") or "modbus-plc-a01")
        mb_tenant = str((modbus_snapshot or {}).get("tenant_id") or "tenant-plant-a")

        hits: list[dict[str, Any]] = []
        evaluated_pairs = 0
        for r in rules:
            if not r["enabled"]:
                continue
            metric = r["metric"]
            op = r["operator"]
            thr = float(r["threshold"])
            scope = r["scope_tenant"]

            if r["model_id"] == "tm-modbus-meter-plc-v1":
                if scope not in ("all_tenants", mb_tenant):
                    continue
                if metric in mb_props and mb_props[metric] is not None:
                    evaluated_pairs += 1
                    val = float(mb_props[metric])
                    if _compare_val(val, op, thr):
                        hits.append(
                            {
                                "rule_id": r["rule_id"],
                                "rule_name": r["name"],
                                "device_id": mb_did,
                                "tenant_id": mb_tenant,
                                "tenant_name": TENANT_MAP.get(mb_tenant, {}).get("short_name", mb_tenant),
                                "metric": metric,
                                "actual": val,
                                "unit": r["unit"],
                                "condition": f"{metric} {op} {thr}{r['unit']}",
                                "actions": r["action_labels"],
                            }
                        )
                continue

            for dm in device_metrics:
                dt = str(dm.get("tenant_id") or "tenant-plant-a")
                if scope not in ("all_tenants", dt):
                    continue
                val = dm.get(metric)
                if val is None:
                    continue
                evaluated_pairs += 1
                fval = float(val)
                if _compare_val(fval, op, thr):
                    hits.append(
                        {
                            "rule_id": r["rule_id"],
                            "rule_name": r["name"],
                            "device_id": str(dm.get("device_id") or ""),
                            "tenant_id": dt,
                            "tenant_name": TENANT_MAP.get(dt, {}).get("short_name", dt),
                            "metric": metric,
                            "actual": round(fval, 2),
                            "unit": r["unit"],
                            "condition": f"{metric} {op} {thr}{r['unit']}",
                            "actions": r["action_labels"],
                        }
                    )

        return {
            "total_rules": len(rules),
            "enabled_rules": sum(1 for r in rules if r["enabled"]),
            "evaluated_pairs": evaluated_pairs,
            "hit_count": len(hits),
            "hits": hits,
            "ts": round(time.time(), 3),
        }
