# MT Laser printer 固件工程指南

## 1. 项目概况

- **工程与仓库名**：`MT Laser printer`（CMake / STM32CubeMX 安全目标名：`MT_Laser_printer`）
- **主控芯片**：**STM32F407VGT6**（Cortex-M4 @ 168 MHz，LQFP100，**1024 KB Flash** / 128 KB SRAM + 64 KB CCMRAM）
- **系统组成**：CoreXY + Z 轴丝杆三路闭环步进电机（张大头 Emm42 / X42）、硬件 `I2C1` 0.96 寸 SSD1306 OLED、6 路实体按键、X/Y 常闭限位开关、ESP32-B 无线遥测与远控串口
- **端口兼容性**：由 `STM32F407VET6` 平滑移植至 `STM32F407VGT6`，同为 LQFP100 封装，全部 GPIO/串口/DMA/I2C1/TIM6 端口保持不变，Flash 容量由 512 KB 扩展为 1024 KB。

## 2. 分层软件架构

| 层级 | 目录 | 核心模块 |
| :--- | :--- | :--- |
| **BSP 板级层** | `BSP/` | `bsp_led`、`bsp_input`（TIM6 1ms 消抖/限位滤波）、`bsp_uart_bus`（4 路全双工 Circular RX + 队列式 TX DMA + 急停插队）、`bsp_oled_ssd1306`（硬件 `I2C1` 400kHz + 9-Pulse 总线自愈 + 单页步进刷新） |
| **Components 器件层** | `Components/` | `emm42_proto`、`emm42_motor`（协议自动适配防误翻 + 细分白名单） |
| **App 应用层** | `App/` | `app_config.h`、`app_types.h`、`scheduler`（协作式时间片 + DWT 耗时统计）、`app_main`、`motion/*`（运动学/Z 轴/回零/轨迹/状态机仲裁器）、`comm/*`（ESP 路由表与节流遥测）、`ui/oled_menu` |

## 3. 硬件引脚与 DMA 映射速查

- **M1 (CoreXY A)**：`USART1` (`PB6=TX`, `PB7=RX`, `AF7`) — `RX: DMA2_S2_C4 (Circ)`, `TX: DMA2_S7_C4 (Norm)`
- **M2 (CoreXY B)**：`USART3` (`PB10=TX`, `PB11=RX`, `AF7`) — `RX: DMA1_S1_C4 (Circ)`, `TX: DMA1_S3_C4 (Norm)`
- **M3 (Z 轴丝杆)**：`USART6` (`PC6=TX`, `PC7=RX`, `AF8`) — `RX: DMA2_S1_C5 (Circ)`, `TX: DMA2_S6_C5 (Norm)`
- **ESP32-B 双向通信**：`USART2` (`PD5=TX`, `PD6=RX`, `AF7`) — `RX: DMA1_S5_C4 (Circ)`, `TX: DMA1_S6_C4 (Norm)`
- **OLED (SSD1306)**：硬件 `I2C1` (`PB8=SCL`, `PB9=SDA`, `AF4`, 400 kHz)
- **限位与按键**：`LIMIT_X=PC4`, `LIMIT_Y=PE2`（NC 常闭高有效）；`KEY1=PA6`, `KEY2=PA5`, `KEY3=PB1`, `KEY4=PB0`, `KEY5=PA7`, `KEY6=PC5`；`LED_G=PA15`

完整接线见 [项目信号线引脚IO总表.txt](项目信号线引脚IO总表.txt)。

## 4. 构建与烧录

- **构建**：`cube-cmake --preset Debug && cube-cmake --build --preset Debug`
- **产物**：`build/Debug/MT_Laser_printer.{elf,hex,bin,list,map}`
- **烧录 / 调试**：VS Code 中按下 `Ctrl+Shift+B`（`Build & Flash (ST-Link)`）或 `F5`（`STM32Cube: Launch ST-Link GDB Server`）
