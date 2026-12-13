# MT-Laser-printer

STM32F407VET6三轴底层固件与RDK X5设备触控面板。当前采用 **RDK X5 → USB CDC → STM32 → 三路串口电机**，不再使用ESP32/BLE中继或设备端网页服务。

| 模块 | 内容 | 文档 |
| --- | --- | --- |
| `stm32/` | 48KB Bootloader、448KB App；USB v3控制与升级；CoreXY + Z；软件原点与软限位 | [固件说明](stm32/README.md) |
| `rdk_x5/` | 1024×600原生Qt触控面板：控制、设备、Wi-Fi、维护；USB通信与升级 | [设备端安装与运行](rdk_x5/README.md) |

## 当前边界

- 基础定位、点动、设零、急停、风扇开关、激光强度调节、64 颗 WS2812B 灯光控制、遥测与USB固件升级已实现。
- 预设图形已删除。打印文件由未来上层处理成切片运动段；底层打印执行器目前只有 [接口声明](stm32/App/print/print_control.h) 和 [交接文档](stm32/docs/print_pipeline_handover.md)，尚未实现队列/连续打印。
- 服务器网页管理端以后单独部署，本仓库当前不启动HTTP/WebSocket服务。
- 限位PB1/PB0仅原始电平读取，尚未接入硬限位联锁；激光PA3（10kHz TIM2_CH4 PWM，默认0%）、排烟风扇PA15（高电平启动GPIO，默认低电平关闭）与 64 颗 WS2812B 灯光 PB4（TIM3_CH1 + DMA1_Stream4 Ch5 800 kHz）均已接入USB v3控制命令（`LASER=`/`FAN=`/`RGB=`）、遥测、安全联锁/急停全红覆盖与RDK X5面板控制。
- App已启用FreeRTOS（CMSIS_V1，TIM6 HAL时基，通信/运动/遥测/状态灯四任务协作）。

## 接线速查

| 用途 | 接口 |
| --- | --- |
| USB设备端 | PA11 D−、PA12 D+，独立供电，无PA9 VBUS检测 |
| M1 / CoreXY A | USART6：PC6 TX、PC7 RX |
| M2 / CoreXY B | USART3：PC10 TX、PC11 RX |
| Z | UART5：PC12 TX、PD2 RX |
| 激光 PWM | PA3 / TIM2_CH4（10 kHz PWM，高电平有效，默认 0%） |
| 排烟风扇 | PA15（GPIO 推挽，高电平启动，默认低电平关闭） |
| WS2812B 灯光 | PB4 / TIM3_CH1 + DMA1_Stream4 Ch5（64 颗，800 kHz PWM+DMA，急停全红/出光警示橙优先覆盖） |
| SHT4x 温度 | PB8（SCL）、PB9（SDA），开漏软件 I2C 100 kHz，1 Hz 非阻塞采样，顶栏实时显示 |
| 运行状态灯 | PB10（高电平亮）：Bootloader 5 Hz 快闪，App 0.5 Hz 闪烁 |

完整 [IO总表](stm32/项目信号线引脚IO总表.txt)、[预留接口交接](stm32/docs/reserved_io_handover.md)、[USB协议](stm32/docs/usb_host_protocol.md)、[设备端结构与验收](rdk_x5/docs/device_panel.md)。

## 快速开始

STM32构建：

```powershell
cd stm32
cube-cmake --preset Release
cube-cmake --build --preset Release
```

首次SWD烧录`build/Release/stm32_full.hex`，后续USB升级使用`build/Release/stm32.bin`。旧Bootloader需随完整镜像更新，避免PA15旧状态灯行为。

RDK X5安装与启动（先按子目录README安装系统依赖）：

```bash
cd rdk_x5
bash deploy/install_device.sh --autostart
bash deploy/start_desktop.sh
```

离线UI预览：`python rdk_x5/run.py --preview --windowed`（需安装rdk_x5/requirements.txt）。USB命令行：`python rdk_x5/usb_cli.py --help`。

当前完成宿主机软件测试和Qt离线渲染；真实RDK触摸、USB设备和Wi-Fi硬件联调仍需按验收文档执行。
