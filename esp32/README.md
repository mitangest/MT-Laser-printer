# MT-Laser-printer ESP32 蓝牙（BLE）中继网关固件

基于 **ESP-IDF v6.1.1 + NimBLE（BLE-Only）**（目标芯片 `ESP32`，4 MB Flash）开发，作为 **RDK X5 (BLE Central)** 与 **STM32F407VGT6 (v2.1.0 固件, USART2)** 之间的实时低延迟中继网桥、断连急停安全守护节点与远程 OTA 代理。

## 1. 硬件接线（3.3V TTL，严禁接 5V，必须共地）

| 信号方向 | ESP32 引脚 | STM32F407VGT6 引脚 | 说明 |
| :--- | :--- | :--- | :--- |
| **ESP32 RX ← STM32 TX** | `GPIO26` (`UART2_RX`) | `PD5` (`USART2_TX`) | 3.3V TTL，默认 `115200 8N1`，无流控 |
| **ESP32 TX → STM32 RX** | `GPIO27` (`UART2_TX`) | `PD6` (`USART2_RX`) | 3.3V TTL，OTA 时可临时升至 `460800` |
| **共地 GND** | `GND` | `GND` | **必须共地** |
| **板载状态 LED** | `GPIO2`（可宏改） | — | 慢闪=广播等待 / 常亮=已连接正常中继 / 快闪=OTA 或救砖态 |

> 所有引脚、广播名 `BLE_DEVICE_NAME`（默认 `CoreXY_ESP32_B`）、**RDK 目标蓝牙名 `BLE_RDK_HOST_NAME`（默认留空 `""` 由您按需填写）**、UUID 与超时参数均集中定义在 [main/app_config.h](main/app_config.h)。

## 2. 4MB Flash 分区布局（`partitions.csv`）

| 分区名 | 类型/子类型 | 起始地址 | 大小 | 用途 |
| :--- | :--- | :--- | ---: | :--- |
| `nvs` | `data/nvs` | `0x9000` | 24 KB | NimBLE 与 PHY 校准存储 |
| `phy_init` | `data/phy` | `0xF000` | 4 KB | 射频初始化数据 |
| `factory` | `app/factory` | `0x10000` | 1.5 MB | ESP32 BLE 网关固件（实测约 523 KB，67% 空余） |
| `stm32_ota` | `data/0x40` | `0x190000` | 1.0 MB | 本地暂存 `MT-Laser-printer.bin`（最大 960 KB） |

## 3. 编译、烧录与协议单元测试

```powershell
# 1. 宿主机 GCC 协议单元测试（含第 6 节全部标准向量）
D:\code\path\mingw64\bin\gcc.exe -Wall -Wextra -Werror -std=c11 -I main tests/test_protocol.c main/protocol_crc.c -o build/test_protocol.exe
.\build\test_protocol.exe

# 2. 编译并烧录 ESP32（按实际串口替换 COM20）
idf.py build
idf.py -p COM20 flash monitor
```

## 4. RDK X5 BLE 对接契约（供 Python `bleak` / BlueZ 接入）

- **本机广播名**：`CoreXY_ESP32_B`（Adv 含完整名称，Scan Response 含 NUS 128-bit UUID）
- **RDK 主机名过滤**：`BLE_RDK_HOST_NAME` 留空 `""` 时允许任意 BLE Central 接入；填入指定名称后，ESP32 在连接建立时读取对端 GAP `0x2A00` 名称校验，不符主动断开
- **推荐 MTU / 连接参数**：MTU `247 ~ 512 B`（ESP32 偏好 `512 B`，单包发完完整 `$TEL` 与 `$ACK`；同时兼容 MTU=20 分片重组）；连接间隔 `7.5 ~ 15 ms`、`latency = 0`、`supervision_timeout = 3000 ms`

| 服务 | 特征名 | UUID | 属性 | 用途 |
| :--- | :--- | :--- | :--- | :--- |
| **NUS 透传服务** | Service | `6E400001-B5A3-F393-E0A9-E50E24DCCA9E` | Primary | 主控制与遥测 |
| | `CMD/RX` | `6E400002-B5A3-F393-E0A9-E50E24DCCA9E` | `WRITE \| WRITE_NO_RSP` | RDK → STM32 完整 `$CMD,...*CS\r\n` 文本帧（高频 `HOLD=` 用 `WRITE_NO_RSP`，`ESTOP` 绕队直写） |
| | `TEL/TX` | `6E400003-B5A3-F393-E0A9-E50E24DCCA9E` | `NOTIFY` | STM32 → RDK（`$ACK`/`$NAK`/`$EVT` 高优可靠 FIFO，`$TEL` 单槽最新覆盖） |
| **STM32 OTA 服务** | Service | `6E400101-B5A3-F393-E0A9-E50E24DCCA9E` | Primary | 暂存校验与串口烧录 |
| | `OTA_CTRL` | `6E400102-B5A3-F393-E0A9-E50E24DCCA9E` | `WRITE \| NOTIFY` | 下发 `START`/`COMMIT`/`ABORT`/`QUERY`/`RESCUE`；接收 `RX_ACK`/`RX_NACK`/`OK,STAGED`/`PROG`/`DONE`/`ERR`/`EVT,BL_READY` |
| | `OTA_DATA` | `6E400103-B5A3-F393-E0A9-E50E24DCCA9E` | `WRITE_NO_RSP \| WRITE` | `[u32_le offset][payload]`，每发满 `4096 B` 等一次 `RX_ACK` |

## 5. 关联协议文档

- STM32 ↔ ESP32 完整通信与二进制 OTA 协议规范：[../stm32/docs/esp32_stm32_protocol.md](../stm32/docs/esp32_stm32_protocol.md)
- 串口通信协议说明书：[../stm32/串口通信协议说明书.md](../stm32/串口通信协议说明书.md)
