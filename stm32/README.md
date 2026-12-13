# MT Laser printer — STM32F407VET6 USB 固件

STM32F407VET6（168 MHz，512 KB Flash，128 KB SRAM + 64 KB CCM）负责 CoreXY + Z 三轴闭环运动。上位机通过 **USB_OTG_FS CDC** 控制、查询遥测及升级固件，三个电机继续使用独立串口 DMA。

当前 App 版本 **3.0.0**，通信采用 **v3 CRC16 文本协议**（已支持三轴运动、`HOME=` XY 双段自动回零、`FAN=` 排烟风扇、`LASER=` 激光强度、`RGB=` 64 颗 WS2812B 灯光、SHT4x 温度与安全联锁）。USART2 上位机通道已停用；`rdk_x5/` 设备端已适配本协议。完整接入规范、命令表和升级时序见 [USB 主机协议](docs/usb_host_protocol.md)。

## 打印开发状态

固件不再内置预设打印图形。打印文件由上位机切片并生成有序运动段；底层打印队列和执行器留待接手者开发。本次只保留 [打印控制接口声明](App/print/print_control.h) 和 [开发交接文档](docs/print_pipeline_handover.md)，没有空实现、USB打印命令或切片处理代码。现有 GOTO/STEP 用于基础定位，不能直接当作连续打印接口。

## 接线与分区

| 用途 | 引脚 / 配置 |
| --- | --- |
| USB 上位机 | PA11 D−、PA12 D+；独立供电、无 PA9 VBUS 检测；CDC Device Only |
| 电机 M1 / CoreXY A | USART6，PC6 TX / PC7 RX，115200 8N1，DMA RX/TX |
| 电机 M2 / CoreXY B | USART3，PC10 TX / PC11 RX，115200 8N1，DMA RX/TX |
| 电机 M3 / Z | UART5，PC12 TX / PD2 RX，115200 8N1，DMA RX/TX |
| 时钟 | 外部 8 MHz HSE，PLLM=4、PLLN=168、PLLP=2、PLLQ=7，USB 48 MHz |
| 调试 | PA13 SWDIO、PA14 SWCLK |
| 状态灯 | PB10（高电平亮）：Bootloader 5 Hz 快闪（100 ms 翻转），App 0.5 Hz 闪烁（1000 ms 翻转） |
| WS2812B | PB4（TIM3_CH1 / AF2 + DMA1_Stream4 Ch5，800 kHz PWM+DMA，64 颗灯珠，急停全红/出光警示橙强制覆盖） |
| SHT4x 温度 | PB8（SCL）、PB9（SDA），开漏软件 I2C（支持 `0x44`/`0x45`，CRC-8 校验，1 Hz 非阻塞采样，连续 3 次失败保护） |
| RTOS / 时基 | App 启用 FreeRTOS（CMSIS_V1，32 KB 堆，TIM6 作为 HAL 1 ms 时基）；Bootloader 仍为裸机 |

| 分区 | 起始地址 | 大小 |
| --- | --- | ---: |
| Bootloader | `0x08000000` | 48 KB，Sector 0..2 |
| OTA 元数据 | `0x0800C000` | 16 KB，Sector 3 |
| App | `0x08010000` | 448 KB，Sector 4..7 |
| 跨复位信箱 | `0x2001FFC0` | 64 B，链接脚本预留 |

## 预留硬件接口

X 限位 PB1、Y 限位 PB0（位于台面左上角，常开型接 GND）已启用内部上拉（低电平触发），接入 1 ms 消抖、双段精准 XY 自动回零（`HOME=XY|X|Y`，顺序 X→Y 粗寻零/退离/慢寻零/脱离开关 1.5 mm 设零，暂不改动 Z 轴）及常规运动负向硬限位急停防护；PA3/TIM2_CH4 为激光 10 kHz PWM（高电平有效、默认 0%）；PA15 为排烟风扇电平输出（`FAN`，高电平启动、默认低电平关闭）。激光与风扇已接入 USB v3 控制（`LASER=<0..1000>|OFF`、`FAN=1|0|ON|OFF|TOGGLE`）、遥测字段及 `STOP`/`ESTOP`/断连/`LINK_TIMEOUT`/`RX_OVERFLOW`/`OTA_ENTER` 安全联锁。底层接口位于 `BSP/bsp_reserved_io.h` 与 `App/motion/homing_ctrl.h`，详见 [IO 总表](项目信号线引脚IO总表.txt) 与 [预留接口交接](docs/reserved_io_handover.md)。

首次更新请烧录完整 Bootloader + App 镜像，确保新版 Bootloader 将 PA3/PA15 保持低电平并在 PB10 上执行快闪状态指示。

## 构建与固件

在 `stm32/` 目录运行：

```powershell
cube-cmake --preset Debug
cube-cmake --build --preset Debug
cube-cmake --preset Release
cube-cmake --build --preset Release
```

ARM GCC、Ninja 在 PATH 时也可使用 `cmake`。当前仓库 CMake 目标名为 `stm32`：

- `build/Release/stm32_full.hex` / `stm32_full.bin`：Bootloader + App 完整镜像，首次通过 SWD 烧录。
- `build/Release/stm32.bin`：App 二进制，后续 USB 升级使用。
- `build/Release/bootloader/stm32_boot.*`：独立 Bootloader。

首次从串口版迁移到 USB 版必须更新 Bootloader。App 与 Bootloader 分别枚举为 `0483:5740` 和 `0483:5741`，两者 USB 序列号相同；升级后 COM 号可能变化。有效 App 冷启动有 2.5 秒 USB Bootloader 救援窗口。

## 调试与升级

在仓库根目录：

```powershell
python -m pip install -r stm32/tools/requirements.txt
python stm32/tools/usb_host.py list
python stm32/tools/usb_host.py --port COM5 command INFO
python stm32/tools/usb_host.py --port COM5 monitor --seconds 60
python stm32/tools/usb_host.py flash stm32/build/Release/stm32.bin
```

工具自动 HELLO 握手，按序号重试，监视期间发送心跳，升级时校验文件、分片应答和全镜像 CRC32，并按 USB 序列号等待 App 重枚举。多板连接用 `--serial-number` 区分。详细参数见 `--help`。

命令单次执行完会关闭端口并停机；需要维持 GOTO 执行时添加 `--watch 10`。连续 HOLD/Z_HOLD 需要主机周期发新序号命令。App 默认关闭遥测，`TEL=ON` 开启。1000 ms 无新请求触发链路急停，长按另有 450 ms 看门狗。

## 代码组织

- `Core/`、`USB_DEVICE/`、`Middlewares/`：CubeMX 6.19.0 + FW_F4 1.28.3 生成的三串口、六 DMA、USB CDC/PCD、TIM6 HAL 时基与 FreeRTOS（CMSIS_V1）。
- `App/app_os.*`、`App/app_rgb.*`、`App/app_main.*`：FreeRTOS 四任务装配（`defaultTask`/通信、`motionTask`/安全与运动、`telemTask`/遥测、`ledTask`/0.5 Hz 状态灯 + 25 ms 64 颗 WS2812B 灯效与安全覆盖）及 `Telemetry -> Motion -> HostTx` 递归互斥保护。
- `BSP/bsp_ws2812.*`：PB4 (`TIM3_CH1` + `DMA1_Stream4 Ch5`) 800 kHz 非阻塞 PWM+DMA 驱动（支持 WS2812B-V5 >280 µs 复位锁存）。
- `BSP/bsp_sht4x.*`：PB8/PB9 开漏软件 I2C 驱动与 1 Hz 非阻塞 SHT4x 采样（CRC-8 校验、9 时钟总线恢复、连续 3 次失败保护）。
- `BSP/bsp_usb_cdc.*`：USB RX/TX 环形缓冲、DTR、断连事件、溢出和发送维护。
- `Shared/host_protocol.*`：CRC16 文本帧、限长、超时与序号规则。
- `App/comm/host_link.*`：USB 会话、命令路由、ACK/NAK、心跳守护、OTA 入口。
- `App/motion/`、`Components/`：原有运动控制和电机协议。
- `Bootloader/`：USB CDC 升级、Flash 边界、元数据、重试缓存与 App 跳转。
- `tools/usb_host.py`、`tests/`：Python 主机工具、C 协议/状态机测试及 Python 测试。

重新生成 CubeMX 后必须检查自定义双目标 CMake、两份链接脚本、信箱、用户回调和 App 向量表重定位。删除文件按本仓库要求通过 Windows 回收站完成。

[交接指南](project_handover_guide.md) 保留作历史参考，通信部分已由 USB v3 规范替代；最新清理结果见 [代码审查记录](docs/code_review.md)。

当前验证包括 Debug/Release 构建、原生 C 状态机测试、Python 工具测试和固件镜像检查；尚未进行目标板 USB 枚举、三轴运动、断连停车或真实 Flash 升级实测。
