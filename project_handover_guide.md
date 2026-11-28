# CXY_Emm42 项目接手指南

## 1. 项目概览

**CXY_Emm42** 是一套运行在 **STM32F407VET6 (168 MHz, LQFP100)** 上的 **CoreXY + Z 轴丝杆三电机闭环运动控制固件**，通过独立串口驱动三台张大头 Emm42/X42 系列闭环步进电机，配合 0.96 寸 SSD1306 OLED、6 个实体按键、X/Y 常闭限位开关以及 **ESP32-B 蓝牙透传桥接板**（对接 RDK X5 触控屏与无线 PS2 手柄）实现本地与远程协同控制。

- **主控与工程配置**：STM32CubeMX 6.18.1 (`STM32Cube FW_F4 V1.28.3`) + CMake + Ninja + `arm-none-eabi-gcc`（硬件浮点 `fpv4-sp-d16`，`hard` ABI）
- **版本控制状态**：已初始化本地 Git 仓库（`main` 分支，初始提交 `0455aee`），已完善 [.gitignore](file:///d:/code/projects/CXY_Emm42-main/.gitignore) 排除 `build/` 与编译中间文件

---

## 2. 系统架构与核心代码分布

```mermaid
flowchart LR
    subgraph Hardware["硬件与外部交互"]
        KEYS["6路按键 + X/Y常闭限位"]
        OLED_HW["0.96寸 SSD1306 OLED"]
        M1["电机1 CoreXY A"]
        M2["电机2 CoreXY B"]
        M3["电机3 Z轴丝杆"]
        ESP["ESP32-B BLE桥接 / RDK X5"]
    end

    subgraph MCU["STM32F407VET6 固件架构"]
        MAIN["main.c 主循环"]
        TIM6["TIM6 1ms中断: 按键消抖/限位滤波"]
        CTRL["emm42_ctrl.c 核心控制引擎"]
        OLED_DRV["oled_ssd1306.c 软件I2C与中文字库"]
        UARTS["USART1/3 + DWT软TX/UART5_RX + USART2"]
    end

    KEYS --> TIM6
    TIM6 --> CTRL
    MAIN --> CTRL
    CTRL --> OLED_DRV --> OLED_HW
    CTRL <--> UARTS
    UARTS <--> M1
    UARTS <--> M2
    UARTS <--> M3
    UARTS <--> ESP
```

### 核心文件清单

| 文件 | 职责说明 |
| :--- | :--- |
| [main.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/main.c) / [main.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/main.h) | 时钟配置（HSE 8MHz → PLL 168MHz）、外设初始化、调用 `Emm42_Init()` 与 `Emm42_Process()`；自定义 `Error_Handler()` 闪灯 6 次后自动软复位 |
| [emm42_ctrl.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/emm42_ctrl.h) | 所有标定宏参数、枚举类型、电机状态结构及对外控制 API 声明 |
| [emm42_ctrl.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/emm42_ctrl.c) | **项目全部核心业务逻辑（5154 行）**：三电机串口协议收发与协议自适应、CoreXY 运动学与绝对脉冲环、Z 轴控制、上电与手动二段式回零状态机、7 种图形轨迹插补、GOTO 定点 S 曲线插补、三级 OLED 菜单、ESP32-B 双向文本协议 |
| [oled_ssd1306.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/oled_ssd1306.c) / [oled_ssd1306.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/oled_ssd1306.h) | 基于 PB12/PB13 的约 300kHz 软件 I2C 驱动，含差分页刷新、断线不阻塞与热插拔自动重连、8×16 ASCII 与 **97 字定制 16×16 宋体中文字库** |
| [usart.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/usart.c) / [usart.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/usart.h) | `USART1/2/3` CubeMX 初始化 + 手写 `MX_UART5_M3_Init()`（开启 DWT 周期计数器供 `PD1` 软发送、`PD2` 配置 `UART5_RX` 中断接收） |
| [tim.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/tim.c) / [stm32f4xx_it.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/stm32f4xx_it.c) | `TIM6` 配置为 1ms 周期中断（APB1 Timer 84MHz，PSC=83，ARR=999），驱动限位 2ms 滤波与按键 12ms 积分消抖 |
| [项目信号线引脚IO总表.txt](file:///d:/code/projects/CXY_Emm42-main/项目信号线引脚IO总表.txt) | 完整硬件接线表、STM32 按端口速查表、ESP32-B 接线表及空闲备用 IO 清单 |
| [CMakeLists.txt](file:///d:/code/projects/CXY_Emm42-main/CMakeLists.txt) / [CMakePresets.json](file:///d:/code/projects/CXY_Emm42-main/CMakePresets.json) | CMake 构建脚本（包含 `HSE_STARTUP_TIMEOUT=2000U` 与 `flash` 自定义目标）及 Debug/Release 预设 |
| [CXY_Emm42.ioc](file:///d:/code/projects/CXY_Emm42-main/CXY_Emm42.ioc) / [openocd.cfg](file:///d:/code/projects/CXY_Emm42-main/openocd.cfg) | STM32CubeMX 工程文件与 OpenOCD（支持 CMSIS-DAP / ST-Link，4MHz SWD）配置 |

---

## 3. 硬件外设与引脚摘要

详细接线与电源注意事项请直接查阅 [项目信号线引脚IO总表.txt](file:///d:/code/projects/CXY_Emm42-main/项目信号线引脚IO总表.txt)。

| 功能模块 | MCU 引脚 | 外设 / 驱动方式 | 关键参数 / 逻辑 |
| :--- | :--- | :--- | :--- |
| 电机 1（CoreXY A） | `PB6` (TX), `PB7` (RX) | `USART1` (AF7, NVIC 优先级 4) | 115200 8N1，地址 `0x01`，校验 `0x6B`，寄存器直发无锁 TX + 中断 RX |
| 电机 2（CoreXY B） | `PB10` (TX), `PB11` (RX) | `USART3` (AF7, NVIC 优先级 4) | 同上 |
| 电机 3（Z 轴丝杆） | `PD1` (TX), `PD2` (RX) | `PD1` DWT 周期计数软件 TX + `UART5_RX` (AF8, 优先级 4) | 115200 8N1；发送单字节期间短关中断，停止位立即开中断 |
| ESP32-B 无线桥接 | `PD5` (TX), `PD6` (RX) | `USART2` (AF7, NVIC 优先级 5) | 115200 8N1，DMA 未用，中断接收 + `HAL_UART_Transmit_IT` 遥测上报 |
| 0.96 寸 OLED | `PB12` (SCL), `PB13` (SDA) | GPIO 开漏上拉 + 软件 I2C | 自动探测地址 `0x78` / `0x7A` |
| X / Y 限位开关 | `PC4` (LIMIT_X), `PE2` (LIMIT_Y) | 输入上拉，TIM6 1ms 轮询（2ms 滤波） | **常闭(NC)断线安全型**：低电平正常，高电平(撞开或断线)触发急停 |
| 6 路按键 & 状态灯 | `PA6`(K1), `PA5`(K2), `PB1`(K3), `PB0`(K4), `PA7`(K5), `PC5`(K6), `PA15`(LED_G) | 输入上拉，TIM6 1ms 轮询（12ms 消抖） | 低电平按下；任一有效按键翻转 `LED_G` |
| 空闲备用 IO | `PD0, PD3, PD4` / `PB3, PB4, PB5, PB8, PB9` | 未占用 | 预留用于后续扩展（如 Z 轴上下限位） |

---

## 4. 核心控制机制与坐标系约定

### 4.1 机械参数与坐标系（以代码实际实现为准）
- **传动比**：GT2-20 齿同步轮，齿距 2.0 mm → `COREXY_BELT_MM_PER_REV = 40.0 mm/圈`；默认 64 细分（`12800 pulses/rev`），上电发 `0x42` 自动读取真实细分覆盖。
- **物理坐标系**：
  - 原点 `(0.0, 0.0)` 位于**左上角**（`LIMIT_X` 与 `LIMIT_Y` 交点）。
  - **X 轴**：向右为 `X+`，软件上限 `COREXY_MAX_X_MM = 280.0 mm`；向左为 `X-`（靠向 `LIMIT_X`）。
  - **Y 轴**：向下/后为 `Y+`，软件上限 `COREXY_MAX_Y_MM = 180.0 mm`；向上/前为 `Y-`（靠向 `LIMIT_Y`）。
- **CoreXY 运动学映射**（[emm42_ctrl.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/emm42_ctrl.c#L827-L832)）：
  - `target_p1 ∝ (rel_x_mm - rel_y_mm)`，`target_p2 ∝ (rel_x_mm + rel_y_mm)`。
- **闭环驱动策略**：
  - 长按移动（100 Hz）、GOTO 定点（50 Hz 余弦 S 曲线）、图形演示（50 Hz 流式插补）及 Z 轴移动（100 Hz）均采用 **`0xFD` (Emm_V5) / `0xFB` (X42_V2) 绝对位置脉冲模式 (`Mode=0x01`)**，支持收到 `0x00 0xEE` 应答时在 `EMM_V5` 与 `X42_V2` 协议间自动切换一次并重试。

### 4.2 工作模式与三级 OLED 菜单
1. **上电自动流程**：`Emm42_Init()` 后默认进入菜单 2 (`HOMING_BOOT_WAIT`)，等待 M1/M2 就绪后自动执行一次 **XY 二段式精校**（40 RPM 快找限位 → 回退 3.2 mm 释放微动开关 → 8 RPM 慢触精校 → 编码器清零置 `(0, 0)` → 自动跳回菜单 1）。期间支持“先上单片机 USB、后开 24V 电机电源”自动重连补发，也可随时按 `K4` 或 `K1` 中止。
2. **菜单 1 (`1/3 坐标`)**：实时显示 `X`/`Y` 坐标（0.1 mm 分辨率）；`K2/K5/K4/K6` 长按连续移动（支持双键组合 8 向、松手即停、距软/硬限位 6.0 mm 内线性降速缓触）。
3. **菜单 2 (`2/3 校准`)**：`K2/K5` 选择 `1.X左限位校准` / `2.Y前限位校准` / `3.XY双轴连校`，`K4` 启动或中止。
4. **菜单 3 (`3/3 演示`)**：内置 7 种 2 圈内轨迹图形（圆形、正三角形、等腰梯形、正方形、菱形、横八字、五角星）。启动前自动检查边界包络（预留 3 mm 余量），空间不足时自动平滑移至中心 `(140.0, 90.0)` 后开画；停止时平滑复位回起点。

---

## 5. ESP32-B 双向串口通信协议（USART2）

格式采用类 NMEA 文本帧：`$载荷*XX\r\n`（`XX` 为载荷逐字节异或校验和，大写十六进制；下行也兼容不带 `$...*XX` 的裸指令调试）。

### 上行遥测帧（STM32 → ESP32-B，空闲 80ms / 运动 55ms / 紧急事件 25ms）
```text
$CXY,X=0.0,Y=0.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,LX=0,LY=0,MENU=0,STATE=IDLE,SHAPE=0,KEY=00,LASTK=0,KSEQ=0,ZT=0.0,ZS=IDLE*CS
```

### 下行控制指令（ESP32-B → STM32，可选前缀 `CMD,`）

| 指令格式 | 功能说明 |
| :--- | :--- |
| `ESTOP` | 全局三电机急停并锁存当前位置（已校准状态下保留硬件零点） |
| `EN=1` / `EN=0` / `EN=TOGGLE` | 全局三电机使能锁轴 / 失能松轴 / 翻转 |
| `HOLD=U\|D\|L\|R\|UL\|UR\|DL\|DR[,rpm]` | 8 向远程长按移动（450ms 看门狗超时防飞车） |
| `HOLD=V,ux,uy[,rpm]` | 360° 任意角度向量移动（用于 PS2 摇杆） |
| `HOLD=STOP` 或 `HOLD=0` | 停止远程 XY 移动 |
| `Z_HOLD=U\|D\|F\|R[,rpm]` / `Z_HOLD=STOP` | Z 轴丝杆升降控制（最高 300 RPM，450ms 看门狗） |
| `Z_ZERO` | 将当前 Z 轴圈数清零并同步电机 3 编码器零点 |
| `GOTO=x,y[,rpm]` / `STEP=dx,dy[,rpm]` | 绝对坐标 / 相对增量 S 曲线定点移动 |
| `GOTO_ZERO` / `GOTO_CENTER` / `GOTO_XMAX` / `GOTO_YMAX` / `GOTO_MAX` / `GOTO_STOP` | 快捷定位与停止 |
| `HOME=X\|Y\|XY\|STOP` | 触发单轴/双轴精校或中止 |
| `DEMO=START[,0..6]` / `DEMO=STOP` / `SHAPE=0..6` | 图形演示启停与选型 |
| `MENU=NEXT\|0\|1\|2` | 空闲时切换 OLED 菜单页 |

---

## 6. 本地开发环境状态与编译烧录指引

已对本机工具链进行核查：
- **已就绪**：STM32Cube for VS Code 工具链 bundle 已存在于 `%LOCALAPPDATA%\stm32cube\bundles\`（包含 `gnu-tools-for-stm32 15.3.1+st.1`、`cmake 4.4.3+st.1`、`ninja 1.13.2+st.1`），且工作区下已有此前构建的 `build/Debug/`。
- **待补齐**：`openocd` 当前既不在系统 `PATH` 中，也不在 [.vscode/tasks.json](file:///d:/code/projects/CXY_Emm42-main/.vscode/tasks.json) 预设的 WinGet 路径中。若需一键烧录或调试，需先安装 OpenOCD（例如通过 `winget install xpack-dev-tools.openocd-xpack` 或将其 `bin` 目录加入系统 `PATH`）。
- **VS Code 快捷操作**（见 [.vscode/tasks.json](file:///d:/code/projects/CXY_Emm42-main/.vscode/tasks.json) 与 [.vscode/launch.json](file:///d:/code/projects/CXY_Emm42-main/.vscode/launch.json)）：
  - `Ctrl+Shift+B`：运行默认任务 `Build & Flash (OpenOCD)`，弹窗选择 `CMSIS-DAP` 或 `ST-Link` 编译并烧录。
  - `F5`：通过 `cortex-debug` + OpenOCD 启动硬件单步调试（支持 4 Hz Live Watch）。

---

## 7. 接手避坑与后续改进建议

> [!WARNING]
> **修改 CubeMX（`.ioc`）重新生成代码时的必看事项**
> `MOTOR_3` 使用的 `PD1`（软 TX）与 `PD2`（`UART5_RX`）并未配置在 [CXY_Emm42.ioc](file:///d:/code/projects/CXY_Emm42-main/CXY_Emm42.ioc) 中，而是手写在 `USER CODE` 块里（涉及 [main.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/main.h#L95-L100)、[usart.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/usart.h#L41-L51)、[usart.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/usart.c#L271-L316)、[stm32f4xx_it.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/stm32f4xx_it.c#L261-L265) 和 [main.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/main.c#L95-L98)）。重新生成代码时切勿在 CubeMX 中误用 `PD1`/`PD2`，并务必先用 `git diff` 复查生成结果。

1. **桌面脱机调试提示**：因 `LIMIT_X` (`PC4`) 与 `LIMIT_Y` (`PE2`) 为常闭断线保护且开启内部上拉，**如果主板未接微动开关单独上电**，两个限位都会被判定为已触发；上电自动回零时会尝试右退 3 次后提示 `X未释放!查开关`。脱机测试时可先按 `K4`/`K1` 中止，或将 `PC4`/`PE2` 临时短接至 `GND`。
2. **新增 OLED 中文显示需补字库**：[oled_ssd1306.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/oled_ssd1306.c#L128-L323) 内置的是 97 字精简 16×16 点阵表，新增 UI 中文字符若不在表中会显示空白。
3. **注释与坐标系符号差异**：
   - [emm42_ctrl.h](file:///d:/code/projects/CXY_Emm42-main/Core/Inc/emm42_ctrl.h#L90) 顶部旧注释写着“双电机”、“+Y=前”，实际代码是**三电机**且屏幕/工作台坐标为**左上角 `(0,0)`、右 `X+`、下 `Y+`**。
   - [CoreXY_MoveDeltaXY_MM](file:///d:/code/projects/CXY_Emm42-main/Core/Src/emm42_ctrl.c#L4543-L4590) 中 `dy_mm` 与工作台 `Y` 轴反向（`s_cur_y_mm -= dy_mm`，与 Demo 数学坐标一致），调用时注意符号。
4. **代码与配置小瑕疵（可供后续清理）**：
   - [.vscode/settings.json](file:///d:/code/projects/CXY_Emm42-main/.vscode/settings.json#L12-L13) 中 `clangd` 的 `--query-driver` 指向 `14.3.1+st.2`，而 [.settings/bundles.store.json](file:///d:/code/projects/CXY_Emm42-main/.settings/bundles.store.json#L12-L13) 实际为 `15.3.1+st.1`，如遇到代码补全头文件报错可同步版本号。
   - [emm42_ctrl.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/emm42_ctrl.c#L4931-L4943) 的 `Emm42_ToggleAllEnable()` 仅检查了 `s_all_enabled`、`MOTOR_1`、`MOTOR_2`，若仅远程使能了 `MOTOR_3`，首次按 `KEY1` 会执行全局使能而非松轴。
   - [emm42_ctrl.c](file:///d:/code/projects/CXY_Emm42-main/Core/Src/emm42_ctrl.c) 单文件超过 5100 行，且 CubeMX 栈大小配置为 `0x400` (1 KB)，后续扩展功能建议按“电机底层协议 / CoreXY+Z 运动控制 / 轨迹规划 / OLED 菜单 / ESP32 通信”拆分模块，并关注 `.su` 栈使用报告。
