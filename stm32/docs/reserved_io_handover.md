# 限位、激光与排烟风扇接口交接（2026-12-09）

目标 MCU：STM32F407VET6，LQFP100。完整引脚表见 [IO 总表](../项目信号线引脚IO总表.txt)。CubeMX 工程为 `MT_Laser_printer.ioc`，底层接口为 `BSP/bsp_reserved_io.h/.c`。

## 已完成的配置

| 用途 | MCU 引脚 / LQFP100 脚号 | CubeMX 配置 | 当前状态 |
| --- | --- | --- | --- |
| X 限位 | PB1 / 36 | `X_LIMIT`，Input，No pull | 只读原始电平 |
| Y 限位 | PB0 / 35 | `Y_LIMIT`，Input，No pull | 只读原始电平 |
| 激光 PWM | PA3 / 26 | `LASER_PWM`，AF1，TIM2_CH4 | 高电平有效，默认 0% |
| 排烟风扇 PWM | PA15 / 77 | `FAN_PWM`，AF1，TIM2_CH1 | 高电平有效，默认 0% |

PB1/PB0 **无内部上拉或下拉**，接口未连接或外部没有定义电平时可能浮动。接手者应按实际开关常开/常闭接法、外部偏置及电平转换决定触发逻辑。本次没有定义“高/低即触发”，没有 EXTI、消抖、硬限位停机或自动归零。现有软件原点、软限位行为保持原样。

PA3/PA15 输出的是 MCU 的 3.3 V 控制信号，应接激光驱动器/PWM 控制输入或风扇驱动级，不能直接供电驱动负载。PA15 原 Bootloader 状态灯已停用，Bootloader 不再闪灯。App 状态灯仍为 PB2。

## PWM 时基与启动状态

- SYSCLK=168 MHz；APB1 PCLK=42 MHz，分频不为 1，TIM2 输入时钟为 **84 MHz**。
- TIM2 向上计数，`PSC=0`、`ARR=8399`，`84,000,000 / (0+1) / (8399+1) = 10,000 Hz`。
- CH1 与 CH4 均为 PWM mode 1、高极性，初始 `CCR1=CCR4=0`。占空比独立，频率共享。
- `MX_TIM2_Init()` 由 CubeMX 生成；随后 `App_Init()` 调用 `BspReservedIO_Init()`，以零占空比启动两通道。当前没有任何 USB 命令或运动任务调用非零占空比设置。
- Bootloader 在初始化早期将 PA3/PA15 配置为低电平输出，在救援/升级期间持续保持低电平；跳转 App 时交由 TIM2 接管。
- MCU 复位到软件初始化之间，引脚仍受芯片复位态影响（PA15 还兼具 JTAG 功能）。负载侧应有硬件默认关闭偏置/使能联锁，软件不能保证上电瞬间的电气状态。当前调试方式为 SWD，只使用 PA13/PA14，不使用 PA15 的 JTAG 功能。

## C 接口

```c
#include "bsp_reserved_io.h"

/* 已在 App_Init() 调用；顺序必须在 MX_GPIO_Init/MX_TIM2_Init 之后。 */
HAL_StatusTypeDef BspReservedIO_Init(void);

GPIO_PinState BspReservedIO_ReadXLimitLevel(void); /* PB1，RESET=低，SET=高 */
GPIO_PinState BspReservedIO_ReadYLimitLevel(void); /* PB0，RESET=低，SET=高 */

HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille); /* PA3 / CH4 */
HAL_StatusTypeDef BspReservedIO_SetFanDuty(uint16_t permille);   /* PA15 / CH1 */
void BspReservedIO_AllOff(void);
```

占空比单位是千分比：`0=0%`，`250=25%`，`500=50%`，`1000=100%`。大于 1000 或未成功初始化时返回 `HAL_ERROR`，保持原占空比。不得把百分数 50 直接当作 50%，应传入 500。

比较值为 `floor((ARR+1) * permille / 1000)`，例如 50% 为 4200；100% 为 **8400（ARR+1）**，不是 8399。初始化已成功时再次调用 Init 不会清掉现有占空比；关闭应显式调用 AllOff 或将对应占空比设为 0。第二通道启动失败时会停止已启动的第一通道，调用方检查 HAL 状态；当前 App 初始化失败进入 `Error_Handler`。

接口由主循环调用，不在 USB/串口 ISR 内直接控制。比较寄存器使用 PWM preload，修改在下一次 TIM2 更新生效，最长一个周期约 100 μs。`AllOff()` 是将比较值清零，**不是独立的硬件急停通道**。不要单独修改某通道的 PSC/ARR、强制重置 TIM2 或另行管理 PWM Start/Stop；两路共用时基，当前 BSP 持有两通道的初始化状态。

## 下一位开发者的接入位置

切片打印执行器尚未实现，运动段队列与激光同步接入请先阅读 [打印流程交接](print_pipeline_handover.md)。

1. **限位**：先确定电气极性、常开/常闭、滤波和断线策略；在 `App/app_main.c` 的 1 ms `Task_MotionSafety()` / `App/motion/motion_manager.c` 中接入，明确朝限位方向停车与反向脱离策略。当前 USB `INFO` 的 `LIM=0` 仍表示未接入硬限位功能。
2. **激光**：先实现使能/互锁状态机，再从打印运动调度调用 `SetLaserDuty`；应覆盖急停、STOP、通信断开/心跳超时、故障、进入 OTA、复位等路径。当前固件未实现这些激光业务联锁，因此不要仅新增一条“设置功率”命令便直接用于实际激光打印。
3. **风扇**：按驱动器确定最低启动占空比、延时关闭和故障策略，再接入 `SetFanDuty`。本次默认关闭，没有自动排烟策略。
4. **协议**：需要上位机控制/遥测时，在 `App/comm/host_link.c`、`telemetry.c` 中新增命令和字段，并同步 `docs/usb_host_protocol.md` 与 `tools/usb_host.py`；现有协议尚无激光/风扇控制命令。
5. **重新生成**：保留 `Core`、`USB_DEVICE` 的 USER CODE，BSP 代码位于生成目录外；核对 TIM2 初始化调用、CMake 中 `Core/Src/tim.c` 和 `BSP/bsp_reserved_io.c`、USB 48 MHz 时钟、App/Boot 链接分区及信箱。

## 电机引脚迁移

- M1：`PB6/PB7 USART1` → **PC6/PC7 USART6 AF8**，`BSP_UART_M1` 绑定 `huart6`；RX DMA2 Stream2 Channel5（Circular），TX DMA2 Stream7 Channel5（Normal）。
- M2：`PB10/PC11 USART3` → **PC10/PC11 USART3 AF7**，保留 `huart3`；RX DMA1 Stream1 Channel4，TX DMA1 Stream3 Channel4。
- Z：**PC12/PD2 UART5 AF8**，`huart5`；RX DMA1 Stream0 Channel4，TX DMA1 Stream7 Channel4，保持原样。

三路均为 115200、8N1、无流控。逻辑电机顺序、协议地址、方向标定和运动参数没有改变。PB6、PB7、PB10 已不再配置为电机串口。

## 验证

CubeMX 6.19.0 / FW_F4 1.28.3 重新生成成功，无配置警告。软件验证包括 Debug/Release 编译、现有主机/OTA 测试和新增 `tests/test_reserved_io.c`（零占空比启动、失败回滚、上下界、通道独立及 X/Y 原始电平映射）。尚未上板，需用示波器确认 PA3/PA15 的 10 kHz、0/50/100% 输出，并逐轴验证串口与限位端子接线。

首次更新需烧录 **Bootloader + App 完整镜像**，否则旧 Bootloader 仍可能在 PA15 上输出状态灯闪烁信号。
