/**
  ******************************************************************************
  * @file    ota_proto.h
  * @brief   Bootloader 二进制分片升级协议定义（ESP32 <-> STM32 USART2）
  *
  * 帧格式（全小端 Little-Endian）:
  * +------+------+-----+-----+--------+--------+---------+--------+
  * | SOF0 | SOF1 | VER | CMD | SEQ_LO | SEQ_HI | LEN_LO  | LEN_HI |
  * | 0xAA | 0x55 | 0x01| u8  |      u16        |       u16        |
  * +------+------+-----+-----+--------+--------+---------+--------+
  * |                    PAYLOAD (0 .. 520 B)                      |
  * +-------------------------------------------+--------+---------+
  * |                                           | CRC_LO | CRC_HI  |
  * +-------------------------------------------+--------+---------+
  * CRC16 = CRC16-CCITT-FALSE(VER .. PAYLOAD 末尾)，不含 SOF0/SOF1 与 CRC 本身。
  ******************************************************************************
  */

#ifndef __OTA_PROTO_H
#define __OTA_PROTO_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* ======================== 1. 帧常量与 Bootloader 版本 ======================== */

#define OTA_FRAME_SOF0              0xAAU
#define OTA_FRAME_SOF1              0x55U
#define OTA_PROTO_VERSION           0x01U

#define OTA_BL_VER_MAJOR            1U
#define OTA_BL_VER_MINOR            0U
#define OTA_BL_VER_PATCH            0U
#define OTA_BL_VERSION_U32          (((uint32_t)OTA_BL_VER_MAJOR << 16) | \
                                     ((uint32_t)OTA_BL_VER_MINOR << 8)  | \
                                     ((uint32_t)OTA_BL_VER_PATCH))

#define OTA_MAX_CHUNK_SIZE          512U    /* 单片固件净荷最大字节数 */
#define OTA_DATA_HDR_SIZE           4U      /* DATA 命令中 offset(u32) 头部长度 */
#define OTA_MAX_PAYLOAD_SIZE        (OTA_DATA_HDR_SIZE + OTA_MAX_CHUNK_SIZE) /* 516 B */
#define OTA_FRAME_OVERHEAD          10U     /* 2(SOF)+1(VER)+1(CMD)+2(SEQ)+2(LEN)+2(CRC16) */

/* ======================== 2. 命令字与应答码 ======================== */

typedef enum
{
    /* Host (ESP32) -> Bootloader (STM32) */
    OTA_CMD_HELLO       = 0x01U, /* 握手与查询 Bootloader / 分区 / 当前 App 信息 */
    OTA_CMD_BEGIN       = 0x02U, /* 启动 OTA：声明镜像大小/CRC32/版本并按需擦除 Flash */
    OTA_CMD_DATA        = 0x03U, /* 写入固件分片：offset(u32) + data[1..512] */
    OTA_CMD_VERIFY      = 0x04U, /* 全镜像 CRC32 与向量表校验，通过后写入 Meta 标记有效 */
    OTA_CMD_REBOOT      = 0x05U, /* 退出 Bootloader 并复位启动新 App */
    OTA_CMD_ABORT       = 0x06U, /* 中止当前 OTA 会话，留在 Bootloader 待命 */
    OTA_CMD_SET_BAUD    = 0x07U, /* 临时切换升级波特率（115200/230400/460800/921600） */

    /* Bootloader (STM32) -> Host (ESP32) */
    OTA_EVT_READY       = 0x80U, /* Bootloader 就绪主动广播通知 */
    OTA_RSP_ACK         = 0x81U, /* 命令成功应答 */
    OTA_RSP_NACK        = 0x82U  /* 命令失败应答（含错误码与详情） */
} OtaCmd_t;

typedef enum
{
    OTA_OK                  = 0x00U,
    OTA_ERR_CRC             = 0x01U, /* 帧 CRC16 校验错误 */
    OTA_ERR_UNKNOWN_CMD     = 0x02U, /* 不支持的命令码 */
    OTA_ERR_BAD_LEN         = 0x03U, /* 载荷长度与命令定义不符 */
    OTA_ERR_BAD_STATE       = 0x04U, /* 当前会话状态不允许该命令 */
    OTA_ERR_SIZE_RANGE      = 0x05U, /* 固件大小超出 [512, 448KB] 或分片大小非法 */
    OTA_ERR_BAD_OFFSET      = 0x06U, /* 分片偏移不对齐、越界或不连续 */
    OTA_ERR_FLASH_ERASE     = 0x07U, /* Flash 扇区擦除失败 */
    OTA_ERR_FLASH_WRITE     = 0x08U, /* Flash 写入或回读比对失败 */
    OTA_ERR_VERIFY_CRC      = 0x09U, /* 全镜像 CRC32 校验不匹配 */
    OTA_ERR_VERIFY_VEC      = 0x0AU, /* App 向量表 MSP 或 Reset_Handler 非法 */
    OTA_ERR_META_WRITE      = 0x0BU, /* Sector 3 元数据写入失败 */
    OTA_ERR_BAD_BAUD        = 0x0CU, /* 不支持的波特率 */
    OTA_ERR_NO_VALID_APP    = 0x0DU  /* 当前无有效 App，拒绝 REBOOT 跳转 */
} OtaErr_t;

/* ======================== 3. 载荷结构定义（全小端打包） ======================== */

/* OTA_EVT_READY (0x80) 与 OTA_CMD_HELLO 应答体 (24 B) */
typedef struct __attribute__((packed))
{
    uint32_t bl_version;        /* Bootloader 版本 0x00MMNNPP */
    uint32_t app_base;          /* App 起始地址 0x08010000 */
    uint32_t app_max_size;      /* App 最大可用字节数 0x00070000 (448 KB) */
    uint32_t cur_app_version;   /* 当前 Meta 中的 App 版本号（无效时为 0） */
    uint16_t max_chunk_size;    /* 最大支持单包分片长度 (512) */
    uint8_t  enter_reason;      /* BootReason_t */
    uint8_t  app_valid;         /* 1=当前存在可运行 App, 0=无有效 App */
    uint32_t cur_baudrate;      /* USB 固定为 0；保留二进制字段布局 */
} OtaInfoPayload_t;

/* OTA_CMD_BEGIN (0x02) 请求载荷 (16 B) */
typedef struct __attribute__((packed))
{
    uint32_t total_size;        /* App .bin 总字节数 */
    uint32_t image_crc32;       /* 整个 .bin 的标准 IEEE CRC32 */
    uint32_t fw_version;        /* 目标固件版本号 0x00MMNNPP */
    uint16_t chunk_size;        /* 本次升级使用的分片大小 (16..512, 须为 4 的倍数) */
    uint16_t flags;             /* 预留标志，填 0 */
} OtaBeginReq_t;

/* OTA_CMD_BEGIN 成功时的 ACK 附加载荷 (8 B) */
typedef struct __attribute__((packed))
{
    uint32_t erased_bytes;      /* 实际已擦除 Flash 字节数 */
    uint16_t chunk_size;        /* 协商确认的分片大小 */
    uint16_t reserved;
} OtaBeginAck_t;

/* OTA_CMD_DATA (0x03) 成功时的 ACK 附加载荷 (4 B) */
typedef struct __attribute__((packed))
{
    uint32_t next_offset;       /* 期望接收的下一个字节偏移 */
} OtaDataAck_t;

/* OTA_CMD_VERIFY (0x04) 成功时的 ACK 附加载荷 (8 B) */
typedef struct __attribute__((packed))
{
    uint32_t calc_crc32;        /* Bootloader 实测全镜像 CRC32 */
    uint32_t total_size;        /* 已校验总字节数 */
} OtaVerifyAck_t;

/* OTA_CMD_SET_BAUD (0x07) 请求载荷 (4 B) */
typedef struct __attribute__((packed))
{
    uint32_t baudrate;          /* 历史串口字段；USB 固件拒绝 SET_BAUD */
} OtaSetBaudReq_t;

/* OTA_RSP_ACK (0x81) 通用头部 (2 B)，后接对应命令的可选附加载荷 */
typedef struct __attribute__((packed))
{
    uint8_t orig_cmd;           /* 对应的请求命令码 */
    uint8_t status;             /* 固定为 OTA_OK (0x00) */
} OtaAckHdr_t;

/* OTA_RSP_NACK (0x82) 固定载荷 (6 B) */
typedef struct __attribute__((packed))
{
    uint8_t  orig_cmd;          /* 对应的请求命令码（帧级 CRC 错时为 0） */
    uint8_t  err_code;          /* OtaErr_t */
    uint32_t detail;            /* 附加诊断值（如期望的 next_offset 或实测 CRC32） */
} OtaNackPayload_t;

#ifdef __cplusplus
}
#endif

#endif /* __OTA_PROTO_H */
