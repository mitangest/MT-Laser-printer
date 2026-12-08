# MT-Laser-printer 亚博 RDK X5 蓝牙（BLE）上位机与局域网 Web 控制台

本目录为 **MT-Laser-printer** 的 **RDK X5（Ubuntu 22.04 ARM64 / BlueZ）BLE 中央控制上位机**，通过 BLE 直连 ESP32 NimBLE 中继网关（默认广播名 `CoreXY_ESP32_B`），同时对外提供：

1. **RDK 本地桌面控制窗口**（`launch_desktop.py` / `tk_console.py`，保持原样不变）；
2. **增强版局域网 Web 控制台**（`0.0.0.0:8080`，纯离线零外部依赖，手机/平板/电脑同局域网打开浏览器或扫码即可直连，与 RDK 桌面端共享同一条 BLE 链路）。

```text
局域网电脑 / 手机浏览器 ──┐
                          ├─ HTTP / WebSocket (:8080) ─▶ RDK X5 后端 (rdk_x5)
RDK X5 本地桌面控制台 ────┘                                   ↕  BLE GATT (CoreXY_ESP32_B)
                                                       ESP32 NimBLE 中继网关
                                                              ↕  UART2 (115200 / OTA 460800)
                                                       STM32F407VGT6 (v2.1.0 固件)
```

---

## 1. 局域网 Web 控制台核心功能

在保留原有全部基础功能与安全看门狗（300 ms 点动续帧超时停机、WS 断连停机、`ESTOP` 永久放行）之上，局域网 Web 控制台新增了以下功能：

- **增强型 2D 交互工作台（280×180 mm，左上原点）**：支持「🎯 点击定位 / 📍 打点规划 / 👁 仅查看」三模式切换，实时叠加激光头速度矢量、运动尾迹、已保存书签标注、规划路径与外框包围盒，网格支持 10/20/50 mm 切换。
- **路径规划与简易 G-Code 批处理**：
  - 支持 `G0/G1 X.. Y.. F..`（进给速率 `F` 自动换算 CoreXY 转速）、`G90/G91`、`G4 P/S`、`G28`、`M0`、`M17/M18`、`WAIT`、`XY_ZERO`、`Z_ZERO`、`DEMO`；
  - 支持在 2D 画布上直接点选航点编辑并一键转 G-Code、加载 4 套内置测试模板（矩形对框、九宫格标定、中心十字靶、回字扫掠）、导入/导出 `.gcode` 文件；
  - **一键外框巡边（Framing）**：沿当前任务包围盒顺时针绕行一圈，激光对位前快速核对工件边界；
  - 执行前强制校验 `[0..280]×[0..180] mm` 软限位，执行过程支持实时进度、暂停/继续/中止，触发 `ESTOP` 或 BLE 断连自动秒停。
- **常用坐标书签（Presets）**：一键采集当前 `(X,Y)` 存为命名书签，支持直达定位、一键加入航点、备注、JSON 备份导入导出，持久化于 `presets.json` 并在局域网所有终端间实时同步。
- **实时遥测波形监视器**：纯 Canvas 双通道 30 秒滚动波形（`X/Y` 位置曲线 + `SPD/RPM` 速度曲线），支持暂停采样与一键导出 CSV。
- **多端控制权管理与手机扫码直连**：
  - 支持「开放共享 / 本端独占控制锁 / 只读观察」切换，防止多人同时误操作；**`ESTOP` 急停对所有终端永久无条件放行**；
  - 内置纯 Python 离线 QR Code SVG 生成器（`/api/lan/qr.svg`），网页内直接展示本机全部局域网地址与手机扫码二维码；
  - 链路健康诊断面板实时展示实测 RTT、MTU、TX/RX/ACK/NAK/TEL/EVT 帧统计、RDK X5 温度与内存，日志支持分类过滤、历史指令 `↑/↓` 回溯与 `.txt` 导出。
- **STM32 BLE 远程 OTA 与 250 ms 救砖**：本地向量表 + CRC32 预检（自动拦截 `*_boot.bin`），双阶段 6 步可视化进度条。

---

## 2. 局域网一键部署与运行

### 方式 A：在 RDK X5 上一键部署局域网 Web 服务（推荐）

不会修改您现有的 RDK 本地桌面控制台启动方式，自动配置 Avahi mDNS 广播、放行 ufw 8080 端口并重启后台服务：

```bash
cd rdk_x5
sudo bash deploy/setup_lan_web.sh

# 可选：自定义端口或将 RDK 主机名同步设为 mt-laser（启用 http://mt-laser.local:8080）
sudo bash deploy/setup_lan_web.sh --port 8080 --set-hostname
```

部署完成后，局域网内任何电脑、平板或手机浏览器打开脚本输出的 `http://<RDK_X5_IP>:8080` 或 `http://<主机名>.local:8080` 即可使用（打开网页后点击右上角 **「📱 扫码」** 可分享给其他移动设备）。

### 方式 B：调试直接运行

```bash
cd rdk_x5
sudo systemctl enable --now bluetooth
python3 -c "import bleak" || pip3 install bleak

# 1) 仅启动局域网 Web + BLE 后端（默认监听 0.0.0.0:8080）
python3 run.py

# 2) 同时启动后端并弹出 RDK X5 原生桌面控制窗口
python3 run.py --ui

# 3) 若 ESP32 侧限定了 BLE_RDK_HOST_NAME，启动时指定本机蓝牙别名：
python3 run.py --rdk-bt-name "你的RDK蓝牙名称"
```

### 方式 C：完整生产安装（含桌面快捷方式与开机自启）

```bash
cd rdk_x5
sudo bash deploy/install_rdkx5_ble.sh
# 可选触控屏全屏自启：
sudo bash deploy/install_rdkx5_ble.sh --autostart-ui --kiosk --rdk-bt-name "你的RDK蓝牙名称"
```

---

## 3. 蓝牙配置与命令行 OTA 刷机

- **目标 ESP32 广播名**：默认 `CoreXY_ESP32_B`（可在 [mt_laser_ble/config.py](mt_laser_ble/config.py) 或网页右上角 **「📡 BLE」** 弹窗扫描并切换保存至 `config.json`）。
- **命令行工具 `flash_stm32_ble.py`**：
  ```bash
  # 因 ESP32 为单连接独占，命令行刷机前需先暂停后台服务
  sudo systemctl stop mt-laser-rdkx5-ble

  python3 flash_stm32_ble.py MT-Laser-printer.bin
  # 变砖时先触发 250ms 截停窗口救砖再自动刷写：
  python3 flash_stm32_ble.py MT-Laser-printer.bin --rescue

  sudo systemctl start mt-laser-rdkx5-ble
  ```

---

## 4. 运行自动化单元测试

```bash
python3 -m unittest discover -s tests -v
```
