#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* ==================== 文本协议 v2.1.0 常量与数据结构 ==================== */

/** 文本协议帧单行最大 PAYLOAD 长度 */
#define STM32_TEXT_MAX_PAYLOAD_LEN      191U

/** 完整文本帧缓冲区建议长度：'$'(1) + PAYLOAD(191) + '*'(1) + CS(2) + "\r\n"(2) + '\0'(1) */
#define STM32_TEXT_MAX_FRAME_LEN        200U

/** BLE 断连强制注入的两条标准停止帧（字节级预验证） */
#define STM32_FRAME_HOLD_STOP           "$CMD,0,HOLD=STOP*50\r\n"
#define STM32_FRAME_Z_HOLD_STOP         "$CMD,0,Z_HOLD=STOP*55\r\n"

/** 上行文本帧类型（STM32 -> ESP32） */
typedef enum {
    STM32_MSG_UNKNOWN = 0,
    STM32_MSG_ACK,
    STM32_MSG_NAK,
    STM32_MSG_TEL,
    STM32_MSG_EVT,
} stm32_msg_type_t;

/** $NAK 错误码（1..5） */
typedef enum {
    STM32_NAK_ERR_NONE        = 0,
    STM32_NAK_ERR_BAD_CS      = 1,
    STM32_NAK_ERR_UNKNOWN_CMD = 2,
    STM32_NAK_ERR_BAD_ARG     = 3,
    STM32_NAK_ERR_BUSY        = 4,
    STM32_NAK_ERR_REJECTED    = 5,
} stm32_nak_err_t;

typedef struct {
    uint32_t seq;
    char cmd[32];
    char extra[160];
} stm32_ack_msg_t;

typedef struct {
    uint32_t seq;
    char cmd[32];
    stm32_nak_err_t err_code;
    char reason[96];
} stm32_nak_msg_t;

/** $TEL 周期状态遥测结构体（v2.1.0，14 字段，无 LX/LY 硬限位） */
typedef struct {
    float x;
    float y;
    float vx;
    float vy;
    float spd;
    uint16_t rpm;
    uint8_t en;
    uint8_t org;
    uint8_t xh;
    uint8_t yh;
    char state[24];
    uint8_t shape;
    float zt;
    char zs[12];
    int64_t rx_time_ms;
    bool valid;
} stm32_telemetry_t;

typedef struct {
    char event_code[32];
    char detail[160];
} stm32_evt_msg_t;

typedef struct {
    stm32_msg_type_t type;
    union {
        stm32_ack_msg_t ack;
        stm32_nak_msg_t nak;
        stm32_telemetry_t tel;
        stm32_evt_msg_t evt;
    } data;
} stm32_text_msg_t;

/* ==================== 二进制 OTA v1 协议常量与结构体 ==================== */

#define OTA_SOF0                        0xAAU
#define OTA_SOF1                        0x55U
#define OTA_PROTO_VER                   0x01U

#define OTA_MAX_CHUNK_SIZE              512U
#define OTA_MIN_CHUNK_SIZE              16U
#define OTA_MAX_PAYLOAD_LEN             (4U + OTA_MAX_CHUNK_SIZE) /**< 516 B */
#define OTA_FRAME_OVERHEAD              10U                       /**< SOF(2)+VER(1)+CMD(1)+SEQ(2)+LEN(2)+CRC(2) */
#define OTA_MAX_FRAME_LEN               (OTA_FRAME_OVERHEAD + OTA_MAX_PAYLOAD_LEN) /**< 526 B */

#define OTA_APP_BASE_ADDR               0x08010000UL
#define OTA_APP_END_ADDR                0x080FFFFFUL
#define OTA_BL_BASE_ADDR                0x08000000UL
#define OTA_SRAM_MIN_ADDR               0x20000000UL
#define OTA_SRAM_MAX_ADDR               0x20020000UL
#define OTA_APP_MIN_SIZE                512U
#define OTA_APP_MAX_SIZE                983040U /**< 960 KB */
#define OTA_FRAME_BYTE_TIMEOUT_MS       200U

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
    OTA_ERR_CRC          = 0x01,
    OTA_ERR_UNKNOWN_CMD  = 0x02,
    OTA_ERR_BAD_LEN      = 0x03,
    OTA_ERR_BAD_STATE    = 0x04,
    OTA_ERR_SIZE_RANGE   = 0x05,
    OTA_ERR_BAD_OFFSET   = 0x06,
    OTA_ERR_FLASH_ERASE  = 0x07,
    OTA_ERR_FLASH_WRITE  = 0x08,
    OTA_ERR_VERIFY_CRC   = 0x09,
    OTA_ERR_VERIFY_VEC   = 0x0A,
    OTA_ERR_META_WRITE   = 0x0B,
    OTA_ERR_BAD_BAUD     = 0x0C,
    OTA_ERR_NO_VALID_APP = 0x0D,
} ota_err_t;

typedef enum {
    BOOT_REASON_NONE        = 0,
    BOOT_REASON_APP_CMD     = 1,
    BOOT_REASON_RESERVED    = 2,
    BOOT_REASON_APP_INVALID = 3,
    BOOT_REASON_HOST_SYNC   = 4,
} boot_reason_t;

typedef struct __attribute__((packed)) {
    uint32_t bl_version;
    uint32_t app_base;
    uint32_t app_max_size;
    uint32_t cur_app_version;
    uint16_t max_chunk_size;
    uint8_t  enter_reason;
    uint8_t  app_valid;
    uint32_t cur_baudrate;
} ota_info_payload_t;

typedef struct __attribute__((packed)) {
    uint32_t total_size;
    uint32_t image_crc32;
    uint32_t fw_version;
    uint16_t chunk_size;
    uint16_t flags;
} ota_begin_req_t;

typedef struct __attribute__((packed)) {
    uint32_t erased_bytes;
    uint16_t chunk_size;
    uint16_t reserved;
} ota_begin_ack_t;

typedef struct __attribute__((packed)) {
    uint32_t next_offset;
} ota_data_ack_t;

typedef struct __attribute__((packed)) {
    uint32_t calc_crc32;
    uint32_t total_size;
} ota_verify_ack_t;

typedef struct __attribute__((packed)) {
    uint32_t baudrate;
} ota_set_baud_req_t;

typedef struct __attribute__((packed)) {
    uint8_t orig_cmd;
    uint8_t status;
} ota_ack_hdr_t;

typedef struct __attribute__((packed)) {
    uint8_t  orig_cmd;
    uint8_t  err_code;
    uint32_t detail;
} ota_nack_payload_t;

_Static_assert(sizeof(ota_info_payload_t) == 24, "ota_info_payload_t 必须为 24 字节");
_Static_assert(sizeof(ota_begin_req_t)    == 16, "ota_begin_req_t 必须为 16 字节");
_Static_assert(sizeof(ota_begin_ack_t)    == 8,  "ota_begin_ack_t 必须为 8 字节");
_Static_assert(sizeof(ota_data_ack_t)     == 4,  "ota_data_ack_t 必须为 4 字节");
_Static_assert(sizeof(ota_verify_ack_t)   == 8,  "ota_verify_ack_t 必须为 8 字节");
_Static_assert(sizeof(ota_set_baud_req_t) == 4,  "ota_set_baud_req_t 必须为 4 字节");
_Static_assert(sizeof(ota_ack_hdr_t)      == 2,  "ota_ack_hdr_t 必须为 2 字节");
_Static_assert(sizeof(ota_nack_payload_t) == 6,  "ota_nack_payload_t 必须为 6 字节");

typedef struct {
    uint8_t  ver;
    uint8_t  cmd;
    uint16_t seq;
    uint16_t len;
    uint8_t  payload[OTA_MAX_PAYLOAD_LEN];
} ota_frame_t;

typedef enum {
    OTA_PARSE_WAIT_SOF0 = 0,
    OTA_PARSE_WAIT_SOF1,
    OTA_PARSE_WAIT_VER,
    OTA_PARSE_WAIT_CMD,
    OTA_PARSE_WAIT_SEQ_L,
    OTA_PARSE_WAIT_SEQ_H,
    OTA_PARSE_WAIT_LEN_L,
    OTA_PARSE_WAIT_LEN_H,
    OTA_PARSE_WAIT_PAYLOAD,
    OTA_PARSE_WAIT_CRC_L,
    OTA_PARSE_WAIT_CRC_H,
} ota_parse_state_t;

typedef struct {
    ota_parse_state_t state;
    uint8_t  raw_hdr[6];
    uint8_t  cmd;
    uint16_t seq;
    uint16_t len;
    uint16_t payload_pos;
    uint8_t  payload[OTA_MAX_PAYLOAD_LEN];
    uint16_t rx_crc;
    int64_t  last_byte_ms;
    uint32_t crc_err_count;
} ota_frame_parser_t;

/* ==================== 文本协议接口 ==================== */

uint8_t proto_text_calc_xor(const char *payload, size_t len);
size_t  proto_text_pack_frame(char *out, size_t out_size, const char *payload);
size_t  proto_text_pack_cmd(char *out, size_t out_size, uint32_t seq, const char *op_and_args);

/**
 * @brief 校验一条以 '$' 开头的完整文本帧（支持末尾带或不带 \r\n），并可选提取 PAYLOAD
 * @return true 格式与 XOR 校验均通过
 */
bool proto_text_verify_frame(const char *line, char *out_payload, size_t out_payload_size);

/** 判断已提取的 PAYLOAD 是否为急停指令（ESTOP 或 CMD,<seq>,ESTOP） */
bool proto_text_is_estop_payload(const char *payload);

/** 解析一行 STM32 上行文本帧（$ACK / $NAK / $TEL / $EVT）并校验 XOR */
bool proto_text_parse_line(const char *line, int64_t rx_time_ms, stm32_text_msg_t *out_msg);

const char *proto_nak_err_to_str(stm32_nak_err_t err);

/* ==================== 二进制 OTA 校验与帧解析接口 ==================== */

/** CRC16-CCITT-FALSE（初值 0xFFFF，多项式 0x1021，"123456789" -> 0x29B1） */
uint16_t ota_crc16(const uint8_t *data, size_t len);

/** IEEE 802.3 CRC32（反射多项式 0xEDB88320，"123456789" -> 0xCBF43926） */
uint32_t ota_crc32_update(uint32_t crc, const uint8_t *data, size_t len);
uint32_t ota_crc32_calc(const uint8_t *data, size_t len);

/** 打包一帧 OTA v1 二进制帧（返回总字节数 10 + len，失败返回 0） */
size_t ota_pack_frame(uint8_t *out, uint8_t cmd, uint16_t seq, const void *payload, uint16_t len);

/** 初始化/完全复位流式解析器（含清零 crc_err_count） */
void ota_parser_reset(ota_frame_parser_t *parser);

/** 逐字节喂入二进制流，200 ms 字节间隔超时自动复位，校验通过返回 true */
bool ota_parser_feed(ota_frame_parser_t *parser, uint8_t byte, int64_t now_ms, ota_frame_t *out_frame);

/** 判断波特率是否为支持的 OTA 波特率（115200/230400/460800/921600） */
bool ota_is_valid_baudrate(uint32_t baudrate);

/** STM32F407 纯 App 镜像前置防呆校验（大小、HEX/ELF/Boot 拦截、MSP & Thumb Reset_Handler） */
bool ota_validate_stm32_image_header(const uint8_t *hdr, size_t hdr_len, uint32_t total_size,
                                     uint32_t *out_msp, uint32_t *out_reset,
                                     char *err_buf, size_t err_buf_size);

const char *ota_cmd_to_str(uint8_t cmd);
const char *ota_err_to_str(uint8_t err);
const char *ota_boot_reason_to_str(uint8_t reason);

/**
 * @brief 启动期全量标准测试向量自检（覆盖文档第 6 节全部文本与二进制校验向量）
 */
bool protocol_crc_self_test(void);

#ifdef __cplusplus
}
#endif
