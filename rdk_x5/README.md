# RDK X5 本地设备控制面板

面向 **1024×600 横屏触控、Ubuntu 22.04 ARM64** 的原生设备端。RDK X5 通过 USB CDC 直接连接 STM32F407VET6，使用 Python + Qt Widgets（PySide6 Essentials）和 pyserial。

界面包含 **控制 / 设备 / 设置** 三页。设置页内含 **无线网络 / 设备与维护 / 显示与电源** 三个子页签。不启动 HTTP/WebSocket 服务，不监听8080端口，不依赖BLE、ESP32或浏览器。服务器网页管理端及打印任务上传以后独立开发；当前不包含打印队列或切片任务上传，设备页已提供排烟风扇开关与激光强度手动调节，顶部状态栏常驻 64 颗 WS2812B 灯光快捷胶囊与触控调色弹窗。

## 功能

- **控制**：XY位置（mm）、Z位置（圈）；XY单步1/5/10 mm或按住移动；Z按住升降；低/中/高速；停止和急停始终固定在底部。未标定XY原点时手动调整固定使用低速。
- **设备**：2×2 布局。左上为**机内监控**（USB 摄像头实时画面，底部浮层有档位/拍摄/延时摄影）；右上为**工作原点与电机**（**XY 自动回零**主按钮、设 XY 原点、设 Z 零点、使能/松开电机、清除标定，底部实时显示原点校准与 PB1/PB0 限位触发状态；暂不动 Z 轴回零）；左下为**激光与排烟风扇**（激光 0.0%–100.0% 滑块与数字键盘调节、一键关闭激光、由 0% 首次开光前防误触确认及 450 nm 防护提醒、排烟风扇开关，老固件未声明 `LASER=1`/`FAN=1` 时自动禁用并提示升级）；右下为**XY 指定位置**移动。出光期间顶部状态栏在全三页持续高亮显示当前激光功率，自动回零期间显示 `回零中`。绝对移动需已标定，范围 X 0..280 / Y 0..180 mm。
- **设置**：三个子页签。*无线网络*——NetworkManager网卡发现、接入点扫描、信号/认证方式/IP显示、连接和断开、屏幕键盘输入密码，操作在独立线程执行，新连接为本次会话连接，密码不保存；*设备与维护*——USB端口和序列号、固件版本、近期事件与日志导出、STM32 App升级、图库入口；*显示与电源*——**无操作休眠时长**（1/5/10/30分钟或不自动休眠）与摄像头默认档位。系统原有连接配置不变。
- **机内摄像头**：杰锐微通 H200S（USB2.0，1080P，UVC免驱，自带麦克风但本面板从不采集音频）。采集由一个 ffmpeg 进程完成，stdout 输出缩放后的预览画面、FIFO 输出原分辨率 mjpeg 流供抓拍与延时摄影使用。三个档位对应采集分辨率：T1 640×480、T2 1280×720（默认）、T3 1920×1080，均为 30fps 采集；面板预览固定 640 宽、10fps。该板无硬件视频编解码器，档位越高 CPU 开销越大（T1/T2/T3 约占 77%/96%/128% 单核）。切换档位会重启采集进程。
- **延时摄影**：每 5/15/30/60/300 秒抓取一张原分辨率照片，停止后用 ffmpeg 合成 MP4，成片与原始帧都在 `~/Pictures/mt-laser-camera/`。
- **SHT4x 温度与 WS2812B 灯光控制（PB8/PB9 · PB4 64 颗）**：顶部状态栏全三页常驻 SHT4x 实时温度胶囊（位于灯光胶囊左侧，显示 `XX.X°C`，未接入显示 `--.-°C`）与带实时光点的**灯光**快捷胶囊，点击灯光胶囊弹出 `740×464` 原生触控调色弹窗，支持 **状态联动 / 手动常亮 / 柔和呼吸 / 关闭灯光** 四模式、8 色大号触控预设、独立三行全宽 R/G/B 滑块、全局亮度调节及**休眠自动熄灯**开关（持久化至 `settings.json`）。触发急停时 STM32 强制覆盖全红警示、激光出光时覆盖警示橙，解除操作锁自动下发 `RGB=RESUME` 恢复原灯光模式。
- **超时休眠**：无操作达到设定时长后关闭摄像头并用**纯黑遮罩覆盖全屏**，点击触屏唤醒。休眠期间USB心跳与遥测照常，机器不会停机，但若有手动激光输出会自动发送 `LASER=0` 关光（开启「休眠自动熄灯」时同步下发 `RGB=OFF`）且运动操作被锁定，唤醒后需人工点"允许操作"。延时摄影进行中不会进入休眠。

界面展示方案、模块分工和上板验收见 [设备端交接](docs/device_panel.md)。

## 安装与运行

在RDK桌面用户会话中操作，建议桌面缩放为100%。先安装系统依赖（已有的无需重复）：

```bash
sudo apt update
sudo apt install python3-venv python3-pip network-manager fonts-noto-cjk \
  libegl1 libopengl0 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
  libxcb-keysyms1 libxcb-image0 libxcb-render-util0 \
  ffmpeg v4l-utils
cd rdk_x5
bash deploy/install_device.sh --autostart
bash deploy/start_desktop.sh
```

`ffmpeg` 是摄像头功能的必需依赖（预览解码、抓拍、延时摄影合成），`v4l-utils` 仅用于排查（`v4l2-ctl --list-devices`）。缺少 ffmpeg 时面板照常运行，摄像头页会提示不可用。

安装脚本以当前桌面用户创建本目录`.venv`，写入应用快捷方式；`--autostart`可选，启用桌面登录后自动全屏启动。快捷方式和启动脚本统一通过systemd用户级临时服务管理，不创建系统级Web服务，也不需要以root运行界面。部署后请保持仓库路径不变，或重新执行安装更新快捷方式。

### 通过 SSH 在 RDK 触摸屏启动和关闭

将本次代码同步到RDK，使用**与本地桌面相同的用户**SSH登录（例如`sunrise`），不要使用sudo启动。RDK触摸屏需已有登录的图形桌面；SSH命令负责启动应用，不负责启动显示管理器或登录桌面。

```bash
cd /你的项目路径/MT-Laser-printer/rdk_x5
bash deploy/device.sh start       # 在RDK本地屏幕后台全屏启动
bash deploy/device.sh status      # 查看进程状态与PID
bash deploy/device.sh stop        # 请求停机、释放USB并关闭界面
bash deploy/device.sh restart     # 正常关闭后重新启动
bash deploy/device.sh logs        # 最近100条日志
bash deploy/device.sh logs --follow
```

`start`成功后可以退出SSH，界面由systemd用户服务继续管理；本地桌面会话仍需保持登录。重复start不会开第二个窗口。服务未设置自动重启，stop后不会自行启动；下一次桌面登录是否启动取决于是否安装了`--autostart`。

可附加`--serial-number MCU序列号`、`--port /dev/ttyACM0`、`--windowed`或`--preview`。例：

```bash
bash deploy/device.sh start --serial-number MCU序列号
bash deploy/device.sh restart --preview --windowed
```

新程序自动从当前用户的本地图形会话检测X11/Wayland显示信息，忽略SSH的X11转发地址。如果自动检测失败或有多个桌面，可指定**实际本地桌面**参数：

```bash
bash deploy/device.sh start --display :0
# 认证文件位置以RDK实际桌面会话为准，不能随意填写：
bash deploy/device.sh start --display :0 --xauthority /home/sunrise/.Xauthority
bash deploy/device.sh start --wayland wayland-0
```

不需要`ssh -X`、`xhost +`或`sudo`；界面显示在设备触摸屏上，不是SSH客户端。无图形会话或认证文件不可读时会明确报错。若systemd用户总线不可用，先确认当前用户已在RDK本地桌面登录。SSH使用其他账户时，请改用桌面用户连接。

关闭使用SIGTERM，程序通过Qt事件循环退出：撤销长按、关闭弹窗、请求急停、关闭DTR/串口。Wi-Fi后台操作可能等待nmcli超时，通常最长约25秒；服务最多等待35秒，不自动强杀。异常卡死时stop会报告未正常退出，需检查日志和实际设备状态；不能把进程关闭当作机械停稳确认。GUI卡死时已有USB工作线程及STM32看门狗仍负责停机兜底。

`status`表示托管进程是否运行，不代表USB已连接或设备已到位。日志可查看Qt插件、依赖或串口错误。用户服务名为`mt-laser-device.service`，也可使用`systemctl --user status mt-laser-device.service`。

**从旧启动方式迁移**：之前通过`python run.py`前台启动的实例不属于该服务，首次请关闭原窗口或在其终端Ctrl+C。重新运行`bash deploy/install_device.sh --autostart`更新桌面快捷方式，再使用上述命令。开发时仍可直接运行run.py，但SSH的stop/status只管理托管服务，不会扫描并杀掉其他Python进程。

依赖固定为`PySide6-Essentials==6.7.3`、`pyserial==3.5`。已核对6.7.3 ARM64发行包为manylinux_2_31，适配Ubuntu22.04的glibc2.35；部分更新版ARM64包要求glibc2.39，升级前须验证。未安装WebEngine。

USB权限：

```bash
sudo install -m 0644 deploy/70-mt-laser-usb.rules /etc/udev/rules.d/70-mt-laser-usb.rules
sudo udevadm control --reload-rules
sudo usermod -aG dialout "$USER"
sudo usermod -aG video "$USER"
# 重新登录并重新插拔STM32 USB与摄像头，使组与规则生效。
```

支持App `0483:5740`与Bootloader `0483:5741`。摄像头为 `10bb:2b08`，规则只放开 video 节点，**其麦克风接口不授予任何权限**。三电机仍直接连接STM32；本机网络变化不会切断USB链路。

### 启动选项

```bash
.venv/bin/python run.py                         # 正常全屏模式
.venv/bin/python run.py --windowed              # 1024×600开发窗口
.venv/bin/python run.py --serial-number MCU序列号 # 多设备时指定目标
.venv/bin/python run.py --port /dev/ttyACM0      # 首次连接端口；之后按序列号重连
.venv/bin/python run.py --preview --windowed    # 离线界面预览，不操作USB和Wi-Fi
.venv/bin/python run.py --camera /dev/video0    # 指定摄像头节点（默认自动探测）
.venv/bin/python run.py --no-camera             # 完全禁用摄像头
.venv/bin/python run.py --camera-tier T3        # 启动即用 T1/T2/T3 档位（T3 为 1080P）
.venv/bin/python run.py --sleep-minutes 10      # 无操作10分钟后休眠（0为不自动休眠）
```

摄像头节点默认按USB VID:PID `10bb:2b08` 在 `/sys/class/video4linux` 中查找。休眠时长等设置持久化在 `~/.config/mt-laser-device/settings.json`，命令行参数优先。

日常使用`deploy/device.sh start`或`deploy/start_desktop.sh`后台启动，开发调试可直接使用`run.py`前台启动。旧启动器别名已移除；旧`--ui`、`--device`、BLE地址、HTTP端口等参数不再适用。界面和USB CLI共享单实例锁（Linux统一使用`/run/user/UID`，SSH未设置XDG_RUNTIME_DIR也能识别）；Linux串口额外使用exclusive模式，避免升级中发生多进程抢占。不同用户/其他第三方工具仍需自行避免同时打开串口。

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

测试包括USB分包/CRC/重试、升级与同序列号重新枚举模拟、界面失活与点动续期失效、触摸取消/页面切换、Wi-Fi字段转义与密码不进入argv，以及1024×600三页布局、摄像头帧切分与延时摄影调度、休眠时长持久化。缺少PySide6时UI测试会明确跳过，不应将其当作UI验证完成。

当前已在Windows宿主机使用同版本Qt离线渲染并运行模拟测试；尚未连接RDK X5/STM32硬件，未验证RDK实际USB枚举、触摸驱动、真实Flash写入、Wi-Fi网卡与polkit权限。首次上板先保持激光断开，逐项执行交接文档验收。
