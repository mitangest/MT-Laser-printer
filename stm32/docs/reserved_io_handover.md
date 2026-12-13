# 限位、激光、排烟风扇与状态灯接口交接（2026-12-13）

目标 MCU：STM32F407VET6，LQFP100。完整引脚表见 [IO 总表](../项目信号线引脚IO总表.txt)。CubeMX 工程为 `MT_Laser_printer.ioc`，底层接口为 `BSP/bsp_reserved_io.h/.c` 与 `BSP/bsp_led.h/.c`。

## 已完成的配置

| 用途 | MCU 引脚 / LQFP100 脚号 | CubeMX 配置 | 当前状态 |
| --- | --- | --- | --- |
| X 限位 | PB1 / 36 | `X_LIMIT`，Input，Pull-up | 左上角常开接 GND（低电平触发）；已接入 5 ms 消抖、双段自动回零与硬限位保护 |
| Y 限位 | PB0 / 35 | `Y_LIMIT`，Input，Pull-up | 左上角常开接 GND（低电平触发）；已接入 5 ms 消抖、双段自动回零与硬限位保护 |
| 激光 PWM | PA3 / 26 | `LASER_PWM`，AF1，TIM2_CH4 | 10 kHz PWM，高电平有效，默认 0%；已接入 USB `LASER=` 控制、遥测与安全联锁 |
| 排烟风扇 | PA15 / 77 | `FAN`，GPIO_Output，Push-Pull | 高电平启动风扇，默认低电平关闭；已接入 USB `FAN=` 控制、遥测与失联保护 |
| 运行状态灯 | PB10 / 47 | `LED_G`，GPIO_Output，Push-Pull | 高电平亮：Bootloader 5 Hz 快闪，App 0.5 Hz 闪烁 |

PB1/PB0 **无内部上拉或下拉**，接口未连接或外部没有定义电平时可能浮动。接手者应按实际开关常开/常闭接法、外部偏置及电平转换决定触发逻辑。本次没有定义“高/低即触发”，没有 EXTI、消抖、硬限位停机或自动归零。现有软件原点、软限位行为保持原样。

PA3/PA15 输出的是 MCU 的 3.3 V 控制信号，应接激光驱动器/PWM 控制输入或风扇驱动级（如 MOS/继电器/带使能输入模块），不能直接供电驱动负载。运行状态灯现位于独立引脚 PB10（高电平点亮）：Bootloader 期间 5 Hz 快闪（100 ms 翻转），App FreeRTOS 运行期间由 `ledTask` 驱动 0.5 Hz 闪烁（1000 ms 翻转）。

## 激光 PWM 时基与启动状态

- SYSCLK=168 MHz；APB1 PCLK=42 MHz，分频不为 1，TIM2 输入时钟为 **84 MHz**。
- TIM2 向上计数，`PSC=0`、`ARR=8399`，`84,000,000 / (0+1) / (8399+1) = 10,000 Hz`。
- 仅 CH4（PA3）配置为 PWM mode 1、高极性，初始 `CCR4=0`。PA15 已改为普通 GPIO 推挽输出，初始低电平关闭。
- `MX_TIM2_Init()` 与 `MX_GPIO_Init()` 由 CubeMX 生成；随后 `App_Init()` 调用 `BspReservedIO_Init()`，拉低风扇并以零占空比启动激光 PWM。上电默认保持关闭，仅响应有效 USB 会话的 `LASER=` / `FAN=` 控制命令，并在 `STOP`/`ESTOP`/断连/`LINK_TIMEOUT`/`RX_OVERFLOW`/`OTA_ENTER` 路径强制安全关断。
- Bootloader 在初始化早期将 PA3/PA15 配置为低电平输出，在救援/升级期间持续保持低电平；跳转 App 时由 App 重新接管。
- MCU 复位到软件初始化之间，引脚仍受芯片复位态影响（PA15 还兼具 JTAG 功能）。负载侧应有硬件默认关闭偏置/使能联锁，软件不能保证上电瞬间的电气状态。当前调试方式为 SWD，只使用 PA13/PA14，不使用 PA15 的 JTAG 功能。

## C 接口

```c
#include "bsp_reserved_io.h"

/* 已在 App_Init() 调用；顺序必须在 MX_GPIO_Init/MX_TIM2_Init 之后。 */
HAL_StatusTypeDef BspReservedIO_Init(void);

GPIO_PinState BspReservedIO_ReadXLimitLevel(void); /* PB1，RESET=低，SET=高 */
GPIO_PinState BspReservedIO_ReadYLimitLevel(void); /* PB0，RESET=低，SET=高 */

HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille); /* PA3 / TIM2_CH4，0..1000 */
uint16_t BspReservedIO_GetLaserDuty(void);                       /* 返回当前已应用的千分比占空比 */
HAL_StatusTypeDef BspReservedIO_SetFanEnable(uint8_t enable);    /* PA15 / FAN，高电平启动 */
uint8_t BspReservedIO_GetFanEnable(void);
void BspReservedIO_AllOff(void);
```

激光占空比单位是千分比：`0=0%`，`250=25%`，`500=50%`，`1000=100%`。大于 1000 或未成功初始化时返回 `HAL_ERROR`，保持原占空比。比较值为 `floor((ARR+1) * permille / 1000)`，例如 50% 为 4200；100% 为 **8400（ARR+1）**。风扇使用 `BspReservedIO_SetFanEnable(1/0)` 电平控制（非 0 输出高电平启动，0 输出低电平关闭）；未初始化时返回 `HAL_ERROR`。初始化已成功时再次调用 Init 不会清掉现有状态；关闭应显式调用 `BspReservedIO_AllOff()` 或单独关闭对应输出。

接口由任务上下文调用，不在 USB/串口 ISR 内直接控制。激光比较寄存器使用 PWM preload，修改在下一次 TIM2 更新生效，最长一个周期约 100 μs；风扇 GPIO 电平立即生效。`AllOff()` 是将激光比较值清零并拉低 PA15，**不是独立的硬件急停通道**。不要单独修改 TIM2 的 PSC/ARR 或另行管理 PWM Start/Stop。

## 下一位开发者的接入位置

切片打印执行器尚未实现，运动段队列与激光同步接入请先阅读 [打印流程交接](print_pipeline_handover.md)。

1. **限位与自动回零**：PB1（X 左限位）/ PB0（Y 上限位）已启用内部上拉（常开接 GND、低电平触发），在 `App/motion/homing_ctrl.c` 与 `motion_manager.c` 中实现 1 ms 消抖、双段精准 XY 自动回零（`HOME=XY|X|Y`，脱离开关 1.5 mm 设零）及常规运动负向硬限位急停防护（允许向 `+X/+Y` 脱离），USB `INFO` 已声明 `LIM=1`。Z 轴暂未接入堵转检测回零，留待后续硬件测试。
2. **激光与打印同步**：USB v3 手动调试命令 `LASER=<0..1000>|OFF` 及 `STOP`/`ESTOP`/断连/`LINK_TIMEOUT`/`RX_OVERFLOW`/`OTA_ENTER` 基础安全联锁已在 `App/comm/host_link.c` 实现；后续切片打印队列接入时，仍需在打印调度器中补充运动段-出光同步、超时保护与硬件安全开关互锁。
3. **风扇**：USB v3 手动开关 `FAN=1|0|ON|OFF|TOGGLE` 及失联/OTA 全关保护已实现，默认低电平关闭；若后续需要打印自动延时排烟，可基于 `BspReservedIO_SetFanEnable(1/0)` 扩展。
4. **协议**：`App/comm/host_link.c`、`telemetry.c` 与 `docs/usb_host_protocol.md` 已同步 `INFO` 能力标志（`LASER=1,FAN=1`）、`FAN=`/`LASER=` 命令及 `TEL` 实时状态字段。
5. **重新生成**：保留 `Core`、`USB_DEVICE` 的 USER CODE，BSP 代码位于生成目录外；核对 TIM2 初始化调用、CMake 中 `Core/Src/tim.c` 和 `BSP/bsp_reserved_io.c`、USB 48 MHz 时钟、App/Boot 链接分区及信箱。

## 电机引脚迁移

- M1：`PB6/PB7 USART1` → **PC6/PC7 USART6 AF8**，`BSP_UART_M1` 绑定 `huart6`；RX DMA2 Stream2 Channel5（Circular），TX DMA2 Stream7 Channel5（Normal）。
- M2：`PB10/PC11 USART3` → **PC10/PC11 USART3 AF7**，保留 `huart3`；RX DMA1 Stream1 Channel4，TX DMA1 Stream3 Channel4。
- Z：**PC12/PD2 UART5 AF8**，`huart5`；RX DMA1 Stream0 Channel4，TX DMA1 Stream7 Channel4，保持原样。

三路均为 115200、8N1、无流控。逻辑电机顺序、协议地址、方向标定和运动参数没有改变。PB6、PB7、PB10 已不再配置为电机串口。

## 验证

CubeMX 6.19.0 / FW_F4 1.28.3 重新生成成功，无配置警告。软件验证包括 Debug/Release 编译、现有主机/OTA 测试和新增 `tests/test_reserved_io.c`（零占空比启动、失败回滚、上下界、通道独立及 X/Y 原始电平映射）。尚未上板，需用示波器确认 PA3/PA15 的 10 kHz、0/50/100% 输出，并逐轴验证串口与限位端子接线。

首次更新需烧录 **Bootloader + App 完整镜像**，否则旧 Bootloader 仍可能在 PA15 上输出状态灯闪烁信号。
