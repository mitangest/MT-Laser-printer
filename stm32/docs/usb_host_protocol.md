# USB 主机协议 v3 与固件升级

本规范对应 STM32F407VET6、App v3.0.0。USB 是唯一上位机接口；USART2、PD5/PD6 及 DMA1 Stream5/6 已停用。三路电机串口当前为 USART6（PC6/PC7）、USART3（PC10/PC11）、UART5（PC12/PD2）；运动算法、软件原点与软限位沿用原实现。限位、激光 PWM（PA3）与排烟风扇（PA15）硬件配置见 [接口交接](reserved_io_handover.md)；其中激光强度与排烟风扇开关已接入本协议 v3 控制与遥测，限位仍仅提供原始电平读取。`rdk_x5/` 设备面板已同步适配本协议。

## 1. 硬件与设备发现

| 项目 | 配置 |
| --- | --- |
| 外设 / 类 | `USB_OTG_FS`、Device Only、USB Device CDC ACM |
| 引脚 | PA11 = D−，PA12 = D+；独立供电、共地，无 PA9 VBUS 检测 |
| 时钟 | HSE 8 MHz，PLLM=4、PLLN=168、PLLP=2、PLLQ=7；CPU 168 MHz，USB 48 MHz |
| App | VID:PID `0483:5740`，产品名 `MT-Laser-Printer App` |
| Bootloader | VID:PID `0483:5741`，产品名 `MT-Laser-Printer Bootloader` |
| USB 序列号 | MCU UID 派生，App 与 Bootloader 相同，用于升级时识别同一块板 |
| 系统端口 | Windows COMx；Linux `/dev/ttyACM*`；端口号可能在升级后改变 |

CDC 的波特率设置不改变 USB 速度。App 要求主机打开端口并置 DTR=1；关闭端口或 DTR=0 会结束会话并停止运动。软件不依赖固定 COM 号。VID/PID 沿用参考工程。

USB IN/OUT 都是字节流，USB 的 64 字节包边界与协议帧边界无关。接收端必须支持拆包与粘包。固件只在主循环解析和执行命令，中断仅搬运缓冲与处理 CDC 控制请求。

## 2. App 文本帧

```text
请求：@3,CMD,<seq>,<OP>[=<ARGS>]*<CRC16>\r\n
成功：@3,ACK,<seq>,<OP>[,<key=value>...]*<CRC16>\r\n
失败：@3,NAK,<seq>,<OP>,<error>,<reason>*<CRC16>\r\n
事件：@3,EVT,<event>[,<detail>...]*<CRC16>\r\n
遥测：@3,TEL,<key=value>...*<CRC16>\r\n
```

- `3` 是协议版本。CRC16-CCITT-FALSE：多项式 `0x1021`、初值 `0xFFFF`、不反射、结果不异或；范围从 `3` 到 `*` 前最后一个字节，排除 `@`、`*`、换行。编码为四位十六进制。标准校验向量 `123456789 → 29B1`。
- 请求序号是十进制 `1..4294967295`。只接受大写命令，操作及参数合计最多 191 个字符；请求中的字符限于 `A-Z 0-9 _ = , . + -`。禁止空格、NUL、换行嵌入和裸命令。
- LF 才结束一帧，也接受 CRLF。CR 单独不触发执行。帧缓冲 320 字节，包含结尾 NUL；发送端每帧不超过 319 字节（包含 CRLF）。
- 帧内空闲达到 250 ms、超长或非法控制字节时，丢弃到下一个 LF。不能将截断帧尾部解释成新命令。CRC 不符不执行。
- ACK 代表命令被接收/调度，**不代表运动已到达目标**。到位应结合后续遥测和事件判断。
- `NAK,0,FRAME,...` 表示无法可靠获得序号的格式/CRC 错误。

可直接校验的握手帧：`@3,CMD,1,HELLO*4C93\r\n`（末尾为实际 CRLF）。

### 会话、重试与停机

1. 打开端口，DTR=1；发送序号 1 的 `HELLO`。设备返回协议、CRC、窗口、心跳与容量能力。
2. 一次只允许一条未完成请求（`WINDOW=1`）。得到 ACK/NAK 后递增序号再发下一条。
3. 未收到响应时，用**相同序号、相同命令、相同字节**重发。固件缓存最近请求的 ACK/NAK；重复帧只返回缓存，不再次执行 `STEP`、`EN=TOGGLE` 等操作。
4. 同序号不同命令返回 `SEQ_CONFLICT`；小于最近序号返回 `STALE_SEQ`。序号不回绕，耗尽前关闭并重新打开端口建立新会话。
5. 在 DTR 断开、USB reset/deconfigure 或连接状态失效后，停止运动并清除会话；重连重新 HELLO。会话内 1000 ms 没有新的有效序号请求则急停，并要求新序号 HELLO。**重复包不续期心跳，也不续期点动**。
6. 建议空闲时每 250 ms 发一个新序号 `PING`。运动期间仍需心跳；GOTO 也受链路超时约束。XY/Z 长按另有 450 ms 看门狗，必须每 100~200 ms 用新序号重发 `HOLD`/`Z_HOLD`，单独 PING 不能维持长按。
7. 超时后保留序号记录：不能用旧序号重新执行已完成的移动。发更大的序号 HELLO，或关闭并重开端口。跨会话/复位不保证“恰好一次”；响应结果不明时先查询状态，不能自动把旧移动换成新序号重发。
8. `ESTOP` 在未握手、超时或序号过期时仍会停机；其回复仍遵守序号规则。RX 环形队列溢出会停机、清理输入并要求重新握手。

App 默认关闭遥测，主机显式 `TEL=ON` 开启。TX 不阻塞运动循环；队列满时允许丢弃遥测。命令应答可能因断连/队列满丢失，可通过相同序号重试取回。TX 启动失败保留原数据，不覆盖 USB 仍在发送的缓冲。每次主循环最多处理 512 个输入字节。

独立供电且没有 VBUS 检测时，拔线识别依赖 USB suspend/状态变化及心跳兜底；不能承诺拔线瞬间硬件急停。正常调度下，1000 ms 心跳守护会终止失联运动，实际延迟需上板验证。

## 3. 命令

2026-12-09：预设图形已移除，`DEMO`/`SHAPE` 返回 UNKNOWN，遥测不再包含 `SHAPE`。USB v3 帧格式保持不变。切片打印尚未实现，预留接口与开发约定见 [打印流程交接](print_pipeline_handover.md)；当前没有任何 PRINT 命令。

| 命令 | 参数与语义 |
| --- | --- |
| `HELLO` | 建立/恢复会话；返回 `PROTO=3,CRC=CCITT_FALSE,WINDOW=1,HB_MS=1000,MAX_CMD=191,APP_MAX=458752` |
| `PING` | 心跳，回复 `UPTIME` 毫秒 |
| `VER` / `INFO` | 固件/协议版本；硬件型号、USB、App 容量、能力标志（`LIM=1,LASER=1,FAN=1,RGB=1,TEMP=1,Z_CUR=1,Z_PITCH=12.0`）、行程和起始地址 |
| `TEL=ON` / `TEL=OFF` / `TEL=NOW` | 开/关周期遥测或获取一次快照；也接受 `1` / `0` |
| `ESTOP` | 三轴急停；立即将激光归零并锁存 64 颗 WS2812B 全红警示覆盖，重置轨迹和长按状态（保留手动风扇） |
| `STOP` / `GOTO_STOP` | 停止当前运动并立即将激光归零（保留手动风扇以便继续排烟，不锁存急停红灯） |
| `EN=1` / `EN=0` / `EN=TOGGLE` | 电机使能控制 |
| `FAN=1` / `FAN=0` / `FAN=ON` / `FAN=OFF` / `FAN=TOGGLE` | 排烟风扇开关（PA15 高电平启动）；回复 `EN=0\|1` 并触发紧急遥测 |
| `LASER=<0..1000>` / `LASER=OFF` | 激光 PWM 占空比千分比（PA3，10 kHz，`0` 为关闭，`1000` 为 100.0%）；回复 `PWR=<0..1000>` 并触发紧急遥测 |
| `RGB=OFF` / `RGB=AUTO[,bri]` / `RGB=SOLID\|BREATH,r,g,b[,bri]` / `RGB=BRI,bri` / `RGB=RESUME` | PB4 64 颗 WS2812B 灯控（`r,g,b,bri` 为 `0..255`，`RESUME` 解除急停全红锁存）；回复 `MODE,HEX,BRI,OVR` 并触发紧急遥测 |
| `HOLD=U[,rpm]` 等 | XY 八方向：`U,D,L,R,UL,UR,DL,DR`；也接受 `LU,RU,LD,RD` |
| `HOLD=V,ux,uy[,rpm]` | XY 向量长按，方向向量会归一化，长度须大于 0.1 |
| `HOLD=STOP` / `HOLD=0` | 停止 XY 长按 |
| `Z_HOLD=U[,rpm]` / `Z_HOLD=D[,rpm]` | Z 长按；U 可写 F，D 可写 R；`8..300 rpm`（导程 `12.0 mm/圈`） |
| `Z_HOLD=STOP` / `Z_HOLD=0` | 停止 Z 长按 |
| `HOME` / `HOME=XYZ` / `HOME=XY` / `HOME=X` / `HOME=Y` / `HOME=Z` | 自动回零校准（先强制关光）：`HOME` / `HOME=XYZ` 执行一键回零校准——先将 Z 轴向上碰撞回零清空台面，完成后自动衔接 X→Y 左上角双段限位回零并激活三轴原点防越界保护（`X>=0, Y>=0, Z<=0`）；也可单独指定 `XY/X/Y/Z` |
| `Z_HOME` | Z 轴向上碰撞回零（先关光，通过 Emm42 V5.0 `0x4C`+`0x9A` 模式 2 向上触顶，随后下退 `HBACK` mm 设顶零 `Z=0.0 mm, ZH=1`）；回零中 `ZS=HOME`，完成 `EVT,Z_HOME_DONE,...`，失败 `EVT,Z_HOME_FAIL,...`，中止时同时发送 `0x9C`+`0xFE` |
| `Z_PROBE` | Z 轴向下检测料板高度（打印预留/调试用；先关光，STM32 以 50 Hz 交错轮询 `0x27` 实时相电流，含起步屏蔽窗与持续确认消抖，触碰立即 `0xFE` 刹停记录 `ZP` mm 并向上回退 `PRET` mm）；探测中 `ZS=PROBE`，完成 `EVT,Z_PROBE_DONE,...` |
| `Z_CFG` / `Z_CFG=<k=v,...>` | 读写 Z 轴混合电流参数（`HRPM,HMA,HMS,HSLR,HTMO,HBACK,PRPM,PMA,PMS,PMAX,PRET`）；查询或修改均返回完整参数快照（含 `PITCH=12.0`） |
| `XY_ZERO` / `SET_ZERO=XY` | 将当前位置设为 XY 原点并激活软限位 |
| `SET_ZERO=X,Y,Z,ALL,CLEAR` | **每次一个枚举值**，例如 `SET_ZERO=X`；CLEAR 清除软件原点标定 |
| `Z_ZERO` | Z 原点标定 |
| `GOTO=x,y[,rpm]` | XY 绝对位置，单位 mm |
| `STEP=dx,dy[,rpm]` | XY 相对位移，单位 mm |
| `GOTO_ZERO` / `GOTO_CENTER` / `GOTO_MAX` | 去原点、中心、最大坐标 |
| `GOTO_XMAX` / `GOTO_YMAX` | 单轴最大坐标 |
| `OTA_ENTER` / `BOOT` | 急停三轴、关闭激光与风扇（`BspReservedIO_AllOff`）、发送应答、关闭 USB、重启进入 Bootloader；不接受波特率参数 |

安全联锁：`STOP`/`GOTO_STOP`/`ESTOP`（含未握手或序号异常触发的 `ESTOP`）会立即将激光占空比归零，同时保留排烟风扇状态；`ESTOP`、USB 断开、`RX_OVERFLOW`、`LINK_TIMEOUT` 会锁存 64 颗 WS2812B **全红高亮警示覆盖**（激光 `> 0` 时为**警示橙覆盖**），经 `RGB=RESUME`、显式 `RGB=` 模式设置或恢复运动后自动解除。USB 断开、`RX_OVERFLOW`、`LINK_TIMEOUT`（1000 ms）及 `OTA_ENTER` 会调用 `BspReservedIO_AllOff()` 同时关闭激光与风扇（`OTA_ENTER` 亦会熄灭 64 颗 WS2812B 后再重启进入 Bootloader）。

XY 转速范围以 `App/app_config.h` 的 `MOTION_MAX_RPM` 为上限，最小 8 rpm。数字不支持指数、NaN、Inf；尾随垃圾与整数溢出均拒绝。运动的原点/软限位检查仍由 `motion_manager` 执行；台面范围为 `[0..280] × [0..180] mm`。

错误码：`0 OK`、`1 BAD_FRAME/CRC`、`2 UNKNOWN_CMD`、`3 BAD_ARG/SEQ`、`4 BUSY`、`5 REJECTED/HELLO_REQUIRED`。同时检查 reason 字段，不应只匹配自然语言。

遥测字段沿用原运动快照并新增硬限位、Z 轴毫米/相电流/测高、激光、风扇、灯光与温度实时状态（`X,Y,VX,VY,SPD,RPM,EN,ORG,XH,YH,XL,YL,STATE,ZT,ZM,ZS,ZH,ZC,ZP,LASER,FAN,RGB,TEMP`，其中 `XH/YH` 为 XY 各轴已校准标志、`XL/YL` 为 PB1/PB0 消抖限位实时触发状态 `0|1`、`STATE=HOMING` 表示 XY 回零中、`ZM` 为 Z 坐标 mm（`12.0 mm/圈`）、`ZS` 为 `IDLE|UP|DN|HOME|PROBE`、`ZH` 为 Z 顶部回零完成标志 `0|1`、`ZC` 为 Z 轴实时相电流 mA 或 `NA`、`ZP` 为最近料板测高坐标 mm 或 `NA`、`LASER` 为 `0..1000` 千分比、`FAN` 为 `0|1`、`RGB` 为 `<MODE>-<RRGGBB>-<BRI>-<OVR>`、`TEMP` 为 SHT4x 温度 `±XX.X` ℃ 或 `NA`），外层帧为 v3 CRC16。主机按键名解析并允许未来新增字段。

## 4. USB Bootloader 升级

Flash 分区：Bootloader `0x08000000..0x0800BFFF`，48 KB；元数据 `0x0800C000..0x0800FFFF`，16 KB；App `0x08010000..0x0807FFFF`，448 KB。镜像必须是链接在 `0x08010000` 的 **App .bin**，大小 `512..458752 B`，不能上传 `_full.bin`、`_boot.bin`、HEX 或 ELF。

App 收到 `OTA_ENTER` 后 PID 从 5740 切换为 5741。主机关闭旧端口，按 VID/PID 和相同 USB 序列号等待新端口（建议 15 s）。Bootloader 启动时有 2500 ms USB 救援窗口；App 无效或由 OTA_ENTER 进入时无限等待升级。有效 App 的正常冷启动会先枚举 Bootloader，再枚举 App，不能把首次出现的 Bootloader 当作故障。救援模式需要在窗口内完成枚举并发送 HELLO；首次系统驱动安装较慢时可能错过窗口，可在工具等待期间再次复位。

二进制帧沿用升级协议 v1，小端：

| 字段 | 字节数 | 内容 |
| --- | ---: | --- |
| SOF | 2 | `AA 55` |
| version | 1 | `01` |
| command | 1 | 见下表 |
| sequence | 2 | `1..65535`，同一连接中严格递增 |
| payload length | 2 | `0..516` |
| payload | N | 命令载荷 |
| CRC16 | 2 | CCITT-FALSE，从 version 至 payload 末尾，小端 |

| 命令 | 载荷 / ACK 附加内容 |
| --- | --- |
| `01 HELLO` | 空 / 24 B：`<IIIIHBBI` = Boot版本、App地址、App上限、当前App版本、最大分片、进入原因、App有效标志、保留波特率（USB 为 0） |
| `02 BEGIN` | `<IIIHH` = 总大小、IEEE CRC32、版本 `0x00MMNNPP`、分片大小、flags=0 / `<IHH` = 已擦字节、分片大小、reserved=0 |
| `03 DATA` | `<I` offset + 1..512 B 数据 / `<I` next_offset |
| `04 VERIFY` | 空 / `<II` = 实测 CRC32、已验证大小 |
| `05 REBOOT` | 空 / 空；只有有效 App 才允许 |
| `06 ABORT` | 空 / 空；中止会话但不恢复已擦除的旧 App |
| `07 SET_BAUD` | USB 固件返回 UNKNOWN_CMD |

`81 ACK` 载荷前两字节为原命令、status=0，其后为上表附加内容。`82 NACK` 载荷为 `<BBI`：原命令、错误码、detail。`80 READY` 是无请求序号的 24 B 状态广播。

升级顺序：HELLO → BEGIN → DATA（每片等待 ACK）→ VERIFY → REBOOT → 等待 App PID → App HELLO/INFO。帧内空闲超时 200 ms；USB 分包不限，但不要人为在一帧中间等待超过该时间。建议请求超时：HELLO/DATA/REBOOT 800 ms，BEGIN 15 s，VERIFY 3 s。

每次重试使用相同序号和载荷。Bootloader 缓存最近命令的响应，包括 BEGIN/DATA/VERIFY，避免 ACK 丢失导致再次擦除、重复写入或 VERIFY 状态错误。序号冲突/过期返回 BAD_STATE。断开、USB reset 或 RX 溢出后中止传输会话，清除序号缓存；重新连接后从 HELLO、BEGIN 重新升级，不声称支持跨断电续传。CRC 不符的帧不会消耗序号。

DATA 必须连续，offset 四字节对齐；非末片长度为 4 的倍数。BEGIN 先将元数据置为 IN_PROGRESS；VERIFY 检查向量表、全镜像 CRC32，成功后写入 VALID 元数据。升级中断电会留在 Bootloader，不运行半写 App。详细二进制结构与错误码以 `Shared/ota_proto.h` 为准。

## 5. Python 工具

在仓库根目录运行：

```powershell
python -m pip install -r stm32/tools/requirements.txt
python stm32/tools/usb_host.py list
python stm32/tools/usb_host.py --port COM5 command INFO
python stm32/tools/usb_host.py --port COM5 monitor --seconds 60
python stm32/tools/usb_host.py --port COM5 command "GOTO=100,50,60" --watch 10
python stm32/tools/usb_host.py flash stm32/build/Release/stm32.bin --version 0x00030000
# 已处于 Bootloader / 正在等待手动复位救援：
python stm32/tools/usb_host.py flash stm32/build/Release/stm32.bin --boot
```

也可 `uv run --with pyserial python stm32/tools/usb_host.py ...`。不指定端口时按 VID/PID 自动发现；多设备使用 `--serial-number` 或 `--port`，升级可指定 `--boot-port`。`--port`、`--serial-number` 放在子命令前。

`command` 执行后会关闭端口，关闭即触发停机；需要等待 GOTO 执行时用 `--watch` 保持连接及心跳。它不会自动重复 HOLD，连续点动应由调用方周期发新序号命令。所有运动命令都会真实驱动硬件。工具只做文件预检、串口收发和升级，不会自动执行设零/使能/移动。

首次使用 USB 版必须通过 SWD 烧录新版 Bootloader + App 完整镜像 `stm32_full.hex`。仅升级 App 无法把旧串口 Bootloader 改为 USB。当前 CMake 目标名为 `stm32`，文件名随目标名变化。

## 6. 验证与再生成

`tests/test_host_link.c` 测试实际 C 命令路由；`tests/test_boot_ota.c` 测试实际 OTA 状态机并模拟 Flash；`tests/test_usb_host.py` 测试 Python 编解码、分包、重试和完整上传交互。它们不替代硬件枚举、CDC 驱动、USB 中断与实际 Flash 擦写测试。

CubeMX 6.19.0 / FW_F4 1.28.3 已生成 USB CDC、PCD 和三串口六 DMA 配置。重新生成后保留 `USER CODE` 回调、App/Boot 的自定义 CMake、App `0x08010000/448K` 链接地址、48 KB Boot 分区、64 B SRAM 信箱和 `PLLQ=7`。`USB_DEVICE/Target/usbd_conf.c` 同时编入两个独立镜像，App 与 Bootloader 各自提供描述符、CDC 回调和中断入口。
