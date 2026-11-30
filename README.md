# MT Laser printer

基于 **STM32F407VGT6**（ARM Cortex-M4 @ 168 MHz，1024 KB Flash / 192 KB RAM）的 **CoreXY + Z 轴丝杆三电机闭环运动控制固件**，面向激光打印平台运动控制系统设计。

系统通过 4 路全双工硬件串口 DMA 独立驱动三台张大头闭环步进电机（Emm42 / X42）并与 ESP32-B 无线桥接板通信，支持本地 OLED 三级菜单、6 路实体按键、常闭断线安全限位开关以及 RDK X5 触控上位机 / 无线 PS2 手柄协同控制。

---

## 核心特性

- **主控与存储余量**：`STM32F407VGT6`（LQFP100，168 MHz，硬件浮点 `fpv4-sp-d16`，`1024 KB Flash` / `128 KB SRAM` + `64 KB CCMRAM`，4 KB 主栈）。当前 Debug 构建仅占用 **7.41% Flash** 与 **9.78% SRAM**，为激光调制、G-Code 解析与外设扩展预留充裕空间。
- **4 路全双工硬件串口 + 8 路 DMA 总线**：
  - `USART1`（M1 CoreXY A）、`USART3`（M2 CoreXY B）、`USART6`（M3 Z 轴丝杆）、`USART2`（ESP32-B 无线遥测与远控）全部采用 **Circular RX DMA + IDLE 中断** 与 **软件环形队列链式 TX DMA**。
  - 支持急停命令高优先级插队（`BspUart_SendUrgent` 清空待发队列立即触发 DMA）、TX DMA 失败原样重试、以及串口 ORE/FE/NE 硬件错误后的主循环安全重装。
- **硬件 I2C1 0.96 寸 SSD1306 OLED 驱动**：
  - `PB8 (SCL)` / `PB9 (SDA)` 400 kHz Fast Mode 寄存器直控，内置 **9-Pulse 总线防锁死解锁**、4 ms 短超时防卡死、热插拔自动重连与**单页步进非阻塞刷新**（每次调度最多刷 1 页，约 3.0 ms，避免阻塞运动控制）。
  - 内置 8×16 ASCII 与 97 字定制 16×16 宋体中文字库。
- **三层解耦架构与协作式调度**：
  - 清晰划分为 `BSP`（板级驱动）、`Components`（电机器件协议）、`App`（运动状态机、轨迹插补、通信遥测、UI 菜单与调度器）。
  - 统一单写者运动状态机（`Motion_DispatchCmd`）+ 6 路分级协作式时间片调度器（内置 DWT 微秒级耗时统计），无循环依赖，可按需平滑迁移至 FreeRTOS。
- **高精度闭环运动与多重安全保护**：
  - **磁编码器绝对脉冲环**：支持 `Emm_V5 (0xFD)` / `X42_V2 (0xFB)` 协议自动适配与上电 `0x42` 真实细分读取（2 的幂次白名单校验）。
  - **二段式限位精校回零**：40 RPM 快找限位 → 回退 3.2 mm 释放微动开关 → 8 RPM 慢速精触 → 编码器清零置 `(0.0, 0.0)`；支持“先上单片机 USB、后开 24V 动力电”自动重连。
  - **丰富的运动模式**：100 Hz 八向长按与 360° 摇杆向量移动（距边界 6 mm 自动缓触降速）、50 Hz 余弦 S 曲线定点 `GOTO` / 相对 `STEP`、7 种 2 圈内轨迹图形演示（自动边界检查与居中）、Z 轴 100 Hz 丝杆控制。
  - **安全联锁**：X/Y 常闭（NC）断线安全型限位（`TIM6` 1 ms 采样 / 2 ms 滤波 + 1 ms 高频防撞守护）、远程长按 450 ms 看门狗超时防飞车、冷启动异常自动复位保护。

---

## 目录结构

```text
MT Laser printer/
├── App/                        # 应用层（参数配置、调度器、运动状态机、通信与 UI）
│   ├── app_config.h            # 机械标定、串口 DMA 缓冲、运动与定时参数集中配置中心
│   ├── app_types.h             # 跨模块共享枚举、统一运动命令与只读状态快照
│   ├── app_main.c / .h         # 应用顶层装配、依赖注入与 6 路周期任务注册
│   ├── scheduler.c / .h        # 非阻塞协作式时间片调度器（含 DWT 微秒耗时观测）
│   ├── motion/                 # 运动控制引擎
│   │   ├── motion_manager.c/.h # 统一运动状态机仲裁器与单写者命令分发入口
│   │   ├── corexy_kinematics.* # CoreXY 正交运动学与绝对脉冲闭环映射
│   │   ├── motion_homing.c/.h  # 上电自动与手动二段式高精度回零状态机
│   │   ├── motion_traj.c/.h    # S 曲线定点 GOTO 与 7 种图形轨迹插补
│   │   └── z_axis_ctrl.c/.h    # Z 轴丝杆 100 Hz 绝对脉冲角度环控制
│   ├── comm/                   # 上位机双向通信
│   │   ├── esp_link.c / .h     # ESP32-B 文本帧解析与 18 条下行指令路由表
│   │   └── telemetry.c / .h    # 异步非阻塞遥测帧打包、速度估算与分级节流上报
│   └── ui/
│       └── oled_menu.c / .h    # 三级 OLED 菜单、6 路实体按键事件路由与单页刷新调度
├── BSP/                        # 板级硬件抽象层
│   ├── bsp_uart_bus.c / .h     # 4 路全双工硬件串口 DMA 总线（含急停插队与自愈）
│   ├── bsp_oled_ssd1306.c / .h # 硬件 I2C1 (PB8/PB9) OLED 驱动与 9-Pulse 总线解锁
│   ├── bsp_oled_font.h         # 8×16 ASCII 与 97 字 16×16 宋体中文字库
│   ├── bsp_input.c / .h        # TIM6 1 ms 按键 12 ms 积分消抖与限位 2 ms 滤波
│   └── bsp_led.c / .h          # 板载 LED_G (PA15) 状态灯与上电双闪自检
├── Components/                 # 外部器件驱动层
│   ├── emm42_proto.c / .h      # 张大头 Emm_V5 / X42_V2 串口协议帧编解码
│   └── emm42_motor.c / .h      # 三路闭环步进电机对象驱动与协议自适应
├── Core/                       # STM32CubeMX 生成的时钟、外设初始化与中断入口
├── Drivers/                    # STM32F4xx HAL 库与 CMSIS
├── cmake/                      # ARM GCC 工具链脚本与 CubeMX CMake 子模块
├── .vscode/                    # VS Code 编译/烧录任务、ST-Link/J-Link 调试与 clangd 配置
├── .settings/                  # STM32Cube for VS Code 器件与工具链 bundle 声明
├── MT_Laser_printer.ioc        # STM32CubeMX 工程文件 (STM32F407VGT6)
├── STM32F407xx_FLASH.ld        # 链接脚本 (1024 KB Flash / 128 KB RAM / 64 KB CCMRAM / 4 KB Stack)
├── CMakeLists.txt              # 主构建脚本（自动输出 .elf / .hex / .bin / .list / .map）
├── CMakePresets.json           # Debug / Release Ninja 构建预设
├── openocd.cfg                 # OpenOCD SWD 烧录调试配置（备用）
├── 项目信号线引脚IO总表.txt      # 完整硬件引脚接线、电源规范与空闲备用 IO 清单
└── project_handover_guide.md   # 完整工程接手与二次开发维护指南
```

---

## 硬件引脚与外设速查

详细接线、共地规范及 ESP32-B 对接定义见 [项目信号线引脚IO总表.txt](项目信号线引脚IO总表.txt)。

| 功能模块 | MCU 引脚 | 硬件外设 | DMA / 关键配置 |
| :--- | :--- | :--- | :--- |
| **电机 1（CoreXY A）** | `PB6` (TX), `PB7` (RX) | `USART1` (AF7) | 115200 8N1；RX `DMA2_S2_C4` (Circ 128B) / TX `DMA2_S7_C4` (Norm 128B 队列) |
| **电机 2（CoreXY B）** | `PB10` (TX), `PB11` (RX) | `USART3` (AF7) | 115200 8N1；RX `DMA1_S1_C4` (Circ 128B) / TX `DMA1_S3_C4` (Norm 128B 队列) |
| **电机 3（Z 轴丝杆）** | `PC6` (TX), `PC7` (RX) | `USART6` (AF8) | 115200 8N1；RX `DMA2_S1_C5` (Circ 128B) / TX `DMA2_S6_C5` (Norm 128B 队列) |
| **ESP32-B 无线桥接** | `PD5` (TX), `PD6` (RX) | `USART2` (AF7) | 115200 8N1；RX `DMA1_S5_C4` (Circ 512B) / TX `DMA1_S6_C4` (Norm 512B 队列) |
| **0.96 寸 OLED** | `PB8` (SCL), `PB9` (SDA) | `I2C1` (AF4 OD) | 400 kHz Fast Mode，自动探测 `0x78` / `0x7A`，含 9-Pulse 总线解锁 |
| **X / Y 限位开关** | `PC4` (`LIMIT_X`), `PE2` (`LIMIT_Y`) | GPIO 上拉输入 + `TIM6` | **常闭 (NC) 断线安全型**：低电平正常，高电平（撞开或断线）立即急停 |
| **6 路实体按键** | `PA6`(K1), `PA5`(K2), `PB1`(K3), `PB0`(K4), `PA7`(K5), `PC5`(K6) | GPIO 上拉输入 + `TIM6` | 低电平有效，12 ms 积分消抖 |
| **状态灯 & 调试口** | `PA15` (`LED_G`), `PA13` (`SWDIO`), `PA14` (`SWCLK`), `PH0/PH1` (8MHz HSE) | GPIO / SWD / RCC | 上电双闪自检，按键按下翻转 `LED_G` |
| **空闲备用 IO** | `PD0~PD4`, `PB3~PB5`, `PB12~PB13` | 未占用 | 预留用于激光 PWM 调功、安全门锁、Z 轴上下限位等扩展 |

---

## 快速开始：编译、烧录与调试

### 1. 环境准备

推荐使用 **VS Code + STM32Cube for VS Code 扩展包**（工具链 bundle 自动由 `.settings/bundles.store.json` 管理）：

- `gnu-tools-for-stm32` (`15.3.1+st.1`)
- `cmake` (`4.4.3+st.1`) + `ninja` (`1.13.2+st.1`)
- `programmer` (`STM32_Programmer_CLI 2.24.0+st.1`)
- `stlink-gdbserver` (`7.14.0+st.2`) + `gnu-gdb-for-stm32` (`15.3.1+st.1`)

> **命名说明**：本仓库文件夹名称为 `MT Laser printer`；为兼容 CMake 目标命名规则与 STM32CubeMX，CMake 可执行目标名与 `.ioc` 文件名统一使用无空格标识符 **`MT_Laser_printer`**。

### 2. 命令行构建

```powershell
# 配置并编译 Debug 固件
cube-cmake --preset Debug
cube-cmake --build --preset Debug

# 或编译 Release 固件
cube-cmake --preset Release
cube-cmake --build --preset Release
```

构建完成后将在 `build/Debug/` 下自动生成以下产物：

- `MT_Laser_printer.elf`（带调试符号，供 GDB 与 Build Analyzer 分析）
- `MT_Laser_printer.hex` / `MT_Laser_printer.bin`（量产烧录文件）
- `MT_Laser_printer.list`（反汇编清单）/ `MT_Laser_printer.map`（链接内存映射）

当前 Debug 构建资源占用参考：

| 存储区域 | 已用字节 | 总容量 | 占用率 |
| :--- | ---: | ---: | ---: |
| **FLASH** (`text + data`) | 77,652 B | 1,024 KB | **7.41%** |
| **RAM** (`data + bss`，含 4 KB 栈与 DMA 缓冲) | 12,824 B | 128 KB | **9.78%** |
| **CCMRAM** | 0 B | 64 KB | **0.00%** |

### 3. VS Code 一键烧录与单步调试

在 VS Code 中打开本项目根目录：

- **`Ctrl+Shift+B`**：执行默认构建任务 **`Build & Flash (ST-Link)`**（增量编译并通过 ST-Link SWD 烧录、校验、自动复位）。
- **`F5`**：启动 **`STM32Cube: Launch ST-Link GDB Server`** 单步调试（已开启 `4 Hz Live Watch`；同时提供 `Attach` 与 `J-Link` 配置）。
- **其他任务**（`Terminal → Run Task`）：`CMake: Build`、`Flash Only (ST-Link)`、`Reset MCU (ST-Link)`，以及支持 CMSIS-DAP 的备用任务 `Build & Flash (OpenOCD - 备用)`。

---

## 操作与通信协议速览

### 1. 本地三级 OLED 菜单与按键

| 按键 | 菜单 1 (`1/3 坐标`) | 菜单 2 (`2/3 校准`) | 菜单 3 (`3/3 演示`) |
| :--- | :--- | :--- | :--- |
| **KEY1 (`PA6`)** | 全局三电机锁轴 / 急停松轴 | 全局锁轴 / 急停松轴（兼中止回零） | 全局锁轴 / 急停松轴 |
| **KEY2 (`PA5`)** | 长按向上 (`-Y`) | 光标上移 | 切换上一图形 |
| **KEY3 (`PB1`)** | 空闲时循环切换三级菜单 | 空闲时循环切换三级菜单 | 空闲时循环切换三级菜单 |
| **KEY4 (`PB0`)** | 长按向左 (`-X`) / 中止 `GOTO` | 启动或中止选中校准项 | 启动或平滑停止图形演示 |
| **KEY5 (`PA7`)** | 长按向下 (`+Y`) | 光标下移 | 切换下一图形 |
| **KEY6 (`PC5`)** | 长按向右 (`+X`，支持双键斜向 8 向) | — | — |

### 2. ESP32-B 双向串口协议（`USART2`, 115200 8N1）

采用类 NMEA 文本帧 `$载荷*CS\r\n`（`CS` 为载荷逐字节异或校验，两位大写十六进制；下行调试亦兼容裸文本与可选 `CMD,` 前缀）：

- **上行遥测示例**（空闲 80 ms / 运动 55 ms / 紧急事件 25 ms）：
  ```text
  $CXY,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,LX=0,LY=0,MENU=0,STATE=IDLE,SHAPE=0,KEY=00,LASTK=0,KSEQ=0,ZT=0.0,ZS=IDLE*CS
  ```
- **常用下行指令示例**：
  - 急停与使能：`ESTOP`、`EN=1`、`EN=0`、`EN=TOGGLE`
  - 连续移动：`HOLD=UR,80`、`HOLD=V,0.7,-0.7,60`、`HOLD=STOP`、`Z_HOLD=U,120`、`Z_ZERO`
  - 定点与校准：`GOTO=140,90,85`、`STEP=10,-5,65`、`GOTO_CENTER`、`HOME=XY`、`DEMO=START,0`

---

## 进阶文档

- 深入理解软件分层架构、状态机、DMA/NVIC 优先级设计、全部 18 条远程协议指令、CubeMX 重新生成注意事项与激光打印后续扩展指南，请阅读 **[project_handover_guide.md](project_handover_guide.md)**。
- 完整物理接线、供电与丝印核对，请查阅 **[项目信号线引脚IO总表.txt](项目信号线引脚IO总表.txt)**。
