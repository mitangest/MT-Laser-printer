# MT-Laser-printer 局域网打印队列与 PC 切片系统设计方案及分段实施规范

> **文档状态**：定版（v4 · 2026-12-14），可直接作为后续独立开发对话的实施蓝图与验收基线。  
> **仓库与分支**：`D:\code\projects\MT-Laser-printer`，工作分支 `main`（基线提交 `9b30e97`，已含 Z 轴 `-55.5 mm` 底板下限软限位保护）。  
> **关联已有文档**：[print_control.h](../stm32/App/print/print_control.h) · [print_pipeline_handover.md](../stm32/docs/print_pipeline_handover.md) · [usb_host_protocol.md](../stm32/docs/usb_host_protocol.md) · [device_panel.md](../rdk_x5/docs/device_panel.md) · [camera_plan.md](../rdk_x5/docs/camera_plan.md)

---

## 0. 已锁定核心需求与设计决策

1. **三层架构与部署演进**：
   - **当前阶段（局域网上传打印）**：**PC 桌面客户端（Python + PySide6）**本地完成全部切片、排版与越界校验 → 局域网上传不可变 `.mtjob` 切片包至 **RDK X5 指挥端** → RDK 维护持久化打印队列并经 USB v3 流式指挥 **STM32F407VET6** 实时执行。
   - **后续阶段（公网远程打印）**：`.mtjob` 格式、REST/WS 消息 Schema 与队列接口完全同构；公网阶段仅在 PC 与 RDK 两侧外挂 `CloudRelayTransport`（RDK 主动出站 TLS WSS 连公网服务器），**不改切片器、不改 `.mtjob`、不改 STM32 固件**。
2. **自动启动出光权限**：已配对的 PC 客户端下发打印任务（`auto_start=true`）后，若设备空闲且前置安全互锁全绿，**由 RDK 自动执行料高就位、开排烟并启动出光打印，无需到 RDK 触屏二次手动点击**。若上传时已有作业在运行，则排队入队；前序任务完成后队列下一项等待操作员换料并由 PC 或 RDK 任一端启动。
3. **严格越界拦截与精确标红**：图稿任意带光部分超出已标定的矩形或异形多边形范围时，**严格拒绝打印（禁止静默裁剪）**，PC 画布将**超出部分精确高亮标红**并提示越界方向/距离，要求用户手动调整至 100% 合法后方可下发；RDK 入队与启动前执行二次硬校验。
4. **40W 激光头两级动态调光**：
   - 第一级（PC 切片期）：依据 **料板材料档案 × 打印内容类型**（位图浅雕 / 线条雕刻 / 填充深雕 / 折痕半切 / 贯穿切割）自动分配差异化功率、速度、拐角底限、遍数与 Z 下沉量。
   - 第二级（STM32 执行期）：每 10 ms 依据实时合成速度与段目标速度比值动态调制 PA3 10 kHz PWM（`0..1000` 千分比 = **`0.04 W/档`**），彻底消除 40W 激光在起止点与急弯处的过烧起火风险。
5. **自动 / 手动双模定料高**：同时支持自动多触 `Z_PROBE` 定料高对焦、手动 Z 轴微调直接锁存焦面，以及基于空台面基准输入料板厚度推算焦面。
6. **5% 激光标点定矩形 / 异形范围**：STM32 新增独立 `AIM=ON[,permille]` 弱光瞄准模式（默认 `50` = **5.0%**，40W 安全硬上限 `<= 50`，支持 `0.5%–5.0%` 微调，**30 秒静止自动关光**），支持 2 点矩形与 3–32 点异形多边形（含凹多边形）采点、非自相交校验、安全内缩与 5% 弱光沿边巡检。
7. **PC 实时摄像头监控 & 打印前可选延时摄影（默认关闭）**：PC 客户端可低延迟实时查看 RDK 上 H200S 摄像头画面（流畅 10 fps / 高清 2 fps 切换），辅助远程 5% 标点与调焦；打印前选项可按次设置该次打印是否开启延时摄影，**严格默认关闭**。

---

## 1. 硬件与工程环境基线（新对话必读）

| 项目 | 实测参数 / 路径 |
| --- | --- |
| **主仓库** | `D:\code\projects\MT-Laser-printer`，分支 `main`（**严禁 `git push`**，所有提交留在本地 `main`） |
| **STM32 硬件** | STM32F407VET6（168 MHz，128 KB SRAM 已用 `55.4 KB / 42.3%` + 64 KB CCMRAM 全空，320 KB App Flash 已用 `80.2 KB / 24.5%`），FreeRTOS 4 任务（`motionTask = osPriorityHigh`，`defaultTask = osPriorityAboveNormal`） |
| **工作台行程（硬边界）** | `X ∈ [0.0, 280.0] mm`、`Y ∈ [0.0, 180.0] mm`（CoreXY GT2-20 `40.0 mm/圈`, `12800 ppr`, `3.125 µm/脉冲`, 最大 `220 RPM ≈ 146.7 mm/s`）；**`Z ∈ [-55.5, 0.0] mm`**（`Z_MAX_DOWN_MM = 55.5f`, `12.0 mm/圈`, `0.94 µm/脉冲`，向上至顶部 `0.0 mm`，向下严禁超 `-55.5 mm`） |
| **激光 / 排烟 / 外设** | 40W 450 nm 激光 `PA3 / TIM2_CH4`（10 kHz PWM, `ARR=8399`, `0..1000` 千分比 = `0.04 W/档`）；排烟风扇 `PA15` GPIO 高电平启动；64×WS2812B `PB4`；SHT4x 温湿度 `PB8/PB9`；限位 `PB1(X)/PB0(Y)` 常开接 GND |
| **三路电机串口** | M1=`USART6`, M2=`USART3`, M3=`UART5`，均为 `115200 8N1` DMA；已验证 10 ms 固定相位流式 `0xFD`（1.13 ms）+ 25 ms 前瞻 + 5 ms 中点 `0x27` 过流轮询（0.26 ms） |
| **STM32 编译工具链** | `C:\Users\mitang\AppData\Local\stm32cube\bundles\gnu-tools-for-stm32\15.3.1+st.1\bin`、`cmake\4.4.3+st.1\bin`、`ninja\1.13.2+st.1\bin`；构建命令：`cmake --build --preset Debug` 与 `cmake --build --preset Release`（均须零告警） |
| **RDK X5 目标机** | 局域网 `10.42.0.101:22`，用户名/密码 `sunrise`/`sunrise`；8×Cortex-A55 @1.5GHz，Ubuntu 22.04，无硬件视频编解码器；上位机目录 `/home/sunrise/rdkx5/`，Python `/home/sunrise/rdkx5/.venv/bin/python`（含 `PySide6-Essentials 6.7.3`）；固件同步路径 `/home/sunrise/stm32.bin`；服务启停 `systemctl --user restart mt-laser-device.service`（**严禁 `sudo systemctl`**，**严禁自动刷写 STM32**，**严禁远程驱动真实电机或出光**） |
| **摄像头** | H200S UVC（`10bb:2b08`），[camera.py](../rdk_x5/mt_laser_device/camera.py) 单 `ffmpeg` 进程输出 `FrameHub.latest_preview()`（`640×360` RGB24 @ `10 fps`）与 `FrameHub.latest_full()`（原分辨率 MJPEG @ `2 fps`） |

---

## 2. 系统总体架构

```mermaid
flowchart LR
    subgraph PC["1. PC 桌面客户端 (pc_client/ · Python + PySide6)"]
        IMP["导入: SVG / 位图 / LightBurn·GRBL G-code"]
        CANVAS["2D 排版画布 (叠加异形围栏 · 越界标红禁发)"]
        SLICE["本地切片器 (40W 料板×内容分级 / 内孔优先 / TSP / RLE)"]
        PACK["不可变 .mtjob 包 (ZIP: meta.json + segments.bin + preview.png)"]
        PC_CAM["实时摄像头窗格 (10fps流畅 / 720P高清 · 辅助标点调焦)"]
        PC_NET["TransportBase: LanClient (当前) / CloudClient (未来公网)"]
        IMP --> CANVAS --> SLICE --> PACK --> PC_NET
        PC_CAM <--> PC_NET
    end

    subgraph RDK["2. RDK X5 设备指挥端 (rdk_x5/ · 1024x600 触控屏)"]
        LAN["局域网服务 lan_api.py (:8090 HTTP+WS · 6位PIN配对 · mDNS)"]
        CLOUD["未来: 公网中继 cloud_relay.py (出站 TLS WSS)"]
        JQ["持久化作业队列 job_queue.py (自动启动 / 排队 / 历史复打)"]
        CAL["标定管理 calibration.py (双模料高 + 5%激光矩形/异形围栏)"]
        STRM["流式推流器 print_streamer.py (预填充 / 批提交 / 续打)"]
        CTRL["DeviceController (唯一 USB 所有者与安全仲裁)"]
        UI["1024x600 本地触控屏 ('打印'页 + 标点/料高向导)"]
        CAM["H200S Camera + Timelapse (实时 MJPEG / 按次延时摄影默认关)"]

        LAN --> JQ
        LAN <--> CAL
        LAN <--> CAM
        CLOUD -.-> JQ
        JQ --> STRM --> CTRL
        CAL --> CTRL
        UI <--> JQ
        UI <--> CAL
        UI <--> CTRL
        CAM -.->|"按次勾选启用"| JQ
    end

    subgraph STM["3. STM32F407VET6 实时执行端 (FreeRTOS)"]
        HL["host_link.c (USB v3 路由: PRINT_* / AIM / Z_GOTO)"]
        ARB["motion_manager.c (手动/回零/打印独占仲裁)"]
        PC_FW["print_control.c (64段环形队列 + 前瞻 + 40W速度联动PWM)"]
        HW["3x Emm42 (10ms 0xFD + 25ms前瞻) + PA3 10kHz激光 + PA15风扇"]
        SAFE["1kHz 硬安全 (PB1/PB0限位 · XY过流 · 55°C过温 · 急停 · 心跳)"]
        HL --> ARB --> PC_FW --> HW
        SAFE -->|"瞬时关光+停机"| PC_FW
    end

    PC_NET <-->|"局域网 HTTP+WS (未来切公网)"| LAN
    CTRL <-->|"USB CDC v3 (12M / CRC16 / WINDOW=1)"| HL
```

---

## 3. 核心子系统技术规范

### 3.1 料高设定双模式（自动定料高 + 手动设定料高）
- 所有 Z 轴目标严格约束在 **`[-55.5, 0.0] mm`**（与 `Z_MAX_DOWN_MM = 55.5f` 一致，禁止越界）。
- **模式 A：自动定料高（`AUTO_PROBE`）**：XY 移至测高点（默认标定围栏几何中心或用户指定点）→ 调用现有 `Z_PROBE` 测得料板表面 `Z_surface = ZP` → 结合持久化的激光模组固定焦距抬升量 `focal_offset_mm` → 计算工作焦面 $Z_{\text{focus}} = \text{clamp}(Z_{\text{probe}} + \Delta Z_{\text{focal}},\; -55.5,\; 0.0)$ → 下发 `Z_GOTO` 精准就位。
- **模式 B1：手动调焦锁存（`MANUAL_DIRECT`）**：用户在 RDK 触屏或 PC 端微调 Z 轴升降（可配合 5% 弱光与实时摄像头看最小光斑或用定焦柱对焦），点击「将当前 Z 设为工作焦面」直接锁存当前 `ZM` 为 `Z_focus`。
- **模式 B2：手动输入料厚（`MANUAL_THICKNESS`）**：基于已标定并持久化的空台面基准 `Z_bed_mm`（默认约 `-55.5 mm`，可实测校准），输入当前料板厚度 $H_{\text{mat}}$ 自动计算 $Z_{\text{focus}} = \text{clamp}(Z_{\text{bed}} + H_{\text{mat}} + \Delta Z_{\text{focal}},\; -55.5,\; 0.0)$。
- **多遍切割 Z 轴逐遍下沉**：第 $k$ 遍平面 $Z_k = \max(-55.5,\; Z_{\text{focus}} - k \cdot \Delta Z_{\text{step}})$，每遍换层段由 STM32 在关光状态下独立执行 Z 定位。

### 3.2 5% 激光标点 & 手动设定矩形 / 异形可打印范围
- **STM32 弱光瞄准模式 `AIM=ON[,permille]` / `AIM=OFF`**：
  - 默认 `permille = 50`（5.0% = 2.0 W），可微调区间 **`5..50`（0.5%–5.0%）**，固件硬安全上限锁死 `<= 50`。
  - 前置条件：`XH=1, YH=1, ZH=1` 且不在打印中。
  - 允许在 `AIM=ON` 下自由使用 `HOLD`、`STEP`、`GOTO` 移动光斑（松手 `HOLD=STOP` 与 `GOTO` 到位后保持弱光常亮）；**连续 30 秒无移动/采点操作自动关光**并发 `EVT,AIM_TIMEOUT`；急停、`STOP`、限位、过流、休眠、USB 断连、`LINK_TIMEOUT` 均 `< 1 ms` 强制归零。
- **矩形标定（2 点法）**：开启弱光依次采集对角两点 $P_1, P_2$，自动规范化为轴对齐矩形。
- **异形多边形标定（N 点法，$3 \le N \le 32$）**：支持任意凸/凹多边形（L 形、边角料、避开压板夹具），支持撤销上一点、重采某顶点、清空、保存常用治具模板、可选安全内缩边距（Inset Margin，默认 `1.0 mm`）。闭合前校验：全顶点在 `[0..280]×[0..180]` 内、**非自相交（Simple Polygon）**、面积 $\ge 10\text{ mm}^2$。
- **5% 弱光沿边巡检（Trace Boundary）**：保持弱光按序慢速沿 `P1 → P2 → ... → Pn → P1` 走一圈肉眼复核。
- **严格越界拒打与精确标红**：PC 端对每条带光加工线段 $\overline{AB}$ 执行 **Ray Casting 点在多边形内 + 边相交检测**；只要任意端点落在围栏外或线段穿越围栏边，即在画布中将越界部分**精确加粗标红**并标出越界方向/毫米数，**禁用下发与打印按钮**；RDK 端入队和启动前执行完全一致的二次硬校验。

### 3.3 40W 激光头两级动态功率调节
- **第一级（PC 切片期：料板档案 × 内容类型分级）**：
  - 同一图稿可按图层/对象区分内容类型，自动按 **位图/浅雕 → 矢量雕刻 → 内孔切割 → 外框切断** 排序，并匹配 40W 初始预设库（支持用户微调与「功率×速度测试网格」生成）：

| 料板材质 | 内容类型 | 推荐速度 (mm/s) | 基准功率 (% / W) | 拐角动态底限 (%) | 遍数 / Z下沉 | 排烟策略 |
| --- | --- | ---: | ---: | ---: | --- | --- |
| 3mm 椴木板 | 贯穿切割 | 16–20 | 65–75% (26–30 W) | 20% | 1 遍 / 0 mm | 强制开，结束后延时 25 s |
| 5mm 椴木/胶合板 | 贯穿切割 | 10–14 | 80–85% (32–34 W) | 25% | 1–2 遍 / 1.5 mm | 强制开，结束后延时 30 s |
| 3mm 椴木板 | 线条 / 填充雕刻 | 55–70 | 12–20% (4.8–8.0 W) | 4% | 1 遍 / 0 mm | 强制开，结束后延时 20 s |
| 3mm 椴木板 | 位图 RLE 雕刻 | 60–80 | 10–18% (4.0–7.2 W) | 3% | 1 遍 / 0 mm | 强制开，结束后延时 20 s |
| 牛皮纸 / 卡纸 | 切割 / 浅雕 | 50 / 80 | 10% / 6% (4.0 / 2.4 W) | 2% / 1% | 1 遍 / 0 mm | 强制开，结束后延时 15 s |
| 3mm 黑色亚克力 | 贯穿切割 | 10–15 | 70–85% (28–34 W) | 20% | 1 遍 / 0 mm | 强制开，结束后延时 30 s |
| 皮革 (2mm) | 雕刻 / 切割 | 70 / 25 | 10% / 45% (4 / 18 W) | 3% / 15% | 1 遍 / 0 mm | 强制开，结束后延时 30 s |
| 阳极氧化铝 | 表面打标 | 35–55 | 40–65% (16–26 W) | 15% | 1 遍 / 0 mm | 强制开，结束后延时 20 s |

- **第二级（STM32 执行期：速度联动动态 PWM）**：
  - 在 `PrintControl_Tick()` 中按当前瞬时合成速度 $v_{\text{cur}}$ 与段目标速度 $v_{\text{nom}}$ 实时缩放 PA3 PWM：
    $$P_{\text{eff}} = \begin{cases} 0, & v_{\text{cur}} < v_{\text{cutoff}} \\ \text{clamp}\!\left(P_{\text{min}} + (P_{\text{cmd}} - P_{\text{min}}) \cdot \dfrac{v_{\text{cur}}}{v_{\text{nom}}},\; 0,\; P_{\text{cmd}}\right), & v_{\text{cur}} \ge v_{\text{cutoff}} \end{cases}$$
  - 40W 打印期间强制排烟常开，结束后默认延时排烟 `25 s`（按材料预设 `15–30 s`）；SHT4x 舱温超限（默认 **`> 55 °C`**）立即停光报警并保持强排风。

### 3.4 `.mtjob` 不可变切片包标准（PC 与 RDK 共享契约）
标准 ZIP 归档（扩展名 `.mtjob`），包含 3 个文件：
1. **`meta.json`**：
   ```json
   {
     "schema_version": 1,
     "job_uuid": "uuid4",
     "name": "logo_3mm_basswood",
     "machine": "MT-Laser-STM32F407",
     "created_at": "2026-12-14T15:00:00+08:00",
     "material": {"name": "3mm 椴木板", "thickness_mm": 3.0},
     "bounds_mm": {"min_x": 20.0, "max_x": 120.0, "min_y": 15.0, "max_y": 95.0},
     "region_hash": "sha256_of_calibrated_polygon_or_empty",
     "z_policy": {"mode": "auto_probe", "probe_x_mm": 70.0, "probe_y_mm": 55.0, "thickness_mm": 3.0, "z_step_mm": 0.0},
     "timelapse": {"enabled": false, "interval_s": 5},
     "fan_cooldown_s": 25,
     "min_power_permille": 40,
     "passes": 1,
     "total_segments": 1842,
     "est_seconds": 145,
     "segments_sha256": "..."
   }
   ```
2. **`segments.bin`**：定长小端二进制数组，每段 **28 字节**（`struct.Struct("<iiiIHHHHHH")`）：
   - `x_um` (`int32`), `y_um` (`int32`), `z_um` (`int32`)：目标绝对工作坐标（µm）
   - `feed_um_s` (`uint32`)：路径目标速度（µm/s）
   - `laser_permille` (`uint16`, `0..1000`)：段目标功率（`0` = 空移）
   - `min_power_permille` (`uint16`, `0..1000`)：动态调光拐角底限功率
   - `fan_flag` (`uint16`, `0|1`)：排烟风扇开关
   - `pass_idx` (`uint16`)：所属遍次（`0`-based）
   - `flags` (`uint16`)：bit0=`is_dynamic_pwm(M4)`, bit1=`is_z_only`, bit2=`is_raster_rle`
   - `reserved` (`uint16`)：固定 `0`
3. **`preview.png`**：`480×310` 轨迹预览图（红 = 加工路径，灰虚线 = 空移，绿 = 标定围栏）。

### 3.5 USB v3 协议扩展契约（严格兼容 `MAX_CMD=191`、`WINDOW=1`、CRC16）

- `INFO` 新增能力宣告（仅在 M1 验收通过后置 1）：`PRINT=1,PQUEUE=64,PVER=1,AIM=1`
- 新增命令：
  - `AIM=ON[,permille]` / `AIM=OFF` → `ACK,<seq>,AIM,EN=0|1,PWR=<0..50>`
  - `Z_GOTO=<z_mm>[,rpm]` → `ACK,<seq>,Z_GOTO,Z=<z_mm>,RPM=<rpm>`（仅允许 `ZH=1`、`LASER==0`、`-55.5 <= z_mm <= 0.0`、`8..150 rpm`）
  - `PRINT_BEGIN=<job_id>,<total_seg>[,<min_pwr>]` → `ACK,<seq>,PRINT_BEGIN,JOB=<id>,CAP=64,FREE=64,ST=BUF`
  - `PRINT_SEG=<job>,<seg1>,<x1>,<y1>,<z1>,<f1>,<p1>,<fn1>[,<x2>,<y2>,<z2>,<f2>,<p2>,<fn2>...]`（单帧 1–3 段，约 `<= 180` 字符）→ `ACK,<seq>,PRINT_SEG,JOB=<id>,ACC=<acc>,FREE=<free>`（队满 `NAK,<seq>,PRINT_SEG,4,QUEUE_FULL`，冲突 `NAK,<seq>,PRINT_SEG,3,SEG_CONFLICT`）
  - `PRINT_START=<job_id>` → `ACK,<seq>,PRINT_START,JOB=<id>,ST=RUN`（须已预填充 `>= min(16, total_seg)`）
  - `PRINT_PAUSE=<job_id>` → `ACK,<seq>,PRINT_PAUSE,JOB=<id>,ST=PAUSING`（停稳后发 `EVT,PRINT_PAUSED,JOB=<id>,SEG=<seg>`）
  - `PRINT_RESUME=<job_id>` → `ACK,<seq>,PRINT_RESUME,JOB=<id>,ST=RUN`
  - `PRINT_FIN=<job_id>` → `ACK,<seq>,PRINT_FIN,JOB=<id>,CLOSED=1`（末段到位关光后发 `EVT,PRINT_DONE,JOB=<id>,DONE=<total>`）
  - `PRINT_ABORT` → `ACK,<seq>,PRINT_ABORT,ST=ABORTED`
  - `PRINT_STAT` → `ACK,<seq>,PRINT_STAT,ST=<st>,JOB=<id>,ACC=<a>,ACT=<c>,DONE=<d>,FREE=<f>,CLOSED=<0|1>,FLT=<code>`
- 遥测 `TEL` 紧凑扩展（控制总帧长 `<= 265 B < 319 B`）：
  - 空闲：`...,PR=IDLE,AIM=0`
  - 打印中：`...,PR=RUN,PJ=<id>,PA=<acc>,PC=<done>,PF=<free>,AIM=0`（`PR` 取值 `IDLE/BUF/RUN/PAUSING/PAUSED/DONE/ABORT/FAULT`）
- 新增事件 `EVT`：`PRINT_PAUSED`、`PRINT_DONE`、`PRINT_UNDERRUN`、`PRINT_FAULT,<reason>`、`AIM_TIMEOUT`、`OVER_TEMP,C=<temp>`。

### 3.6 局域网 API 契约（`lan_api.py` `:8090` · 同时为未来公网协议规范）
- 认证：RDK 触屏生成 6 位配对码 → `POST /api/v1/pair` 换取持久化 `Bearer Token`；所有写接口、文件上传与视频流均校验 Token；通过 mDNS 广播 `_mtlaser._tcp.local.`。
- 接口清单：
  - `GET /api/v1/device/status` · `WS /api/v1/ws`（10 Hz 遥测、队列、打印进度、料高与围栏推送）
  - `GET / POST /api/v1/jobs`（`POST` 支持 `auto_start=true/false`）· `PATCH /api/v1/jobs/{id}/order` · `POST /api/v1/jobs/{id}/action`（`start/pause/resume/abort/requeue`，`start` 可覆盖本次料高与延时摄影开关）
  - `GET / POST /api/v1/calibration/height`（`auto_probe` / `set_manual` / `set_bed` / `set_thickness` / `set_focal_offset`）
  - `GET / PUT / POST /api/v1/calibration/region`（读取/保存围栏、`aim_on`、`aim_off`、`record_point`、`trace_boundary`）
  - `POST /api/v1/control/jog`（受控 XY/Z 低速微调，经 `DeviceController` 单线程仲裁，带 250 ms 租约）
  - `GET /api/v1/camera/stream?mode=live|hd`（实时 MJPEG：`live`=640×360@10fps 按需编码 `<3 ms`/帧，`hd`=1280×720@2fps 零编码复用 `FrameHub.latest_full()`，丢旧帧防积压，最多 2 路并发）
  - `GET /api/v1/camera/snapshot` · `POST /api/v1/camera/tier` · `GET /api/v1/media/timelapse/{job_id}`

---

## 4. 分段实施要求（供新对话逐阶段独立执行）

> **强制执行纪律（每个 Milestone 均须遵守）**：
> 1. 所有修改在 `D:\code\projects\MT-Laser-printer` 的 `main` 分支进行；**严禁 `git push`**，**严禁自动刷写单片机**，**严禁远程控制真实电机移动或开激光**。
> 2. 所有回复、代码注释、Docstring 与 Git Commit Message 统一使用**简体中文**（标识符、文件路径、技术术语保留英文）。
> 3. **禁止跨阶段偷跑或留空壳**：每完成一个 Milestone，必须跑通**既有全量回归单测 + 本阶段新增单测**、完成固件零告警构建（若涉及 STM32）或 RDK 远端部署与服务重启确认 `active`（若涉及 RDK），并在本地 `main` 分支产生一个独立、干净的提交后再进入下一阶段。
> 4. 不得破坏 STM32 CubeMX `USER CODE` 标记，不得破坏现有 USB v3 手动点动、一键回零、多触 Z 测高、OTA 升级、灯光与温度功能。

---

### Milestone 1：STM32 实时打印队列、`AIM` 5% 瞄准与 `Z_GOTO` 固件实现

- **目标**：在不依赖上位机 UI 的前提下，完整交付确定性、硬安全、可宿主机全路径验证的 STM32 打印执行固件。
- **范围与文件清单**：
  1. [stm32/App/print/print_control.h](../stm32/App/print/print_control.h) 与新增 `stm32/App/print/print_control.c`：
     - 严格实现既有全部 API（`Init / Begin / Submit / Start / Pause / Resume / FinishInput / Abort / GetStatus / Tick`），补充 `PrintControl_IsActive()`、`PrintControl_SetMinPower()`、`PrintControl_NotifyFault()` 与故障码枚举（`PRINT_FAULT_NONE / HARD_LIMIT / XY_OVERCURRENT / OVER_TEMP / MOTOR_FAULT / UNDERRUN / LINK_LOST`）。
     - `64` 段静态环形规划队列（约 `4 KB` SRAM），含最近 `16` 段 `(segment_id, content_crc32)` 幂等指纹表。
     - 严格边界硬校验（`0..280000 µm`、`0..180000 µm`、**`-55500..0 µm`**、`500..100000 µm/s`、`laser <= 1000`、拒零长/带光 Z/带光 3D）。
     - 前瞻衔接速度规划（Junction Velocity）+ 10 ms 梯形插补 + 25 ms `0xFD` 前瞻 + 速度联动动态激光 PWM（M4）+ 段边界精准关光 + 暂停保留剩余子段续打 + 欠载瞬时关光转 `PAUSED` + 末段机械到位稳态窗后 `COMPLETED`。
  2. [stm32/App/motion/z_axis_ctrl.h](../stm32/App/motion/z_axis_ctrl.h) & `z_axis_ctrl.c`：
     - 新增 `ZAxis_GotoMm(float z_mm, uint16_t rpm, uint32_t now)`：仅 `z_homed_ok == 1`、`Z_OP_IDLE`、`-Z_MAX_DOWN_MM <= z_mm <= 0.0f` 时执行单次曲线 `0xFD`（`acc=220`）精准毫米定位并追踪到位。
  3. [stm32/App/motion/motion_manager.h](../stm32/App/motion/motion_manager.h) & `motion_manager.c`：
     - 接入 `MOTION_MODE_PRINT` 单一写者独占仲裁（打印活跃时拒绝手动/回零/测高/设零/松轴/手动调光）。
     - 接入 40W 弱光瞄准模式状态机（`AIM=ON/OFF`，硬限幅 `5..50` 千分比，**30 s** 静止自动关光看门狗，急停/停止/限位/过流/断连瞬时归零）。
     - 接入 SHT4x 过温保护（默认 `55.0 °C`，超温瞬时关光并触发 `PrintControl_NotifyFault(PRINT_FAULT_OVER_TEMP)` 且强制开排烟风扇）。
     - 打印中复用 5 ms 中点 `0x27` XY 过流检测与 1 ms PB1/PB0 硬限位保护，触发即 `< 1 ms` 关光并中止打印。
  4. [stm32/App/comm/host_link.c](../stm32/App/comm/host_link.c)、[telemetry.c](../stm32/App/comm/telemetry.c)、[app_rgb.c](../stm32/App/app_rgb.c)、[stm32/CMakeLists.txt](../stm32/CMakeLists.txt)：
     - 路由 `AIM=`、`Z_GOTO=`、`PRINT_BEGIN=`、`PRINT_SEG=`（支持 1–3 段批解析）、`PRINT_START=`、`PRINT_PAUSE=`、`PRINT_RESUME=`、`PRINT_FIN=`、`PRINT_ABORT`、`PRINT_STAT`；`INFO` 增加 `PRINT=1,PQUEUE=64,PVER=1,AIM=1`；`TEL` 增加紧凑 `PR=...` 与 `AIM=...` 字段（严格校验 `len < 280`）；`OTA_ENTER` 先调用 `PrintControl_Abort()`；`app_rgb` 增加瞄准/暂停/完成指示灯效。
- **必须交付的测试与验收门禁**：
  - 新增 `stm32/tests/test_print_control.c`：覆盖 64 段队满不推进 ID、同 ID 同内容幂等与异内容冲突、未回零拒打、越界（含 `Z < -55.5 mm`）拒打、零长/带光 Z 拒打、连续带光拐角速度联动动态 PWM 缩放、激光开关边界零拖烧、Z 换层段、反复暂停/恢复不重放已曝光路径、欠载瞬时关光转 `PAUSED`、末段到位才 `COMPLETED`、过流/限位/过温/急停瞬时关光中止。
  - 扩展 `stm32/tests/test_host_link.c` 与 `test_origin_guard.c`：覆盖 `AIM=ON,50` / 超限 `AIM=ON,51` 拒绝 / 30 s 静止超时关光、`Z_GOTO` 合法与越界拒绝、`PRINT_SEG` 3 段批解析、打印期互斥拒绝手动命令与 `OTA_ENTER` 优先中止。
  - 全部 6 组 C 单测（`test_print_control`, `test_host_link`, `test_origin_guard`, `test_homing`, `test_z_ctrl`, `test_app_nvm`）以 `-std=c11 -Wall -Wextra -Werror` 全通过；`Debug` & `Release` 零告警编译通过；同步 `Release/stm32.bin` 至 RDK `/home/sunrise/stm32.bin`（校验 SHA256，不自动刷写）；提交本地 `main`。

---

### Milestone 2：共享 `.mtjob` 契约库与 RDK X5 指挥端核心服务

- **目标**：在 RDK X5 上打通「局域网接收 `.mtjob` → 围栏/行程复核 → 自动/手动定料高 → 流式推流 STM32 自动启动打印 → 实时 MJPEG 摄像头流 → 按次可选延时摄影（默认关闭）」的完整后端闭环。
- **范围与文件清单**：
  1. 共享纯 Python 模块 `rdk_x5/mt_laser_device/mt_job.py`（独立零 Qt 依赖，供 RDK 与 M4 的 `pc_client` 直接复用）：
     - `.mtjob` ZIP 打包/解包、`meta.json` 校验、`segments.bin`（`28 B/段`）流式迭代读取、SHA256 校验。
     - 完整二维几何校验库：矩形 2 点规范化、多边形非自相交（Simple Polygon）检测、Shoelace 面积计算、安全内缩（Inset）、**射线法 Point-in-Polygon + 边穿越相交检测**（返回所有越界线段索引、坐标与越界距离，供 PC 精确标红与 RDK 二次硬拦截）。
  2. [rdk_x5/mt_laser_device/protocol.py](../rdk_x5/mt_laser_device/protocol.py) & [controller.py](../rdk_x5/mt_laser_device/controller.py)：
     - 新增 `aim(enabled, permille=50)`、`z_goto(z_mm, rpm=40)`、`print_begin / print_seg_batch / print_start / print_pause / print_resume / print_fin / print_abort / print_stat` 方法；全部严格经唯一 USB 工作线程执行，保持 250 ms 心跳与急停抢占。
  3. 新增 `rdk_x5/mt_laser_device/calibration.py`：
     - 持久化料高状态（`auto_probe` / `manual_direct` / `manual_thickness`、`z_bed_mm`、`focal_offset_mm`、`z_focus_mm`）与可打印围栏（当前矩形/异形多边形 + 治具模板列表），提供 5% 激光标点会话状态机（开光 → 采点/撤销/清空 → 闭合校验 → 5% 沿边巡检 → 关光）。
  4. 新增 `rdk_x5/mt_laser_device/job_queue.py` & `print_streamer.py`：
     - 持久化多任务作业队列（`~/.local/share/mt-laser-device/jobs/`，原子 JSON 索引 + 任务目录），支持上传入队、排序、删除、历史复打。
     - **自动启动编排**：当上传 `auto_start=true`（或调用 `start`）且设备空闲、互锁全绿时，自动执行：二次校验围栏与行程 → 按任务 `z_policy` 执行自动测高或 Z 轴回焦面 → 开启排烟风扇 → 按次检查延时摄影（**默认关闭**；若开启且摄像头可用则启动抓拍，故障时告警并继续打印）→ 预填充 16 段并 `PRINT_START` → 稳态 3 段批推流维持队列水位 → `PRINT_FIN` → 等待 `EVT,PRINT_DONE` → 延时排烟 `fan_cooldown_s` 后关风扇 → 后台低优先级合成延时 MP4（若开启）。
  5. [rdk_x5/mt_laser_device/timelapse.py](../rdk_x5/mt_laser_device/timelapse.py)：
     - 扩展支持 `pause()` / `resume()`（打印 `PAUSED` 时暂停抓帧防成片静止），支持关联 `job_id` 与自动注册到 `gallery.py`；合成子进程加 `nice` 降权。
  6. 新增 `rdk_x5/mt_laser_device/lan_api.py`（后台独立线程运行，零阻塞 Qt/USB）：
     - 实现 §3.6 全部 REST + WebSocket + 6 位 PIN 配对 + mDNS 广播 + `/api/v1/camera/stream`（`live` 10fps 按需编码 / `hd` 2fps 零编码复用 `FrameHub`，最多 2 路并发、丢旧帧防积压）。
     - 同步定义 `TransportAdapter` / `DeviceHubService` 抽象边界，为 M5 公网中继零重构接入铺路。
- **必须交付的测试与验收门禁**：
  - 新增 `rdk_x5/tests/test_mt_job.py`（含凹多边形弦越界识别、自相交拒绝、`.mtjob` 篡改校验）、`test_print_streamer.py`（模拟队满/丢 ACK 幂等/欠载暂停/恢复/急停中止/自动启动/延时摄影默认关闭与开启暂停恢复）、`test_lan_api.py`（配对鉴权、上传自动启动、越界拒收、MJPEG 流限流与摄像头关闭降级）。
  - 跑通本地全套 Python 单测（含既有 `test_usb_device.py` 等 71+ 项零回归）；同步至 RDK X5 并重启 `mt-laser-device.service` 验证 `active` 与局域网 `:8090` 存活；提交本地 `main`。

---

### Milestone 3：RDK X5 本地 1024×600 触控屏「打印」页与标定向导 UI

- **目标**：在 RDK 本地触控屏上提供简洁直观的队列管理、自动/手动双模定料高、5% 激光标点定矩形/异形范围、打印前延时摄影开关（默认关闭）与打印进度监控。
- **范围与文件清单**：
  1. [rdk_x5/mt_laser_device/ui.py](../rdk_x5/mt_laser_device/ui.py) & [preview.py](../rdk_x5/mt_laser_device/preview.py)：
     - 左侧导航扩展为 4 页：**`打印` / `控制` / `设备` / `设置`**（按钮高度 `>= 52 px`，严禁 1024×600 溢出或裁切）。
     - 「打印」页待机态（队列列表 + 选中任务预览 + 料高摘要 + 围栏摘要 + **本次延时摄影开关默认关闭与间隔选择** + 弱光走边 + 开始打印）与打印态（2D 实时进度轨迹 ↔ H200S 实况切换 + 大号进度条 + 暂停/继续/终止）。
     - `RegionCalibDialog`（5% 激光开关与 `0.5%–5.0%` 微调、矩形 2 点 / 异形多边形切换、内嵌 XY 点动垫、采点/撤销/闭合/5% 沿边巡检/保存模板）。
     - `MaterialHeightDialog`（自动多触测高对焦 / 手动 Z 微调锁存当前焦面 / 空台面基准 + 料厚直输 / 模组焦距偏置配置）。
     - 「设置 → 设备与维护」增加局域网服务状态、IP、6 位配对码（一键刷新）与「本地维护锁定（临时屏蔽远端启动）」开关。
     - `PreviewController` 补齐打印队列、标定与瞄准离线模拟数据。
- **必须交付的测试与验收门禁**：
  - 扩展 `rdk_x5/tests/test_device_ui.py`：覆盖 4 页导航、1024×600 尺寸防溢出、延时摄影默认关闭与勾选联动、双模料高弹窗、5% 标点围栏弹窗与打印态切换。
  - 在 **RDK X5 远端 `.venv`（PySide6 `QT_QPA_PLATFORM=offscreen`）跑通全部 Qt UI 单测**；同步部署并重启 `mt-laser-device.service` 确认 `active`；提交本地 `main`。

---

### Milestone 4：PC 桌面切片客户端（`pc_client/`，Python + PySide6）

- **目标**：交付可在 Windows/macOS/Linux 直接运行的独立 PC 桌面客户端，完成图稿导入、2D 可视化排版、40W 料板×内容切片、异形围栏越界标红拦截、实时摄像头监控、远程辅助标点/定料高与局域网一键上传自动打印。
- **范围与文件清单**：
  1. `pc_client/slicer/`：
     - `svg_parser.py`（SVG 路径/图元/变换 + `<= 0.05 mm` 弦高离散）
     - `raster_slicer.py`（PNG/JPG/BMP 灰度化 + 阈值/Floyd-Steinberg/Atkinson 抖动 + 双向 Zigzag RLE + `6 mm` Overscan）
     - `gcode_parser.py`（LightBurn/LaserGRBL 标准 GRBL 激光子集解析）
     - `path_opt.py`（内孔优先拓扑排序 + 最近邻/2-opt TSP 空移优化 + 共线合并 + `< 0.05 mm` 微段过滤 + 多遍 Z 下沉展开）
     - `material_presets.py`（§3.3 完整 40W 激光材料工艺库、按料板×内容自动分配参数、`P_cap` 安全上限与**功率×速度测试网格生成器**）
     - `exporter.py`（调用共享 `mt_job.py` 生成 `.mtjob` + `preview.png`）
  2. `pc_client/net/`：
     - `transport.py`（抽象 `TransportBase`，便于 M5 无缝扩展 `CloudTransport`）
     - `lan_client.py`（mDNS 自动发现 + 手动 IP + 6 位配对码认证 + `.mtjob` 上传自动启动 + WS 10 Hz 实时状态流 + 异步 MJPEG 实时摄像头流解码线程 + 延时摄影 MP4 下载）
  3. `pc_client/ui/`：
     - 2D 交互式排版画布（`QGraphicsView`：显示 `280×180 mm` 工作台、绿框显示从 RDK 同步的矩形/异形多边形围栏、支持叠加 H200S 抓拍底图、拖拽/缩放/旋转图稿、**实时执行多边形包含+边相交检测并将越界线段加粗标红显示越界毫米数，越界时禁用下发按钮**）。
     - 实时摄像头监控窗格（流畅 10 fps / 高清 2 fps 一键切换、抓拍、设为画布底图、与远程 5% 标点/手动调焦联动）。
     - 工艺与打印前选项栏（选料板档案、按图层指定雕刻/切割内容类型、料高模式选择、**本次延时摄影开关默认关闭 + 间隔**、「仅加入队列」/「发送并自动打印」双按钮）。
     - 队列与历史监控页（实时进度、暂停/继续/急停、历史任务复打与延时摄影 MP4 下载）。
  4. `pc_client/requirements.txt`、`pc_client/README.md` 与 Windows PyInstaller 打包脚本。
- **必须交付的测试与验收门禁**：
  - 新增 `pc_client/tests/`：覆盖 SVG/位图/G-code 切片精度、40W 料板×内容参数映射、内孔优先与 TSP 优化、凹多边形越界检测与标红线段定位、模拟局域网上传自动启动与 MJPEG 断线重连。
  - Windows 宿主机本地全量单测通过 + 验证客户端 GUI 启动与联调 RDK X5 局域网接口；提交本地 `main`。

---

### Milestone 5（后续独立扩展，不阻塞 M1–M4）

- 公网中继服务器（账号/设备绑定、对象存储中转 `.mtjob` 与延时摄影 MP4、低带宽抽帧监控）+ RDK `cloud_relay.py`（主动出站 TLS WSS）+ PC `CloudTransport`；
- DXF 工程图解析与 STM32 `PRINT_RASTER` 8-bit 真灰度高速行流。

---

## 5. 供下一对话直接使用的启动指令模板

在新对话中，只需粘贴以下对应阶段的提示即可直接无缝衔接：

- **启动 Milestone 1**：
  > 请先阅读 `D:\code\projects\MT-Laser-printer\docs\print_queue_and_slicing_plan.md` 与 `stm32/App/print/print_control.h`，严格按照文档中的 **Milestone 1** 要求在 `D:\code\projects\MT-Laser-printer` 的 `main` 分支实施 STM32 固件开发、宿主机单测、`Debug`/`Release` 零告警构建、同步 `/home/sunrise/stm32.bin` 到 RDK X5（不自动刷写单片机，不 `git push`）并本地提交。
- **启动 Milestone 2**：
  > 请先阅读 `D:\code\projects\MT-Laser-printer\docs\print_queue_and_slicing_plan.md`，严格按照 **Milestone 2** 要求在 `D:\code\projects\MT-Laser-printer` 的 `main` 分支实现共享 `.mtjob` 契约库、RDK X5 作业队列/流式推流、双模料高与 5% 激光围栏标定、`lan_api.py`（含实时 MJPEG 流与按次可选延时摄影默认关闭），跑通全量单测、部署 RDK X5 并本地提交。
- **启动 Milestone 3**：
  > 请先阅读 `D:\code\projects\MT-Laser-printer\docs\print_queue_and_slicing_plan.md`，严格按照 **Milestone 3** 要求完成 RDK X5 1024×600 触控屏「打印」页、5% 标点范围向导、双模料高弹窗及局域网配对设置 UI，在 RDK X5 远端跑通全量 PySide6 UI 单测、重启服务并本地提交。
- **启动 Milestone 4**：
  > 请先阅读 `D:\code\projects\MT-Laser-printer\docs\print_queue_and_slicing_plan.md`，严格按照 **Milestone 4** 要求在 `D:\code\projects\MT-Laser-printer\pc_client/` 下实现 Python + PySide6 PC 桌面切片客户端（40W 料板×内容动态调光切片、异形围栏越界精确标红拒打、实时摄像头监控、按次延时摄影默认关闭、局域网上传自动打印），跑通全套单测并本地提交。
