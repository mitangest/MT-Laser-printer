# MT-Laser 工业互联网精密激光柔性微制造平台 — 工程技术附件册

> **文档用途**：竞赛现场供评委查阅、答辩备查与打印随附（完整覆盖指导教师要求之 **架构图、网络拓扑图、设备接线图、数据流转图、采集点位表、IP/端口与访问控制策略表、RBAC 权限矩阵、需求—功能—技术对应表、接口与数据库表结构、真/仿边界声明、五步法故障排查实录**）。
> **安全规范**：本文档严格遵守工业信息安全要求，**不包含任何公网服务器真实 IP、口令、Token 或 SSH 私钥**。

---

## 1. 系统总体架构图（感知控制 — 工业网络与边缘 — 平台 — 工业 APP 与安全）

```mermaid
flowchart TD
    subgraph L1["感知与现场控制层 (OT Field · STM32F407VET6 + FreeRTOS)"]
        S1["SHT4x 温湿度 (I2C PB8/PB9)"]
        S2["三路 Emm42 V5.0 闭环步进 (UART 115200 8N1)"]
        S3["PB1/PB0 硬限位 & 实体急停"]
        A1["40W 450nm 激光器 (TIM5_CH4 256级PWM)"]
        A2["WS2812B 64珠灯环 / 蜂鸣器(TIM2_CH4) / 排烟风扇"]
        MCU["STM32F407VET6\n10ms高优轨迹环 + 5ms空闲中点采电流\n48KB双区防砖BL + Sector 7 NVM"]
        S1 & S2 & S3 --> MCU
        MCU --> A1 & A2
    end

    subgraph L2["工业边缘网关与双网融合层 (IIoT Edge · 国产地平线 RDK X5)"]
        HMI["PySide6 本地工业 HMI & 64段流控引擎"]
        RULES["EdgeRuleEngine 离线自治\n断网100ms本地急停断光+排烟"]
        SPOOL["Store-and-Forward 断网环形缓存\noffline_spool.jsonl 重连自动补传"]
        CAM["按需 H.264 编码(0观众0%CPU) & 延时MP4"]
        NET["有线以太网(10.42.0.*) + 无线Wi-Fi 双网"]
        MCU <-->|"USB CDC 确定性帧"| HMI
        HMI <--> RULES
        RULES --> SPOOL
        HMI --> CAM
        SPOOL & CAM --> NET
    end

    subgraph L3["工业互联网平台层 (4C4G 云主机 / local_lan_kit 孤岛热备)"]
        OT_EP["OT直连入口 :8443 TLSv1.3\n仅放行4设备端点 · 其余444静默"]
        IT_EP["IT隔离入口 Cloudflare Tunnel HTTP/2\nhttps://mitangest.work"]
        MQTT["Mosquitto MQTT v3.1.1\n物模型 / LWT / Device Shadow"]
        CORE["aiohttp 工业云中枢 + SQLite 时序库\nOEE三因子 · PdM诊断 · APS-Lite排产\n88.100.MT 标识解析 · 审计日志 · FOTA仓库"]
        NET <-->|"MQTT+WSS双轨 / :8443直连"| OT_EP --> MQTT & CORE
        MQTT <--> CORE
        CORE <--> IT_EP
    end

    subgraph L4["工业 APP 与多端可视化层 (零外部 CDN)"]
        U1["工艺员端 /user.html\n一键可扫铭牌 · 虚拟切片预仿真 · APS下单"]
        U2["产线总控 /admin.html\nMES审单改派 · H.264监控 · FOTA · 审计"]
        U3["SCADA大屏 /dashboard.html\n真实OEE · PdM维保工单 · Canvas波形 · CSV"]
        U4["产品数字质量护照 /p/{sn}\n免登录严格脱敏 · 质检印章 · 延时MP4"]
        IT_EP <--> U1 & U2 & U3 & U4
    end
```

---

## 2. 工业网络拓扑与安全分区图（有线抗干扰主干 + 无线终端双网融合）

```mermaid
flowchart LR
    subgraph ZONE_OT["OT 设备现场区（物理隔离）"]
        STM["STM32F407 控制板\n(无公网IP)"]
        RDK["RDK X5 边缘网关\n有线主干: 10.42.0.101\n无线备链: Wi-Fi DHCP"]
        STM <-->|"USB CDC"| RDK
    end

    subgraph ZONE_DMZ["网络边界与 OT/IT 分流区"]
        OT8443["Nginx OT 专用口 :8443\nTLSv1.3 正规IP证书\n白名单4端点 / 其余444"]
        CFT["Cloudflare Tunnel\nHTTP/2 隐藏源站IP"]
    end

    subgraph ZONE_CLOUD["工业云平台区 (127.0.0.1 内网绑定)"]
        MQ["Mosquitto Broker\n127.0.0.1:1883"]
        WEB["mt-laser-web\n127.0.0.1:8085"]
        OT8443 -->|"强Token/MQTT鉴权"| MQ & WEB
        CFT -->|"仅Web/H264反代"| WEB
    end

    subgraph ZONE_IT["IT 监控与操作终端区"]
        PC["主控笔记本\n/admin.html & /dashboard.html"]
        PHONE["团队演示手机\n/user.html & /p/{sn}"]
        CFT <--> PC & PHONE
    end

    subgraph ZONE_ISLAND["断外网孤岛热备区 (local_lan_kit · 30s切换)"]
        LAPTOP_HUB["主控笔记本本地全栈\n0.0.0.0:8085 + 内嵌MQTT :1883"]
        RDK -.->|"有线直连 10.42.0.*"| LAPTOP_HUB
        PHONE -.->|"无线热点 192.168.137.*"| LAPTOP_HUB
    end

    RDK <-->|"OT直连 RTT~75ms"| OT8443
```

---

## 3. 端-边-云核心数据流转图（含断网缓存与重连自动补传）

```mermaid
sequenceDiagram
    participant OT as STM32F407 (OT)
    participant EDGE as RDK X5 边缘网关
    participant CLOUD as 工业云平台 (MQTT+Web)
    participant APP as 工艺员/SCADA/数字护照

    OT->>EDGE: 10ms 轨迹周期 + 5ms 空闲中点上报 SHT4x/三轴电流/限位
    EDGE->>EDGE: EdgeRuleEngine 100ms 离线安全判定（超限直发急停+排烟）
    alt 网络在线
        EDGE->>CLOUD: MQTT thing/property/post + thing/event/post (QoS 1)
        CLOUD->>APP: WebSocket/SCADA 实时曲线、OEE/PdM 刷新
    else 现场断网 / 拔网线
        CLOUD->>APP: LWT + 12s 心跳巡检精准标红「已离线」（严禁切仿真）
        EDGE->>EDGE: 离线遥测(5s/点)与事件原子落盘 offline_spool.jsonl (FIFO)
        EDGE->>EDGE: 本地 HMI 与安全自治 100% 照常运行
    end
    Note over EDGE,CLOUD: 网络恢复重连
    EDGE->>CLOUD: 触发 flush_offline_spool() 按原时间戳补传 (replayed=True)
    CLOUD->>CLOUD: 无损回填 telemetry_series 曲线空缺 + 事件标[补传]入库
    CLOUD->>APP: 大屏推送「边缘断网缓存补传完成」通知并自动补齐历史曲线
    APP->>CLOUD: 预签发 88.100.MT/PROD-{sn} → 实雕可扫铭牌 → 完工固化QC快照
    APP->>CLOUD: 扫实体铭牌免登录 GET /p/{sn} → 返回脱敏数字质量护照 + MP4
```

---

## 4. 需求 — 功能 — 技术对应表

| 典型工业痛点 / 业务需求 | 对应系统功能模块 | 核心技术选型与落地依据 | 工业量化收益 |
| :--- | :--- | :--- | :--- |
| 传统激光头易振纹重影、废件率高 | 256 级 45° 双遍精雕 + 虚拟切片预仿真 | CoreXY 低惯量结构 + 5–30 Hz ZV/EI 整形 + 速度自适应相位补偿 + 下单前烧灼/电子围栏预检 | 越界废件加工前 100% 拦截；二维码单码元 `0.67 mm` 手机秒扫 |
| 强能装备断网易失控或整线停产 | 端边离线自治 + 断网缓存补传 + 孤岛热备 | STM32 1 kHz 保护 + RDK `EdgeRuleEngine` 100 ms 急停 + `offline_spool.jsonl` 补传 + `local_lan_kit` 有线/无线双网热备 | 断网 100 ms 本地断光排烟；30 s 切孤岛不停产；重连 0 数据丢失 |
| 单机孤岛无法衡量产线效率与故障预测 | 零 CDN SCADA + 真实 OEE + PdM 诊断 | 5 ms 串口中点零丢拍采集三轴相电流 + `iiot_analytics.py` 计算 $A \times P \times Q$ 与双轴电流对称度/热管理自动签发维保工单 | 变事后抢修为预测性维护（曾实机定位单轴 `Kd` 56 倍出厂失配） |
| 多工位故障/离线混排易积压丢单 | APS-Lite 云制造资源池智能排产 | 综合在线/健康度/排队深度打分自动淘汰故障与离线工位 + 审单改派 + `order_id` 幂等顺延 | 自动规避故障/离线工位，消除重复下单与断单隐患 |
| 成品出厂无法关联真实加工工况 | `88.100.MT` 标识解析 + 实体可扫数字质量护照 | 本地 ISO/IEC 18004 QR（4 模块静区）+ 超短 `/p/{sn}` + 完工自动固化加工窗口遥测快照 + Range MP4 | 一物一码免登录脱敏溯源，扫码即可核验真实温湿度/电流与视频 |
| 现场无线拥堵、OT 暴露风险与刷机变砖 | OT/IT 物理分流 + RBAC 审计 + 四重防砖 FOTA | RDK 有线主干+无线双网、`:8443` 仅 4 端点其余 `444`、`audit_logs` 审计、ARM 向量表校验 + 48 KB Bootloader | OT 直连 RTT `~75 ms`；越权 `403` 全留痕；远程升级 100% 防变砖 |

---

## 5. 设备清单、STM32 电气接线映射与国产化软硬件清单

### 5.1 核心硬件与国产化清单

| 类别 | 设备 / 元器件型号 | 数量 | 角色与国产化说明 |
| :--- | :--- | :---: | :--- |
| 边缘工业网关 | **地平线 RDK X5**（国产 BPU/ARM64 Linux） | 1 | **国产核心算力网关**：流控、离线规则自治、断网缓存补传、按需 H.264、有线/无线双网 |
| OT 主控板 | STM32F407VET6（168 MHz, 512 KB Flash） | 1 | FreeRTOS 硬实时运动控制、48 KB 双区防砖 Bootloader、Sector 7 NVM |
| 闭环伺服步进 | **国产张大头 Emm42 V5.0**（M1/M2 CoreXY + Z 轴） | 3 | **国产闭环驱动**：20 kHz FOC、实时回传相电流 `0x27`、在线读写 PID/细分/开闭环 |
| 激光加工模组 | 40W 450nm 蓝紫光半导体激光头（带风冷） | 1 | TIM5_CH4 256 级动态 PWM 精准调光与 5% 弱光定位 |
| 环境与安全传感 | SHT4x 高精度温湿度模块 + 常开机械限位 + 实体急停 | 1 套 | 光学腔体热/湿监控、X/Y 机械零点标定与物理一票否决急停 |
| 声光与排烟执行 | WS2812B 64 珠工业灯环 + 无源蜂鸣器 + 24V 排烟风机 | 1 套 | 待机绿/加工蓝/告警红三态指示、0.5 s 节点蜂鸣、高电平联锁排烟 |
| 视觉监控单元 | USB UVC 工业监控摄像头（俯视对焦 280×180 mm 台面） | 1 | 按需 H.264 直播、单件延时 MP4 归档、抗 450nm 蓝光视觉安全演练 |

### 5.2 STM32F407VET6 关键电气接线映射表

| 引脚 / 外设 | 连接对象 | 信号类型 / 参数 | 安全与工程说明 |
| :--- | :--- | :--- | :--- |
| `PB1` | X 轴左上角限位开关 | 数字量输入（常开，对地拉低） | 1 kHz 安全任务实时捕获，触发即 `0xFE` 急停 |
| `PB0` | Y 轴左上角限位开关 | 数字量输入（常开，对地拉低） | 1 kHz 安全任务实时捕获，与 X 限位构成硬原点保护 |
| `PB8 / PB9` | SHT4x 温湿度传感器 | I2C1（SCL / SDA） | 1 Hz 读取温度/湿度，掉线立即上报 `NA` 并置 `sensor_fault` |
| `TIM5_CH4` | 40W 激光器 PWM 控制端 | 高频 PWM（0–1000‰） | 急停、离线过温或软限位越界时硬件级立即归零断光 |
| `TIM2_CH4 (PB11)` | 无源蜂鸣器驱动电路 | PWM 音频输出 | 上电完成、回零完成、开始/结束加工统一 0.5 s 短鸣提示 |
| `PB10` | 系统运行状态 LED | 数字量输出 | Bootloader 升级窗口 5 Hz 快闪；App 正常运行 0.5 Hz 慢闪 |
| `UART1/2/3` | M1 / M2 / Z 三路 Emm42 V5.0 | 串口 `115200 8N1` | 10 ms 下发 `0xFD`（1.13 ms），5 ms 中点轮询 `0x27`（0.26 ms） |
| `USB OTG FS` | RDK X5 边缘网关 | USB CDC 虚拟串口 | 确定性命令/遥测帧通道，与摄像头采集 USB 通道逻辑隔离 |

---

## 6. 工业数据采集点位表（核心考查证据）

| 点位编码 | 点位名称 | 物理接口 / 协议地址 | 数据类型 | 单位 | 采集 / 上报周期 | 默认预警 / 保护阈值 | 业务与分析用途 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `TEMP` | 光学腔体温度 | I2C1 SHT4x (`0x44`) | `float` | `°C` | 端 1 Hz / 云 2 Hz / 库 5 s | `≥42.0°C` 强开排烟；`≥55.0°C` 急停断光 | 离线热保护、SCADA 曲线、PdM 热管理、数字护照 QC |
| `RH` | 光学腔体相对湿度 | I2C1 SHT4x (`0x44`) | `float` | `%RH` | 端 1 Hz / 云 2 Hz / 库 5 s | `≥70.0%RH` 受潮预警 | 镜片防凝露、板材受潮工艺提示、数字护照 QC |
| `M1C` | CoreXY A 轴相电流 | Emm42 UART `0x27` (M1) | `uint16` | `mA` | 运动 5 ms 空闲中点 / 空闲 250 ms | 硬件过流 50–1000 mA 可调；云端高负载 `≥650 mA` | 限位失效防撞、PdM 双轴电流对称度诊断、护照 QC |
| `M2C` | CoreXY B 轴相电流 | Emm42 UART `0x27` (M2) | `uint16` | `mA` | 运动 5 ms 空闲中点 / 空闲 250 ms | 同上；`|M1-M2| ≥ 85 mA` 失配扣分 | 识别同步带张力不均与 PID 漂移，自动生成 `WO-PDM-XY` |
| `ZC` | Z 轴丝杆相电流 | Emm42 UART `0x27` (Z) | `uint16` | `mA` | 运动 5 ms 中点 / 空闲 250 ms | 硬件过流防撞（Sector 7 持久）；云端 `≥650 mA` | 丝杆负载监测与 `WO-PDM-Z` 诊断 |
| `X / Y / ZM` | 三轴实时物理坐标 | STM32 轨迹规划器 | `float` | `mm` | 10 ms 内部 / 2 Hz 上云 | X `0..280`、Y `0..180`、Z `-56.0..0` | 数字孪生实时位置、防越原点与 `-56 mm` 防撞底板 |
| `XH / YH / ZH` | 三轴回零校准标志 | PB1/PB0 限位 + Z 归零状态 | `bool` | `0/1` | 事件即时 / 2 Hz 上云 | 未回零禁止启动加工工单 | 全周期工艺防呆闭环 |
| `LASER` | 激光实时输出功率 | STM32 `TIM5_CH4` CCR | `uint16` | `‰` (`%`) | 1 kHz 控制 / 2 Hz 上云 | 0–1000‰（急停强制归 0） | 激光工时与单件估算能耗 (Wh) 统计 |
| `FAN` | 排烟风扇联锁状态 | STM32 GPIO 输出 | `bool` | `0/1` | 即时上报 | 加工态或 `TEMP ≥ 42°C` 自动置 `1` | 光学腔体散热排烟监控 |
| `STATE` | 设备主运行状态机 | STM32 状态机枚举 | `enum` | — | 即时上报 | `IDLE / PRINTING / HOMING / ESTOP` | OEE 开动率计算、FOTA 互锁、APS 排产评估 |
| `M1/M2 PID & MDRV` | 闭环驱动 PID / 细分 / 开闭环 | Emm42 `0x21`/`0x42`/`0x1F` | `struct` | — | 按需诊断读写 | 出厂对齐 `18000/10/18000`，失配高亮告警 | 伺服在线诊断与机械波浪纹排查 |

---

## 7. IP / 端口 / 协议规划表 & 访问控制策略表

### 7.1 网络参数与协议规划表

| 网段 / 通道 | IP / 端口规划 | 承载协议 | 通信方向 | 用途与工程说明 |
| :--- | :--- | :--- | :---: | :--- |
| **有线以太网抗干扰主干** | `10.42.0.1`（主控端）↔ `10.42.0.101`（RDK X5） | TCP/IP / SSH / HTTP / MQTT | 双向 | 现场有线直连或交换机主干，避开 2.4 GHz 无线信道拥堵与干扰 |
| **无线终端协作网** | `192.168.137.1`（热点）↔ `192.168.137.*`（手机/备链） | IEEE 802.11 / HTTP / WS | 双向 | 团队演示手机接入，与有线主干由笔记本本地 Hub `0.0.0.0` 无缝桥接 |
| **公网 OT 边缘直连通道** | `<云服务器公网IP>:8443` | TLSv1.3（Let's Encrypt IP 证书）+ WSS / HTTPS | RDK → 云端 | 国内直连 RTT `~75 ms`，承载 MQTT-over-WSS、WSS 视频与 FOTA 拉包 |
| **公网 IT 监控访问入口** | `https://mitangest.work:443` | Cloudflare Tunnel HTTP/2 + HTTPS | 浏览器 → 云端 | 隐藏云服务器真实公网 IP，承载 MES / SCADA / 数字护照页面 |
| **云端内部服务监听** | `127.0.0.1:8085`（Web）、`127.0.0.1:1883`（Mosquitto） | HTTP / MQTT v3.1.1 | 仅本机回环 | 不直接对公网暴露，统一由 Nginx / Cloudflare 经鉴权反代 |
| **孤岛热备临时放行端口** | `0.0.0.0:8085`（Web/H264）、`0.0.0.0:1883`（内嵌 MQTT） | HTTP / WS / MQTT v3.1.1 | 仅局域网 | `firewall_ctrl.ps1` 按需放行，赛后 `4_停止并一键清理恢复电脑.bat` 一键撤销 |

### 7.2 网络安全分区与访问控制策略表

| 边界位置 | 放行策略（白名单） | 拦截 / 处置动作 | 安全目的 |
| :--- | :--- | :--- | :--- |
| Nginx OT 专用 `:8443` | 仅放行 `/mqtt`、`/ws/rdk-bridge`、`/api/v1/bridge/*`、`/api/v1/firmware/*/download` 4 条设备端点 | 根路径 `/` 及任意扫描/网页路径一律返回 **`444` 静默断连** | 最小化 OT 暴露面，防公网爬虫与越权扫描 |
| MQTT Broker | 必须携带独立设备凭据（`username + password`） | 匿名连接拒绝；异常断线触发 LWT 遗嘱即时标红离线 | 防止非法设备接入与假在线欺骗 |
| Web 管理与控机 API | 必须携带 `HttpOnly` 管理员会话 Cookie | 未登录 `401`；普通工艺员调用控机/删单/导出/FOTA 强制 **`403` 并写入 `audit_logs`** | 落实工业 RBAC 权限最小化 |
| 公开护照 `/p/{sn}` | 仅放行脱敏只读查询与已完工单延时 MP4 | 剥离 `username`/`reviewed_by`/`lan_ip`/`token`/`password`；未完工 MP4 返回 `404` | 防止外网扫码泄露产线操作员与内网拓扑信息 |

---

## 8. 账号权限矩阵（RBAC）

| 功能 / 接口能力 | 匿名扫码（`/p/{sn}`） | 工艺员（`user` · `/user.html`） | 管理员（`admin` · `/admin.html` & `/dashboard.html`） | 边缘设备（`rdk-bridge` / MQTT） |
| :--- | :---: | :---: | :---: | :---: |
| 查看脱敏产品数字质量护照 & 完工 MP4 | ✅ 允许 | ✅ 允许 | ✅ 允许 | — |
| 预签发工业标识 / 一键生成可扫铭牌 | ❌ `401` | ✅ 允许 | ✅ 允许 | — |
| 虚拟切片预仿真 & APS-Lite 寻优下单 | ❌ `401` | ✅ 允许 | ✅ 允许 | — |
| 查看本人订单 / 撤回待审订单 | ❌ `401` | ✅ 仅本人 | ✅ 全部订单 | — |
| 审单批准 / 改派工位 / 驳回 / 删单 | ❌ `401` | ❌ `403`（写审计日志） | ✅ 允许 | — |
| 激光/电机点动、回零、围栏编辑、Shadow 下发 | ❌ `401` | ❌ `403`（写审计日志） | ✅ 允许 | ✅ 仅响应签名服务调用 |
| SCADA OEE/PdM/审计日志/UTF-8 CSV 导出 | ❌ `401` | ❌ `403` | ✅ 允许 | — |
| 远程 FOTA 入库与触发刷写 | ❌ `401` | ❌ `403` | ✅ 允许（受四重防砖互锁） | ✅ 二次校验 SHA-256 后烧录 |

---

## 9. 核心接口清单、MQTT 物模型 Topic 树与数据库表结构

### 9.1 MQTT v3.1.1 标准物模型 Topic 树

| Topic 路径 | 方向 | QoS / Retain | 说明 |
| :--- | :---: | :---: | :--- |
| `mtlaser/v1/{did}/thing/property/post` | 边 → 云 | `QoS 0`（补传 `QoS 1`） | 2 Hz 实时属性上报；断网重连补传带 `replayed=true` 与原始 `ts` |
| `mtlaser/v1/{did}/thing/event/post` | 边 → 云 | `QoS 1` | 急停、过温、FOTA 终态、断网补传汇总（`edge_offline_replayed`） |
| `mtlaser/v1/{did}/shadow/desired` | 云 → 边 | `QoS 1 / Retain` | 云端期望安全阈值下发，边缘自动合并持久化并同步规则引擎 |
| `mtlaser/v1/{did}/shadow/reported` | 边 → 云 | `QoS 1 / Retain` | 边缘上报实际生效配置与版本，消除云端 `delta` |
| `mtlaser/v1/{did}/service/invoke` & `reply` | 双向 | `QoS 1` | 异步 RPC 控制与状态查询通道（超时自动回退 WSS） |
| `mtlaser/v1/{did}/status/lwt` | 边 → 云 | `QoS 1 / Retain` | 设备掉电/断网遗嘱机制，配合 12 s 巡检实现真实离线标红 |

### 9.2 核心 RESTful API 与 SQLite 数据表汇总

- **核心 REST 接口**：
  - 认证与设备：`/api/v1/auth/login|me|logout`、`/api/v1/devices`、`/api/v1/device/status`、`/api/v1/logs`（审计日志）
  - 工业互联网 P0+P1：`POST /api/v1/iiot/reserve_sn`、`GET /api/v1/iiot/dispatch/recommend`、`GET /p/{sn}`、`GET /api/v1/public/passport/{sn}[/timelapse]`、`GET /api/v1/iot/export/report?type=orders|events|telemetry`
  - 排产与切片：`POST /api/v1/slice/preview`、`POST /api/v1/orders`、`POST /api/v1/orders/{id}/approve|reject|cancel`
  - 运维与安全：`GET /api/v1/iot/overview`（含 OEE/PdM）、`GET /api/v1/iot/timeseries`、`GET/POST /api/v1/iot/events`、`POST /api/v1/devices/{id}/shadow/desired`、`/api/v1/firmware/*`
- **SQLite 核心数据表（[db.py](file:///D:/code/projects/MT-Laser-printer/web/server/db.py)）**：
  - `users` / `sessions`（RBAC 账户与会话）
  - `devices` / `device_shadows`（多工位资产档案、在线态与影子版本）
  - `orders`（工单全生命周期、含 `product_sn`、`batch_no`、`started_at`、`finished_at`、`qc_snapshot_json`、`dispatch_mode`、`dispatch_note`、`timelapse_path`）
  - `telemetry_series`（时序库：7 天滚动保存温湿度、三轴电流、激光功率、运行态，支撑 OEE/PdM/护照 QC/断网补传回填）
  - `device_events`（告警与边缘事件时间线 + 抓拍存证 + 确认状态 `acked`）
  - `firmware_releases` / `ota_tasks`（FOTA 固件库与可观测升级状态流）
  - `audit_logs`（全站操作与安全越权审计留痕）

---

## 10. 真实硬件联调 vs 演示集群仿真边界声明（答辩透明表态）

| 能力模块 | 真实度属性 | 客观说明 |
| :--- | :---: | :--- |
| `mt-laser-ubuntu` 机台全部运动、激光雕刻、SHT4x 温湿度、三轴 Emm42 闭环电流、限位/急停、H.264 监控、延时 MP4、实体可扫铭牌、断网 10 s LWT 离线与断网本地缓存补传 | **100% 真实物理硬件联调** | 现场可对 SHT4x 呼气实时看曲线抬升、现场实雕实体可扫铭牌、现场拔网线看 10 s 真实标红离线与插回自动补传 |
| 4 台虚拟演示工位（`mt-laser-lab-01~04`） | **可开关的多机台车间扩展仿真** | 仅用于在不故意损坏物理真机的前提下，向评委完整演示车间级多工位状态墙、`lab-03` 双故障 PdM 维保工单生成与 APS-Lite 故障/离线避障；右上角可一键关闭，且**真机离线绝不偷切仿真** |
| 端侧摄像头明火检测 | **零风险安全演练模式** | 因 40W 450nm 强反射光易引发纯 RGB 误停废件，实机主防线由确定性硬件+传感守底线，视觉明火保留为安全演练与红外热像仪拓展接口 |

---

## 11. 典型工业故障诊断实录（「现象 — 排查 — 定位 — 修复 — 验证」五步法）

### 案例 1：CoreXY 高速扫描持续 Y 向波浪纹与待机抖动（硬件 + 固件联合排错）
1. **现象**：40 mm/s 以上纯 X 轴水平光栅扫描时线条出现持续周期性波浪纹，且静止待机时 M1 电机有轻微异响与 `26~74 mA` 抖动电流。
2. **排查**：先排除机械皮带松动，再用自研 Emm42 在线诊断指令（`0x21`/`0x42`）回读 M1 与 M2 驱动器内部参数。
3. **定位**：发现 M1 驱动器出厂配置异常：`Ki=20`（2 倍）、**`Kd=1024000`（为 M2 默认值 `18000` 的 56.9 倍）**，导致 CoreXY 双电机闭环刚度与相位严重失配。
4. **修复**：重构 RDK 电机诊断弹窗增加「双电机参数失配红色告警」与真实 42 系出厂对齐预设（`18000/10/18000`），同步开放 5–30 Hz ZV/EI 输入整形共振频率可调并持久化至 Sector 7。
5. **验证**：对齐参数并叠加 45° 斜扫后，待机电流降至 `6 mA` 零抖动，测试网格与 256 级样板波浪纹彻底消除，且这套电流对称度判据直接沉淀为云端 PdM 诊断规则。

### 案例 2：手动点动与回零周期性颤抖丢拍（OT 实时通信排错）
1. **现象**：手动长按与自动回零时存在约 10–12 Hz 周期性微小顿挫。
2. **排查**：分析 STM32 UART 串口时序与 FreeRTOS 任务调度周期。
3. **定位**：原逻辑在 10 ms 运动拍内直接串行插入 `0x27` 电流查询并跳过当前步进下发，叠加 `1.12×` 超速导致每拍提前撞终点急刹。
4. **修复**：将 `motionTask` 提升至 `osPriorityHigh` 固定累加节拍，把 `0x27` 轮询精准迁移至 10 ms 节拍正中 **5 ms 串口空闲中点**（前后各留 >3.8 ms 空闲窗），引入 25 ms 前瞻缓冲与软启动斜坡。
5. **验证**：STM32 宿主机单测断言 0 丢拍且帧间隔 `≥ 4 ms`，实机长按与回零全程丝滑无顿挫。

### 案例 3：公网高延迟与闲置休眠锁导致审单偶发不启动（网络与系统联调排错）
1. **现象**：早期全部设备流量经 Cloudflare 跨境转发，控制与快照延迟高；偶发管理员审批通过后工单停在队列不自动开打。
2. **排查**：分段测 RTT 与追踪 `approve` → RDK `job_queue` 状态机日志。
3. **定位**：跨境隧道导致设备大包抖动；设备空闲锁屏休眠后 `inhibited=True` 与急停硬锁共用判断逻辑，阻塞了合法远程开单。
4. **修复**：开辟国内专用 `:8443` TLSv1.3 OT 直连通道（RTT 降至 `~75 ms`），区分「空闲软休眠（审单可安全唤醒）」与「急停/过温硬安全锁（绝对拦截）」，并加固 `order_id` 幂等与完工顺延机制。
5. **验证**：云端 0.25 s 优雅重启与连续多单压力测试 100% 自动顺延通过，全部 220 项三端自动化单测绿灯。

---

## 12. 职业本科“岗课赛证融通 / 三真项目 / 推广价值”总结

- **岗课赛证融通**：完整对标国家职业技能标准 **《工业互联网运维员》** 与 **《工业互联网工程技术人员》** 的「组网—解析—采集—开发—安全—运维」六大核心能力模块，将嵌入式实时控制、工业通信、边缘计算与云制造平台贯通为一体化工程实训载体。
- **三真项目与国产化特色**：以**真实工业装备、真实传感器/伺服数据、真实定制铭牌微制造任务**为牵引，核心边缘算力选用 **国产地平线 RDK X5**、闭环伺服选用 **国产张大头 Emm42**、端边云代码全栈自主可控且零外部 CDN 依赖。
- **可复制推广价值**：单工位改造成本低、部署极简（自带 `local_lan_kit` 30 秒孤岛热备与 FOTA 远程运维），除激光微加工外，架构可直接横向复用于中小型数控雕刻机、3D 打印农场、点胶机与 SMT 辅机等离散柔性产线联网改造。
