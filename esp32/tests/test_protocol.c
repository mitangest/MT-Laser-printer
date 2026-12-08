/**
 * @file test_protocol.c
 * @brief MT-Laser-printer ESP32 BLE 中继网关协议层独立单元测试（宿主机 GCC 直接编译运行）
 *
 * 编译运行方式（Windows PowerShell）:
 *   D:\code\path\mingw64\bin\gcc.exe -Wall -Wextra -Werror -std=c11 -I main tests/test_protocol.c main/protocol_crc.c -o build/test_protocol.exe
 *   .\build\test_protocol.exe
 */

#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "protocol_crc.h"

static int g_passed = 0;
static int g_failed = 0;

#define ASSERT_TRUE(cond, msg)                                                \
    do {                                                                      \
        if (cond) {                                                           \
            g_passed++;                                                       \
        } else {                                                              \
            g_failed++;                                                       \
            fprintf(stderr, "[FAIL] %s:%d: %s\n", __FILE__, __LINE__, (msg)); \
        }                                                                     \
    } while (0)

#define ASSERT_EQ_U32(actual, expected, msg)                                                \
    do {                                                                                    \
        uint32_t _a = (uint32_t)(actual);                                                   \
        uint32_t _e = (uint32_t)(expected);                                                 \
        if (_a == _e) {                                                                     \
            g_passed++;                                                                     \
        } else {                                                                            \
            g_failed++;                                                                     \
            fprintf(stderr, "[FAIL] %s:%d: %s (actual=0x%08X, expected=0x%08X)\n",          \
                    __FILE__, __LINE__, (msg), _a, _e);                                     \
        }                                                                                   \
    } while (0)

#define ASSERT_STR_EQ(actual, expected, msg)                                                \
    do {                                                                                    \
        if (strcmp((actual), (expected)) == 0) {                                            \
            g_passed++;                                                                     \
        } else {                                                                            \
            g_failed++;                                                                     \
            fprintf(stderr, "[FAIL] %s:%d: %s (actual=\"%s\", expected=\"%s\")\n",          \
                    __FILE__, __LINE__, (msg), (actual), (expected));                       \
        }                                                                                   \
    } while (0)

static void write_u32_le(uint8_t *dst, uint32_t v)
{
    dst[0] = (uint8_t)(v & 0xFFU);
    dst[1] = (uint8_t)((v >> 8) & 0xFFU);
    dst[2] = (uint8_t)((v >> 16) & 0xFFU);
    dst[3] = (uint8_t)((v >> 24) & 0xFFU);
}

static void test_section6_text_vectors(void)
{
    char frame[STM32_TEXT_MAX_FRAME_LEN];
    char payload[STM32_TEXT_MAX_PAYLOAD_LEN + 1];

    /* 第 6 节全部 9 条文本帧 XOR 标准测试向量 */
    const struct {
        uint32_t seq;
        const char *op;
        const char *expected;
    } vecs[] = {
        { 1, "PING",        "$CMD,1,PING*6B\r\n" },
        { 2, "VER",         "$CMD,2,VER*39\r\n" },
        { 3, "INFO",        "$CMD,3,INFO*77\r\n" },
        { 4, "XY_ZERO",     "$CMD,4,XY_ZERO*22\r\n" },
        { 0, "HOLD=R,80",   "$CMD,0,HOLD=R,80*3E\r\n" },
        { 0, "HOLD=STOP",   "$CMD,0,HOLD=STOP*50\r\n" },
        { 0, "Z_HOLD=STOP", "$CMD,0,Z_HOLD=STOP*55\r\n" },
        { 7, "ESTOP",       "$CMD,7,ESTOP*20\r\n" },
        { 9, "OTA_ENTER",   "$CMD,9,OTA_ENTER*3E\r\n" },
    };

    for (size_t i = 0; i < sizeof(vecs) / sizeof(vecs[0]); i++) {
        size_t n = proto_text_pack_cmd(frame, sizeof(frame), vecs[i].seq, vecs[i].op);
        ASSERT_TRUE(n > 0U, "pack section 6 cmd");
        ASSERT_STR_EQ(frame, vecs[i].expected, vecs[i].expected);
        ASSERT_TRUE(proto_text_verify_frame(frame, payload, sizeof(payload)), "verify packed frame");
    }

    /* ESTOP 识别与防误判 */
    ASSERT_TRUE(proto_text_is_estop_payload("CMD,7,ESTOP"), "detect CMD,7,ESTOP");
    ASSERT_TRUE(proto_text_is_estop_payload("CMD,0,ESTOP"), "detect CMD,0,ESTOP");
    ASSERT_TRUE(proto_text_is_estop_payload("ESTOP"), "detect bare ESTOP");
    ASSERT_TRUE(!proto_text_is_estop_payload("CMD,0,HOLD=STOP"), "HOLD=STOP is not ESTOP");
    ASSERT_TRUE(!proto_text_is_estop_payload("CMD,1,STOP"), "STOP is not ESTOP");

    /* 禁止字符拦截 */
    ASSERT_TRUE(proto_text_pack_frame(frame, sizeof(frame), "BAD*STAR") == 0U, "reject '*' in payload");
    ASSERT_TRUE(proto_text_pack_frame(frame, sizeof(frame), "BAD$DOLLAR") == 0U, "reject '$' in payload");
    ASSERT_TRUE(proto_text_pack_frame(frame, sizeof(frame), "BAD\nLF") == 0U, "reject '\\n' in payload");
}

static void test_text_parsing_v21(void)
{
    stm32_text_msg_t msg;

    /* 1. v2.1.0 典型 14 字段 $TEL (*26) */
    const char *tel_doc =
        "$TEL,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,"
        "STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE*26\r\n";
    ASSERT_TRUE(proto_text_parse_line(tel_doc, 2000, &msg), "parse v2.1.0 doc TEL (*26)");
    ASSERT_EQ_U32(msg.type, STM32_MSG_TEL, "TEL type");
    ASSERT_TRUE(fabsf(msg.data.tel.x - 140.0f) < 0.01f, "TEL X=140.0");
    ASSERT_TRUE(fabsf(msg.data.tel.y - 90.0f) < 0.01f, "TEL Y=90.0");
    ASSERT_EQ_U32(msg.data.tel.en, 1, "TEL EN=1");
    ASSERT_EQ_U32(msg.data.tel.org, 1, "TEL ORG=1");
    ASSERT_STR_EQ(msg.data.tel.state, "IDLE", "TEL STATE=IDLE");
    ASSERT_STR_EQ(msg.data.tel.zs, "IDLE", "TEL ZS=IDLE");

    /* 2. v2.1.0 典型 $ACK INFO (*0B) */
    const char *info_doc =
        "$ACK,3,INFO,HW=STM32F407VG,FW=2.1.0,PROTO=2,BL=1,LIM=0,MAX_X=280.0,MAX_Y=180.0,APP_ADDR=0x08010000*0B\r\n";
    ASSERT_TRUE(proto_text_parse_line(info_doc, 2001, &msg), "parse v2.1.0 INFO (*0B)");
    ASSERT_EQ_U32(msg.type, STM32_MSG_ACK, "ACK type");
    ASSERT_EQ_U32(msg.data.ack.seq, 3, "ACK seq=3");
    ASSERT_STR_EQ(msg.data.ack.cmd, "INFO", "ACK cmd=INFO");
    ASSERT_TRUE(strstr(msg.data.ack.extra, "LIM=0") != NULL, "INFO contains LIM=0");

    /* 3. $NAK 与 坏校验拒绝 */
    ASSERT_TRUE(proto_text_parse_line("$NAK,3,GOTO,4,MOTION_BUSY*0C\r\n", 2002, &msg), "parse NAK");
    ASSERT_EQ_U32(msg.data.nak.err_code, STM32_NAK_ERR_BUSY, "NAK err_code=4");
    ASSERT_STR_EQ(msg.data.nak.reason, "MOTION_BUSY", "NAK reason");
    ASSERT_TRUE(!proto_text_parse_line("$NAK,3,GOTO,4,MOTION_BUSY*0D\r\n", 2003, &msg), "reject bad XOR");

    /* 4. $EVT: ORIGIN_SET / ORIGIN_CLEARED / 6 边界 SOFT_LIMIT */
    ASSERT_TRUE(proto_text_parse_line("$EVT,ORIGIN_SET,XY*4F\r\n", 2004, &msg) &&
                msg.type == STM32_MSG_EVT &&
                strcmp(msg.data.evt.event_code, "ORIGIN_SET") == 0, "parse ORIGIN_SET");
    ASSERT_TRUE(proto_text_parse_line("$EVT,ORIGIN_CLEARED,XY*55\r\n", 2005, &msg) &&
                msg.type == STM32_MSG_EVT &&
                strcmp(msg.data.evt.event_code, "ORIGIN_CLEARED") == 0, "parse ORIGIN_CLEARED");

    const char *bounds[6] = { "X_MIN", "Y_MIN", "XY_MIN", "X_MAX", "Y_MAX", "XY_MAX" };
    for (int i = 0; i < 6; i++) {
        char body[64], evt_frame[STM32_TEXT_MAX_FRAME_LEN];
        snprintf(body, sizeof(body), "EVT,SOFT_LIMIT,%s", bounds[i]);
        proto_text_pack_frame(evt_frame, sizeof(evt_frame), body);
        ASSERT_TRUE(proto_text_parse_line(evt_frame, 2010 + i, &msg) &&
                    msg.type == STM32_MSG_EVT &&
                    strcmp(msg.data.evt.detail, bounds[i]) == 0, "parse 6-boundary SOFT_LIMIT");
    }
}

static void test_ota_crc_frames_and_validation(void)
{
    const uint8_t vec[] = "123456789";

    /* 1. 标准 CRC16-CCITT-FALSE 与 IEEE CRC32 */
    ASSERT_EQ_U32(ota_crc16(vec, 9), 0x29B1U, "CRC16(\"123456789\") == 0x29B1");
    ASSERT_EQ_U32(ota_crc32_calc(vec, 9), 0xCBF43926UL, "CRC32(\"123456789\") == 0xCBF43926");

    uint32_t stream_crc = 0xFFFFFFFFUL;
    stream_crc = ota_crc32_update(stream_crc, vec, 4);
    stream_crc = ota_crc32_update(stream_crc, vec + 4, 5);
    stream_crc ^= 0xFFFFFFFFUL;
    ASSERT_EQ_U32(stream_crc, 0xCBF43926UL, "streaming CRC32 == 0xCBF43926");

    /* 2. HELLO(seq=1) 与 REBOOT(seq=10) 完整二进制帧 */
    uint8_t buf[OTA_MAX_FRAME_LEN];
    const uint8_t exp_hello[10]  = { 0xAA, 0x55, 0x01, 0x01, 0x01, 0x00, 0x00, 0x00, 0x55, 0x97 };
    const uint8_t exp_reboot[10] = { 0xAA, 0x55, 0x01, 0x05, 0x0A, 0x00, 0x00, 0x00, 0x4C, 0x00 };
    ASSERT_EQ_U32((uint32_t)ota_pack_frame(buf, OTA_CMD_HELLO, 1, NULL, 0), 10U, "HELLO len=10");
    ASSERT_TRUE(memcmp(buf, exp_hello, 10) == 0, "HELLO == AA 55 01 01 01 00 00 00 55 97");
    ASSERT_EQ_U32((uint32_t)ota_pack_frame(buf, OTA_CMD_REBOOT, 10, NULL, 0), 10U, "REBOOT len=10");
    ASSERT_TRUE(memcmp(buf, exp_reboot, 10) == 0, "REBOOT == AA 55 01 05 0A 00 00 00 4C 00");

    /* 3. 最大 526 B DATA 帧流式解包 + 200 ms 超时复位 + 坏 CRC 拒绝 */
    uint8_t data_payload[OTA_MAX_PAYLOAD_LEN];
    write_u32_le(data_payload, 0x00001200UL);
    for (size_t i = 0; i < OTA_MAX_CHUNK_SIZE; i++) {
        data_payload[4 + i] = (uint8_t)(i & 0xFFU);
    }
    size_t n = ota_pack_frame(buf, OTA_CMD_DATA, 0x1234, data_payload, OTA_MAX_PAYLOAD_LEN);
    ASSERT_EQ_U32((uint32_t)n, OTA_MAX_FRAME_LEN, "DATA max frame len=526");

    ota_frame_parser_t parser;
    ota_frame_t rx;
    ota_parser_reset(&parser);
    bool got = false;
    ota_parser_feed(&parser, 0xAA, 100, &rx);
    for (size_t i = 0; i < n; i++) {
        if (ota_parser_feed(&parser, buf[i], (int64_t)(101 + i), &rx)) {
            got = true;
        }
    }
    ASSERT_TRUE(got && rx.cmd == OTA_CMD_DATA && rx.seq == 0x1234 && rx.len == OTA_MAX_PAYLOAD_LEN,
                "decode max 526B DATA frame");
    ASSERT_TRUE(memcmp(rx.payload, data_payload, OTA_MAX_PAYLOAD_LEN) == 0, "DATA payload exact match");

    /* 坏 CRC 计数验证 */
    buf[n - 1] ^= 0xFFU;
    got = false;
    for (size_t i = 0; i < n; i++) {
        if (ota_parser_feed(&parser, buf[i], (int64_t)(1000 + i), &rx)) {
            got = true;
        }
    }
    ASSERT_TRUE(!got, "reject corrupted CRC16");
    ASSERT_EQ_U32(parser.crc_err_count, 1U, "crc_err_count == 1");

    /* 200 ms 字节间隔超时复位验证 */
    ota_parser_reset(&parser);
    for (size_t i = 0; i < 4; i++) {
        ota_parser_feed(&parser, exp_hello[i], (int64_t)i, &rx);
    }
    got = false;
    for (size_t i = 0; i < sizeof(exp_hello); i++) {
        if (ota_parser_feed(&parser, exp_hello[i], (int64_t)(250 + i), &rx)) {
            got = true;
        }
    }
    ASSERT_TRUE(got && rx.cmd == OTA_CMD_HELLO && rx.seq == 1, "200ms inter-byte timeout resets cleanly");

    /* 4. STM32F407 向量表与镜像头防呆验证 */
    uint8_t hdr[8];
    uint32_t msp = 0, rst = 0;
    char err[128];

    write_u32_le(&hdr[0], 0x20020000UL);
    write_u32_le(&hdr[4], 0x08010251UL);
    ASSERT_TRUE(ota_validate_stm32_image_header(hdr, 8, 68000U, &msp, &rst, err, sizeof(err)),
                "accept valid STM32F407 App .bin");
    ASSERT_EQ_U32(msp, 0x20020000UL, "MSP == 0x20020000");
    ASSERT_EQ_U32(rst, 0x08010251UL, "Reset_Handler == 0x08010251");

    /* 拦截 boot/full/HEX/ELF/偶数入口/MSP越界/尺寸越界 */
    write_u32_le(&hdr[4], 0x08000189UL);
    ASSERT_TRUE(!ota_validate_stm32_image_header(hdr, 8, 68000U, NULL, NULL, err, sizeof(err)),
                "reject boot/full image");
    memcpy(hdr, ":02000004", 8);
    ASSERT_TRUE(!ota_validate_stm32_image_header(hdr, 8, 68000U, NULL, NULL, err, sizeof(err)),
                "reject Intel HEX");
    const uint8_t elf_hdr[8] = { 0x7F, 'E', 'L', 'F', 1, 1, 1, 0 };
    ASSERT_TRUE(!ota_validate_stm32_image_header(elf_hdr, 8, 68000U, NULL, NULL, err, sizeof(err)),
                "reject ELF");
    write_u32_le(&hdr[0], 0x20018000UL);
    write_u32_le(&hdr[4], 0x08010250UL);
    ASSERT_TRUE(!ota_validate_stm32_image_header(hdr, 8, 68000U, NULL, NULL, err, sizeof(err)),
                "reject non-Thumb even Reset_Handler");
    write_u32_le(&hdr[0], 0x1FFF0000UL);
    write_u32_le(&hdr[4], 0x08010251UL);
    ASSERT_TRUE(!ota_validate_stm32_image_header(hdr, 8, 68000U, NULL, NULL, err, sizeof(err)),
                "reject out-of-SRAM MSP");
    write_u32_le(&hdr[0], 0x20020000UL);
    ASSERT_TRUE(!ota_validate_stm32_image_header(hdr, 8, 511U, NULL, NULL, err, sizeof(err)),
                "reject size < 512");
    ASSERT_TRUE(!ota_validate_stm32_image_header(hdr, 8, 983041U, NULL, NULL, err, sizeof(err)),
                "reject size > 983040");
}

int main(void)
{
    printf("=== MT-Laser-printer ESP32 BLE 网关协议层单元测试 ===\n");
    ASSERT_TRUE(protocol_crc_self_test(), "built-in protocol_crc_self_test()");
    test_section6_text_vectors();
    test_text_parsing_v21();
    test_ota_crc_frames_and_validation();

    printf("测试结果: PASS=%d, FAIL=%d\n", g_passed, g_failed);
    return (g_failed == 0) ? 0 : 1;
}
