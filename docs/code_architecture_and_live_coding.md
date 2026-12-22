# 精密激光柔性微制造工业互联网平台 — 代码结构、主要技术与现场编写代码实演指南

> **文档用途**：
> 1. 供答辩与巡检阶段向评委清晰讲透 **STM32 嵌入式 / RDK X5 边缘网关 / 工业云与零 CDN 前端 / PC 工艺端** 四大代码域的分层架构与主要技术选型；
> 2. 提供 **2 套零风险、3 分钟现场编写代码（Live Coding）实战剧本**（软件 1 现场写 Python 工业质检引擎 + 软件 2 现场写 STM32 嵌入式 C 协议并交叉编译），含精确文件路径、行号、手敲代码、一键终端验证命令与 1 秒 `git checkout` 无痕复原流程，**绝不干扰正在联机的真实设备与服务**。

---

## 一、全栈四域分层代码结构全景

本工程采用 **高内聚、低耦合、硬件抽象与业务逻辑严格分离** 的四端单体仓库组织方式（全栈 **228 项自动化单元测试** 覆盖核心协议、运动学、流控、切片、边缘规则与云端 API）：

```text
MT-Laser-printer/
├── stm32/                          # 【OT 现场硬实时控制层 · C11 + FreeRTOS + ARM GCC】
│   ├── Bootloader/Src/             # 48 KB 独立防变砖引导程序 (0x08000000)
│   │   ├── boot_main.c / boot_ota.c / boot_flash.c / boot_usb.c
│   ├── Shared/                     # Bootloader 与 App 共享协议与安全校验层
│   │   ├── host_protocol.c         # 串口帧编解码、CRC-16 校验与递增序列号防重放
│   │   ├── crc_util.c / boot_shared.c / ota_proto.h
│   ├── BSP/                        # 板级硬件外设驱动层（隔离寄存器与 HAL）
│   │   ├── bsp_sht4x.c             # PB8/PB9 I2C 温湿度采集 (0x44, 1 Hz)
│   │   ├── bsp_buzzer.c            # PB11 TIM2_CH4 无源蜂鸣器 PWM 驱动
│   │   ├── bsp_reserved_io.c       # TIM5_CH4 40W 激光 PWM、排烟风扇与急停硬断光
│   │   ├── bsp_ws2812.c            # 64 珠 WS2812B 警示灯环 TIM+DMA 驱动
│   │   ├── bsp_uart_bus.c / bsp_usb_cdc.c
│   ├── Components/                 # 器件协议驱动层
│   │   ├── emm42_proto.c           # 国产 Emm42 V5.0 安全定向指令 (0x1F/0x21/0x27/0x42/0x44/0x46/0x84)
│   │   └── emm42_motor.c           # 三路闭环电机状态机与 5 ms 空闲中点电流采集
│   ├── App/                        # FreeRTOS 多任务应用层
│   │   ├── motion/                 # corexy_kinematics.c · z_axis_ctrl.c (-56/-1mm) · motion_traj.c · homing_ctrl.c · motion_manager.c
│   │   ├── print/                  # print_control.c (64段矢量+5–30Hz ZV/EI) · raster_engine.c (16行256级光栅+速度自适应RLAG)
│   │   ├── comm/                   # host_link.c (全量命令分发与急停/断线保护) · telemetry.c (10 Hz 遥测打包)
│   │   └── app_buzzer.c · app_rgb.c · app_nvm.c (Sector 7 掉电持久) · app_main.c
│   └── tests/                      # 宿主机 GCC (-Wall -Wextra -Werror) C 单元测试套件
│
├── rdk_x5/                         # 【Edge 国产边缘网关层 · Python 3 + PySide6 + FFmpeg】
│   ├── mt_laser_device/
│   │   ├── usb_link.py / protocol.py / controller.py   # STM32 串控通信、急停安全锁与指令白名单
│   │   ├── print_streamer.py / job_queue.py / mt_job.py # 64 段前瞻流控、双层禁休眠与完工自动回零
│   │   ├── edge_rules.py / edge_vision.py              # 100 ms 本地离线安全自治 + 抗450nm蓝光安全演练
│   │   ├── mqtt_bridge.py / cloud_relay.py             # MQTT v3.1.1 (LWT/Shadow) + WSS :8443 双轨 + offline_spool 补传
│   │   ├── h264_streamer.py / camera.py / timelapse.py # 按需 FFmpeg H.264 fMP4 (0观众0%CPU) + 延时 MP4 合成
│   │   ├── fota_manager.py / lan_api.py / ui.py        # 端侧 FOTA 二次复核 + 声光故障联动 + 5 寸本地触屏 HMI
│   └── tests/                      # 140 项边缘服务与急停互锁自动化单测
│
├── web/                            # 【Cloud 工业云中枢 & 零 CDN 工业 APP · aiohttp + SQLite WAL + 原生 JS】
│   ├── server/
│   │   ├── app.py                  # REST/WS 主服务、RBAC 权限隔离、APS 派单、故障演练与 FOTA 调度
│   │   ├── iiot_analytics.py       # 真实 OEE (A×P×Q)、PdM 预测性维护、APS 评分与单件数字护照质检快照
│   │   ├── web_slicer.py           # 256 级 45° 斜扫/矢量混合切片与双视图虚拟烧灼预仿真
│   │   ├── mqtt_hub.py / embedded_mqtt.py # 云端 MQTT 接入 + 孤岛热备内嵌 Broker
│   │   ├── db.py / demo_fleet.py / notifier.py # SQLite 7 日时序库、5 工位演示集群与 Webhook 告警
│   ├── js/                         # 纯原生 ES Module（零外部 CDN、断网秒开）
│   │   ├── canvas.js / image_convert.js / nameplate.js / qr_svg.js # 2D 组合排版、45° 排线与 ISO 18004 二维码引擎
│   │   ├── dashboard.js / passport.js / fault_drill.js / h264_player.js # 原生 Canvas SCADA、脱敏护照与 MSE 播放器
│   └── tests/                      # 45 项端到端 RBAC、OEE/PdM、护照、FOTA 与断网补传单测
│
├── pc_client/                      # 【桌面工艺工作站 · PySide6 + 共享切片内核】
│   └── slicer/ · ui/ · net/ · tests/
└── local_lan_kit/                  # 【30 秒有线+无线断外网孤岛热备工具包（零配置残留）】
```

---

## 二、核心技术栈与工程选型依据（答辩速查表）

| 架构层次 | 核心技术 / 算法 | 解决的真实工业痛点与选型依据 |
| :--- | :--- | :--- |
| **OT 硬实时控制** | **STM32F407VE + FreeRTOS + ARM-GCC (C11)** | 10 ms 确定性 CoreXY 插补 + 1 kHz 激光 PWM 与硬限位联锁；比通用 PLC 成本降一个量级且胜任高频光栅流控 |
| **伺服闭环与抑振** | **Emm42 定向协议 (`0x21`/`0x27`/`0x42`) + 5 ms 空闲中点采流 + 5–30 Hz ZV/EI + 速度自适应 `RLAG`** | 不阻塞 10 ms 运动节拍实现零丢拍电流采样；根治 M1 `Kd` 56.9 倍失配波浪、消除高速双向重影；Z 轴 `-56/-1 mm` 消除待机过流 |
| **防变砖 OTA** | **48 KB 独立 Bootloader + ARM 向量表/SHA-256 + 加工锁四重防砖** | 断电重启自动回退 Bootloader 等待重刷，彻底杜绝产线远程升级变砖风险 |
| **边缘计算网关** | **国产地平线 RDK X5 + Python 3 asyncio + PySide6 + `offline_spool.jsonl`** | 断网 100 ms 本地急停排烟自治，每 5 s 原子落盘 FIFO 缓存，复网带原时间戳无损补传；有线 (`10.42.0.*`) + 无线双网抗干扰 |
| **工业通信与安全** | **OT `:8443` TLSv1.3 国内直连 (`~75 ms`) + MQTT v3.1.1 (LWT/Shadow) + WSS 双轨 + Cloudflare IT 隔离** | OT 与 IT 物理分流，`:8443` 非设备端点 `444` 静默丢弃；LWT + 12 s 心跳 10 s 判真离线绝不造假；RBAC `403` 与急停锁 `423` 硬拦截 |
| **切片与标识解析** | **256 级 45° 单电机斜扫 + 多对象组合/子层独立调参 + ISO/IEC 18004 纯 JS QR (`0.67 mm`) + `88.100.MT`** | 规避双轴同步耦合波浪；下单前云端同源双视图虚拟切片预仿真防呆；成品扫码 0.2 s 免登录直达脱敏数字质量护照 |
| **零 CDN 工业 APP** | **aiohttp + SQLite WAL + 原生 Canvas 2D + MSE H.264 按需流** | 零外部 CDN 依赖（局域网孤岛 100% 秒开）；0 观众时编码器退出 0% 占边缘 CPU；UTF-8 BOM CSV 中文零乱码对接 ERP |

---

## 三、赛场现场编写代码实演方案（Live Coding · 共 3 分钟 · 零炸场）

> **设计原则（国赛高分防翻车铁律）**：
> 1. **真实仓库、真实源码、真实跑测**：直接在主控电脑 **VS Code** 里打开本仓库真实文件现场编写，不打开假 Demo；
> 2. **短小精悍、高工程含金量**：每段只需手敲 **8–10 行核心代码**（约 40 秒敲完，零语法风险），每行都有明确工业含义；
> 3. **即时自动化验证 + 1 秒无痕复原**：保存后直接在 VS Code 集成终端 3 秒跑出绿灯验证与 ARM 交叉编译内存统计，随后 `git checkout` 1 秒复原，**绝不重启/影响正在联机运行的真机与云服务**！

### 现场准备（开场 `00:00–08:00` 提前做好）
- 主控笔记本提前打开 **VS Code**（字体调大至 **`16 pt`**，让后排评委也能一眼看清代码），分屏预开两个标签页：
  - 标签 1：`web/server/iiot_analytics.py`（光标停在第 **122 行** `build_qc_snapshot`）
  - 标签 2：`stm32/App/comm/host_link.c`（光标停在第 **579 行** `Cmd_Buzz` 末尾）
- 底部打开 PowerShell 集成终端（切好 `D:\code\projects\MT-Laser-printer` 目录，字体 `15 pt`）。

---

### Live Coding 秀 A｜软件 1：现场扩展工业数字护照「CoreXY 双轴电流对称度」质检规则（约 90 秒）

#### 1. 业务背景（讲给评委听）
当前单件数字护照 `build_qc_snapshot()` 已有 4 项工况校验（腔体热安全、湿度防潮、三轴峰值电流、加工严重告警）。现在我们在评委面前**现场新增第 5 项工业质检规则**：结合我们真实踩坑沉淀的 **85 mA CoreXY 双轴电流对称度红线**，自动拦截双轴刚度失配的隐患工件并立即跑单测验证！

#### 2. 精确操作步骤与现场手敲代码（`web/server/iiot_analytics.py` 第 122–172 行）
1. **在 VS Code 定位第 123 行**（`cur_ok = cur_peak_all <= cur_warn * 1.15` 下方），手敲加入 1 行对称度判定并将第 127 行 `verdict` 接入该规则：
   ```python
   # 现场编码演示：新增 CoreXY 双轴电流对称度质检红线（<= 85 mA，与 PdM 规则同源）
   xy_sym_ok = (xy_diff is None) or (xy_diff <= 85.0)
   ```
   将第 127 行：
   ```python
   if temp_ok and cur_ok and xy_sym_ok and not crit_events:
   ```
2. **在 `checks` 列表末尾（第 171 行后）追加第 5 项校验卡片**：
   ```python
        {
            "name": "CoreXY 双轴电流对称度校验",
            "ok": xy_sym_ok,
            "value": f"M1/M2 均值差 {xy_diff:.1f} mA" if xy_diff is not None else "双轴均衡",
            "limit": "≤ 85 mA",
        },
   ```
3. **`Ctrl + S` 保存**，在终端运行即时验证命令（先测正常 vs 失配两种实测工况，再跑原全量工业平台单测）：
   ```powershell
   python -c "import sys; sys.path.insert(0,'web/server'); import iiot_analytics as ia; o={'status':'completed','started_at':0,'finished_at':60}; r1=ia.build_qc_snapshot(o,[{'m1_ma':210,'m2_ma':204,'z_ma':54,'temp_c':26}]); r2=ia.build_qc_snapshot(o,[{'m1_ma':420,'m2_ma':190,'z_ma':54,'temp_c':26}]); print('均衡件:', r1['verdict'], r1['checks'][-1]); print('失配件:', r2['verdict'], r2['checks'][-1])"
   python -m unittest web/tests/test_iiot_industrial_platform.py
   ```
   - **预期大屏输出（2 秒出结果）**：
     - `均衡件: PASS {'name': 'CoreXY 双轴电流对称度校验', 'ok': True, 'value': 'M1/M2 均值差 6.0 mA', 'limit': '≤ 85 mA'}`
     - `失配件: ATTENTION {'name': 'CoreXY 双轴电流对称度校验', 'ok': False, 'value': 'M1/M2 均值差 230.0 mA', 'limit': '≤ 85 mA'}`
     - 紧接着原平台端到端单测 **5 项全部 OK（约 1.95 秒）**！
4. **亮 `git diff` 并 1 秒无痕复原**：
   ```powershell
   git checkout -- web/server/iiot_analytics.py
   ```

#### 3. 软件 1 现场边敲边讲口播台词（约 80 秒）
> 各位评委老师，为了让老师们确认系统全部核心逻辑均为我们团队自主开发，我先用 1 分钟展示云端代码结构，并现场手写一段工业质检规则并即时跑测。
> `[快速指左侧文件树]` 大家看仓库结构分为四大清晰工程域：`stm32/` 嵌入式实时控制、`rdk_x5/` 边缘网关、`web/` 工业云与零 CDN 前端，以及 `pc_client/` 桌面工作站。我现在打开的是 `web/server/iiot_analytics.py`——整个大屏的 OEE、PdM 和数字质量护照都在这个模块里动态计算。
> `[边敲 10 行代码边解释]` 刚刚的护照有四项校验，我现在现场为它新增第五项 **CoreXY 双轴相电流对称度校验**，阈值与 PdM 同源定为 85 毫安：均差超标就把工件结论自动降级为 `ATTENTION` 提醒复检。
> `[保存并执行终端命令]` 保存！终端立刻喂入两组实测数据：第一组 M1/M2 差 6 毫安，结论绿色 **`PASS`**；第二组 M1 420 毫安对 M2 190 毫安，瞬间抓出差值 230 毫安并拦截降级为 **`ATTENTION`**，同时原有工业平台回归单测全部通过！演示完用 `git checkout` 一键复原，绝不干扰正在运行的演示环境。下面请软件 2 演示 STM32 嵌入式底层 C 代码编写与 ARM 交叉编译！

---

### Live Coding 秀 B｜软件 2：现场为 STM32 新增跨任务安全 `BUZZ?` 协议指令 + C 单测与 ARM 零告警编译（约 90 秒）

#### 1. 业务背景（讲给评委听）
在嵌入式 FreeRTOS 架构下，新增一条上位机诊断指令必须严格遵守 **分层解耦（`BSP → App → comm`）与跨任务并发安全**。现在当场在 `stm32/App/comm/host_link.c` 中手写一条只读状态查询命令 **`BUZZ?`**（供边缘网关无损回读蜂鸣器当前模式、发声状态与频率），立刻跑 `-Wall -Wextra -Werror` 宿主机 C 单测和 ARM Cortex-M4 交叉编译验证！

#### 2. 精确操作步骤与现场手敲代码（`stm32/App/comm/host_link.c` 第 579 行与第 2345 行）
1. **在 `Cmd_Buzz` 结束括号后（第 580 行）手敲 9 行标准嵌入式 C 代码**：
   ```c
   /* 现场编码演示：新增只读状态查询命令 BUZZ?（复用跨任务安全只读接口，零硬件竞态） */
   static void Cmd_BuzzQuery(uint32_t seq, const char *arg, uint32_t now)
   {
       (void)arg;
       (void)now;
       char extra[40];
       (void)snprintf(extra, sizeof(extra), "MODE=%u,ON=%u,HZ=%u",
                      (unsigned)AppBuzzer_GetMode(),
                      (unsigned)AppBuzzer_IsSounding(),
                      (unsigned)AppBuzzer_GetCurrentFreqHz());
       HostLink_SendAck(seq, "BUZZ?", extra);
   }
   ```
2. **在命令分发表 `s_cmd_table`（第 2345 行 `{ "BUZZ=", 0U, Cmd_Buzz },` 下方）追加 1 行注册**：
   ```c
       { "BUZZ?",       1U, Cmd_BuzzQuery     },
   ```
3. **`Ctrl + S` 保存**，在终端 5 秒完成 **严苛 C 单测验证 + ARM Cortex-M4 Release 零告警增量编译**：
   ```powershell
   Push-Location stm32
   $cubeBins = Get-ChildItem 'C:\Users\mitang\AppData\Local\stm32cube\bundles' -Recurse -Directory -Filter 'bin' | ForEach-Object { $_.FullName }
   $env:PATH = (($cubeBins -join ';') + ';' + $env:PATH)
   gcc -Wall -Wextra -Werror -Itests/stubs -IBSP -IApp -IApp/comm -IApp/motion -IApp/print -IComponents -IShared tests/test_host_link.c Shared/host_protocol.c Shared/crc_util.c App/app_buzzer.c App/app_rgb.c App/print/print_control.c App/print/raster_engine.c -lm -o "$env:TEMP\live_host_link.exe"; & "$env:TEMP\live_host_link.exe"
   C:\Users\mitang\AppData\Local\stm32cube\bundles\cmake\4.4.3+st.1\bin\cmake.exe --build --preset Release
   Pop-Location
   ```
   - **预期大屏输出**：
     - `-Wall -Wextra -Werror` 零告警编译通过，宿主机 C 单测 **`host_link: ... passed`**；
     - ARM GCC 增量编译 **0 warnings**，打印清晰的内存使用表：**`RAM: 103,264 B (78.82%) · FLASH: 116,884 B / 320 KB (35.67%)`** 并自动合并生成防砖 `stm32_full.bin`！
4. **1 秒无痕复原（严守赛场不盲刷真机红线）**：
   ```powershell
   git checkout -- stm32/App/comm/host_link.c
   ```

#### 3. 软件 2 现场边敲边讲口播台词（约 80 秒）
> `[接手 VS Code，展开左侧 stm32/ 目录]` 各位评委请看 STM32 固件分层：`Bootloader/` 是 48 KB 防砖引导区，`BSP/` 隔离硬件寄存器，`Components/` 封装 Emm42 协议，`App/` 下清晰拆成运动、打印、通信三个子模块，同时支持宿主机 GCC 无硬件跑 C 单测。
> `[敲下 Cmd_BuzzQuery 与命令表注册]` 我现在现场在 `host_link.c` 里新增一条只读诊断指令 **`BUZZ?`**，专门给上位机无损回读蜂鸣器当前模式、发声标志和频率。注意这里我直接调用 `app_buzzer.h` 导出的只读查询接口，绝不在通信任务里跨任务直接碰 TIM2 寄存器，守住 FreeRTOS 并发安全红线！
> `[保存并执行终端编译验证]` 保存！先跑 `-Wall -Wextra -Werror` 宿主机 C 单测——零警告一次通过；再跑一遍 ARM Cortex-M4 Release 增量交叉编译——大家看同样是 **0 警告**，Flash 只占 35.67%，还自动合成了带 Bootloader 的完整烧录镜像！遵循赛场安全规范我们不现场盲刷真机，用 `git checkout` 一键复原。

---

## 四、现场编码防翻车安全检查表
1. **代码预演**：赛前将上面两段 10 行代码各实敲练习 2 遍，并把两条验证命令提前在终端跑 1 遍存入方向键 `↑` 历史，现场敲完代码直接按 `↑ + Enter` 秒出绿灯；
2. **硬件配合**：编码演示期间，**硬件同学**继续守位机台，并在软件 2 介绍 `BSP/` 层时顺手对应指出机台上的 `SHT4x`、`PB11` 蜂鸣器与 `WS2812B` 灯环，呈现软硬件 100% 映射；
3. **1 秒回退兜底**：无论是否敲错任何字符，执行 `git checkout -- web/server/iiot_analytics.py stm32/App/comm/host_link.c` 即可瞬间恢复干净工作区。
