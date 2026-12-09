# RDK X5 本地设备控制面板

面向 **1024×600 横屏触控、Ubuntu 22.04 ARM64** 的原生设备端。RDK X5 通过 USB CDC 直接连接 STM32F407VET6，使用 Python + Qt Widgets（PySide6 Essentials）和 pyserial。

界面包含 **控制 / 设备 / Wi-Fi / 维护** 四页。不启动 HTTP/WebSocket 服务，不监听8080端口，不依赖BLE、ESP32或浏览器。服务器网页管理端及打印任务上传以后独立开发；当前没有打印、激光功率、风扇控制按钮。

## 功能

- **控制**：XY位置（mm）、Z位置（圈）；XY单步1/5/10 mm或按住移动；Z按住升降；低/中/高速；停止和急停始终固定在底部。未标定XY原点时手动调整固定使用低速。
- **设备**：设置XY工作原点、Z清零、清除XY标定、电机使能/松轴、XY指定位置移动。设原点不等于自动找限位；绝对移动需已标定，范围X 0..280 / Y 0..180 mm。
- **Wi-Fi**：NetworkManager网卡发现、接入点扫描、信号/认证方式/IP显示、连接和断开；屏幕键盘输入密码。操作在独立线程执行。新连接为本次会话连接，密码不保存，重启后需重新连接；系统原有连接配置不变。
- **维护**：USB端口和序列号、固件版本、近期事件与日志导出、STM32 App升级。使用同一MCU序列号关联App/Bootloader切换，完成CRC32校验与App重新握手后才显示升级成功。

界面展示方案、模块分工和上板验收见 [设备端交接](docs/device_panel.md)。

## 安装与运行

在RDK桌面用户会话中操作，建议桌面缩放为100%。先安装系统依赖（已有的无需重复）：

```bash
sudo apt update
sudo apt install python3-venv python3-pip network-manager fonts-noto-cjk \
  libegl1 libopengl0 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
  libxcb-keysyms1 libxcb-image0 libxcb-render-util0
cd rdk_x5
bash deploy/install_device.sh --autostart
bash deploy/start_desktop.sh
```

安装脚本以当前桌面用户创建本目录`.venv`，写入应用快捷方式；`--autostart`可选，启用桌面登录后自动全屏启动。不创建系统级Web服务，也不需要以root运行界面。部署后请保持仓库路径不变，或重新执行安装更新快捷方式。

依赖固定为`PySide6-Essentials==6.7.3`、`pyserial==3.5`。已核对6.7.3 ARM64发行包为manylinux_2_31，适配Ubuntu22.04的glibc2.35；部分更新版ARM64包要求glibc2.39，升级前须验证。未安装WebEngine。

USB权限：

```bash
sudo install -m 0644 deploy/70-mt-laser-usb.rules /etc/udev/rules.d/70-mt-laser-usb.rules
sudo udevadm control --reload-rules
sudo usermod -aG dialout "$USER"
# 重新登录并重新插拔STM32 USB，使组与规则生效。
```

支持App `0483:5740`与Bootloader `0483:5741`。三电机仍直接连接STM32；本机网络变化不会切断USB链路。

### 启动选项

```bash
.venv/bin/python run.py                         # 正常全屏模式
.venv/bin/python run.py --windowed              # 1024×600开发窗口
.venv/bin/python run.py --serial-number MCU序列号 # 多设备时指定目标
.venv/bin/python run.py --port /dev/ttyACM0      # 首次连接端口；之后按序列号重连
.venv/bin/python run.py --preview --windowed    # 离线界面预览，不操作USB和Wi-Fi
```

桌面统一使用`run.py`启动，或调用`deploy/start_desktop.sh`。旧启动器别名已移除；旧`--ui`、`--device`、BLE地址、HTTP端口等参数不再适用。界面和USB CLI共享单实例锁；Linux串口额外使用exclusive模式，避免升级中发生多进程抢占。不同用户/其他第三方工具仍需自行避免同时打开串口。

### USB命令行（不依赖Qt）

```bash
.venv/bin/python usb_cli.py list
.venv/bin/python usb_cli.py --port /dev/ttyACM0 command INFO
.venv/bin/python usb_cli.py monitor --seconds 60
.venv/bin/python usb_cli.py command 'GOTO=100,50,60' --watch 10
.venv/bin/python usb_cli.py flash ../stm32/build/Release/stm32.bin
.venv/bin/python usb_cli.py flash ../stm32/build/Release/stm32.bin --boot
```

运行CLI前关闭设备面板。`command`默认完成应答后即关闭端口并请求急停，移动需要用`--watch`维持会话；它只续心跳，不续HOLD。升级只能使用App `.bin`，不能使用`_full.bin`、`_boot.bin`或HEX。Bootloader为旧串口版时，先通过SWD更新完整镜像。

App镜像没有独立版本清单，因此USB上传元数据版本填0（未知）；升级后的真实固件版本以App的INFO应答为准，不推测版本。

## Wi-Fi的范围与权限

要求系统已由NetworkManager管理无线网卡、`nmcli`可执行。支持开放网络、WPA/WPA2个人网络，以及系统支持时的WPA3个人认证；企业802.1X、WEP、隐藏SSID手工录入、静态IP和热点管理首版不提供。

连接时创建`save no`、不自动连接的临时配置；密码通过继承管道作为`passwd-file`输入给nmcli，不进入命令行参数、应用配置或日志。临时配置可能保留到NetworkManager重启，密码不落盘；连接失败只清理由本次操作创建的配置。常驻自动重连需要先用RDK系统网络设置建立持久连接，页面也能显示该连接。后续若需要应用内“记住网络”，应单独接入系统密钥存储。

操作授权由系统polkit决定。程序不会执行sudo、修改polkit规则或擅自替换网络服务。无网卡、无nmcli或权限不足时Wi-Fi页显示原因，USB控制仍可运行。Wi-Fi操作最长可能等待约25秒，期间UI与USB线程保持运行。

## 旧版迁移

源码中的旧BLE包、局域网网页、BLE升级器和旧部署脚本已移除，Windows工作区文件删除通过回收站完成。目标RDK上已经安装的旧服务不会因更新仓库自动停止，部署时检查并关闭：

```bash
sudo systemctl disable --now mt-laser-rdkx5-ble.service
```

若系统提示单元不存在则跳过；同时在桌面“会话与启动”中停用旧BLE快捷方式/自启动项。不要同时运行旧网关与新面板。旧config.json/presets.json不会导入；新设备面板没有图形模板、G-code解析或坐标书签。

## 测试与预览

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python run.py --preview --screenshots build/ui-preview
```

测试包括USB分包/CRC/重试、升级与同序列号重新枚举模拟、界面失活与点动续期失效、触摸取消/页面切换、Wi-Fi字段转义与密码不进入argv，以及1024×600四页布局。缺少PySide6时UI测试会明确跳过，不应将其当作UI验证完成。

当前已在Windows宿主机使用同版本Qt离线渲染并运行模拟测试；尚未连接RDK X5/STM32硬件，未验证RDK实际USB枚举、触摸驱动、真实Flash写入、Wi-Fi网卡与polkit权限。首次上板先保持激光断开，逐项执行交接文档验收。
