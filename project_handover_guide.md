# MT Laser printer 项目接手与开发维护指南

> 本文档面向接手本项目的嵌入式开发工程师，全面记录 **MT Laser printer** 固件的硬件平台、分层软件架构、状态机与调度设计、串口 DMA 与中断规划、核心控制算法、ESP32-B 通信协议、调试烧录流程及二次开发避坑要点。

---

## 1. 项目概览与演进基线

**MT Laser printer** 是一套运行在 **STM32F407VGT6 (168 MHz, LQFP100)** 上的 **CoreXY + Z 轴丝杆三电机闭环运动控制固件**，是原 `CXY_Emm42` 工程经架构解耦、外设全面硬件 DMA 化、可靠性加固并移植至 1 MB Flash 平台后的全新演进基线。

系统通过三路独立全双工硬件串口驱动三台张大头 Emm42 / X42 闭环步进电机，配合硬件 `I2C1` 0.96 寸 SSD1306 OLED、6 路实体按键、X/Y 常闭断线安全限位开关以及 **ESP32-B 蓝牙透传桥接板**（对接 RDK X5 触控屏与无线 PS2 手柄），实现本地与远程协同控制。

### 1.1 平台与工具链基线

| 项目 | 当前基线配置 |
| :--- | :--- |
| **工程与仓库名** | `MT Laser printer`（CMake 可执行目标名与 CubeMX 工程名采用安全无空格标识符 `MT_Laser_printer`） |
| **主控芯片** | `STM32F407VGT6`（Cortex-M4F @ 168 MHz，LQFP100，**1024 KB Flash** / 128 KB SRAM + 64 KB CCMRAM） |
| **端口兼容性** | 由 `STM32F407VET6` 平滑移植而来，封装与 25 根外设引脚 100% 一致，Flash 容量由 512 KB 翻倍至 1024 KB |
| **CubeMX / HAL 版本** | `STM32CubeMX 6.19.0` + `STM32Cube FW_F4 V1.28.3` |
| **编译工具链** | `arm-none-eabi-gcc 15.3.1+st.1`（C11、硬件浮点 `fpv4-sp-d16` / `hard` ABI）+ `CMake 4.4.3+st.1` + `Ninja 1.13.2+st.1` |
| **栈与堆配置** | 主栈 `_Min_Stack_Size = 0x1000`（**4 KB**），堆 `_Min_Heap_Size = 0x200`（512 B） |
| **烧录与调试器** | 主推 **ST-Link**（`STM32_Programmer_CLI 2.24.0+st.1` + `ST-Link GDB Server 7.14.0+st.2`）；兼容 OpenOCD (CMSIS-DAP / ST-Link) 与 J-Link |

### 1.2 核心架构演进脉络（Git 历史）

1. **模块化重构与调度器引入**（`6e3f91f`）：将原 5154 行单文件 `emm42_ctrl.c` 彻底拆分为 `BSP` / `Components` / `App` 三层，建立统一运动状态机仲裁器与 6 路协作式任务调度器。
2. **外设全硬件化与 8 路 DMA 升级**（`023ea6b`）：OLED 从 PB12/PB13 软件 I2C 切换为硬件 `I2C1 (PB8/PB9, 400 kHz)`；电机 3 从 `PD1` 软 TX + `UART5_RX` 迁移至原生硬件 `USART6 (PC6/PC7)`；四路串口全部升级为全双工 Circular RX + 队列式 TX DMA。
3. **代码审查 P0/P1 安全加固**（`9b11e8e`）：修复 LED 重复翻转、主栈扩容至 4 KB、新增急停 TX DMA 插队与发送失败原样重试、补齐 `GOTO` 1 ms 限位保护、OLED 升级为单页步进非阻塞刷新、电机细分白名单校验与协议自动适配防误翻。
4. **主控升级与工程更名迁移**（`f399fc4`）：移植至 `STM32F407VGT6`（1 MB Flash），完整更名至独立新目录 `MT Laser printer`，并修复带空格路径下 `objdump` / `.list` 构建兼容。

---

## 2. 分层软件架构、状态机与任务调度

### 2.1 系统分层架构图

```mermaid
flowchart LR
    subgraph HW["外部硬件"]
        KEYS["6路按键 + X/Y常闭限位"]
        OLED_HW["0.96寸 SSD1306 OLED"]
        M1["M1 CoreXY A"]
        M2["M2 CoreXY B"]
        M3["M3 Z轴丝杆"]
        ESP["ESP32-B BLE / RDK X5"]
    end

    subgraph BSP["BSP 板级抽象层"]
        INPUT["bsp_input (TIM6 1ms)"]
        LED["bsp_led (PA15)"]
        OLED_DRV["bsp_oled_ssd1306 (硬件I2C1)"]
        UART_BUS["bsp_uart_bus (4路全双工DMA)"]
    end

    subgraph COMP["Components 器件层"]
        MOTOR["emm42_motor + emm42_proto"]
    end

    subgraph APP["App 应用层 (Scheduler 协作调度)"]
        MGR["motion_manager (统一状态机/单写者)"]
        SUBM["corexy_kinematics / motion_homing / motion_traj / z_axis_ctrl"]
        COMM["esp_link (指令路由) + telemetry (节流遥测)"]
        UI["oled_menu (三级菜单/按键路由)"]
    end

    KEYS --> INPUT
    INPUT --> UI
    INPUT --> MGR
    INPUT -. "按键中断翻转" .-> LED
    UI --> OLED_DRV --> OLED_HW
    UI -- "Motion_DispatchCmd" --> MGR
    COMM -- "Motion_DispatchCmd" --> MGR
    MGR <--> SUBM
    MGR -. "Hooks回调" .-> UI
    MGR -. "只读快照" .-> COMM
    SUBM --> MOTOR
    MGR --> MOTOR
    MOTOR <--> UART_BUS
    COMM <--> UART_BUS
    UART_BUS <--> M1
    UART_BUS <--> M2
    UART_BUS <--> M3
    UART_BUS <--> ESP
```

### 2.2 核心模块文件清单

| 层级 | 文件路径 | 核心职责 |
| :--- | :--- | :--- |
| **Core** | [main.c](Core/Src/main.c) / [main.h](Core/Inc/main.h) | 时钟树（HSE 8 MHz → PLL 168 MHz）、外设初始化、调用 `App_Init()` 与 `App_Loop()`；自定义 `Error_Handler()` 闪 `LED_G` 6 次后自动软复位 |
| **Core** | [usart.c](Core/Src/usart.c) / [dma.c](Core/Src/dma.c) / [tim.c](Core/Src/tim.c) / [stm32f4xx_it.c](Core/Src/stm32f4xx_it.c) | 4 路硬件串口（`USART1/2/3/6`）、8 路 DMA、1 ms `TIM6` 初始化与全部中断向量入口 |
| **Core** | [emm42_ctrl.h](Core/Inc/emm42_ctrl.h) | 对外兼容门面头文件（保留原 API 声明，实际实现已分散至分层模块） |
| **BSP** | [bsp_uart_bus.c](BSP/bsp_uart_bus.c) / [bsp_uart_bus.h](BSP/bsp_uart_bus.h) | 4 路全双工 DMA 串口总线：Circular RX + IDLE、队列式链式 TX DMA、急停插队 `BspUart_SendUrgent`、失败原样重试、错误统计与安全重装 |
| **BSP** | [bsp_oled_ssd1306.c](BSP/bsp_oled_ssd1306.c) / [bsp_oled_ssd1306.h](BSP/bsp_oled_ssd1306.h) / [bsp_oled_font.h](BSP/bsp_oled_font.h) | 硬件 `I2C1 (PB8/PB9)` 400 kHz 驱动、9-Pulse 总线防锁死解锁、热插拔自动重连、差分页与单页步进非阻塞刷新、8×16 ASCII + 97 字 16×16 中文字库 |
| **BSP** | [bsp_input.c](BSP/bsp_input.c) / [bsp_input.h](BSP/bsp_input.h) | `TIM6` 1 ms 中断驱动的 6 路按键 12 ms 饱和积分消抖、X/Y 限位 2 ms 滤波、边沿事件消费与按键序列号统计 |
| **BSP** | [bsp_led.c](BSP/bsp_led.c) / [bsp_led.h](BSP/bsp_led.h) | 板载状态绿灯 `PA15` 初始化、翻转及上电双闪自检 |
| **Components** | [emm42_proto.c](Components/emm42_proto.c) / [emm42_proto.h](Components/emm42_proto.h) | 张大头 `Emm_V5` / `X42_V2` 串口二进制协议帧打包与期望应答长度表 |
| **Components** | [emm42_motor.c](Components/emm42_motor.c) / [emm42_motor.h](Components/emm42_motor.h) | 三台电机对象状态机、非阻塞应答流解包、协议自动适配（防单帧毛刺误翻）、细分白名单校验与急停通道封装 |
| **App/核心** | [app_config.h](App/app_config.h) / [app_types.h](App/app_types.h) | 全部机械标定/DMA 缓冲/定时参数宏；跨模块枚举、`MotionCmd_t` 命令包与 `MotionSnapshot_t` 只读快照 |
| **App/核心** | [scheduler.c](App/scheduler.c) / [scheduler.h](App/scheduler.h) | 非阻塞协作式时间片调度器，内置 Cortex-M4 DWT `CYCCNT` 微秒级耗时统计 |
| **App/核心** | [app_main.c](App/app_main.c) / [app_main.h](App/app_main.h) | 顶层依赖注入（通过函数指针 Hooks 解耦运动/UI/遥测）、上电预读配置、启动上电回零与注册 6 项周期任务 |
| **App/motion** | [motion_manager.c](App/motion/motion_manager.c) / [motion_manager.h](App/motion/motion_manager.h) | 统一运动状态机仲裁器、单写者分发入口 `Motion_DispatchCmd()`、菜单 1 长按/摇杆引擎、防撞守护与兼容 API |
| **App/motion** | [corexy_kinematics.c](App/motion/corexy_kinematics.c) / [corexy_kinematics.h](App/motion/corexy_kinematics.h) | CoreXY 正交脉冲解算、双轴比例限速、编码器零点锚定与急停后延迟重锚定 |
| **App/motion** | [motion_homing.c](App/motion/motion_homing.c) / [motion_homing.h](App/motion/motion_homing.h) | 15 状态二段式高精度回零状态机（含上电自动连校与后开 24V 自动重连） |
| **App/motion** | [motion_traj.c](App/motion/motion_traj.c) / [motion_traj.h](App/motion/motion_traj.h) | 50 Hz 余弦 S 曲线定点 `GOTO` 插补与 7 种 2 圈内多图形轨迹演示引擎 |
| **App/motion** | [z_axis_ctrl.c](App/motion/z_axis_ctrl.c) / [z_axis_ctrl.h](App/motion/z_axis_ctrl.h) | 电机 3（Z 轴丝杆）独立 100 Hz 绝对脉冲角度环控制与 450 ms 看门狗 |
| **App/comm** | [esp_link.c](App/comm/esp_link.c) / [esp_link.h](App/comm/esp_link.h) | ESP32-B 文本帧异或校验解析与 18 条下行指令表驱动路由 |
| **App/comm** | [telemetry.c](App/comm/telemetry.c) / [telemetry.h](App/comm/telemetry.h) | 实时速度/RPM 估算、静态缓冲区零栈压力打包与 80/55/25 ms 分级节流上报 |
| **App/ui** | [oled_menu.c](App/ui/oled_menu.c) / [oled_menu.h](App/ui/oled_menu.h) | 三级 OLED 菜单渲染、6 路按键事件路由、Toast 提示与单页非阻塞刷新推进 |

### 2.3 协作式任务调度表（[app_main.c](App/app_main.c#L121-L128)）

主循环 `while (1)` 调用 `Scheduler_RunOnce()` 按周期推进以下 6 项非阻塞任务：

| 序号 | 任务名 | 周期 | 入口函数 | 核心职责 |
| :---: | :--- | :---: | :--- | :--- |
| 1 | `rx_poll` | **0 ms**（每轮必跑） | `Task_CommRxPoll` | 零拷贝排空三路电机应答帧 + ESP32-B 下行指令，触发异常通道 RX DMA 重装 |
| 2 | `safety` | **1 ms** | `Task_MotionSafety` | 回零状态机推进、长按 / `GOTO` / `DEMO` / 点动限位防撞急停检查、急停重锚定 |
| 3 | `motion` | **10 ms** | `Task_MotionControl` | 100 Hz 长按与 360° 摇杆插补、Z 轴 100 Hz 角度环、50 Hz `GOTO` 与多图形插补 |
| 4 | `keepalive` | **500 ms** | `Task_KeepAlive` | 首次操作前松轴守护 + 未就绪电机 `0x42` 真实细分周期重试 |
| 5 | `telemetry` | **25 ms** | `Task_Telemetry` | 实时速度估算与 ESP32-B 异步非阻塞遥测上报（内部二次节流 80 / 55 / 25 ms） |
| 6 | `ui_menu` | **10 ms** | `Task_UiMenu` | 6 路按键消费、三级菜单渲染至显存、单页步进非阻塞刷新硬件 `I2C1`（约 3 ms/页） |

> **性能观测**：调度器内置 DWT 周期计数器统计，可在 Live Watch 或调试代码中查看 `Scheduler_GetTaskInfo(idx)`（包含 `run_count`、`last_exec_us`、`max_exec_us`）及 `Scheduler_GetMaxLoopUs()`，快速定位是否存在某任务耗时过长。

### 2.4 统一运动状态机与单写者仲裁

系统维护 5 个互斥主模式 `MotionMode_t`：`MOTION_MODE_IDLE`、`MOTION_MODE_HOMING`、`MOTION_MODE_JOG`、`MOTION_MODE_GOTO`、`MOTION_MODE_DEMO`（Z 轴丝杆作为独立轴允许并发升降，急停/锁轴全局联动）。

- **单写者命令入口**：无论本地按键还是 ESP32-B 远程命令，均封装为 `MotionCmd_t` 并统一调用 `Motion_DispatchCmd(&cmd, now)`，由 `motion_manager` 统一完成模式抢占、安全检查与状态切换。
- **只读快照解耦**：UI 与遥测模块仅通过 `Motion_GetSnapshot(&snap)` 读取快照，不直接访问运动层内部变量；运动层反向通知 UI/遥测仅通过启动时注入的 `MotionHooks_t` 回调表完成，彻底消除模块间循环依赖。
- **未来迁移 RTOS 预留**：如需引入 FreeRTOS，仅需将 `Motion_DispatchCmd()` 内部改为向 `MotionCmdQueue` 投递消息，并把 `Task_*` 映射为对应优先级的 RTOS 任务即可，无需推倒重来。

---

## 3. 硬件外设、8 路 DMA 与 NVIC 优先级规划

完整物理接线与电源注意事项请直接查阅 [项目信号线引脚IO总表.txt](项目信号线引脚IO总表.txt)。

### 3.1 四路全双工硬件串口与 8 路 DMA 映射

| 逻辑通道 | 外设与引脚 | 波特率 | RX DMA（模式 / 缓冲 / DMA优先级） | TX DMA（模式 / 软件队列 / 块缓冲 / DMA优先级） |
| :--- | :--- | :---: | :--- | :--- |
| `BSP_UART_M1` (CoreXY A) | `USART1` (`PB6` TX / `PB7` RX, AF7) | 115200 | `DMA2_Stream2_Ch4` / Circular / 128 B / Medium | `DMA2_Stream7_Ch4` / Normal / 128 B 队列 + 64 B 块 / Low |
| `BSP_UART_M2` (CoreXY B) | `USART3` (`PB10` TX / `PB11` RX, AF7) | 115200 | `DMA1_Stream1_Ch4` / Circular / 128 B / Medium | `DMA1_Stream3_Ch4` / Normal / 128 B 队列 + 64 B 块 / Low |
| `BSP_UART_M3` (Z 轴丝杆) | `USART6` (`PC6` TX / `PC7` RX, AF8) | 115200 | `DMA2_Stream1_Ch5` / Circular / 128 B / Medium | `DMA2_Stream6_Ch5` / Normal / 128 B 队列 + 64 B 块 / Low |
| `BSP_UART_ESP` (ESP32-B) | `USART2` (`PD5` TX / `PD6` RX, AF7) | 115200 | `DMA1_Stream5_Ch4` / Circular / 512 B / **High** | `DMA1_Stream6_Ch4` / Normal / 512 B 队列 + 256 B 块 / Low |

**总线层可靠性机制（[bsp_uart_bus.c](BSP/bsp_uart_bus.c)）**：
- **零阻塞并行发射**：`BspUart_SendBlocking()` 实际将帧拷贝进软件环形发送队列并立即触发 `HAL_UART_Transmit_DMA`，三台电机指令可微秒级并行下发，仅在队列满时短超时等待腾空。
- **急停最高优先级插队**：`BspUart_SendUrgent()` 在临界区内清空待发普通运动指令队列；若当前 DMA 空闲则立即发急停帧，若在途则将急停帧置顶队列首部，在当前在途字节 `TxCplt` 瞬间无缝接续发出。
- **零丢字节重试与错误自愈**：若 `HAL_UART_Transmit_DMA` 启动失败，工作块长度保留在 `tx_dma_pending_len` 下次原样重试；若发生 `ORE/FE/NE/PE` 或 DMA 错误，ISR 仅置 `rx_rearm_needed` 标志并累计 `BspUartDiag_t` 诊断计数，由主循环 `BspUart_EnsureRxArmed()` 安全重装接收。

### 3.2 NVIC 中断抢占优先级规划（`NVIC_PRIORITYGROUP_4`）

| 抢占优先级 | 中断源 | 设计考量 |
| :---: | :--- | :--- |
| **3** | `USART2`、`DMA1_Stream5/6`（ESP32-B 无线通信） | 高频遥测与急停远程下行指令最高通信响应，防长文本突发丢字节 |
| **4** | `USART1/3/6`、`DMA1_Stream1/3`、`DMA2_Stream1/2/6/7`（三路电机） | 三台电机同级公平调度，互不抢占 |
| **5** | `TIM6_DAC_IRQn`（1 ms 周期定时） | 限位 2 ms 滤波与按键 12 ms 消抖；不抢占串口/DMA 中断 |
| **15** | `SysTick_IRQn`（1 ms HAL 时基） | 最低优先级，确保 `HAL_GetTick()` 正常递增 |

### 3.3 OLED 硬件 I2C1 与输入外设

- **0.96 寸 SSD1306 OLED（`PB8=SCL`, `PB9=SDA`, `AF4`, 400 kHz）**：由 [bsp_oled_ssd1306.c](BSP/bsp_oled_ssd1306.c) 以寄存器方式独立托管，包含 RCC 强制硬复位、热插拔/从机锁死时的 **9-Pulse SCL 总线释放**、4 ms 短超时防死等、自动探测 `0x78` / `0x7A`，并采用**单页步进刷新**（`OLED_RefreshStep()`，每次仅传输 1 个脏页约 3.0 ms，8 页分散在多个 10 ms 周期完成）。
- **X/Y 常闭限位（`PC4=LIMIT_X`, `PE2=LIMIT_Y`）**：内部上拉，`TIM6` 1 ms 轮询 + 2 ms 饱和滤波。正常接通 GND 为低电平（允许移动）；撞开开关或断线脱落拉高为高电平（立即急停并单向锁死该方向）。
- **6 路按键（`PA6/PA5/PB1/PB0/PA7/PC5`）**：内部上拉，低电平按下，12 ms 积分消抖；`TIM6` ISR 检测到有效按下边沿后即时回调 `OnHardwareKeyPressed()` 翻转 `LED_G (PA15)` 并触发紧急遥测。

---

## 4. 核心控制机制、坐标系约定与人机交互

### 4.1 机械参数与坐标系（以 [app_config.h](App/app_config.h) 与代码实现为准）

- **传动与细分**：GT2-20 齿同步轮，齿距 2.0 mm → `COREXY_BELT_MM_PER_REV = 40.0 mm/圈`；默认 64 细分（`12800 pulses/rev`），上电及保活期自动发送 `0x42` 读取真实细分（经 `{1, 2, 4, 8, 16, 32, 64, 128, 256}` 白名单校验后生效）。
- **工作台物理坐标系**：
  - 原点 `(0.0, 0.0)` 位于**左上角**（`LIMIT_X` 与 `LIMIT_Y` 机械限位交点）。
  - **X 轴**：向右为 `X+`，软件上限 `COREXY_MAX_X_MM = 280.0 mm`；向左为 `X-`（靠向 `LIMIT_X`）。
  - **Y 轴**：向下/后为 `Y+`，软件上限 `COREXY_MAX_Y_MM = 180.0 mm`；向上/前为 `Y-`（靠向 `LIMIT_Y`）。
- **CoreXY 正交脉冲映射**（[corexy_kinematics.c](App/motion/corexy_kinematics.c#L171-L176)）：
  - `target_p1 ∝ (rel_x_mm - rel_y_mm)`，`target_p2 ∝ (rel_x_mm + rel_y_mm)`；
  - 右 (`+X`)：`M1=+1, M2=+1`；左 (`-X`)：`M1=-1, M2=-1`；下 (`+Y`)：`M1=-1, M2=+1`；上 (`-Y`)：`M1=+1, M2=-1`。
- **闭环驱动策略**：
  - 长按/摇杆（100 Hz）、`GOTO` 定点（50 Hz 余弦 S 曲线）、多图形演示（50 Hz 流式插补）及 Z 轴丝杆（100 Hz）均使用 **`0xFD` (Emm_V5) / `0xFB` (X42_V2) 绝对位置脉冲模式 (`Mode=0x01`)**，由电机内部磁编码器消除多步累计误差。
  - 收到连续 `0x00 0xEE`（格式错）应答时，在 `EMM_V5` 与 `X42_V2` 之间自动切换一次协议并重试当前动作（已加连续帧计数防单字节干扰误翻）。

### 4.2 上电自动回零与三级 OLED 菜单

1. **上电自动流程**：`App_Init()` 后默认切入菜单 2 并启动 `HOMING_BOOT_WAIT`，等待 M1/M2 串口应答就绪后自动执行 **XY 二段式精校**：
   - `40 RPM` 快找限位 → 初撞停稳 `120 ms` → `30 RPM` 反向回退 `3.2 mm` 释放微动开关（最多重试 3 次，仍未释放则报错 `X未释放!查开关`）→ `8 RPM` 慢触精校 → 编码器清零置 `(0.0, 0.0)` → 自动跳回菜单 1。
   - 支持**先插单片机 USB、后开 24V 电机电源**的自动重连补发；任意时刻可按 `K4` 或 `K1` 中止。
2. **菜单 1（`1/3 坐标`）**：实时显示 `X` / `Y` 坐标（0.1 mm 分辨率）与 `[锁轴]/[松轴]`、`[已回0]/[未回0]` 状态；`K2/K5/K4/K6` 长按连续移动（支持双键组合 8 向、松手即停、距软/硬限位 `6.0 mm` 内线性缓触降速）。
3. **菜单 2（`2/3 校准`）**：`K2/K5` 选择 `1.X左限位校准` / `2.Y前限位校准` / `3.XY双轴连校`，`K4` 启动或中止。
4. **菜单 3（`3/3 演示`）**：内置 7 种 2 圈内轨迹图形（`0` 圆形、`1` 正三角形、`2` 等腰梯形、`3` 正方形、`4` 菱形、`5` 横八字形、`6` 五角星）。启动前自动校核边界包络（预留 `3.0 mm` 余量），空间不足时先平滑移动至工作台中心 `(140.0, 90.0)` 停稳再起画；停止时平滑回中复位至起点。

---

## 5. ESP32-B 双向串口通信协议（USART2）

通信参数：`115200 8N1`，文本帧格式 `$载荷*XX\r\n`（`XX` 为载荷逐字节异或校验，两位大写十六进制）。下行解析同时兼容不带 `$...*XX` 的裸指令与可选 `CMD,` 前缀，且带 60 ms 无换行断帧兜底超时。

### 5.1 上行遥测帧（STM32 → ESP32-B）

上报周期由 [telemetry.c](App/comm/telemetry.c) 自动节流：**空闲 80 ms / 运动中 55 ms / 按键或状态突变紧急事件 25 ms**。

```text
$CXY,X=0.0,Y=0.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,LX=0,LY=0,MENU=0,STATE=IDLE,SHAPE=0,KEY=00,LASTK=0,KSEQ=0,ZT=0.0,ZS=IDLE*CS
```

| 字段 | 含义 | 字段 | 含义 |
| :--- | :--- | :--- | :--- |
| `X`, `Y` | 当前工作台坐标（mm，1 位小数） | `LX`, `LY` | 限位触发状态（`1`=触发/断线，`0`=正常） |
| `VX`, `VY`, `SPD` | 实时分速度与合速度估算（mm/s） | `MENU` | 当前 OLED 菜单页（`0`=坐标，`1`=校准，`2`=演示） |
| `RPM` | 当前运行/估算电机转速 | `STATE` | 运动状态码（如 `IDLE`、`HOMING`、`JOG`、`GOTO`、`DEMO` 等） |
| `EN` | 全局锁轴状态（`1`=锁轴，`0`=松轴） | `SHAPE` | 当前选中的演示图形编号（`0..6`） |
| `ORG`, `XH`, `YH` | 原点有效标志 / X 已校准 / Y 已校准 | `KEY`, `LASTK`, `KSEQ` | 6 路按键实时十六进制掩码 / 最近按键号 / 累计按键序号 |
| `ZT`, `ZS` | Z 轴当前圈数（1 位小数）/ Z 轴状态（`UP`/`DN`/`IDLE`） | `*CS` | 载荷逐字节异或校验和（两位大写 Hex） |

### 5.2 下行控制指令全量路由表（[esp_link.c](App/comm/esp_link.c#L401-L420)）

| 指令格式（不区分大小写，可选前缀 `CMD,`） | 功能说明 |
| :--- | :--- |
| `ESTOP` | 全局三电机最高优先级插队急停并锁存当前位置（已校准零点予以保留） |
| `EN=1` / `EN=ON` / `EN=0` / `EN=OFF` / `EN=TOGGLE` | 全局三电机使能锁轴 / 失能松轴 / 翻转 |
| `HOLD=U\|D\|L\|R\|UL\|UR\|DL\|DR[,rpm]` | 8 向远程长按移动（转速范围 `8..220 RPM`，内置 **450 ms 看门狗**防失联飞车） |
| `HOLD=V,ux,uy[,rpm]` | 360° 任意角度向量移动（供 PS2 模拟摇杆使用，自动归一化向量） |
| `HOLD=STOP` 或 `HOLD=0` | 停止远程 XY 长按移动 |
| `Z_HOLD=U\|D\|F\|R[,rpm]` / `Z_HOLD=STOP` / `Z_HOLD=0` | Z 轴丝杆升降控制（转速范围 `8..300 RPM`，450 ms 看门狗） |
| `Z_ZERO` | 将当前 Z 轴圈数清零并同步清除电机 3 编码器零点 |
| `GOTO=x,y[,rpm]` | 绝对工作台坐标 S 曲线定点移动（默认 `80 RPM`） |
| `STEP=dx,dy[,rpm]` | 相对增量 S 曲线移动（默认 `65 RPM`） |
| `GOTO_ZERO` / `GOTO_CENTER` / `GOTO_XMAX` / `GOTO_YMAX` / `GOTO_MAX` | 快捷定位至原点 / 中心 `(140,90)` / X 上限 / Y 上限 / 对角 `(280,180)` |
| `GOTO_STOP` / `STOP` | 常规停止当前定位/运动 |
| `HOME=X\|Y\|XY\|STOP` | 触发 X 单轴 / Y 单轴 / XY 双轴二段精校，或中止当前回零 |
| `DEMO=START[,0..6]` / `DEMO=STOP` / `SHAPE=0..6` | 启动/平滑停止多图形演示，或在空闲时预选图形编号 |
| `MENU=NEXT\|0\|1\|2` | 空闲时远程切换 OLED 三级菜单页 |

---

## 6. 开发环境、构建产物与调试烧录指南

### 6.1 VS Code 工作区与工具链说明

- 请使用 VS Code **File → Open Folder** 直接打开 `MT Laser printer` 目录，使 `.vscode/`、`.settings/ide.store.json`（已绑定 `STM32F407VGT6`）和 STM32Cube Build Analyzer 正确加载。
- [.vscode/settings.json](.vscode/settings.json) 已将 `starm-clangd` 的 `--query-driver` 对齐为 `gnu-tools-for-stm32/15.3.1+st.1`，无需手动修改即可正常索引 HAL 与标准库头文件。
- [CMakeLists.txt](CMakeLists.txt) 已做带空格路径兼容：当根目录含空格（如 `MT Laser printer`）时，自动将 `CMAKE_PROJECT_NAME` 回退为 `MT_Laser_printer`，且 `POST_BUILD` 规则使用 `$<TARGET_FILE_NAME:...>` 避免 Windows `cmd.exe` 重定向失败。

### 6.2 编译、烧录与调试操作

- **命令行编译**：
  ```powershell
  cube-cmake --preset Debug && cube-cmake --build --preset Debug
  ```
- **VS Code 任务（[.vscode/tasks.json](.vscode/tasks.json)）**：
  - `Ctrl+Shift+B`：默认运行 `Build & Flash (ST-Link)`（自动查找 Cube bundle 中的 `cube-cmake` 与 `STM32_Programmer_CLI`，通过 SWD `mode=UR` 烧录、校验并硬复位）。
  - 其他内置任务：`CMake: Build`、`Flash Only (ST-Link)`、`Reset MCU (ST-Link)`、`Build & Flash (OpenOCD - 备用)`（支持选择 `ST-Link` 或 `CMSIS-DAP`）。
- **VS Code 调试（[.vscode/launch.json](.vscode/launch.json)）**：
  - `F5` 启动 `STM32Cube: Launch ST-Link GDB Server`（自动构建、SWD 校验烧录、停在 `main`，内置 4 Hz Live Watch）。
  - 亦内置 `Attach ST-Link GDB Server`（不复位挂接在线排查现场）与 `Launch J-Link GDB Server`。
- **Build Analyzer 核验**：当前 Debug 产物 `build/Debug/MT_Laser_printer.elf` 已验证 `FLASH = 77,652 B / 1 MB (7.41%)`、`RAM = 12,824 B / 128 KB (9.78%)`、`CCMRAM = 0 B / 64 KB`，`cube starm-readobj` 解析正常。

---

## 7. 接手避坑指南与后续激光打印扩展路线

### 7.1 修改 STM32CubeMX（`.ioc`）重新生成代码时的必看警告

> [!WARNING]
> **硬件 `I2C1` 的托管冲突防范**
> [MT_Laser_printer.ioc](MT_Laser_printer.ioc) 中已启用 `I2C1`（400 kHz）以在引脚图上锁定 `PB8`/`PB9`，但当前固件由 [bsp_oled_ssd1306.c](BSP/bsp_oled_ssd1306.c) 以**寄存器方式独立托管 `I2C1`**（含 `FORCE_RESET` 与 9-Pulse 解锁），[main.c](Core/Src/main.c) 中并未调用 `MX_I2C1_Init()`。
> 若后续使用 CubeMX 重新生成代码，CubeMX 会新增 `Core/Src/i2c.c` 并在 `main.c` 中插入 `MX_I2C1_Init()`：
> 1. 生成前务必保证 Git 工作区干净，生成后立即执行 `git diff` 逐项审查变更；
> 2. **严禁在业务层混用 `HAL_I2C_*` 句柄与 `bsp_oled_ssd1306.c` 同时操作 `I2C1`**（建议在 `main.c` 保持注释或移除 `MX_I2C1_Init()`，继续由 `OLED_Init()` 统一接管）；
> 3. 同时复查 [STM32F407xx_FLASH.ld](STM32F407xx_FLASH.ld) 中 `FLASH LENGTH = 1024K` 与 `_Min_Stack_Size = 0x1000` 未被意外改写。

### 7.2 桌面调试与日常维护注意事项

1. **未接微动开关的脱机上电现象**：由于 `LIMIT_X (PC4)` 与 `LIMIT_Y (PE2)` 为常闭断线安全型并开启内部上拉，**裸板单独上电不接微动开关时，两路限位默认判定为“已触发”**，上电自动回零会在尝试右退 3 次后提示 `X未释放!查开关`。脱机调试时可按 `K4`/`K1` 中止，或用杜邦线将 `PC4`/`PE2` 临时短接至 `GND`。
2. **新增 OLED 中文显示需同步补字库**：[bsp_oled_font.h](BSP/bsp_oled_font.h) 仅包含当前 UI 用到的 97 个 16×16 宋体汉字点阵；新增菜单文案或报错提示时，若含表外汉字会显示为空白，需先生成 16×16 纵向取模点阵追加到表中。
3. **旧兼容 API 的坐标符号约定**：兼容接口 `CoreXY_MoveDeltaXY_MM(dx_mm, dy_mm, ...)`（[motion_manager.c](App/motion/motion_manager.c#L1468-L1485)）沿用原 Demo 数学坐标系语义，**`dy_mm > 0` 向工作台前方移动（`cur_y_mm -= dy_mm`）**，与工作台坐标向下为 `Y+` 相反。新增业务功能请直接通过 `Motion_DispatchCmd()` 使用 `MOTION_CMD_GOTO_ABS` / `MOTION_CMD_GOTO_REL`（完全遵循工作台 `X+` 右、`Y+` 下坐标系）。
4. **串口故障在线排查**：若现场发现某路电机无响应或 ESP32-B 偶发丢帧，可在调试器 Live Watch 中直接查看 `bsp_uart_bus.c` 的 `s_uarts[0..3].diag`（`ore_cnt`、`fe_cnt`、`ne_cnt`、`tx_drop_cnt`、`rearm_cnt`），无需额外接示波器即可定位物理层干扰或波特率问题。

### 7.3 面向“激光打印平台”的后续扩展建议

当前工程已为 **MT Laser printer** 留出清晰的软硬件扩展位：

- **硬件外设预留**：已释放 `PD0~PD4`、`PB3~PB5`、`PB12~PB13` 共 10 根空闲引出脚，且 `TIM1`~`TIM5`、`TIM8`~`TIM14` 及 `SPI`/`ADC` 全部空闲，可直接分配硬件定时器 PWM 输出控制激光器功率调制（建议 `5~20 kHz`），并接入激光使能光耦、机箱安全门锁与 Z 轴上下限位开关。
- **激光安全联锁实现位置**：建议新建 `BSP/bsp_laser_pwm.*` 与 `App/laser/*`，**强制在 1 ms 的 `Task_MotionSafety()` 与 `MOTION_CMD_ESTOP` 路径中接入硬件级关光联锁**（触发限位、急停、门锁打开或 `MOTION_MODE_IDLE` 时必须在 1 ms 内硬关断 PWM 并拉低激光使能）。
- **运动控制升级路径**：在 `App/motion/` 下可扩展 G-Code 环形指令队列、Bresenham/DDA 直线圆弧插补与同步激光开/关光打点；若后续叠加 SD 卡文件系统、USB 虚拟串口或网络协议栈，可直接沿 `Motion_DispatchCmd` 边界平滑引入 FreeRTOS。
