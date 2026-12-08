#include "protocol_crc.h"

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ==================== 内部辅助函数 ==================== */

static int hex_nibble(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'A' && c <= 'F') {
        return 10 + (c - 'A');
    }
    if (c >= 'a' && c <= 'f') {
        return 10 + (c - 'a');
    }
    return -1;
}

static bool parse_u32_decimal(const char *s, uint32_t *out)
{
    if (s == NULL || *s == '\0' || out == NULL) {
        return false;
    }
    char *end = NULL;
    unsigned long val = strtoul(s, &end, 10);
    if (end == s || *end != '\0') {
        return false;
    }
    *out = (uint32_t)val;
    return true;
}

static bool parse_float_str(const char *s, float *out)
{
    if (s == NULL || *s == '\0' || out == NULL) {
        return false;
    }
    char *end = NULL;
    float val = strtof(s, &end);
    if (end == s || *end != '\0') {
        return false;
    }
    *out = val;
    return true;
}

static uint32_t read_u32_le(const uint8_t *p)
{
    return ((uint32_t)p[0]) |
           ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void copy_str_safe(char *dst, size_t dst_size, const char *src, size_t src_len)
{
    if (dst == NULL || dst_size == 0) {
        return;
    }
    size_t n = (src_len < dst_size - 1U) ? src_len : (dst_size - 1U);
    if (n > 0 && src != NULL) {
        memcpy(dst, src, n);
    }
    dst[n] = '\0';
}

/* ==================== 文本协议 v2.1.0 实现 ==================== */

uint8_t proto_text_calc_xor(const char *payload, size_t len)
{
    uint8_t cs = 0;
    if (payload == NULL) {
        return 0;
    }
    for (size_t i = 0; i < len; i++) {
        cs ^= (uint8_t)payload[i];
    }
    return cs;
}

size_t proto_text_pack_frame(char *out, size_t out_size, const char *payload)
{
    if (out == NULL || payload == NULL) {
        return 0;
    }
    size_t plen = strlen(payload);
    if (plen == 0 || plen > STM32_TEXT_MAX_PAYLOAD_LEN) {
        return 0;
    }
    /* PAYLOAD 严禁含 '$' / '*' / '\r' / '\n' */
    for (size_t i = 0; i < plen; i++) {
        char c = payload[i];
        if (c == '$' || c == '*' || c == '\r' || c == '\n') {
            return 0;
        }
    }
    size_t total = plen + 6U; /* '$' + payload + '*' + 2Hex + "\r\n" */
    if (out_size <= total) {
        return 0;
    }

    uint8_t cs = proto_text_calc_xor(payload, plen);
    int written = snprintf(out, out_size, "$%s*%02X\r\n", payload, (unsigned)cs);
    if (written < 0 || (size_t)written != total) {
        return 0;
    }
    return (size_t)written;
}

size_t proto_text_pack_cmd(char *out, size_t out_size, uint32_t seq, const char *op_and_args)
{
    if (out == NULL || op_and_args == NULL || op_and_args[0] == '\0') {
        return 0;
    }
    char payload[STM32_TEXT_MAX_PAYLOAD_LEN + 1];
    int n = snprintf(payload, sizeof(payload), "CMD,%lu,%s",
                     (unsigned long)seq, op_and_args);
    if (n <= 0 || (size_t)n > STM32_TEXT_MAX_PAYLOAD_LEN) {
        return 0;
    }
    return proto_text_pack_frame(out, out_size, payload);
}

bool proto_text_verify_frame(const char *line, char *out_payload, size_t out_payload_size)
{
    if (line == NULL || line[0] != '$') {
        return false;
    }
    size_t len = strlen(line);
    while (len > 0 && (line[len - 1U] == '\r' || line[len - 1U] == '\n')) {
        len--;
    }
    if (len < 5U) {
        return false;
    }

    const char *star = NULL;
    for (size_t i = len; i > 0; i--) {
        if (line[i - 1U] == '*') {
            star = &line[i - 1U];
            break;
        }
    }
    if (star == NULL) {
        return false;
    }

    size_t cs_len = (size_t)((line + len) - (star + 1));
    if (cs_len != 2U) {
        return false;
    }

    int hi = hex_nibble(star[1]);
    int lo = hex_nibble(star[2]);
    if (hi < 0 || lo < 0) {
        return false;
    }
    uint8_t rx_cs = (uint8_t)((hi << 4) | lo);

    const char *payload_ptr = line + 1;
    size_t payload_len = (size_t)(star - payload_ptr);
    if (payload_len == 0 || payload_len > STM32_TEXT_MAX_PAYLOAD_LEN) {
        return false;
    }

    uint8_t calc_cs = proto_text_calc_xor(payload_ptr, payload_len);
    if (calc_cs != rx_cs) {
        return false;
    }

    if (out_payload != NULL && out_payload_size > 0) {
        copy_str_safe(out_payload, out_payload_size, payload_ptr, payload_len);
    }
    return true;
}

bool proto_text_is_estop_payload(const char *payload)
{
    if (payload == NULL) {
        return false;
    }
    if (strcmp(payload, "ESTOP") == 0) {
        return true;
    }
    if (strncmp(payload, "CMD,", 4) == 0) {
        const char *c2 = strchr(payload + 4, ',');
        if (c2 != NULL && strcmp(c2 + 1, "ESTOP") == 0) {
            return true;
        }
    }
    return false;
}

static bool parse_ack_payload(const char *p, stm32_ack_msg_t *ack)
{
    memset(ack, 0, sizeof(*ack));
    const char *c1 = strchr(p, ',');
    if (c1 == NULL) {
        return false;
    }
    char seq_buf[16];
    copy_str_safe(seq_buf, sizeof(seq_buf), p, (size_t)(c1 - p));
    if (!parse_u32_decimal(seq_buf, &ack->seq)) {
        return false;
    }

    const char *cmd_start = c1 + 1;
    const char *c2 = strchr(cmd_start, ',');
    if (c2 == NULL) {
        if (*cmd_start == '\0') {
            return false;
        }
        copy_str_safe(ack->cmd, sizeof(ack->cmd), cmd_start, strlen(cmd_start));
        return true;
    }
    copy_str_safe(ack->cmd, sizeof(ack->cmd), cmd_start, (size_t)(c2 - cmd_start));
    copy_str_safe(ack->extra, sizeof(ack->extra), c2 + 1, strlen(c2 + 1));
    return ack->cmd[0] != '\0';
}

static bool parse_nak_payload(const char *p, stm32_nak_msg_t *nak)
{
    memset(nak, 0, sizeof(*nak));
    const char *c1 = strchr(p, ',');
    if (c1 == NULL) {
        return false;
    }
    char seq_buf[16];
    copy_str_safe(seq_buf, sizeof(seq_buf), p, (size_t)(c1 - p));
    if (!parse_u32_decimal(seq_buf, &nak->seq)) {
        return false;
    }

    const char *cmd_start = c1 + 1;
    const char *c2 = strchr(cmd_start, ',');
    if (c2 == NULL) {
        return false;
    }
    copy_str_safe(nak->cmd, sizeof(nak->cmd), cmd_start, (size_t)(c2 - cmd_start));

    const char *err_start = c2 + 1;
    const char *c3 = strchr(err_start, ',');
    char err_buf[16];
    uint32_t err_num = 0;
    if (c3 == NULL) {
        copy_str_safe(err_buf, sizeof(err_buf), err_start, strlen(err_start));
    } else {
        copy_str_safe(err_buf, sizeof(err_buf), err_start, (size_t)(c3 - err_start));
        copy_str_safe(nak->reason, sizeof(nak->reason), c3 + 1, strlen(c3 + 1));
    }
    if (!parse_u32_decimal(err_buf, &err_num)) {
        return false;
    }
    nak->err_code = (stm32_nak_err_t)err_num;
    return true;
}

static bool parse_tel_payload(const char *p, int64_t rx_time_ms, stm32_telemetry_t *tel)
{
    memset(tel, 0, sizeof(*tel));
    tel->rx_time_ms = rx_time_ms;

    int parsed_fields = 0;
    const char *cur = p;
    while (cur != NULL && *cur != '\0') {
        const char *comma = strchr(cur, ',');
        size_t tok_len = (comma != NULL) ? (size_t)(comma - cur) : strlen(cur);

        char tok[48];
        copy_str_safe(tok, sizeof(tok), cur, tok_len);

        char *eq = strchr(tok, '=');
        if (eq != NULL) {
            *eq = '\0';
            const char *k = tok;
            const char *v = eq + 1;
            uint32_t uval = 0;
            float fval = 0.0f;

            if (strcmp(k, "X") == 0 && parse_float_str(v, &fval)) {
                tel->x = fval;
                parsed_fields++;
            } else if (strcmp(k, "Y") == 0 && parse_float_str(v, &fval)) {
                tel->y = fval;
                parsed_fields++;
            } else if (strcmp(k, "VX") == 0 && parse_float_str(v, &fval)) {
                tel->vx = fval;
                parsed_fields++;
            } else if (strcmp(k, "VY") == 0 && parse_float_str(v, &fval)) {
                tel->vy = fval;
                parsed_fields++;
            } else if (strcmp(k, "SPD") == 0 && parse_float_str(v, &fval)) {
                tel->spd = fval;
                parsed_fields++;
            } else if (strcmp(k, "RPM") == 0 && parse_u32_decimal(v, &uval)) {
                tel->rpm = (uint16_t)uval;
                parsed_fields++;
            } else if (strcmp(k, "EN") == 0 && parse_u32_decimal(v, &uval)) {
                tel->en = (uint8_t)uval;
                parsed_fields++;
            } else if (strcmp(k, "ORG") == 0 && parse_u32_decimal(v, &uval)) {
                tel->org = (uint8_t)uval;
                parsed_fields++;
            } else if (strcmp(k, "XH") == 0 && parse_u32_decimal(v, &uval)) {
                tel->xh = (uint8_t)uval;
                parsed_fields++;
            } else if (strcmp(k, "YH") == 0 && parse_u32_decimal(v, &uval)) {
                tel->yh = (uint8_t)uval;
                parsed_fields++;
            } else if (strcmp(k, "STATE") == 0) {
                copy_str_safe(tel->state, sizeof(tel->state), v, strlen(v));
                parsed_fields++;
            } else if (strcmp(k, "SHAPE") == 0 && parse_u32_decimal(v, &uval)) {
                tel->shape = (uint8_t)uval;
                parsed_fields++;
            } else if (strcmp(k, "ZT") == 0 && parse_float_str(v, &fval)) {
                tel->zt = fval;
                parsed_fields++;
            } else if (strcmp(k, "ZS") == 0) {
                copy_str_safe(tel->zs, sizeof(tel->zs), v, strlen(v));
                parsed_fields++;
            }
        }
        cur = (comma != NULL) ? (comma + 1) : NULL;
    }

    tel->valid = (parsed_fields >= 4);
    return tel->valid;
}

static bool parse_evt_payload(const char *p, stm32_evt_msg_t *evt)
{
    memset(evt, 0, sizeof(*evt));
    if (*p == '\0') {
        return false;
    }
    const char *comma = strchr(p, ',');
    if (comma == NULL) {
        copy_str_safe(evt->event_code, sizeof(evt->event_code), p, strlen(p));
        return true;
    }
    copy_str_safe(evt->event_code, sizeof(evt->event_code), p, (size_t)(comma - p));
    copy_str_safe(evt->detail, sizeof(evt->detail), comma + 1, strlen(comma + 1));
    return evt->event_code[0] != '\0';
}

bool proto_text_parse_line(const char *line, int64_t rx_time_ms, stm32_text_msg_t *out_msg)
{
    if (out_msg == NULL) {
        return false;
    }
    char payload[STM32_TEXT_MAX_PAYLOAD_LEN + 1];
    if (!proto_text_verify_frame(line, payload, sizeof(payload))) {
        return false;
    }

    memset(out_msg, 0, sizeof(*out_msg));
    if (strncmp(payload, "ACK,", 4) == 0) {
        out_msg->type = STM32_MSG_ACK;
        return parse_ack_payload(payload + 4, &out_msg->data.ack);
    }
    if (strncmp(payload, "NAK,", 4) == 0) {
        out_msg->type = STM32_MSG_NAK;
        return parse_nak_payload(payload + 4, &out_msg->data.nak);
    }
    if (strncmp(payload, "TEL,", 4) == 0) {
        out_msg->type = STM32_MSG_TEL;
        return parse_tel_payload(payload + 4, rx_time_ms, &out_msg->data.tel);
    }
    if (strncmp(payload, "EVT,", 4) == 0) {
        out_msg->type = STM32_MSG_EVT;
        return parse_evt_payload(payload + 4, &out_msg->data.evt);
    }
    return false;
}

const char *proto_nak_err_to_str(stm32_nak_err_t err)
{
    switch (err) {
    case STM32_NAK_ERR_NONE:        return "NONE";
    case STM32_NAK_ERR_BAD_CS:      return "BAD_CS";
    case STM32_NAK_ERR_UNKNOWN_CMD: return "UNKNOWN_CMD";
    case STM32_NAK_ERR_BAD_ARG:     return "BAD_ARG";
    case STM32_NAK_ERR_BUSY:        return "BUSY";
    case STM32_NAK_ERR_REJECTED:    return "REJECTED";
    default:                        return "UNKNOWN";
    }
}

/* ==================== 二进制 OTA v1 校验与解析实现 ==================== */

uint16_t ota_crc16(const uint8_t *data, size_t len)
{
    uint16_t crc = 0xFFFFU;
    if (data == NULL) {
        return crc;
    }
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint16_t)((uint16_t)data[i] << 8);
        for (int b = 0; b < 8; b++) {
            if ((crc & 0x8000U) != 0U) {
                crc = (uint16_t)((crc << 1) ^ 0x1021U);
            } else {
                crc = (uint16_t)(crc << 1);
            }
        }
    }
    return crc;
}

uint32_t ota_crc32_update(uint32_t crc, const uint8_t *data, size_t len)
{
    if (data == NULL) {
        return crc;
    }
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint32_t)data[i];
        for (int b = 0; b < 8; b++) {
            if ((crc & 1UL) != 0UL) {
                crc = (crc >> 1) ^ 0xEDB88320UL;
            } else {
                crc >>= 1;
            }
        }
    }
    return crc;
}

uint32_t ota_crc32_calc(const uint8_t *data, size_t len)
{
    return ota_crc32_update(0xFFFFFFFFUL, data, len) ^ 0xFFFFFFFFUL;
}

size_t ota_pack_frame(uint8_t *out, uint8_t cmd, uint16_t seq, const void *payload, uint16_t len)
{
    if (out == NULL || len > OTA_MAX_PAYLOAD_LEN || (len > 0 && payload == NULL)) {
        return 0;
    }
    out[0] = OTA_SOF0;
    out[1] = OTA_SOF1;
    out[2] = OTA_PROTO_VER;
    out[3] = cmd;
    out[4] = (uint8_t)(seq & 0xFFU);
    out[5] = (uint8_t)((seq >> 8) & 0xFFU);
    out[6] = (uint8_t)(len & 0xFFU);
    out[7] = (uint8_t)((len >> 8) & 0xFFU);
    if (len > 0) {
        memcpy(&out[8], payload, len);
    }
    uint16_t crc = ota_crc16(&out[2], (size_t)(6U + len));
    out[8U + len] = (uint8_t)(crc & 0xFFU);
    out[9U + len] = (uint8_t)((crc >> 8) & 0xFFU);
    return (size_t)(OTA_FRAME_OVERHEAD + len);
}

void ota_parser_reset(ota_frame_parser_t *parser)
{
    if (parser == NULL) {
        return;
    }
    memset(parser, 0, sizeof(*parser));
    parser->state = OTA_PARSE_WAIT_SOF0;
}

bool ota_parser_feed(ota_frame_parser_t *parser, uint8_t byte, int64_t now_ms, ota_frame_t *out_frame)
{
    if (parser == NULL || out_frame == NULL) {
        return false;
    }

    if (parser->state != OTA_PARSE_WAIT_SOF0 &&
        (now_ms - parser->last_byte_ms) > (int64_t)OTA_FRAME_BYTE_TIMEOUT_MS) {
        parser->state = OTA_PARSE_WAIT_SOF0;
        parser->payload_pos = 0;
    }
    parser->last_byte_ms = now_ms;

    switch (parser->state) {
    case OTA_PARSE_WAIT_SOF0:
        if (byte == OTA_SOF0) {
            parser->state = OTA_PARSE_WAIT_SOF1;
        }
        break;

    case OTA_PARSE_WAIT_SOF1:
        if (byte == OTA_SOF1) {
            parser->state = OTA_PARSE_WAIT_VER;
        } else if (byte != OTA_SOF0) {
            parser->state = OTA_PARSE_WAIT_SOF0;
        }
        break;

    case OTA_PARSE_WAIT_VER:
        if (byte == OTA_PROTO_VER) {
            parser->raw_hdr[0] = byte;
            parser->state = OTA_PARSE_WAIT_CMD;
        } else if (byte == OTA_SOF0) {
            parser->state = OTA_PARSE_WAIT_SOF1;
        } else {
            parser->state = OTA_PARSE_WAIT_SOF0;
        }
        break;

    case OTA_PARSE_WAIT_CMD:
        parser->raw_hdr[1] = byte;
        parser->cmd = byte;
        parser->state = OTA_PARSE_WAIT_SEQ_L;
        break;

    case OTA_PARSE_WAIT_SEQ_L:
        parser->raw_hdr[2] = byte;
        parser->seq = byte;
        parser->state = OTA_PARSE_WAIT_SEQ_H;
        break;

    case OTA_PARSE_WAIT_SEQ_H:
        parser->raw_hdr[3] = byte;
        parser->seq |= (uint16_t)((uint16_t)byte << 8);
        parser->state = OTA_PARSE_WAIT_LEN_L;
        break;

    case OTA_PARSE_WAIT_LEN_L:
        parser->raw_hdr[4] = byte;
        parser->len = byte;
        parser->state = OTA_PARSE_WAIT_LEN_H;
        break;

    case OTA_PARSE_WAIT_LEN_H:
        parser->raw_hdr[5] = byte;
        parser->len |= (uint16_t)((uint16_t)byte << 8);
        parser->payload_pos = 0;
        if (parser->len > OTA_MAX_PAYLOAD_LEN) {
            parser->state = (byte == OTA_SOF0) ? OTA_PARSE_WAIT_SOF1 : OTA_PARSE_WAIT_SOF0;
        } else if (parser->len == 0U) {
            parser->state = OTA_PARSE_WAIT_CRC_L;
        } else {
            parser->state = OTA_PARSE_WAIT_PAYLOAD;
        }
        break;

    case OTA_PARSE_WAIT_PAYLOAD:
        parser->payload[parser->payload_pos++] = byte;
        if (parser->payload_pos >= parser->len) {
            parser->state = OTA_PARSE_WAIT_CRC_L;
        }
        break;

    case OTA_PARSE_WAIT_CRC_L:
        parser->rx_crc = byte;
        parser->state = OTA_PARSE_WAIT_CRC_H;
        break;

    case OTA_PARSE_WAIT_CRC_H: {
        parser->rx_crc |= (uint16_t)((uint16_t)byte << 8);
        parser->state = OTA_PARSE_WAIT_SOF0;

        /* 合并计算 raw_hdr(6 B) + payload(len B) 的 CRC16 */
        uint8_t crc_buf[6U + OTA_MAX_PAYLOAD_LEN];
        memcpy(crc_buf, parser->raw_hdr, 6U);
        if (parser->len > 0U) {
            memcpy(crc_buf + 6U, parser->payload, parser->len);
        }
        uint16_t calc_crc = ota_crc16(crc_buf, 6U + parser->len);
        if (calc_crc != parser->rx_crc) {
            parser->crc_err_count++;
            return false;
        }

        out_frame->ver = parser->raw_hdr[0];
        out_frame->cmd = parser->cmd;
        out_frame->seq = parser->seq;
        out_frame->len = parser->len;
        if (parser->len > 0U) {
            memcpy(out_frame->payload, parser->payload, parser->len);
        }
        return true;
    }

    default:
        parser->state = OTA_PARSE_WAIT_SOF0;
        break;
    }
    return false;
}

bool ota_is_valid_baudrate(uint32_t baudrate)
{
    return (baudrate == 115200U || baudrate == 230400U ||
            baudrate == 460800U || baudrate == 921600U);
}

bool ota_validate_stm32_image_header(const uint8_t *hdr, size_t hdr_len, uint32_t total_size,
                                     uint32_t *out_msp, uint32_t *out_reset,
                                     char *err_buf, size_t err_buf_size)
{
    if (total_size < OTA_APP_MIN_SIZE || total_size > OTA_APP_MAX_SIZE) {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "固件大小 %lu B 超出合法范围 [%u..%u B]",
                     (unsigned long)total_size, (unsigned)OTA_APP_MIN_SIZE, (unsigned)OTA_APP_MAX_SIZE);
        }
        return false;
    }
    if (hdr == NULL || hdr_len < 8U) {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "固件头部不足 8 字节");
        }
        return false;
    }
    if (hdr[0] == ':') {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "检测到 Intel HEX 文件，禁止烧录，请使用纯二进制 .bin");
        }
        return false;
    }
    if (hdr[0] == 0x7FU && hdr[1] == 'E' && hdr[2] == 'L' && hdr[3] == 'F') {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "检测到 ELF 文件，禁止烧录，请使用纯二进制 .bin");
        }
        return false;
    }

    uint32_t msp = read_u32_le(&hdr[0]);
    uint32_t rst = read_u32_le(&hdr[4]);
    if (out_msp != NULL) {
        *out_msp = msp;
    }
    if (out_reset != NULL) {
        *out_reset = rst;
    }

    if (msp < OTA_SRAM_MIN_ADDR || msp > OTA_SRAM_MAX_ADDR) {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "MSP=0x%08lX 越界(须在 0x20000000..0x20020000)",
                     (unsigned long)msp);
        }
        return false;
    }
    if (rst >= OTA_BL_BASE_ADDR && rst < OTA_APP_BASE_ADDR) {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "Reset_Handler=0x%08lX 位于 Bootloader 区(疑似 boot/full 镜像)",
                     (unsigned long)rst);
        }
        return false;
    }
    if (rst < OTA_APP_BASE_ADDR || rst > OTA_APP_END_ADDR || (rst & 1UL) == 0UL) {
        if (err_buf != NULL && err_buf_size > 0) {
            snprintf(err_buf, err_buf_size, "Reset_Handler=0x%08lX 非合法 App Thumb 入口",
                     (unsigned long)rst);
        }
        return false;
    }
    return true;
}

const char *ota_cmd_to_str(uint8_t cmd)
{
    switch (cmd) {
    case OTA_CMD_HELLO:    return "HELLO";
    case OTA_CMD_BEGIN:    return "BEGIN";
    case OTA_CMD_DATA:     return "DATA";
    case OTA_CMD_VERIFY:   return "VERIFY";
    case OTA_CMD_REBOOT:   return "REBOOT";
    case OTA_CMD_ABORT:    return "ABORT";
    case OTA_CMD_SET_BAUD: return "SET_BAUD";
    case OTA_EVT_READY:    return "EVT_READY";
    case OTA_RSP_ACK:      return "RSP_ACK";
    case OTA_RSP_NACK:     return "RSP_NACK";
    default:               return "UNKNOWN";
    }
}

const char *ota_err_to_str(uint8_t err)
{
    switch (err) {
    case OTA_OK:               return "OK";
    case OTA_ERR_CRC:          return "ERR_CRC";
    case OTA_ERR_UNKNOWN_CMD:  return "ERR_UNKNOWN_CMD";
    case OTA_ERR_BAD_LEN:      return "ERR_BAD_LEN";
    case OTA_ERR_BAD_STATE:    return "ERR_BAD_STATE";
    case OTA_ERR_SIZE_RANGE:   return "ERR_SIZE_RANGE";
    case OTA_ERR_BAD_OFFSET:   return "ERR_BAD_OFFSET";
    case OTA_ERR_FLASH_ERASE:  return "ERR_FLASH_ERASE";
    case OTA_ERR_FLASH_WRITE:  return "ERR_FLASH_WRITE";
    case OTA_ERR_VERIFY_CRC:   return "ERR_VERIFY_CRC";
    case OTA_ERR_VERIFY_VEC:   return "ERR_VERIFY_VEC";
    case OTA_ERR_META_WRITE:   return "ERR_META_WRITE";
    case OTA_ERR_BAD_BAUD:     return "ERR_BAD_BAUD";
    case OTA_ERR_NO_VALID_APP: return "ERR_NO_VALID_APP";
    default:                   return "ERR_UNKNOWN";
    }
}

const char *ota_boot_reason_to_str(uint8_t reason)
{
    switch (reason) {
    case BOOT_REASON_NONE:        return "NONE";
    case BOOT_REASON_APP_CMD:     return "APP_CMD";
    case BOOT_REASON_RESERVED:    return "RESERVED";
    case BOOT_REASON_APP_INVALID: return "APP_INVALID";
    case BOOT_REASON_HOST_SYNC:   return "HOST_SYNC";
    default:                      return "UNKNOWN";
    }
}

/* ==================== 启动期标准向量全量自检（第 6 节） ==================== */

bool protocol_crc_self_test(void)
{
    char frame[STM32_TEXT_MAX_FRAME_LEN];
    stm32_text_msg_t msg;

    /* 1. 文档第 6 节全部 9 条文本指令 XOR 组帧向量 */
    const struct {
        uint32_t seq;
        const char *op;
        const char *expected;
    } text_vecs[] = {
        { 1, "PING",         "$CMD,1,PING*6B\r\n" },
        { 2, "VER",          "$CMD,2,VER*39\r\n" },
        { 3, "INFO",         "$CMD,3,INFO*77\r\n" },
        { 4, "XY_ZERO",      "$CMD,4,XY_ZERO*22\r\n" },
        { 0, "HOLD=R,80",    "$CMD,0,HOLD=R,80*3E\r\n" },
        { 0, "HOLD=STOP",    STM32_FRAME_HOLD_STOP },
        { 0, "Z_HOLD=STOP",  STM32_FRAME_Z_HOLD_STOP },
        { 7, "ESTOP",        "$CMD,7,ESTOP*20\r\n" },
        { 9, "OTA_ENTER",    "$CMD,9,OTA_ENTER*3E\r\n" },
    };

    for (size_t i = 0; i < sizeof(text_vecs) / sizeof(text_vecs[0]); i++) {
        if (proto_text_pack_cmd(frame, sizeof(frame), text_vecs[i].seq, text_vecs[i].op) == 0U ||
            strcmp(frame, text_vecs[i].expected) != 0) {
            return false;
        }
    }

    /* 2. 验证典型上行帧解析（$TEL *26, $ACK INFO *0B, $EVT ORIGIN_SET *4F / ORIGIN_CLEARED *55） */
    if (!proto_text_parse_line(
            "$TEL,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,"
            "STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE*26\r\n", 1000, &msg) ||
        msg.type != STM32_MSG_TEL || msg.data.tel.org != 1) {
        return false;
    }
    if (!proto_text_parse_line(
            "$ACK,3,INFO,HW=STM32F407VG,FW=2.1.0,PROTO=2,BL=1,LIM=0,MAX_X=280.0,MAX_Y=180.0,APP_ADDR=0x08010000*0B\r\n",
            1001, &msg) ||
        msg.type != STM32_MSG_ACK || msg.data.ack.seq != 3) {
        return false;
    }
    if (!proto_text_parse_line("$EVT,ORIGIN_SET,XY*4F\r\n", 1002, &msg) ||
        msg.type != STM32_MSG_EVT) {
        return false;
    }
    if (!proto_text_parse_line("$EVT,ORIGIN_CLEARED,XY*55\r\n", 1003, &msg) ||
        msg.type != STM32_MSG_EVT) {
        return false;
    }

    /* 3. 验证 ESTOP 快速识别 */
    if (!proto_text_is_estop_payload("CMD,7,ESTOP") ||
        !proto_text_is_estop_payload("ESTOP") ||
        proto_text_is_estop_payload("CMD,0,HOLD=STOP")) {
        return false;
    }

    /* 4. OTA CRC16-CCITT-FALSE 与 IEEE CRC32 国际标准向量 */
    const uint8_t std_vec[] = "123456789";
    if (ota_crc16(std_vec, 9U) != 0x29B1U) {
        return false;
    }
    if (ota_crc32_calc(std_vec, 9U) != 0xCBF43926UL) {
        return false;
    }

    /* 5. OTA_CMD_HELLO (seq=1) 与 OTA_CMD_REBOOT (seq=10) 完整二进制帧字节比对 */
    uint8_t bin[OTA_MAX_FRAME_LEN];
    const uint8_t exp_hello[10]  = { 0xAA, 0x55, 0x01, 0x01, 0x01, 0x00, 0x00, 0x00, 0x55, 0x97 };
    const uint8_t exp_reboot[10] = { 0xAA, 0x55, 0x01, 0x05, 0x0A, 0x00, 0x00, 0x00, 0x4C, 0x00 };
    if (ota_pack_frame(bin, OTA_CMD_HELLO, 1U, NULL, 0U) != 10U ||
        memcmp(bin, exp_hello, 10U) != 0) {
        return false;
    }
    if (ota_pack_frame(bin, OTA_CMD_REBOOT, 10U, NULL, 0U) != 10U ||
        memcmp(bin, exp_reboot, 10U) != 0) {
        return false;
    }

    return true;
}
