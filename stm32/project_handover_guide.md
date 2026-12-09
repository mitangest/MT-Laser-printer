> **打印功能更新（2026-12-09）**：预设图形及DEMO/SHAPE已删除，下文相关内容仅为历史记录。后续采用上位机切片、STM32执行运动段，具体接口与待开发事项见 [打印流程交接](docs/print_pipeline_handover.md)。

> **2026-12-09 引脚更新**：M1=USART6 PC6/PC7，M2=USART3 PC10/PC11，Z=UART5 PC12/PD2；新增PB1/PB0限位原始输入和PA3/PA15 TIM2 10 kHz PWM。Bootloader状态灯停用。当前硬件以 [IO总表](项目信号线引脚IO总表.txt) 和 [预留接口交接](docs/reserved_io_handover.md) 为准，下文历史引脚不再适用。

> **历史参考（USB 迁移前）**：当前固件已改为 USB CDC、App 协议 v3，USART2 上位机接口停用。下文串口通信、固件命名与旧模块路径不再代表当前实现；请以 [USB 主机协议](docs/usb_host_protocol.md) 和 [当前 README](README.md) 为准。

# MT Laser printer 项目接手与开发维护指南

> 本文档面向接手本项目的嵌入式开发工程师，全面记录 **MT Laser printer** 固件的硬件平台、Bootloader + App 双目标分区架构、分层软件架构、状态机与调度设计、串口 DMA 与中断规划、核心控制算法、ESP32 双向与 OTA 通信协议、调试烧录流程及二次开发避坑要点。

---

## 1. 项目概览与演进基线

**MT Laser printer** 是一套运行在 **STM32F407VET6 (168 MHz, LQFP100)** 上的 **CoreXY + Z 轴丝杆三电机闭环运动控制固件**（无屏、无实体按键、无限位开关、纯上位机控制架构，内置支持远程串口 OTA 的独立 Bootloader）。

系统通过三路独立全双工硬件串口驱动三台张大头 Emm42 / X42 闭环步进电机，配合 **ESP32 上位机通信链路**（`USART2`），实现软件原点标定、双向软限位运动控制、实时状态遥测与远程固件 OTA 升级。

### 1.1 平台与工具链基线

| 项目 | 当前基线配置 |
| :--- | :--- |
| **工程与仓库名** | `MT-Laser-printer`（CubeMX 工程名为 `MT_Laser_printer`，CMake 构建产物为 `MT-Laser-printer`、`MT-Laser-printer_boot` 与 `MT-Laser-printer_full`） |
| **主控芯片** | `STM32F407VET6`（Cortex-M4F @ 168 MHz，LQFP100，**512 KB Flash** / 128 KB SRAM + 64 KB CCMRAM） |
| **Flash 分区规划** | `Bootloader` `48 KB` (`0x08000000`, Sector 0–2) + `OTA Metadata` `16 KB` (`0x0800C000`, Sector 3) + `App` `448 KB` (`0x08010000`, Sector 4–7) + `64 B` NOINIT RAM Mailbox (`0x2001FFC0`) |
| **CubeMX / HAL 版本** | `STM32CubeMX 6.19.0` + `STM32Cube FW_F4 V1.28.3` |
| **编译工具链** | `arm-none-eabi-gcc 15.3.1+st.1`（C11、硬件浮点 `fpv4-sp-d16` / `hard` ABI）+ `CMake 4.4.3+st.1` + `Ninja 1.13.2+st.1` |
| **栈与堆配置** | App 主栈 `_Min_Stack_Size = 0x1000`（**4 KB**），堆 `_Min_Heap_Size = 0x200`（512 B），栈顶避让 64 B Mailbox 设在 `0x2001FFC0` |
| **烧录与调试器** | 主推 **ST-Link**（`STM32_Programmer_CLI 2.24.0+st.1` + `ST-Link GDB Server 7.14.0+st.2`）；量产/现场支持通过 `USART2` 由 ESP32 远程 OTA 升级 App |

### 1.2 核心架构演进脉络

1. **模块化重构与调度器引入**：将单文件运动控制拆分为 `BSP` / `Components` / `App` 三层，建立统一运动状态机仲裁器与协作式任务调度器。
2. **四路硬件串口与 8 路 DMA 升级**：三路电机与 ESP32 链路全部使用硬件串口全双工 Circular RX + 队列式 TX DMA，并补齐急停插队、失败原样重试与异常自愈机制。
3. **移除 OLED、实体按键与硬件限位开关，转向纯上位机 + OTA 架构**：
   - 删除 0.96 寸 SSD1306 OLED（释放 `I2C1` 的 `PB8`/`PB9`）、全部 6 路实体按键（释放 `PA5/PA6/PA7/PB0/PB1/PC5`）以及 X/Y 硬件限位开关与 `TIM6`（释放 `PC4`/`PE2`），累计释放 22 根备用 GPIO；改由上位机执行 `XY_ZERO` / `SET_ZERO` 标定软件原点并激活 `[0..280] × [0..180] mm` 双向软限位；电机 3（Z 轴）通过 `MOTOR3_DIR_INVERT=1` 对齐物理上下方向。
   - 新增 `Bootloader/` 与 `Shared/` 层，重写 ESP32 双模式通信协议（App 文本帧 `$CMD/$ACK/$NAK/$TEL/$EVT` + Bootloader 二进制分块 OTA 协议，详见 [docs/esp32_stm32_protocol.md](docs/esp32_stm32_protocol.md)）。
4. **M2/M3 串口硬件同步**：M2 迁移至 `USART3 (PB10/PC11)`，M3 迁移至 `UART5 (PC12/PD2)`，并由本机 STM32CubeMX 重新生成对应外设与 8 路 DMA 初始化代码。

---

## 2. 分层软件架构、状态机与任务调度

### 2.1 系统分层架构图

```mermaid
flowchart LR
    subgraph HW["外部硬件"]
        M1["M1 CoreXY A (USART1)"]
        M2["M2 CoreXY B (USART3)"]
        M3["M3 Z轴丝杆 (UART5)"]
        ESP["ESP32 上位机 / OTA 主机 (USART2)"]
    end

    subgraph BOOT["Bootloader (0x08000000, 48KB)"]
        BMAIN["boot_main + boot_ota + boot_flash + boot_uart"]
    end

    subgraph SHARED["Shared 公共层"]
        SH["boot_shared (Mailbox/Meta) + crc_util + ota_proto"]
    end

    subgraph BSP["BSP 板级抽象层"]
        LED["bsp_led (PA15)"]
        UART_BUS["bsp_uart_bus (4路全双工DMA)"]
    end

    subgraph COMP["Components 器件层"]
        MOTOR["emm42_motor + emm42_proto"]
    end

    subgraph APP["App 应用层 (0x08010000, Scheduler 5任务)"]
        MGR["motion_manager (统一状态机/单写者)"]
        SUBM["corexy_kinematics / motion_traj / z_axis_ctrl"]
        COMM["esp_link (文本指令/OTA切换) + telemetry (节流遥测)"]
    end

    COMM -- "Motion_DispatchCmd" --> MGR
    MGR <--> SUBM
    MGR -. "MotionEventCb ($EVT)" .-> COMM
    MGR -. "只读快照" .-> COMM
    SUBM --> MOTOR
    MGR --> MOTOR
    MOTOR <--> UART_BUS
    COMM <--> UART_BUS
    UART_BUS <--> M1
    UART_BUS <--> M2
    UART_BUS <--> M3
    UART_BUS <--> ESP
    BMAIN <--> SH
    COMM <--> SH
    BMAIN -. "OTA 二进制协议" .-> ESP
```

### 2.2 核心模块文件清单

| 层级 | 文件路径 | 核心职责 |
| :--- | :--- | :--- |
| **Shared** | [boot_shared.c](Shared/boot_shared.c) / [boot_shared.h](Shared/boot_shared.h) | Flash 分区定义、`64 B` NOINIT RAM `BootMailbox_t`、Sector 3 `AppMeta_t`、向量表合法性校验 |
| **Shared** | [crc_util.c](Shared/crc_util.c) / [crc_util.h](Shared/crc_util.h) / [ota_proto.h](Shared/ota_proto.h) | CRC16-CCITT-FALSE、IEEE CRC32 与 OTA 二进制分块协议结构体/命令码/错误码定义 |
| **Bootloader** | [boot_main.c](Bootloader/Src/boot_main.c) / [boot_ota.c](Bootloader/Src/boot_ota.c) / [boot_flash.c](Bootloader/Src/boot_flash.c) / [boot_uart.c](Bootloader/Src/boot_uart.c) | 上电决策（Mailbox / 250 ms 串口 `HELLO` 窗口 / App 校验）、Flash 擦写与元数据提交、OTA 二进制状态机与安全跳转 App |
| **Core** | [main.c](Core/Src/main.c) / [main.h](Core/Inc/main.h) | 重定位 `SCB->VTOR = APP_FLASH_BASE`、时钟树（HSE 8 MHz → PLL 168 MHz）、外设初始化、调用 `App_Init()` 与 `App_Loop()` |
| **Core** | [usart.c](Core/Src/usart.c) / [dma.c](Core/Src/dma.c) / [gpio.c](Core/Src/gpio.c) / [stm32f4xx_it.c](Core/Src/stm32f4xx_it.c) | 4 路硬件串口（`USART1/2/3`、`UART5`）、8 路 DMA、`LED_G` 初始化及中断向量入口 |
| **Core** | [emm42_ctrl.h](Core/Inc/emm42_ctrl.h) | 对外兼容门面头文件 |
| **BSP** | [bsp_uart_bus.c](BSP/bsp_uart_bus.c) / [bsp_uart_bus.h](BSP/bsp_uart_bus.h) | 4 路全双工 DMA 串口总线：Circular RX + IDLE、队列式链式 TX DMA、急停插队 `BspUart_SendUrgent`、失败原样重试、错误统计与安全重装 |
| **BSP** | [bsp_led.c](BSP/bsp_led.c) / [bsp_led.h](BSP/bsp_led.h) | 板载状态绿灯 `PA15` 初始化、翻转及上电双闪自检 |
| **Components** | [emm42_proto.c](Components/emm42_proto.c) / [emm42_proto.h](Components/emm42_proto.h) | 张大头 `Emm_V5` / `X42_V2` 串口二进制协议帧打包与期望应答长度表 |
| **Components** | [emm42_motor.c](Components/emm42_motor.c) / [emm42_motor.h](Components/emm42_motor.h) | 三台电机对象状态机、非阻塞应答流解包、协议自动适配（防单帧毛刺误翻）、细分白名单校验与急停通道封装 |
| **App/核心** | [app_config.h](App/app_config.h) / [app_types.h](App/app_types.h) | 全部机械标定（含 `MOTOR3_DIR_INVERT=1`）/DMA 缓冲/定时参数宏；跨模块枚举、`MotionCmd_t` 命令包与 `MotionSnapshot_t` 只读快照 |
| **App/核心** | [scheduler.c](App/scheduler.c) / [scheduler.h](App/scheduler.h) | 非阻塞协作式时间片调度器，内置 Cortex-M4 DWT `CYCCNT` 微秒级耗时统计 |
| **App/核心** | [app_main.c](App/app_main.c) / [app_main.h](App/app_main.h) | 顶层依赖注入（运动事件回调直连 `$EVT` 上报）、上电预读配置与注册 5 项周期任务 |
| **App/motion** | [motion_manager.c](App/motion/motion_manager.c) / [motion_manager.h](App/motion/motion_manager.h) | 统一运动状态机仲裁器、单写者分发入口 `Motion_DispatchCmd()`、软件原点标定、双向软件限位与远程长按/摇杆引擎 |
| **App/motion** | [corexy_kinematics.c](App/motion/corexy_kinematics.c) / [corexy_kinematics.h](App/motion/corexy_kinematics.h) | CoreXY 正交脉冲解算、双轴比例限速、编码器零点锚定与急停后延迟重锚定 |
| **App/motion** | [motion_traj.c](App/motion/motion_traj.c) / [motion_traj.h](App/motion/motion_traj.h) | 50 Hz 余弦 S 曲线定点 `GOTO` 插补与 7 种 2 圈内多图形轨迹演示引擎 |
| **App/motion** | [z_axis_ctrl.c](App/motion/z_axis_ctrl.c) / [z_axis_ctrl.h](App/motion/z_axis_ctrl.h) | 电机 3（Z 轴丝杆）独立 100 Hz 绝对脉冲角度环控制与 450 ms 看门狗 |
| **App/comm** | [esp_link.c](App/comm/esp_link.c) / [esp_link.h](App/comm/esp_link.h) | ESP32 文本帧 `$CMD/$ACK/$NAK/$EVT` 解析路由与 `OTA_ENTER` 安全停机切入 Bootloader |
| **App/comm** | [telemetry.c](App/comm/telemetry.c) / [telemetry.h](App/comm/telemetry.h) | 实时速度/RPM 估算、静态缓冲区零栈压力打包 `$TEL` 与 80/55/25 ms 分级节流上报 |

### 2.3 协作式任务调度表（[app_main.c](App/app_main.c)）

主循环 `while (1)` 调用 `Scheduler_RunOnce()` 按周期推进以下 **5 项**非阻塞任务：

| 序号 | 任务名 | 周期 | 入口函数 | 核心职责 |
| :---: | :--- | :---: | :--- | :--- |
| 1 | `rx_poll` | **0 ms**（每轮必跑） | `Task_CommRxPoll` | 零拷贝排空三路电机应答帧 + ESP32 下行指令，触发异常通道 RX DMA 重装 |
| 2 | `safety` | **1 ms** | `Task_MotionSafety` | 急停停稳后的编码器重锚定与后台状态守护 |
| 3 | `motion` | **10 ms** | `Task_MotionControl` | 100 Hz 长按与 360° 摇杆插补、Z 轴 100 Hz 角度环、50 Hz `GOTO` 与多图形插补 |
| 4 | `keepalive` | **500 ms** | `Task_KeepAlive` | 首次操作前松轴守护 + 未就绪电机 `0x42` 真实细分周期重试 |
| 5 | `telemetry` | **25 ms** | `Task_Telemetry` | 实时速度估算与 ESP32 异步非阻塞 `$TEL` 遥测上报（内部二次节流 80 / 55 / 25 ms） |

> **性能观测**：调度器内置 DWT 周期计数器统计，可在 Live Watch 中查看 `Scheduler_GetTaskInfo(idx)`（包含 `run_count`、`last_exec_us`、`max_exec_us`）及 `Scheduler_GetMaxLoopUs()`。

### 2.4 统一运动状态机与单写者仲裁

系统维护 4 个互斥主模式 `MotionMode_t`：`MOTION_MODE_IDLE`、`MOTION_MODE_JOG`、`MOTION_MODE_GOTO`、`MOTION_MODE_DEMO`（Z 轴丝杆作为独立轴允许并发升降，急停/锁轴全局联动）。

- **单写者命令入口**：全部控制命令均封装为 `MotionCmd_t` 并统一调用 `Motion_DispatchCmd(&cmd, now)`，由 `motion_manager` 统一完成模式抢占、安全检查与状态切换。
- **事件回调与只读快照解耦**：通信层通过 `Motion_GetSnapshot(&snap)` 读取快照，运动层异常/完成等关键事件通过 `MotionEventCb_t` 统一输出 `$EVT,...*CS\r\n` 推送给 ESP32，彻底消除模块间循环依赖。
- **未来迁移 RTOS 预留**：如需引入 FreeRTOS，仅需将 `Motion_DispatchCmd()` 内部改为向 `MotionCmdQueue` 投递消息，并把 `Task_*` 映射为对应优先级的 RTOS 任务即可。

---

## 3. 硬件外设、8 路 DMA 与 NVIC 优先级规划

完整物理接线与 22 根空闲备用 IO 清单请直接查阅 [项目信号线引脚IO总表.txt](项目信号线引脚IO总表.txt)。

### 3.1 四路全双工硬件串口与 8 路 DMA 映射

| 逻辑通道 | 外设与引脚 | 波特率 | RX DMA（模式 / 缓冲 / DMA优先级） | TX DMA（模式 / 软件队列 / 块缓冲 / DMA优先级） |
| :--- | :--- | :---: | :--- | :--- |
| `BSP_UART_M1` (CoreXY A) | `USART1` (`PB6` TX / `PB7` RX, AF7) | 115200 | `DMA2_Stream2_Ch4` / Circular / 128 B / Medium | `DMA2_Stream7_Ch4` / Normal / 128 B 队列 + 64 B 块 / Low |
| `BSP_UART_M2` (CoreXY B) | `USART3` (`PB10` TX / `PC11` RX, AF7) | 115200 | `DMA1_Stream1_Ch4` / Circular / 128 B / Medium | `DMA1_Stream3_Ch4` / Normal / 128 B 队列 + 64 B 块 / Low |
| `BSP_UART_M3` (Z 轴丝杆) | `UART5` (`PC12` TX / `PD2` RX, AF8) | 115200 | `DMA1_Stream0_Ch4` / Circular / 128 B / Medium | `DMA1_Stream7_Ch4` / Normal / 128 B 队列 + 64 B 块 / Low |
| `BSP_UART_ESP` (ESP32 & OTA) | `USART2` (`PD5` TX / `PD6` RX, AF7) | 115200（OTA 可切 921600） | `DMA1_Stream5_Ch4` / Circular / 512 B / **High** | `DMA1_Stream6_Ch4` / Normal / 512 B 队列 + 256 B 块 / Low |

**总线层可靠性机制（[bsp_uart_bus.c](BSP/bsp_uart_bus.c)）**：
- **零阻塞并行发射**：`BspUart_SendBlocking()` 将帧拷贝进软件环形发送队列并立即触发 `HAL_UART_Transmit_DMA`，三台电机指令微秒级并行下发。
- **急停最高优先级插队**：`BspUart_SendUrgent()` 在临界区内清空待发普通运动指令队列；若当前 DMA 空闲则立即发急停帧，若在途则置顶队列首部，在当前 `TxCplt` 瞬间无缝接续发出。
- **零丢字节重试与错误自愈**：若 `HAL_UART_Transmit_DMA` 启动失败，工作块长度保留在 `tx_dma_pending_len` 下次原样重试；若发生 `ORE/FE/NE/PE` 或 DMA 错误，ISR 置 `rx_rearm_needed` 并累计 `BspUartDiag_t` 诊断计数，由主循环 `BspUart_EnsureRxArmed()` 安全重装。

### 3.2 NVIC 中断抢占优先级规划（`NVIC_PRIORITYGROUP_4`）

| 抢占优先级 | 中断源 | 设计考量 |
| :---: | :--- | :--- |
| **3** | `USART2`、`DMA1_Stream5/6`（ESP32 通信） | 高频遥测与急停远程下行指令最高通信响应，防突发丢字节 |
| **4** | `USART1/3`、`UART5`、`DMA1_Stream0/1/3/7`、`DMA2_Stream2/7`（三路电机） | 三台电机同级公平调度，互不抢占 |
| **15** | `SysTick_IRQn`（1 ms HAL 时基） | 最低优先级，确保 `HAL_GetTick()` 正常递增 |

### 3.3 状态指示灯外设

- **状态指示灯（`PA15=LED_G`）**：低电平点亮；Bootloader 模式下以特征频率闪烁区分于 App 模式（原 OLED、实体按键、硬件限位开关及 `TIM6` 均已移除释放）。

---

## 4. 核心控制机制与坐标系约定

### 4.1 机械参数与坐标系（以 [app_config.h](App/app_config.h) 为准）

- **传动与细分**：GT2-20 齿同步轮，齿距 2.0 mm → `COREXY_BELT_MM_PER_REV = 40.0 mm/圈`；默认 64 细分（`12800 pulses/rev`），上电及保活期自动发送 `0x42` 读取真实细分（经 `{1, 2, 4, 8, 16, 32, 64, 128, 256}` 白名单校验后生效）。
- **工作台物理坐标系**：
  - 原点 `(0.0, 0.0)` 位于**左上角软件标定原点**（由上位机通过 `XY_ZERO` / `SET_ZERO=XY` 设定）。
  - **X 轴**：向右为 `X+`，标定软件原点后软件行程 `[0.0, 280.0 mm]`。
  - **Y 轴**：向下/后为 `Y+`，标定软件原点后软件行程 `[0.0, 180.0 mm]`。
  - **Z 轴**：电机 3 配置 `MOTOR3_DIR_INVERT = 1U`，保证 `Z_HOLD=U` 物理上升（`ZT` 增）、`Z_HOLD=D` 物理下降（`ZT` 减）。
- **CoreXY 正交脉冲映射**（[corexy_kinematics.c](App/motion/corexy_kinematics.c)）：
  - 通过 `COREXY_INVERT_X = 1U`、`COREXY_INVERT_Y = 0U` 统一映射：`eff_x = -rel_x_mm`，`target_p1 ∝ (eff_x - rel_y_mm)`，`target_p2 ∝ (eff_x + rel_y_mm)`；
  - 右 (`+X`)：`M1=-1, M2=-1`；左 (`-X`)：`M1=+1, M2=+1`；下 (`+Y`)：`M1=-1, M2=+1`；上 (`-Y`)：`M1=+1, M2=-1`。
- **闭环驱动策略**：
  - 远程长按/摇杆（100 Hz）、`GOTO` 定点（50 Hz 余弦 S 曲线）、多图形演示（50 Hz 流式插补）及 Z 轴丝杆（100 Hz）均使用 **`0xFD` (Emm_V5) / `0xFB` (X42_V2) 绝对位置脉冲模式 (`Mode=0x01`)**，由电机内部磁编码器消除累计误差。
  - 收到连续 `0x00 0xEE`（格式错）应答时，在 `EMM_V5` 与 `X42_V2` 之间自动切换一次协议并重试当前动作。

### 4.2 软件原点标定与多图形演示

1. **软件原点与双向软限位**：`App_Init()` 后直接进入 `IDLE` 待机（不自动回零，`ORG=0`），用户可通过上位机自由向任意方向点动至期望原点位置，然后发送 `XY_ZERO`（或 `SET_ZERO=XY`）清零编码器并置 `ORG=1`，激活 `[0.0..280.0] × [0.0..180.0] mm` 双向软限位（贴近边界 6 mm 自动缓触降速）；发送 `SET_ZERO=CLEAR` 可随时解除软限位重新调整。
2. **多图形演示**：内置 7 种 2 圈内轨迹图形（`0` 圆形、`1` 正三角形、`2` 等腰梯形、`3` 正方形、`4` 菱形、`5` 横八字形、`6` 五角星）。已设软件原点时启动前自动校核 `[0..280] × [0..180]` 包络（预留 `3.0 mm` 余量），空间不足时先平滑移动至中心 `(140.0, 90.0)` 停稳再起画；停止时平滑复位至起点。

---

## 5. ESP32 双向通信与远程 OTA 协议（USART2）

完整的协议规范、校验示例、错误码、OTA 状态机与 ESP32 侧对接指南请直接查阅权威文档：[docs/esp32_stm32_protocol.md](docs/esp32_stm32_protocol.md)。以下为快速索引：

### 5.1 App 模式 ASCII 文本协议（`115200 8N1`）

- 帧格式：`$PAYLOAD*CS\r\n`（`CS` 为 `$` 与 `*` 之间载荷的逐字节 XOR 异或校验，两位大写十六进制）。
- **下行指令**：`$CMD,<seq>,<OP>[=<ARGS>]*CS\r\n`（同步返回 `$ACK,<seq>,<OP>[,<DETAIL>]*CS\r\n` 或 `$NAK,<seq>,<OP>,<ERR_CODE>,<REASON>*CS\r\n`），同时兼容无 `seq` 的旧指令格式。
- **核心指令集**：
  - 系统与链路：`PING`、`VER`、`INFO`、`TEL=ON|OFF|NOW`、`OTA_ENTER[=<baud>]`（自动触发三电机急停、写 RAM Mailbox 并软复位进 Bootloader）。
  - 运动与控制：`ESTOP`、`EN=1|0|ON|OFF|TOGGLE`、`HOLD=U|D|L|R|UL|UR|DL|DR[,rpm]`、`HOLD=V,ux,uy[,rpm]`、`HOLD=STOP`、`Z_HOLD=...`、`Z_ZERO`、`XY_ZERO`、`SET_ZERO=XY|X|Y|Z|ALL|CLEAR`、`GOTO=x,y[,rpm]`、`STEP=dx,dy[,rpm]`、`GOTO_ZERO|CENTER|XMAX|YMAX|MAX`、`STOP`、`DEMO=START[,0..6]|STOP`、`SHAPE=0..6`。
- **上行遥测帧（`$TEL`）**：空闲 80 ms / 运动中 55 ms / 状态突变紧急事件 25 ms 自动节流：
  ```text
  $TEL,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE*26
  ```
- **上行事件帧（`$EVT`）**：由运动层回调实时推送启动、回零完成/失败、限位触发、急停及进入 OTA 等异步事件。

### 5.2 Bootloader 二进制分块 OTA 协议

- **进入方式**：App 收到 `OTA_ENTER[=<baud>]` 后安全停机写 Mailbox 软复位；或系统上电/复位后 **250 ms 窗口内**由 ESP32 连续发送 `OTA_CMD_HELLO (0x01)` 拦截进入（无实体按键，掉电中断/App 损坏时 Bootloader 也会自动停留在 OTA 模式等待重刷）。
- **帧格式**：`0xAA 0x55 | cmd(1B) | seq(2B LE) | len(2B LE) | payload(N B) | crc16(2B LE, CCITT-FALSE)`。
- **升级流程**：`HELLO (0x01)` → 可选 `SET_BAUD (0x07)`（最高 `921600`）→ `BEGIN (0x02)`（按需擦除 App 扇区并先擦除 Sector 3 元数据防半刷误启动）→ `DATA (0x03)`（支持断点/同偏移幂等重传，最大 1024 B/包）→ `END (0x04)`（整包 IEEE CRC32 + 向量表校验 + 写 Sector 3 `AppMeta_t`）→ `BOOT (0x05)` 跳转新 App。

---

## 6. 开发环境、双目标构建与调试烧录指南

### 6.1 构建产物说明（[CMakeLists.txt](CMakeLists.txt)）

单次 CMake 构建会自动生成 **Bootloader + App + 完整合并镜像**三套产物（支持 `Debug` 和 `Release` 预设）：

| 产物路径（以 `build/Debug/` 为例） | 起始地址 | 用途 |
| :--- | :---: | :--- |
| `bootloader/MT-Laser-printer_boot.elf/.hex/.bin` | `0x08000000` | 独立 Bootloader 固件（`48 KB` 分区） |
| `MT-Laser-printer.elf/.hex/.bin` | `0x08010000` | 独立 App 固件（**ESP32 OTA 远程升级直接下发此 `.bin`**） |
| `MT-Laser-printer_full.hex/.bin` | `0x08000000` | Bootloader + `0xFF` 填充元数据区 + App 合并镜像（**首次 ST-Link 全片烧录使用此镜像**） |

> 经 `CMake` 自动合并后逐字节校验：`Boot` 区、`0x0800C000..0x0800FFFF` 全 `0xFF` 元数据区、`App` 区均与独立产物 100% 比特级一致。

### 6.2 编译与烧录操作

- **命令行编译**（Debug / Release）：
  ```powershell
  cmake --preset Debug; cmake --build --preset Debug
  cmake --preset Release; cmake --build --preset Release
  ```
- **VS Code 任务（[.vscode/tasks.json](.vscode/tasks.json)）**：
  - `Build & Flash Full (ST-Link)`：编译并烧录 `MT-Laser-printer_full.hex`（首次烧录或更新 Bootloader 时使用）。
  - `Build & Flash App Only (ST-Link)`：仅烧录 `MT-Laser-printer.hex` 至 `0x08010000`（不覆盖 Bootloader）。
  - 另有 `CMake: Build`、`Reset MCU (ST-Link)` 等任务。
- **VET6 本机编译体积（ARM GCC 14.3.1，2026-12-08）**：
  - `Debug`：Bootloader `16,920 B` (34.42% of 48 KB) / App `58,980 B` (12.86% of 448 KB) / RAM：Boot `7,472 B`、App `10,728 B`。
  - `Release`：Bootloader `9,664 B` (19.66% of 48 KB) / App `38,496 B` (8.39% of 448 KB)。

---

## 7. 接手避坑指南与后续激光打印扩展路线

### 7.1 修改 STM32CubeMX（`.ioc`）重新生成代码时的必看检查项

1. 生成前保证 Git 工作区干净，生成后立即执行 `git diff` 逐项审查。
2. 确认 [STM32F407xx_FLASH.ld](STM32F407xx_FLASH.ld) 中的自定义分区未被覆盖：
   - `FLASH (rx) : ORIGIN = 0x8010000, LENGTH = 448K`
   - `RAM (xrw) : ORIGIN = 0x20000000, LENGTH = 131008`（保留末尾 64 B `BOOT_MB @ 0x2001FFC0`）
   - `_estack = ORIGIN(RAM) + LENGTH(RAM);`、`_Min_Stack_Size = 0x1000`
3. 确认 [Core/Src/main.c](Core/Src/main.c) `USER CODE BEGIN 1` 中的 `SCB->VTOR = APP_FLASH_BASE; __DSB(); __ISB(); __enable_irq();` 保持完整。

### 7.2 桌面调试与日常维护注意事项

1. **无限位开关时的操作顺序**：上电默认 `ORG=0`（不自动回零），请先通过上位机点动将机构移至期望左上角后执行 `XY_ZERO` 标定软件原点，激活 `[0..280] × [0..180] mm` 双向软件限位保护；若标定位置有误，执行 `SET_ZERO=CLEAR` 解锁后重新标定。
2. **旧兼容 API 的坐标符号约定**：兼容接口 `CoreXY_MoveDeltaXY_MM(dx_mm, dy_mm, ...)` 沿用原 Demo 数学坐标系语义，**`dy_mm > 0` 向工作台前方移动（`cur_y_mm -= dy_mm`）**，与工作台坐标向下为 `Y+` 相反。新增业务功能请直接通过 `Motion_DispatchCmd()` 使用 `MOTION_CMD_GOTO_ABS` / `MOTION_CMD_GOTO_REL`。
3. **串口故障在线排查**：若发现某路电机无响应或 ESP32 偶发丢帧，可在调试器 Live Watch 中直接查看 [bsp_uart_bus.c](BSP/bsp_uart_bus.c) 的 `s_uarts[0..3].diag`（`ore_cnt`、`fe_cnt`、`ne_cnt`、`tx_drop_cnt`、`rearm_cnt`）。

### 7.3 面向“激光打印平台”的后续扩展建议

- **硬件外设预留**：当前已释放 **22 根空闲备用 GPIO**（`PA5~PA7`、`PB0~PB1`、`PB3~PB5`、`PB8~PB9`、`PB11~PB13`、`PC4~PC7`、`PD0~PD1`、`PD3~PD4`、`PE2`），且全部定时器（`TIM1`~`TIM14`）及 `SPI`/`I2C`/`ADC` 全部空闲，可直接分配硬件定时器 PWM 输出控制激光器功率调制（建议 `5~20 kHz`）。
- **激光安全联锁实现位置**：建议新建 `BSP/bsp_laser_pwm.*` 与 `App/laser/*`，**强制在 1 ms 的 `Task_MotionSafety()`、`MOTION_CMD_ESTOP` 及 `OTA_ENTER` 路径中接入硬件级关光联锁**（触发限位、急停、切入 OTA 或进入 `MOTION_MODE_IDLE` 时必须在 1 ms 内硬关断 PWM 并拉低激光使能）。
- **运动控制升级路径**：在 `App/motion/` 下可扩展 G-Code 环形指令队列、Bresenham/DDA 直线圆弧插补与同步激光开/关光打点。
