> **历史参考（USB 迁移前）**：当前固件已改为 USB CDC、App 协议 v3，USART2 上位机接口停用。下文串口通信、固件命名与旧模块路径不再代表当前实现；请以 [USB 主机协议](usb_host_protocol.md) 和 [当前 README](../README.md) 为准。

# ESP32 ↔ STM32 串口通信与远程 OTA 固件升级协议规范（v2.0）

> 本文档面向 **ESP32 端固件开发工程师 / AI Agent**，完整定义 **MT-Laser-printer** 系统中 ESP32 与 STM32F407VET6 之间通过 `USART2` 进行**日常控制/遥测（文本模式）**与**远程固件升级（Bootloader 二进制模式）**的全部物理层、帧格式、命令集、事件码、错误码、Flash 分区、状态机时序及参考代码。
>
> 本文档与 STM32 端源码 [esp_link.c](../App/comm/esp_link.c)、[telemetry.c](../App/comm/telemetry.c)、[boot_shared.h](../Shared/boot_shared.h)、[ota_proto.h](../Shared/ota_proto.h)、[boot_ota.c](../Bootloader/Src/boot_ota.c) 保持 100% 字节级一致。

---

## 1. 物理层连接与双模式概览

### 1.1 硬件串口连接

| 信号 | STM32F407VET6 引脚 | ESP32-B 引脚 | 说明 |
| :--- | :--- | :--- | :--- |
| **STM32 TX → ESP32 RX** | `PD5` (`USART2_TX`) | `GPIO26` (`UART2_RX`) | 3.3 V TTL 逻辑电平 |
| **STM32 RX ← ESP32 TX** | `PD6` (`USART2_RX`) | `GPIO27` (`UART2_TX`) | 3.3 V TTL 逻辑电平 |
| **GND** | `GND` | `GND` | 必须共地 |

- **默认通信参数**：`115200 bps, 8N1`，无硬件流控。
- **OTA 高速波特率协商**：进入 Bootloader 后支持可选提速至 `230400` / `460800` / `921600 bps`（默认 `115200 bps` 开箱即用；高速模式 3.5 秒未握手确认将自动回退 `115200`）。

### 1.2 双协议模式划分

| 工作阶段 | STM32 运行镜像 | 通信协议格式 | 典型用途 |
| :--- | :--- | :--- | :--- |
| **正常运行模式** | App (`0x08010000`) | **文本模式** `$PAYLOAD*CS\r\n`（XOR 校验） | 运动控制、实时遥测、告警事件、触发进入 Bootloader |
| **固件升级模式** | Bootloader (`0x08000000`) | **二进制分片模式** `0xAA 0x55 ... CRC16` | 握手查询、按需擦除 Flash、512 B 分片写入、全镜像 CRC32 校验与重启 |

> **给 ESP32 端实现者的关键提示**：
> - ESP32 串口接收器应当同时能识别两种模式，或在触发 `OTA_ENTER` 后将 UART 解析状态机切换至**二进制 OTA 模式**；
> - 若上电即收到 `0xAA 0x55 0x01 0x80 ...`（`OTA_EVT_READY`），说明 STM32 当前因 App 损坏或上次升级断电而停留在 Bootloader，ESP32 应立即暴露“救援重刷”状态，而不要把二进制帧误判为文本乱码。

---

## 2. STM32F407VET6 Flash 分区与升级文件说明

STM32F407VET6 拥有 512 KB 内部 Flash（物理扇区 Sector 0..7），采用**单 App 槽直接升级 + 独立元数据校验**方案：

| 分区名称 | 物理扇区 | 起始地址 | 大小 | 说明 |
| :--- | :--- | :--- | ---: | :--- |
| **Bootloader** | Sector 0 ~ 2 | `0x08000000` | 48 KB | 永不自擦除，负责校验、升级、跳转 |
| **OTA Meta** | Sector 3 | `0x0800C000` | 16 KB | 存放 64 B `AppMeta_t`（状态、大小、CRC32、版本） |
| **App 固件槽** | Sector 4 ~ 7 | `0x08010000` | 448 KB | 存放主控应用程序（最大允许升级镜像 `458,752 B`） |
| **RAM 信箱** | SRAM 顶端 NOINIT | `0x2001FFC0` | 64 B | App 软复位进 Bootloader 用的跨复位内存信箱 |

- **ESP32 远程 OTA 应推送哪个文件**：构建产物 **`MT-Laser-printer.bin`**（App 纯二进制，起始地址 `0x08010000`，大小通常 `40 KB ~ 100 KB`）。**严禁**推送 `*_full.bin` 或 `*_boot.bin`！
- **断电防砖保证**：`OTA_CMD_BEGIN` 擦除 App 扇区前，Bootloader 会先将 Sector 3 Meta 写入 `IN_PROGRESS (0x55AA55AA)`；只有当 `OTA_CMD_VERIFY` 校验通过向量表 + 全镜像 CRC32 后才会写为 `VALID (0xA5A55A5A)`。升级过程中任意时刻掉电，重新上电后 Bootloader 均会拦截启动并持续每 1 秒广播 `OTA_EVT_READY`，等待 ESP32 重新刷写。

---

## 3. 正常运行模式：文本通信协议（App 协议 v2）

### 3.1 帧格式与 XOR 校验规则

```text
$<PAYLOAD>*<CS>\r\n
```

- `$`：帧起始符（`0x24`）
- `<PAYLOAD>`：纯 ASCII 字符串（不含 `$`、`*`、`\r`、`\n`），单行最大长度 `191` 字节
- `*`：校验分隔符（`0x2A`）
- `<CS>`：`<PAYLOAD>` 所有字节的逐字节异或值，固定 **2 位大写十六进制**（`00`~`FF`）
- `\r\n`：行结束符（STM32 上行固定发 `\r\n`；STM32 接收端兼容 `\r`、`\n`、`\r\n` 及 60 ms 无换行断帧兜底）

**XOR 校验算法（C）**：

```c
uint8_t calc_xor(const char *payload, size_t len) {
    uint8_t cs = 0;
    for (size_t i = 0; i < len; i++) {
        cs ^= (uint8_t)payload[i];
    }
    return cs;
}
```

**已验证示例帧**：
- `$CMD,1,PING*6B\r\n`
- `$ACK,1,PING,UPTIME=12345*58\r\n`
- `$CMD,3,GOTO=140.0,90.0,85*66\r\n`
- `$ACK,3,GOTO*69\r\n`
- `$NAK,3,GOTO,4,MOTION_BUSY*0C\r\n`
- `$CMD,9,OTA_ENTER*3E\r\n`
- `$ACK,9,OTA_ENTER,BAUD=115200*39\r\n`

### 3.2 下行指令格式（ESP32 → STM32）

- **推荐生产格式**：`$CMD,<seq>,<OP>[=<ARGS>]*CS\r\n`
  - `<seq>`：无符号十进制整数序号（建议从 `1` 递增，用于匹配 `ACK`/`NAK`；高频 `HOLD=`/`Z_HOLD=` 推荐传 `0` 以静默免刷屏）。
  - 命令字不区分大小写（STM32 自动转大写），建议 ESP32 统一发大写。
- **兼容调试格式**：亦兼容省略 `<seq>`（`$CMD,<OP>*CS`）、省略 `CMD,`（`$<OP>*CS`）或裸文本（`<OP>\r\n`），但 **ESP32 代码务必统一使用带 `$CMD,<seq>,...*CS\r\n` 的规范格式**。

#### 完整下行命令表

| 命令 (`<OP>[=<ARGS>]`) | 参数说明 | 默认应答行为 | 功能说明 |
| :--- | :--- | :--- | :--- |
| `PING` | 无 | 必回 `ACK,UPTIME=<ms>` | 链路保活与探活 |
| `VER` | 无 | 必回 `ACK,FW=2.1.0,PROTO=2` | 查询 App 版本与文本协议版本 |
| `INFO` | 无 | 必回 `ACK,HW=...,FW=...,PROTO=...,BL=1,LIM=0,MAX_X=...,MAX_Y=...,APP_ADDR=0x08010000` | 查询硬件与行程能力（`LIM=0` 表示无硬件限位开关） |
| `TEL=ON\|OFF\|NOW` | `ON`/`1`, `OFF`/`0`, `NOW` | 必回 `ACK`（`NOW` 额外立即发一帧 `$TEL`） | 开关周期遥测，或立即拉取一帧 |
| `OTA_ENTER` 或 `OTA_ENTER=<baud>`（别名 `BOOT`） | 可选波特率：`115200`/`230400`/`460800`/`921600`（默认 `115200`） | 急停三电机 → 回 `ACK` + `$EVT,OTA_REBOOT,ENTERING_BL` → 软复位进入 Bootloader | **进入远程固件升级模式** |
| `ESTOP` | 无 | 必回 `ACK` + `$EVT,ESTOP,REMOTE` | 全局三电机最高优先级插队急停 |
| `STOP`（别名 `GOTO_STOP`） | 无 | 必回 `ACK` | 常规停止长按、`GOTO` 与图形演示 |
| `EN=1\|0\|ON\|OFF\|TOGGLE` | `1`/`ON` 锁轴，`0`/`OFF` 松轴，`TOGGLE` 翻转 | 必回 `ACK` | 三电机全局使能控制 |
| `HOLD=<DIR>[,<rpm>]` | `<DIR>` ∈ `U,D,L,R,UL,UR,DL,DR`；`<rpm>` ∈ `[8, 220]` | `seq==0` 成功静默；`seq>0` 或失败必回 | 8 向连续移动（内置 **450 ms 看门狗**，需 ≤ 200 ms 续发） |
| `HOLD=V,<ux>,<uy>[,<rpm>]` | 任意方向向量（自动归一化，模长须 `>0.1`）；`<rpm>` ∈ `[8, 220]` | 同上 | 360° 模拟摇杆向量移动（450 ms 看门狗） |
| `HOLD=STOP` 或 `HOLD=0` | 无 | 同上 | 停止 XY 连续移动 |
| `Z_HOLD=U\|D\|F\|R[,<rpm>]` | `U`/`F` 上升（`ZT` 增），`D`/`R` 下降（`ZT` 减）；`<rpm>` ∈ `[8, 300]`（v2.1.0 已在 STM32 端校正电机 3 转向） | 同上 | Z 轴丝杆升降（450 ms 看门狗） |
| `Z_HOLD=STOP` 或 `Z_HOLD=0` | 无 | 同上 | 停止 Z 轴移动 |
| `Z_ZERO` | 无 | 必回 `ACK` | Z 轴当前圈数与电机 3 编码器清零 |
| `XY_ZERO` | 无 | 必回 `ACK` + `$EVT,ORIGIN_SET,XY` | 将当前 XY 位置设为 `(0.0, 0.0)` 软件原点、清零 M1/M2 编码器零点，并激活 `[0..280] × [0..180]` 双向软件限位 |
| `SET_ZERO=XY\|X\|Y\|Z\|ALL\|CLEAR` | `XY`/`X`/`Y`/`Z`/`ALL` 设零，`CLEAR` 清除软件原点 | 必回 `ACK,MODE=<arg>` + `$EVT,ORIGIN_SET` / `$EVT,ORIGIN_CLEARED` | 灵活设零单轴/全轴，或 `CLEAR` 解除软限位以便自由移动重选原点 |
| `GOTO=<x>,<y>[,<rpm>]` | 绝对坐标 (mm)，`<rpm>` ∈ `[8, 220]`（默认 `80`） | 必回 `ACK` / `NAK` | S 曲线定点绝对移动（已标定软件原点时自动限幅在 `[0..280] × [0..180]`） |
| `STEP=<dx>,<dy>[,<rpm>]` | 相对增量 (mm)，`<rpm>` ∈ `[8, 220]`（默认 `65`） | 必回 `ACK` / `NAK` | S 曲线相对增量移动 |
| `GOTO_ZERO` / `GOTO_CENTER` / `GOTO_XMAX` / `GOTO_YMAX` / `GOTO_MAX` | 无 | 必回 `ACK` / `NAK` | 快捷定位至 `(0,0)` / `(140,90)` / X 上限 / Y 上限 / `(280,180)` |
| `DEMO=START[,<0..6>]` / `DEMO=STOP` | 图形编号 `0`圆 `1`三角 `2`梯形 `3`正方 `4`菱形 `5`八字 `6`五角星 | 必回 `ACK` / `NAK` | 启停 2 圈内图形演示（已设软件原点时自动边界检查与居中） |
| `SHAPE=<0..6>` | 空闲态预选图形编号 | 必回 `ACK` / `NAK` | 设置默认演示图形 |

### 3.3 上行帧类型（STM32 → ESP32）

STM32 发往 ESP32 的所有文本帧均带 `$...*CS\r\n`，首字段（第一个逗号前）固定为以下 4 种之一：

#### (1) 命令成功应答 `$ACK`
```text
$ACK,<seq>,<cmd>[,<extra_kv>]*CS\r\n
```
- 示例：`$ACK,1,PING,UPTIME=12345*58\r\n`

#### (2) 命令失败应答 `$NAK`
```text
$NAK,<seq>,<cmd>,<err_code>,<reason>*CS\r\n
```
错误码 `err_code` 定义：

| `err_code` | 符号 | 含义 |
| :---: | :--- | :--- |
| `1` | `ESP_ERR_BAD_CS` | 帧 XOR 校验失败或校验和格式非 2 位 Hex |
| `2` | `ESP_ERR_UNKNOWN_CMD` | 未知命令 |
| `3` | `ESP_ERR_BAD_ARG` | 参数数量不对、格式错误或越界 |
| `4` | `ESP_ERR_BUSY` | 状态机互斥繁忙（例如演示/定位期间收到 `SET_ZERO` 或 `GOTO`） |
| `5` | `ESP_ERR_REJECTED` | 运动层安全策略拒绝 |

#### (3) 周期状态遥测 `$TEL`
上报节流周期：空闲 `80 ms`、运动中 `55 ms`、状态突变紧急事件最小 `25 ms`。

```text
$TEL,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE*26\r\n
```

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `X`, `Y` | float (1 位小数) | 工作台当前坐标（mm；软件原点 `(0,0)` 在左上角，右 `X+`，下 `Y+`，标定后软限位 `[0..280.0] × [0..180.0]`） |
| `VX`, `VY`, `SPD` | float (1 位小数) | 实时分速度与合速度估算（mm/s） |
| `RPM` | uint16 | 当前运动/估算转速（RPM） |
| `EN` | `0` / `1` | 三电机锁轴状态（`1`=锁轴，`0`=松轴） |
| `ORG`, `XH`, `YH` | `0` / `1` | XY 软件原点已标定 / X 软件原点已设 / Y 软件原点已设（`1` 时启用对应轴双向软件限位；`0` 时允许自由点动寻找原点） |
| `STATE` | string | 枚举：`IDLE`, `GOTO`, `DEMO_CENTER`, `DEMO_RUN`, `DEMO_STOP`, `JOG`, `JOG_U`, `JOG_D`, `JOG_L`, `JOG_R`, `JOG_UL`, `JOG_UR`, `JOG_DL`, `JOG_DR` |
| `SHAPE` | `0..6` | 当前选中/运行图形编号 |
| `ZT`, `ZS` | float / string | Z 轴当前圈数（1 位小数，上升增/下降减）/ Z 轴状态（`IDLE`, `UP`, `DN`） |

#### (4) 异步告警/状态事件 `$EVT`
```text
$EVT,<event_code>,<detail>*CS\r\n
```

| `event_code` | 常见 `detail` | 触发场景 |
| :--- | :--- | :--- |
| `BOOT` | `APP_READY,VER=2.1.0` | App 上电（或 OTA 升级重启）初始化完成后立即上报（直接进入 `IDLE` 待机） |
| `OTA_REBOOT` | `ENTERING_BL` | 收到 `OTA_ENTER` 即将软复位进入 Bootloader |
| `ORIGIN_SET` | `XY` / `X` / `Y` / `ALL` | 已将当前位置设为软件原点并激活对应轴 `[0..MAX]` 软件限位 |
| `ORIGIN_CLEARED` | `XY` | 已清除软件原点标定标志，解除软件限位以便自由移动 |
| `SOFT_LIMIT` | `X_MIN` / `Y_MIN` / `XY_MIN` / `X_MAX` / `Y_MAX` / `XY_MAX` | 已标定软件原点时触达 `0.0` 下限或 `280/180` 上限已停机 |
| `ESTOP` | `REMOTE` / `LOCAL` | 触发急停 |

---

## 4. 固件升级模式：Bootloader 二进制分片协议（OTA v1）

### 4.1 二进制帧格式（全小端 Little-Endian）

```text
Offset:   0      1      2      3      4      5      6      7      8 .. 8+N-1    8+N    8+N+1
       +------+------+------+------+------+------+------+------+--------------+------+------+
Field: | SOF0 | SOF1 | VER  | CMD  | SEQ_L| SEQ_H| LEN_L| LEN_H|   PAYLOAD    | CRC_L| CRC_H|
Value: | 0xAA | 0x55 | 0x01 |  u8  |     u16     |     u16     |   0..516 B   |    CRC16    |
       +------+------+------+------+------+------+------+------+--------------+------+------+
```

- **字节序**：所有 `u16`、`u32` 字段严格采用 **小端序（Little-Endian）**，结构体零填充（`packed`）。
- **固定开销**：10 字节（`SOF(2) + VER(1) + CMD(1) + SEQ(2) + LEN(2) + CRC16(2)`）。
- **单帧最大长度**：`10 + 516 = 526` 字节（`OTA_CMD_DATA` 含 4 字节 offset + 最多 512 字节固件数据）。
- **帧内超时**：Bootloader 帧内相邻字节间隔超过 `200 ms` 将复位接收解析器，丢弃残帧。

### 4.2 校验算法与标准测试向量

1. **帧级校验：CRC16-CCITT (FALSE)**
   - **校验范围**：从 `VER`（offset 2）到 `PAYLOAD` 最后一字节（共 `6 + LEN` 字节），**不含 `SOF0/SOF1` 与 `CRC16` 自身**。
   - **参数**：`Poly = 0x1021`, `Init = 0xFFFF`, `RefIn = false`, `RefOut = false`, `XorOut = 0x0000`。
   - **测试向量**：ASCII `"123456789"` → **`0x29B1`**。
   - **完整示例帧**：
     - `OTA_CMD_HELLO`（`VER=0x01, CMD=0x01, SEQ=1, LEN=0`）：
       `AA 55 01 01 01 00 00 00 55 97`（CRC16 = `0x9755`，小端发送 `55 97`）
     - `OTA_CMD_REBOOT`（`VER=0x01, CMD=0x05, SEQ=10, LEN=0`）：
       `AA 55 01 05 0A 00 00 00 4C 00`（CRC16 = `0x004C`，小端发送 `4C 00`）

2. **整包镜像校验：IEEE 802.3 CRC32（同 zlib / Ethernet）**
   - **参数**：`Poly = 0xEDB88320` (reflected), `Init = 0xFFFFFFFF`, `XorOut = 0xFFFFFFFF`。
   - **测试向量**：ASCII `"123456789"` → **`0xCBF43926`**。

### 4.3 命令字、载荷结构与错误码

#### 命令码总表

| CMD | 名称 | 方向 | 请求载荷 (`LEN`) | 成功应答附加载荷（跟在 `OtaAckHdr_t` 后） |
| :---: | :--- | :--- | :--- | :--- |
| `0x01` | `OTA_CMD_HELLO` | ESP32 → BL | 无 (`0 B`) | `OtaInfoPayload_t` (`24 B`) |
| `0x02` | `OTA_CMD_BEGIN` | ESP32 → BL | `OtaBeginReq_t` (`16 B`) | `OtaBeginAck_t` (`8 B`) |
| `0x03` | `OTA_CMD_DATA` | ESP32 → BL | `offset(u32)` + `data[1..512]` (`5..516 B`) | `OtaDataAck_t` (`4 B`) |
| `0x04` | `OTA_CMD_VERIFY` | ESP32 → BL | 无 (`0 B`) | `OtaVerifyAck_t` (`8 B`) |
| `0x05` | `OTA_CMD_REBOOT` | ESP32 → BL | 无 (`0 B`) | 无 (`0 B`)；随后 STM32 延时 15 ms 软复位启动新 App |
| `0x06` | `OTA_CMD_ABORT` | ESP32 → BL | 无 (`0 B`) | 无 (`0 B`)；重置 OTA 会话并留在 Bootloader |
| `0x07` | `OTA_CMD_SET_BAUD` | ESP32 → BL | `OtaSetBaudReq_t` (`4 B`) | `OtaSetBaudReq_t` (`4 B`)；旧波特率回 ACK 后切换 |
| `0x80` | `OTA_EVT_READY` | BL → ESP32 | — | 主动推送，载荷为 `OtaInfoPayload_t` (`24 B`)，`SEQ=0` |
| `0x81` | `OTA_RSP_ACK` | BL → ESP32 | — | `OtaAckHdr_t(2 B)` + 上表对应附加载荷，回显请求 `SEQ` |
| `0x82` | `OTA_RSP_NACK` | BL → ESP32 | — | `OtaNackPayload_t(6 B)`，回显请求 `SEQ` |

#### 载荷逐字节定义（可直接拷贝至 ESP32 工程头文件）

```c
#pragma once
#include <stdint.h>

#define OTA_SOF0            0xAAU
#define OTA_SOF1            0x55U
#define OTA_PROTO_VER       0x01U
#define OTA_MAX_CHUNK_SIZE  512U

typedef enum {
    OTA_CMD_HELLO    = 0x01,
    OTA_CMD_BEGIN    = 0x02,
    OTA_CMD_DATA     = 0x03,
    OTA_CMD_VERIFY   = 0x04,
    OTA_CMD_REBOOT   = 0x05,
    OTA_CMD_ABORT    = 0x06,
    OTA_CMD_SET_BAUD = 0x07,
    OTA_EVT_READY    = 0x80,
    OTA_RSP_ACK      = 0x81,
    OTA_RSP_NACK     = 0x82,
} ota_cmd_t;

typedef enum {
    OTA_OK               = 0x00,
    OTA_ERR_CRC          = 0x01, // 帧 CRC16 错误
    OTA_ERR_UNKNOWN_CMD  = 0x02, // 未知命令
    OTA_ERR_BAD_LEN      = 0x03, // 载荷长度非法
    OTA_ERR_BAD_STATE    = 0x04, // 会话状态不合法（如未 BEGIN 就发 DATA/VERIFY）
    OTA_ERR_SIZE_RANGE   = 0x05, // total_size 不在 [512, 458752] 或 chunk_size 非法
    OTA_ERR_BAD_OFFSET   = 0x06, // 偏移不连续/未4字节对齐/越界（detail=期望的 next_offset）
    OTA_ERR_FLASH_ERASE  = 0x07, // Flash 擦除失败
    OTA_ERR_FLASH_WRITE  = 0x08, // Flash 编程或回读校验失败
    OTA_ERR_VERIFY_CRC   = 0x09, // 全镜像 CRC32 不匹配（detail=实测 calc_crc32）
    OTA_ERR_VERIFY_VEC   = 0x0A, // App 向量表 MSP 或 Reset_Handler 非法
    OTA_ERR_META_WRITE   = 0x0B, // 写 Sector 3 元数据失败
    OTA_ERR_BAD_BAUD     = 0x0C, // 不支持的波特率
    OTA_ERR_NO_VALID_APP = 0x0D, // 无有效 App，拒绝 REBOOT
} ota_err_t;

typedef enum {
    BOOT_REASON_NONE        = 0,
    BOOT_REASON_APP_CMD     = 1, // App 收到 OTA_ENTER 进入
    BOOT_REASON_RESERVED    = 2, // 预留编号（无实体按键）
    BOOT_REASON_APP_INVALID = 3, // App 无效或上次 OTA 中断
    BOOT_REASON_HOST_SYNC   = 4, // 250ms 窗口内被 HELLO 截停
} boot_reason_t;

typedef struct __attribute__((packed)) {
    uint32_t bl_version;      // 0x00MMNNPP (如 v1.0.0 = 0x00010000)
    uint32_t app_base;        // 0x08010000
    uint32_t app_max_size;    // 0x00070000 (448 KB)
    uint32_t cur_app_version; // 当前有效 App 的 fw_version（裸烧/无效时为 0）
    uint16_t max_chunk_size;  // 512
    uint8_t  enter_reason;    // boot_reason_t
    uint8_t  app_valid;       // 1=存在可运行 App, 0=无有效 App
    uint32_t cur_baudrate;    // 当前串口波特率
} ota_info_payload_t;         // 24 B

typedef struct __attribute__((packed)) {
    uint32_t total_size;      // App .bin 总字节数 [512 .. 458752]
    uint32_t image_crc32;     // 全镜像 IEEE CRC32
    uint32_t fw_version;      // 新版本号 0x00MMNNPP
    uint16_t chunk_size;      // 分片大小 (16..512，必须为 4 的倍数；推荐 512)
    uint16_t flags;           // 填 0
} ota_begin_req_t;            // 16 B

typedef struct __attribute__((packed)) {
    uint32_t erased_bytes;    // 实际按需擦除的 Flash 字节数
    uint16_t chunk_size;      // 确认的分片大小
    uint16_t reserved;
} ota_begin_ack_t;            // 8 B

typedef struct __attribute__((packed)) {
    uint32_t next_offset;     // Bootloader 下一个期望接收的偏移量
} ota_data_ack_t;             // 4 B

typedef struct __attribute__((packed)) {
    uint32_t calc_crc32;      // Bootloader 实测全镜像 CRC32
    uint32_t total_size;      // 校验总字节数
} ota_verify_ack_t;           // 8 B

typedef struct __attribute__((packed)) {
    uint32_t baudrate;        // 115200 / 230400 / 460800 / 921600
} ota_set_baud_req_t;         // 4 B

typedef struct __attribute__((packed)) {
    uint8_t orig_cmd;
    uint8_t status;           // 固定 0x00
} ota_ack_hdr_t;              // 2 B

typedef struct __attribute__((packed)) {
    uint8_t  orig_cmd;
    uint8_t  err_code;        // ota_err_t
    uint32_t detail;          // 诊断值（如期望 offset 或实测 CRC32）
} ota_nack_payload_t;         // 6 B
```

---

## 5. 完整远程 OTA 升级时序与容错设计

### 5.1 正常升级全流程时序图

```mermaid
sequenceDiagram
    participant ESP as ESP32 (Host)
    participant APP as STM32 App (0x08010000)
    participant BL  as STM32 Bootloader (0x08000000)

    Note over ESP,APP: 阶段 1：文本模式请求切换至 Bootloader
    ESP->>APP: $CMD,9,OTA_ENTER*3E\r\n (可选 OTA_ENTER=460800)
    APP->>APP: 急停三电机 & 关闭周期遥测
    APP-->>ESP: $ACK,9,OTA_ENTER,BAUD=115200*39\r\n
    APP-->>ESP: $EVT,OTA_REBOOT,ENTERING_BL*1A\r\n
    APP->>BL: 写 RAM 信箱 (0x2001FFC0) -> NVIC_SystemReset()

    Note over ESP,BL: 阶段 2：切二进制模式并握手（如指定了新波特率，ESP32 同步切换）
    BL-->>ESP: [0x80] OTA_EVT_READY (未握手前每 1s 广播一次)
    ESP->>BL: [0x01] OTA_CMD_HELLO (seq=1)
    BL-->>ESP: [0x81] ACK + OtaInfoPayload_t (bl_ver, max_chunk=512, ...)

    opt 可选提速（如默认 115200 进入后想切 460800）
        ESP->>BL: [0x07] OTA_CMD_SET_BAUD (460800)
        BL-->>ESP: [0x81] ACK (旧波特率发完后 10ms 切换)
        ESP->>ESP: 延时 20ms 后切换 UART 至 460800
        ESP->>BL: [0x01] OTA_CMD_HELLO (新波特率确认，3.5s 内无帧 BL 自动回退 115200)
        BL-->>ESP: [0x81] ACK
    end

    Note over ESP,BL: 阶段 3：声明固件并按需擦除 Flash（注意长超时！）
    ESP->>BL: [0x02] OTA_CMD_BEGIN (total_size, image_crc32, fw_ver, chunk=512)
    BL->>BL: Sector 3 写 IN_PROGRESS -> 按需擦除 Sector 4..N
    BL-->>ESP: [0x81] ACK + OtaBeginAck_t (erased_bytes)

    Note over ESP,BL: 阶段 4：循环停等分片写入（Stop-and-Wait，支持幂等重传）
    loop offset = 0, 512, 1024 ... < total_size
        ESP->>BL: [0x03] OTA_CMD_DATA (offset + data[<=512])
        BL->>BL: 32-bit Flash 写入 + 回读比对
        BL-->>ESP: [0x81] ACK + next_offset
    end

    Note over ESP,BL: 阶段 5：全镜像校验、写 Meta 并重启进新 App
    ESP->>BL: [0x04] OTA_CMD_VERIFY
    BL->>BL: 查向量表 + 全镜像 CRC32 + Sector 3 写 APP_META_VALID
    BL-->>ESP: [0x81] ACK + calc_crc32
    ESP->>BL: [0x05] OTA_CMD_REBOOT
    BL-->>ESP: [0x81] ACK -> 15ms 后 NVIC_SystemReset()

    Note over ESP,APP: 阶段 6：ESP32 切回 115200 文本模式，确认新版本上线
    ESP->>ESP: 恢复 115200 + 文本解析模式
    BL->>APP: 校验 Meta 通过 -> 无缝跳转 App
    APP-->>ESP: $EVT,BOOT,APP_READY,VER=x.y.z*CS\r\n
```

### 5.2 ESP32 端必守实现规则与超时参数

| 步骤 / 命令 | 推荐单次等待超时 | 最大重试次数 | 实现要点 |
| :--- | :---: | :---: | :--- |
| 等待 `OTA_EVT_READY` | `3000 ms` | — | 发出 `OTA_ENTER` 收到 `ACK` 后，清空 RX 缓冲并开始监听 `0xAA 0x55`；也可在 `150 ms` 后主动每 `200 ms` 发 `OTA_CMD_HELLO` |
| `OTA_CMD_HELLO` | `500 ms` | `5` | 核对 `app_max_size >= bin_size` 且 `chunk_size <= max_chunk_size` |
| `OTA_CMD_SET_BAUD` | `500 ms` | `2` | 收到旧波特率 ACK 后延时 `20 ms` 再重配 ESP32 UART，立即发 `HELLO` 确认；失败则回退 `115200` 重试 |
| `OTA_CMD_BEGIN` | **`15000 ms`** | `1` | **关键**：STM32F4 擦除单个 128 KB 扇区最长约 `1.0 ~ 2.0 s`，448 KB App 槽包含 1 个 64 KB 和 3 个 128 KB 扇区，另需擦除元数据扇区；保留 15 s 超时余量，**超时切勿设太短**！ |
| `OTA_CMD_DATA` | `1000 ms` | `5` | 必须等待上一片 `ACK` 再发下一片（Stop-and-Wait）；若超时直接用同一 `offset` 和数据重发（BL 支持幂等）；若收到 `NACK(OTA_ERR_BAD_OFFSET)`，可直接将 `offset` 跳转为 `nack.detail` 继续！除最后一片外每片长度必须为 4 的倍数 |
| `OTA_CMD_VERIFY` | `3000 ms` | `2` | 校验失败（`OTA_ERR_VERIFY_CRC` 或 `OTA_ERR_VERIFY_VEC`）时不要发 `REBOOT`，应提示失败并重新从 `BEGIN` 发起升级 |
| `OTA_CMD_REBOOT` | `1000 ms` | `2` | 收到 `ACK` 后立刻将 ESP32 UART 恢复为 `115200` 文本模式，等待新 App 发出的 `$EVT,BOOT,APP_READY,VER=...`（超时约 `5000 ms`）确认升级闭环 |

### 5.3 异常与救砖场景处理

1. **升级中途断电 / Wi-Fi 断流**：
   - STM32 下次上电检测 Sector 3 为 `IN_PROGRESS`，自动停留 Bootloader 并每秒发送 `OTA_EVT_READY`（`enter_reason = 3`, `app_valid = 0`）。
   - ESP32 在日常文本解析器中一旦于行首或数据流中连续检测到 `0xAA 0x55 0x01 0x80`，即可识别 STM32 处于 Bootloader 救援态，上报上位机重新推送 `.bin`。
2. **新固件跑飞如何强制救砖**：
   - **方法 A（串口复位窗口截停，推荐）**：重新上电或由 ESP32 拉低 STM32 `NRST` 释放后，立即以 `115200` 连续每 `30 ms` 发送 `OTA_CMD_HELLO`，即可在上电 `250 ms` 静默握手窗口内截停 Bootloader（进入后 `LED_G` 以 5 Hz 闪烁）并重刷固件。
   - **方法 B（SWD 烧录）**：使用 ST-Link 直接烧录 `*_full.hex` 恢复出厂镜像。

---

## 6. ESP32 端参考实现片段（CRC16 / CRC32 与组帧）

```c
// CRC16-CCITT (FALSE): "123456789" -> 0x29B1
uint16_t ota_crc16(const uint8_t *data, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)data[i] << 8;
        for (int b = 0; b < 8; b++) {
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
        }
    }
    return crc;
}

// IEEE 802.3 CRC32: "123456789" -> 0xCBF43926
uint32_t ota_crc32_update(uint32_t crc, const uint8_t *data, size_t len) {
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc & 1U) ? ((crc >> 1) ^ 0xEDB88320UL) : (crc >> 1);
        }
    }
    return crc;
}
// 完整镜像计算: uint32_t c = 0xFFFFFFFFUL; c = ota_crc32_update(c, buf, n); c ^= 0xFFFFFFFFUL;

// 打包发送一帧 OTA 二进制包
size_t ota_pack_frame(uint8_t *out, uint8_t cmd, uint16_t seq, const void *payload, uint16_t len) {
    out[0] = OTA_SOF0;
    out[1] = OTA_SOF1;
    out[2] = OTA_PROTO_VER;
    out[3] = cmd;
    out[4] = (uint8_t)(seq & 0xFF);
    out[5] = (uint8_t)(seq >> 8);
    out[6] = (uint8_t)(len & 0xFF);
    out[7] = (uint8_t)(len >> 8);
    if (payload && len > 0) {
        memcpy(&out[8], payload, len);
    }
    uint16_t crc = ota_crc16(&out[2], (size_t)(6 + len));
    out[8 + len] = (uint8_t)(crc & 0xFF);
    out[9 + len] = (uint8_t)(crc >> 8);
    return (size_t)(10 + len);
}
```
