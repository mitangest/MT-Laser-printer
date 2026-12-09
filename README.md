# MT-Laser-printer 整机系统仓库（STM32 + ESP32 + RDK X5）

本仓库统一管理 **MT-Laser-printer 激光打印运动控制平台** 的三端完整源码：**STM32F407VET6 底层运动控制固件**、**ESP32 NimBLE 蓝牙中继网关固件** 与 **亚博 RDK X5 上位机（桌面端 + 局域网 Web 控制台）**。


> **USB 迁移状态**：`stm32/` 已改用 USB CDC 控制和升级（App v3.0.0），USART2 上位机链路停用。`esp32/` 和 `rdk_x5/` 本次未改造，下文 BLE 架构是旧版链路。当前可用配套工具为 `stm32/tools/usb_host.py`，接口以 [USB v3 协议](stm32/docs/usb_host_protocol.md) 为准。


> **打印开发边界**：STM32预设图形已删除；后续由上层切片、底层执行运动段。本次只预留 [控制接口](stm32/App/print/print_control.h) 与 [接手文档](stm32/docs/print_pipeline_handover.md)，尚未实现打印数据上传和执行器。

---

## 系统架构

```text
局域网手机 / 平板 / 电脑浏览器 ──┐
                                  ├─ HTTP / WebSocket (:8080) ─▶ RDK X5 上位机 (rdk_x5/)
RDK X5 本地桌面控制台 ────────────┘                                   ↕  BLE GATT (CoreXY_ESP32_B)
                                                               ESP32 NimBLE 中继网关 (esp32/)
                                                                      ↕  UART2 (115200 / OTA 460800)
                                                               STM32F407VET6 运动控制器 (stm32/)
                                                                      ↕  USART6 / USART3 / UART5 (DMA)
                                                               CoreXY A/B + Z 轴三台闭环步进电机
```

---

## 仓库目录结构

| 目录 | 平台 / 技术栈 | 职责说明 | 子工程文档 |
| :--- | :--- | :--- | :--- |
| **`stm32/`** | STM32F407VET6（168 MHz，CMake + Ninja + ARM GCC） | 48 KB Bootloader + 448 KB App；CoreXY + Z 轴闭环运动控制、软件原点与 `[0..280]×[0..180] mm` 双向软限位、USB CDC v3 控制与二进制升级 | [stm32/README.md](stm32/README.md) |
| **`esp32/`** | ESP32（ESP-IDF v6.1.1 + NimBLE BLE-Only） | BLE ⇄ UART2 低延迟中继网关、BLE 断连自动停车安全守护、1 MB `stm32_ota` 本地暂存校验与 STM32 串口 OTA 烧录代理 | [esp32/README.md](esp32/README.md) |
| **`rdk_x5/`** | 亚博 RDK X5（Ubuntu 22.04 ARM64 / BlueZ / Python `bleak`） | BLE 中央控制端、原生桌面控制窗口、增强型局域网 Web 控制台（2D 工作台、简易 G-Code 批处理、外框巡边、遥测波形、扫码直连、远程 OTA 与救砖） | [rdk_x5/README.md](rdk_x5/README.md) |

---

## 权威协议与硬件文档

全系统统一以 STM32 端维护的协议规范与硬件清单为准，避免多份副本漂移：

- **串口通信协议说明书（协作版，含全部校验帧示例）**：[stm32/串口通信协议说明书.md](stm32/串口通信协议说明书.md)
- **ESP32 ↔ STM32 双模式通信与二进制 OTA 协议规范**：[stm32/docs/esp32_stm32_protocol.md](stm32/docs/esp32_stm32_protocol.md)
- **完整硬件引脚接线与电源规范**：[stm32/项目信号线引脚IO总表.txt](stm32/项目信号线引脚IO总表.txt)
- **STM32 工程架构与维护交接指南**：[stm32/project_handover_guide.md](stm32/project_handover_guide.md)

---

## 核心硬件与链路参数速查

| 链路 | 接口与参数 | 备注 |
| :--- | :--- | :--- |
| **STM32 ↔ ESP32** | STM32 `PD5 (TX)` → ESP32 `GPIO26 (RX)`；STM32 `PD6 (RX)` ← ESP32 `GPIO27 (TX)`；共地 `GND` | 3.3 V TTL，`115200 8N1`（OTA 时可提速至 `460800`） |
| **ESP32 ↔ RDK X5** | BLE 广播名 `CoreXY_ESP32_B`；NUS 服务 `6E400001-...`；STM32 OTA 服务 `6E400101-...` | 推荐 MTU `247~512 B`，连接间隔 `7.5~15 ms`，断连自动向 STM32 发急停 |
| **STM32 状态灯** | `PB2`（`LED_G`） | 已于 `v2.1.0` 后续修正至 `PB2`；ESP32 状态灯默认 `GPIO2` |
| **三电机串口** | `USART6 (PC6/PC7)`、`USART3 (PC10/PC11)`、`UART5 (PC12/PD2)` | 张大头闭环步进电机 `Emm_V5` / `X42_V2`，6 路电机 DMA |

---

## 各子工程快速上手

### 1. STM32 固件构建（`stm32/`）

```powershell
cd stm32
cube-cmake --preset Release
cube-cmake --build --preset Release
# 首次整片烧录产物：build/Release/stm32_full.hex
# 远程 OTA 升级产物：build/Release/stm32.bin
```

### 2. ESP32 蓝牙网关构建与测试（`esp32/`）

```powershell
cd esp32
# 协议单元测试（宿主机 GCC）
gcc -Wall -Wextra -Werror -std=c11 -I main tests/test_protocol.c main/protocol_crc.c -o build/test_protocol.exe
.\build\test_protocol.exe

# ESP-IDF 编译与烧录（按实际串口替换 COMx）
idf.py build
idf.py -p COM20 flash monitor
```

### 3. RDK X5 上位机部署与测试（`rdk_x5/`）

```bash
cd rdk_x5
# 运行自动化单元测试
python3 -m unittest discover -s tests -v

# 在 RDK X5 上一键部署局域网 Web 服务（端口 8080 + Avahi mDNS）
sudo bash deploy/setup_lan_web.sh

# 本地调试启动（仅后端+Web，或追加 --ui 弹出桌面控制台）
python3 run.py
python3 run.py --ui
```
