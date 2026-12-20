# MT-Laser 工业互联网赛道升级实施方案（P0 + P1）

> 本方案为 MT-Laser 项目面向**工业互联网（Industrial Internet）竞赛赛道**的 P0 + P1 全栈升级规划，分 M1–M5 五个阶段实施与验收。核心原则：**不动已稳定运行的 `stm32/` 固件与 `rdk_x5/` 运动/直连核心代码**，聚焦 `web/` 工业云平台、数据分析、有线/无线双网热备增强与闭环应用，并严格适配**评委不参与现场互动（团队 4 人全程自主闭环演示与投屏呈现）**的赛场要求。

## 里程碑总览

| 阶段 | 主题 | 核心交付物 | 验收标准 |
| :---: | :--- | :--- | :--- |
| **M1** | 工业互联网标识解析 + 免登录产品数字质量护照 | `web/server/iiot_analytics.py`、`web/server/db.py` 扩展字段、`/api/v1/iiot/reserve_sn`、免登录 `/p/{sn}` 护照页（`web/passport.html`、`web/js/passport.js`）与脱敏延时视频流 | 任意手机免登录访问 `/p/{sn}` 展示完整脱敏质检护照（含真实加工窗口温湿度、三轴峰值电流与 MP4 回放），无任何隐私或操控泄露 |
| **M2** | 真实 OEE 综合效率 + PdM 预测性维护 + CSV 导出 | OEE 三因子（$A \times P \times Q$）实时计算、三轴电流对称度/热管理 PdM 诊断引擎与维保工单建议、`GET /api/v1/iot/export/report`（UTF-8 BOM CSV）、`dashboard.html` 升级 | 大屏准确展示 OEE 拆解、PdM 诊断与 `lab-03` 故障联动维保建议；导出 CSV 在 WPS/Excel 打开中文零乱码 |
| **M3** | 多工位云制造资源池智能排产（APS-Lite） | `GET /api/v1/iiot/dispatch/recommend`、下单 `dispatch_mode=auto/manual`、审单可视化排产评分与一键改派 | 自动剔除离线工位（`lab-04`）与故障工位（`lab-03`），透明展示候选打分并优先健康空闲实机 |
| **M4** | 全站 MES/SCADA 术语重构 + 画布一键生成可扫工业追溯铭牌（P1） | `web/index.html`、`user.html`、`admin.html` 工业化升级；`web/js/nameplate.js` 复用本地 `encodeQrMatrix()` 生成激光高对比 QR 工业铭牌 + 可选外框切割层并绑定 `product_sn` | 1 键生成含 `/p/{sn}` 的高对比铭牌并支持「切片预览」；实机雕刻后手机扫码 0.2 s 免登录直达该件数字质量护照 |
| **M5** | 全量单测、三端部署、实机验证与 PPT/剧本终稿 | `web/tests/test_iiot_industrial_platform.py`、云服务器与本地热备双端验收、`docs/` 剧本与 8 页 PPT 最终定稿（WPS 视觉审校全 PASS） | 全量单测 100% 通过；公网与断外网热备双模式闭环畅通；本地 `main` 提交干净（不 `git push`） |

---

## 详细设计要点

### 1. 工业互联网标识规范与短码解析
- 设备标识：`88.100.MT/DEV-{device_id}`
- 产品单件标识：`88.100.MT/PROD-{sn}`（`sn` 为 10 位紧凑唯一码，例如 `261220A3F9`）
- 短解析入口：`<origin>/p/{sn}`（公网约 34 字符，落入 QR Version 2/3，单模块在 24×24 mm 标牌上可达 ~0.9 mm，确保激光雕刻在木板/氧化铝上稳定秒扫）

### 2. 数据真实性与脱敏规范
- **加工窗口实测质量快照**：工单标记 `completed` 时，按 `[started_at, finished_at]` 窗口聚合 `telemetry_series` 的真实温度均值/峰值、湿度均值、M1/M2/Z 三轴峰值相电流与阈值对比，固化到 `orders.qc_snapshot_json`；
- **严格脱敏**：`/api/v1/public/passport/{sn}` 仅输出产品标识、工位标识、批次、料厚、工艺摘要、工况统计、质检印章与只读 MP4 地址，不输出任何用户账号、会话令牌、内网 IP 或设备写接口。

### 3. OEE 与预测性维护（PdM）公式透明化
- **时间开动率 $A$**：统计窗内在线采样占比扣除严重故障停机段；
- **性能开动率 $P$**：结合完工工单速率与有效加工时长比率；
- **质量合格率 $Q$**：正常完结且无严重安全告警工单 / 全部已结工单；
- **PdM 诊断因子**：CoreXY `|avg(M1) - avg(M2)|` 对称度、三轴峰值占过流阈值比例、SHT4x 温湿度越限与告警频次。
