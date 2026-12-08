/**
  ******************************************************************************
  * @file    boot_ota.c
  * @brief   Bootloader 二进制分片升级协议（SOF+VER+CMD+SEQ+LEN+PAYLOAD+CRC16）实现
  ******************************************************************************
  */

#include "boot_ota.h"
#include "boot_flash.h"
#include "boot_usb.h"
#include "crc_util.h"
#include "stm32f4xx_hal.h"
#include <string.h>

#define OTA_INTER_BYTE_TIMEOUT_MS   200UL

typedef enum
{
    RX_WAIT_SOF0 = 0,
    RX_WAIT_SOF1,
    RX_WAIT_VER,
    RX_WAIT_CMD,
    RX_WAIT_SEQ0,
    RX_WAIT_SEQ1,
    RX_WAIT_LEN0,
    RX_WAIT_LEN1,
    RX_WAIT_PAYLOAD,
    RX_WAIT_CRC0,
    RX_WAIT_CRC1
} RxParseState_t;

typedef enum
{
    OTA_SESSION_IDLE = 0,
    OTA_SESSION_RECEIVING,
    OTA_SESSION_VERIFIED
} OtaSessionState_t;

typedef struct
{
    /* 帧接收状态 */
    RxParseState_t    rx_state;
    uint32_t          rx_last_byte_ms;
    uint8_t           rx_hdr[6]; /* VER, CMD, SEQ_LO, SEQ_HI, LEN_LO, LEN_HI */
    uint8_t           rx_payload[OTA_MAX_PAYLOAD_SIZE];
    uint16_t          rx_seq;
    uint16_t          rx_len;
    uint16_t          rx_pos;
    uint16_t          rx_crc;

    /* 会话状态 */
    OtaSessionState_t session;
    BootReason_t      enter_reason;
    uint8_t           app_valid;
    uint32_t          cur_app_ver;
    uint8_t           host_connected;
    uint8_t           reboot_requested;

    /* 当前镜像传输上下文 */
    uint32_t          total_size;
    uint32_t          expect_crc32;
    uint32_t          target_fw_ver;
    uint16_t          chunk_size;
    uint32_t          expected_offset;
    uint32_t          last_offset;
    uint16_t          last_len;
    uint8_t           has_last_chunk;

} OtaCtx_t;

static OtaCtx_t s_ota;
static uint8_t  s_tx_frame[OTA_FRAME_OVERHEAD + 64U];
static uint8_t s_reply_cache[OTA_FRAME_OVERHEAD + 64U];
static uint8_t s_request_cache[OTA_MAX_PAYLOAD_SIZE];
static uint16_t s_reply_len, s_request_len, s_request_seq;
static uint8_t s_request_cmd, s_request_valid, s_record_reply;


/* ======================== 底层组帧与发送 ======================== */

static void SendFrame(uint8_t cmd, uint16_t seq, const void *payload, uint16_t len)
{
    if ((uint32_t)len > (sizeof(s_tx_frame) - OTA_FRAME_OVERHEAD))
    {
        return;
    }

    s_tx_frame[0] = OTA_FRAME_SOF0;
    s_tx_frame[1] = OTA_FRAME_SOF1;
    s_tx_frame[2] = OTA_PROTO_VERSION;
    s_tx_frame[3] = cmd;
    s_tx_frame[4] = (uint8_t)(seq & 0xFFU);
    s_tx_frame[5] = (uint8_t)(seq >> 8);
    s_tx_frame[6] = (uint8_t)(len & 0xFFU);
    s_tx_frame[7] = (uint8_t)(len >> 8);

    if ((payload != NULL) && (len > 0U))
    {
        memcpy(&s_tx_frame[8], payload, len);
    }

    uint16_t crc = Crc16_Ccitt(&s_tx_frame[2], (size_t)(6U + len));
    s_tx_frame[8U + len] = (uint8_t)(crc & 0xFFU);
    s_tx_frame[9U + len] = (uint8_t)(crc >> 8);

    uint16_t frame_len = (uint16_t)(OTA_FRAME_OVERHEAD + len);
    if (s_record_reply) { memcpy(s_reply_cache, s_tx_frame, frame_len); s_reply_len = frame_len; }
    BootUsb_Send(s_tx_frame, frame_len);
}

static void SendAck(uint16_t seq, uint8_t orig_cmd, const void *extra, uint16_t extra_len)
{
    uint8_t buf[48];
    if ((sizeof(OtaAckHdr_t) + extra_len) > sizeof(buf))
    {
        return;
    }

    OtaAckHdr_t hdr;
    hdr.orig_cmd = orig_cmd;
    hdr.status   = (uint8_t)OTA_OK;
    memcpy(buf, &hdr, sizeof(hdr));
    if ((extra != NULL) && (extra_len > 0U))
    {
        memcpy(&buf[sizeof(hdr)], extra, extra_len);
    }
    SendFrame((uint8_t)OTA_RSP_ACK, seq, buf, (uint16_t)(sizeof(hdr) + extra_len));
}

static void SendNack(uint16_t seq, uint8_t orig_cmd, OtaErr_t err, uint32_t detail)
{
    OtaNackPayload_t nack;
    nack.orig_cmd = orig_cmd;
    nack.err_code = (uint8_t)err;
    nack.detail   = detail;
    SendFrame((uint8_t)OTA_RSP_NACK, seq, &nack, (uint16_t)sizeof(nack));
}

static void FillInfoPayload(OtaInfoPayload_t *info)
{
    info->bl_version      = OTA_BL_VERSION_U32;
    info->app_base        = APP_FLASH_BASE;
    info->app_max_size    = APP_FLASH_SIZE;
    info->cur_app_version = s_ota.cur_app_ver;
    info->max_chunk_size  = OTA_MAX_CHUNK_SIZE;
    info->enter_reason    = (uint8_t)s_ota.enter_reason;
    info->app_valid       = s_ota.app_valid;
    info->cur_baudrate    = 0UL;
}

/* ======================== 命令分发处理 ======================== */

static void ExecuteValidFrame(uint8_t cmd, uint16_t seq, const uint8_t *payload, uint16_t len, uint32_t now)
{
    (void)now;
    if (((cmd == OTA_CMD_HELLO) || (cmd == OTA_CMD_VERIFY) ||
         (cmd == OTA_CMD_REBOOT) || (cmd == OTA_CMD_ABORT)) && len != 0U) {
        SendNack(seq, cmd, OTA_ERR_BAD_LEN, len);
        return;
    }
    s_ota.host_connected       = 1U;

    switch ((OtaCmd_t)cmd)
    {
    case OTA_CMD_HELLO:
    {
        OtaInfoPayload_t info;
        FillInfoPayload(&info);
        SendAck(seq, cmd, &info, (uint16_t)sizeof(info));
        break;
    }

    case OTA_CMD_BEGIN:
    {
        if (len != (uint16_t)sizeof(OtaBeginReq_t))
        {
            SendNack(seq, cmd, OTA_ERR_BAD_LEN, len);
            break;
        }

        OtaBeginReq_t req;
        memcpy(&req, payload, sizeof(req));

        if ((req.flags != 0U) || (req.total_size < APP_MIN_IMAGE_SIZE) || (req.total_size > APP_MAX_IMAGE_SIZE))
        {
            SendNack(seq, cmd, OTA_ERR_SIZE_RANGE, req.total_size);
            break;
        }

        uint16_t chunk = (req.chunk_size == 0U) ? OTA_MAX_CHUNK_SIZE : req.chunk_size;
        if ((chunk < 16U) || (chunk > OTA_MAX_CHUNK_SIZE) || ((chunk & 0x03U) != 0U))
        {
            SendNack(seq, cmd, OTA_ERR_SIZE_RANGE, chunk);
            break;
        }

        uint32_t erased_bytes = 0UL;
        if (BootFlash_EraseAppForSize(req.total_size, &erased_bytes) == 0U)
        {
            s_ota.session   = OTA_SESSION_IDLE;
            s_ota.app_valid = 0U;
            SendNack(seq, cmd, OTA_ERR_FLASH_ERASE, req.total_size);
            break;
        }

        s_ota.session         = OTA_SESSION_RECEIVING;
        s_ota.app_valid       = 0U;
        s_ota.cur_app_ver     = 0UL;
        s_ota.total_size      = req.total_size;
        s_ota.expect_crc32    = req.image_crc32;
        s_ota.target_fw_ver   = req.fw_version;
        s_ota.chunk_size      = chunk;
        s_ota.expected_offset = 0UL;
        s_ota.last_offset     = 0UL;
        s_ota.last_len        = 0U;
        s_ota.has_last_chunk  = 0U;

        OtaBeginAck_t ack;
        ack.erased_bytes = erased_bytes;
        ack.chunk_size   = chunk;
        ack.reserved     = 0U;
        SendAck(seq, cmd, &ack, (uint16_t)sizeof(ack));
        break;
    }

    case OTA_CMD_DATA:
    {
        if (s_ota.session != OTA_SESSION_RECEIVING)
        {
            SendNack(seq, cmd, OTA_ERR_BAD_STATE, (uint32_t)s_ota.session);
            break;
        }
        if ((len <= OTA_DATA_HDR_SIZE) || (len > (OTA_DATA_HDR_SIZE + s_ota.chunk_size)))
        {
            SendNack(seq, cmd, OTA_ERR_BAD_LEN, len);
            break;
        }

        uint32_t offset = 0UL;
        memcpy(&offset, payload, sizeof(offset));
        uint16_t data_len       = (uint16_t)(len - OTA_DATA_HDR_SIZE);
        const uint8_t *chunk_pt = &payload[OTA_DATA_HDR_SIZE];

        /* 幂等重传判定：允许重发刚写入过的上一片 */
        if ((s_ota.has_last_chunk != 0U) && (offset == s_ota.last_offset) && (data_len == s_ota.last_len))
        {
            if (BootFlash_WriteChunk(offset, chunk_pt, data_len) == 0U)
            {
                SendNack(seq, cmd, OTA_ERR_FLASH_WRITE, offset);
                break;
            }
            OtaDataAck_t ack = { .next_offset = s_ota.expected_offset };
            SendAck(seq, cmd, &ack, (uint16_t)sizeof(ack));
            break;
        }

        /* 顺序与对齐检查 */
        if ((offset != s_ota.expected_offset) || ((offset & 0x03UL) != 0UL) ||
            ((uint32_t)data_len > (s_ota.total_size - offset)))
        {
            SendNack(seq, cmd, OTA_ERR_BAD_OFFSET, s_ota.expected_offset);
            break;
        }

        /* 非末片必须 4 字节对齐，确保后续偏移始终字对齐 */
        uint32_t end_off = offset + (uint32_t)data_len;
        if ((end_off < s_ota.total_size) && ((data_len & 0x03U) != 0U))
        {
            SendNack(seq, cmd, OTA_ERR_BAD_OFFSET, offset);
            break;
        }

        if (BootFlash_WriteChunk(offset, chunk_pt, data_len) == 0U)
        {
            SendNack(seq, cmd, OTA_ERR_FLASH_WRITE, offset);
            break;
        }

        s_ota.last_offset     = offset;
        s_ota.last_len        = data_len;
        s_ota.has_last_chunk  = 1U;
        s_ota.expected_offset = end_off;

        OtaDataAck_t ack = { .next_offset = s_ota.expected_offset };
        SendAck(seq, cmd, &ack, (uint16_t)sizeof(ack));
        break;
    }

    case OTA_CMD_VERIFY:
    {
        if (s_ota.session != OTA_SESSION_RECEIVING)
        {
            SendNack(seq, cmd, OTA_ERR_BAD_STATE, (uint32_t)s_ota.session);
            break;
        }
        if (s_ota.expected_offset != s_ota.total_size)
        {
            SendNack(seq, cmd, OTA_ERR_BAD_OFFSET, s_ota.expected_offset);
            break;
        }
        if (BootApp_IsVectorTableValid(APP_FLASH_BASE) == 0U)
        {
            SendNack(seq, cmd, OTA_ERR_VERIFY_VEC, *(const volatile uint32_t *)APP_FLASH_BASE);
            break;
        }

        uint32_t calc_crc = BootFlash_CalcAppCrc32(s_ota.total_size);
        if (calc_crc != s_ota.expect_crc32)
        {
            SendNack(seq, cmd, OTA_ERR_VERIFY_CRC, calc_crc);
            break;
        }

        AppMeta_t meta;
        memset(&meta, 0, sizeof(meta));
        meta.magic      = APP_META_MAGIC;
        meta.meta_ver   = APP_META_VERSION;
        meta.state      = APP_META_STATE_VALID;
        meta.app_size   = s_ota.total_size;
        meta.app_crc32  = calc_crc;
        meta.fw_version = s_ota.target_fw_ver;
        if (BootFlash_WriteMeta(&meta) == 0U)
        {
            SendNack(seq, cmd, OTA_ERR_META_WRITE, 0UL);
            break;
        }

        s_ota.session     = OTA_SESSION_VERIFIED;
        s_ota.app_valid   = 1U;
        s_ota.cur_app_ver = s_ota.target_fw_ver;

        OtaVerifyAck_t ack;
        ack.calc_crc32 = calc_crc;
        ack.total_size = s_ota.total_size;
        SendAck(seq, cmd, &ack, (uint16_t)sizeof(ack));
        break;
    }

    case OTA_CMD_REBOOT:
    {
        uint32_t ver = 0UL;
        uint8_t has_meta = 0U;
        if (BootFlash_ValidateApp(&ver, &has_meta) == 0U)
        {
            s_ota.app_valid = 0U;
            SendNack(seq, cmd, OTA_ERR_NO_VALID_APP, 0UL);
            break;
        }

        SendAck(seq, cmd, NULL, 0U);
        s_ota.reboot_requested = 1U;
        break;
    }

    case OTA_CMD_ABORT:
        s_ota.session        = OTA_SESSION_IDLE;
        s_ota.has_last_chunk = 0U;
        SendAck(seq, cmd, NULL, 0U);
        break;

    case OTA_CMD_SET_BAUD:
        SendNack(seq, cmd, OTA_ERR_UNKNOWN_CMD, cmd); /* USB has no baud rate. */
        break;

    default:
        SendNack(seq, cmd, OTA_ERR_UNKNOWN_CMD, cmd);
        break;
    }
}

static void HandleValidFrame(uint8_t cmd, uint16_t seq, const uint8_t *payload, uint16_t len, uint32_t now)
{
    if (s_request_valid && seq == s_request_seq) {
        if (cmd == s_request_cmd && len == s_request_len && !memcmp(payload, s_request_cache, len))
            BootUsb_Send(s_reply_cache, s_reply_len);
        else SendNack(seq, cmd, OTA_ERR_BAD_STATE, seq);
        return;
    }
    if (!seq || (s_request_valid && seq < s_request_seq)) {
        SendNack(seq, cmd, OTA_ERR_BAD_STATE, seq);
        return;
    }
    s_request_valid = 1U; s_request_seq = seq; s_request_cmd = cmd; s_request_len = len;
    memcpy(s_request_cache, payload, len); s_reply_len = 0U; s_record_reply = 1U;
    ExecuteValidFrame(cmd, seq, payload, len, now);
    s_record_reply = 0U;
}

/* ======================== 对外接口 ======================== */

void BootOta_Init(BootReason_t enter_reason, uint8_t app_valid, uint32_t cur_app_ver, uint8_t reserved)
{
    memset(&s_ota, 0, sizeof(s_ota));
    s_request_valid = 0U; s_record_reply = 0U;
    s_ota.enter_reason = enter_reason;
    s_ota.app_valid    = app_valid;
    s_ota.cur_app_ver  = cur_app_ver;
    (void)reserved;
}

void BootOta_SendReadyEvent(void)
{
    OtaInfoPayload_t info;
    FillInfoPayload(&info);
    SendFrame((uint8_t)OTA_EVT_READY, 0U, &info, (uint16_t)sizeof(info));
}

void BootOta_Poll(uint32_t now)
{
    if (BootUsb_ConsumeResetEvent()) {
        s_request_valid = 0U;
        s_ota.rx_state = RX_WAIT_SOF0;
        s_ota.host_connected = 0U;
        s_ota.session = OTA_SESSION_IDLE;
        s_ota.has_last_chunk = 0U;
        s_ota.app_valid = BootFlash_ValidateApp(&s_ota.cur_app_ver, NULL);
    }
    /* 帧内字节间隔超时自动复位解析器 */
    if ((s_ota.rx_state != RX_WAIT_SOF0) && ((now - s_ota.rx_last_byte_ms) >= OTA_INTER_BYTE_TIMEOUT_MS))
    {
        s_ota.rx_state = RX_WAIT_SOF0;
    }

    uint8_t b = 0U;
    while (BootUsb_ReadByte(&b) != 0U)
    {
        s_ota.rx_last_byte_ms = now;

        switch (s_ota.rx_state)
        {
        case RX_WAIT_SOF0:
            if (b == OTA_FRAME_SOF0)
            {
                s_ota.rx_state = RX_WAIT_SOF1;
            }
            break;

        case RX_WAIT_SOF1:
            if (b == OTA_FRAME_SOF1)
            {
                s_ota.rx_state = RX_WAIT_VER;
            }
            else if (b != OTA_FRAME_SOF0)
            {
                s_ota.rx_state = RX_WAIT_SOF0;
            }
            break;

        case RX_WAIT_VER:
            if (b == OTA_PROTO_VERSION)
            {
                s_ota.rx_hdr[0] = b;
                s_ota.rx_state  = RX_WAIT_CMD;
            }
            else
            {
                s_ota.rx_state = (b == OTA_FRAME_SOF0) ? RX_WAIT_SOF1 : RX_WAIT_SOF0;
            }
            break;

        case RX_WAIT_CMD:
            s_ota.rx_hdr[1] = b;
            s_ota.rx_state  = RX_WAIT_SEQ0;
            break;

        case RX_WAIT_SEQ0:
            s_ota.rx_hdr[2] = b;
            s_ota.rx_seq    = b;
            s_ota.rx_state  = RX_WAIT_SEQ1;
            break;

        case RX_WAIT_SEQ1:
            s_ota.rx_hdr[3] = b;
            s_ota.rx_seq   |= (uint16_t)((uint16_t)b << 8);
            s_ota.rx_state  = RX_WAIT_LEN0;
            break;

        case RX_WAIT_LEN0:
            s_ota.rx_hdr[4] = b;
            s_ota.rx_len    = b;
            s_ota.rx_state  = RX_WAIT_LEN1;
            break;

        case RX_WAIT_LEN1:
            s_ota.rx_hdr[5] = b;
            s_ota.rx_len   |= (uint16_t)((uint16_t)b << 8);
            if (s_ota.rx_len > OTA_MAX_PAYLOAD_SIZE)
            {
                SendNack(s_ota.rx_seq, s_ota.rx_hdr[1], OTA_ERR_BAD_LEN, s_ota.rx_len);
                s_ota.rx_state = RX_WAIT_SOF0;
            }
            else if (s_ota.rx_len == 0U)
            {
                s_ota.rx_state = RX_WAIT_CRC0;
            }
            else
            {
                s_ota.rx_pos   = 0U;
                s_ota.rx_state = RX_WAIT_PAYLOAD;
            }
            break;

        case RX_WAIT_PAYLOAD:
            s_ota.rx_payload[s_ota.rx_pos++] = b;
            if (s_ota.rx_pos >= s_ota.rx_len)
            {
                s_ota.rx_state = RX_WAIT_CRC0;
            }
            break;

        case RX_WAIT_CRC0:
            s_ota.rx_crc   = b;
            s_ota.rx_state = RX_WAIT_CRC1;
            break;

        case RX_WAIT_CRC1:
        {
            s_ota.rx_crc  |= (uint16_t)((uint16_t)b << 8);
            s_ota.rx_state = RX_WAIT_SOF0;

            /* 计算 VER..PAYLOAD 的流式 CRC16-CCITT */
            uint16_t crc = 0xFFFFU;
            for (uint16_t i = 0U; i < 6U; i++)
            {
                crc ^= (uint16_t)((uint16_t)s_ota.rx_hdr[i] << 8);
                for (uint8_t bit = 0U; bit < 8U; bit++)
                {
                    crc = ((crc & 0x8000U) != 0U) ? (uint16_t)((crc << 1) ^ 0x1021U) : (uint16_t)(crc << 1);
                }
            }
            for (uint16_t i = 0U; i < s_ota.rx_len; i++)
            {
                crc ^= (uint16_t)((uint16_t)s_ota.rx_payload[i] << 8);
                for (uint8_t bit = 0U; bit < 8U; bit++)
                {
                    crc = ((crc & 0x8000U) != 0U) ? (uint16_t)((crc << 1) ^ 0x1021U) : (uint16_t)(crc << 1);
                }
            }

            if (crc != s_ota.rx_crc)
            {
                SendNack(s_ota.rx_seq, s_ota.rx_hdr[1], OTA_ERR_CRC, crc);
            }
            else
            {
                HandleValidFrame(s_ota.rx_hdr[1], s_ota.rx_seq, s_ota.rx_payload, s_ota.rx_len, now);
            }
            break;
        }

        default:
            s_ota.rx_state = RX_WAIT_SOF0;
            break;
        }
    }
}

uint8_t BootOta_IsHostConnected(void)
{
    return s_ota.host_connected;
}

uint8_t BootOta_IsReceiving(void)
{
    return (s_ota.session == OTA_SESSION_RECEIVING) ? 1U : 0U;
}

uint8_t BootOta_IsRebootRequested(void)
{
    return s_ota.reboot_requested;
}
