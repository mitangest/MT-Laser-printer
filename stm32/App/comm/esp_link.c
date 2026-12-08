/**
  ******************************************************************************
  * @file    esp_link.c
  * @brief   ESP32 <-> STM32 (USART2) 规范文本协议解析、ACK/NAK/EVT 响应与 OTA 跳转实现
  ******************************************************************************
  */

#include "esp_link.h"
#include "app_config.h"
#include "app_types.h"
#include "boot_shared.h"
#include "bsp_uart_bus.h"
#include "motion_manager.h"
#include "telemetry.h"
#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef void (*EspCmdHandler_t)(uint32_t seq, const char *arg, uint32_t now);

typedef struct
{
    const char     *prefix;
    const char     *cmd_name;
    uint8_t         exact_match; /* 1=全字匹配, 0=前缀匹配 */
    EspCmdHandler_t handler;
} EspCmdRoute_t;

static char     s_line_buf[ESP_LINE_MAX_LEN];
static char     s_upper_buf[ESP_LINE_MAX_LEN];
static char     s_frame_tx_buf[256];
static char     s_resp_body_buf[224];
static uint16_t s_line_len        = 0U;
static uint32_t s_last_rx_byte_ms = 0U;

/* ======================== 底层校验、编帧与辅助解析 ======================== */

uint8_t EspLink_CalcXor(const char *s, size_t len)
{
    uint8_t cs = 0U;
    for (size_t i = 0U; i < len; i++)
    {
        cs ^= (uint8_t)s[i];
    }
    return cs;
}

static uint8_t ParseHexByteStrict(const char *s, uint8_t *out_val)
{
    if ((s == NULL) || (!isxdigit((unsigned char)s[0])) || (!isxdigit((unsigned char)s[1])) || (s[2] != '\0'))
    {
        return 0U;
    }

    uint8_t hi = (uint8_t)(isdigit((unsigned char)s[0]) ? (s[0] - '0') : (toupper((unsigned char)s[0]) - 'A' + 10));
    uint8_t lo = (uint8_t)(isdigit((unsigned char)s[1]) ? (s[1] - '0') : (toupper((unsigned char)s[1]) - 'A' + 10));
    *out_val = (uint8_t)((hi << 4) | lo);
    return 1U;
}

static uint8_t ParseFloatStrict(const char *s, float *out_val, const char **end_out)
{
    if ((s == NULL) || (out_val == NULL))
    {
        return 0U;
    }

    while ((*s != '\0') && isspace((unsigned char)*s)) s++;

    float sign = 1.0f;
    if (*s == '-')
    {
        sign = -1.0f;
        s++;
    }
    else if (*s == '+')
    {
        s++;
    }

    uint8_t has_digit = 0U;
    float val = 0.0f;
    while ((*s >= '0') && (*s <= '9'))
    {
        has_digit = 1U;
        val = val * 10.0f + (float)(*s - '0');
        s++;
    }
    if (*s == '.')
    {
        float scale = 0.1f;
        s++;
        while ((*s >= '0') && (*s <= '9'))
        {
            has_digit = 1U;
            val   += (float)(*s - '0') * scale;
            scale *= 0.1f;
            s++;
        }
    }

    if (has_digit == 0U)
    {
        return 0U;
    }

    *out_val = sign * val;
    if (end_out != NULL)
    {
        *end_out = s;
    }
    return 1U;
}

static uint8_t ParseIntStrict(const char *s, int32_t *out_val, const char **end_out)
{
    if ((s == NULL) || (out_val == NULL))
    {
        return 0U;
    }

    while ((*s != '\0') && isspace((unsigned char)*s)) s++;
    char *endptr = NULL;
    long v = strtol(s, &endptr, 10);
    if ((endptr == s) || (endptr == NULL))
    {
        return 0U;
    }
    *out_val = (int32_t)v;
    if (end_out != NULL)
    {
        *end_out = endptr;
    }
    return 1U;
}

static uint8_t IsSupportedOtaBaud(uint32_t baud)
{
    return ((baud == 115200UL) || (baud == 230400UL) ||
            (baud == 460800UL) || (baud == 921600UL)) ? 1U : 0U;
}

uint8_t EspLink_SendFrame(const char *payload)
{
    if ((payload == NULL) || (payload[0] == '\0'))
    {
        return 0U;
    }

    size_t plen = strlen(payload);
    if ((plen + 8U) >= sizeof(s_frame_tx_buf))
    {
        return 0U;
    }

    uint8_t cs = EspLink_CalcXor(payload, plen);
    int flen = snprintf(s_frame_tx_buf, sizeof(s_frame_tx_buf), "$%s*%02X\r\n", payload, (unsigned)cs);
    if ((flen <= 0) || ((size_t)flen >= sizeof(s_frame_tx_buf)))
    {
        return 0U;
    }

    return (BspUart_SendAsyncIT(BSP_UART_ESP, (const uint8_t *)s_frame_tx_buf, (uint16_t)flen) == HAL_OK) ? 1U : 0U;
}

void EspLink_SendAck(uint32_t seq, const char *cmd_name, const char *extra_kv)
{
    const char *cname = (cmd_name != NULL) ? cmd_name : "CMD";
    if ((extra_kv != NULL) && (extra_kv[0] != '\0'))
    {
        (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "ACK,%lu,%s,%s",
                       (unsigned long)seq, cname, extra_kv);
    }
    else
    {
        (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "ACK,%lu,%s",
                       (unsigned long)seq, cname);
    }
    (void)EspLink_SendFrame(s_resp_body_buf);
}

void EspLink_SendNak(uint32_t seq, const char *cmd_name, EspErrCode_t err, const char *reason)
{
    const char *cname = (cmd_name != NULL) ? cmd_name : "CMD";
    const char *rstr  = (reason != NULL) ? reason : "ERR";
    (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "NAK,%lu,%s,%u,%s",
                   (unsigned long)seq, cname, (unsigned)err, rstr);
    (void)EspLink_SendFrame(s_resp_body_buf);
}

void EspLink_SendEvent(const char *event_code, const char *detail)
{
    const char *ec = (event_code != NULL) ? event_code : "INFO";
    if ((detail != NULL) && (detail[0] != '\0'))
    {
        (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "EVT,%s,%s", ec, detail);
    }
    else
    {
        (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "EVT,%s", ec);
    }
    (void)EspLink_SendFrame(s_resp_body_buf);
}

static HAL_StatusTypeDef DispatchMotion(const MotionCmd_t *cmd, uint32_t now)
{
    MotionCmd_t copy = *cmd;
    copy.from_remote = 1U;
    return Motion_DispatchCmd(&copy, now);
}

static void ReplyMotionStatus(uint32_t seq, const char *cmd_name, HAL_StatusTypeDef st)
{
    if (st == HAL_OK)
    {
        EspLink_SendAck(seq, cmd_name, NULL);
    }
    else if (st == HAL_BUSY)
    {
        EspLink_SendNak(seq, cmd_name, ESP_ERR_BUSY, "MOTION_BUSY");
    }
    else
    {
        EspLink_SendNak(seq, cmd_name, ESP_ERR_REJECTED, "MOTION_REJECTED");
    }
}

/* ======================== 系统、遥测与 OTA 命令处理 ======================== */

static void Cmd_Ping(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    char extra[48];
    (void)snprintf(extra, sizeof(extra), "UPTIME=%lu", (unsigned long)now);
    EspLink_SendAck(seq, "PING", extra);
}

static void Cmd_Ver(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    char extra[64];
    (void)snprintf(extra, sizeof(extra), "FW=%s,PROTO=%u",
                   APP_FW_VERSION_STR, (unsigned)ESP_TEXT_PROTO_VER);
    EspLink_SendAck(seq, "VER", extra);
}

static void Cmd_Info(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    char extra[160];
    (void)snprintf(extra, sizeof(extra),
                   "HW=STM32F407VG,FW=%s,PROTO=%u,BL=1,LIM=0,MAX_X=%.1f,MAX_Y=%.1f,APP_ADDR=0x%08lX",
                   APP_FW_VERSION_STR,
                   (unsigned)ESP_TEXT_PROTO_VER,
                   (double)COREXY_MAX_X_MM,
                   (double)COREXY_MAX_Y_MM,
                   (unsigned long)APP_FLASH_BASE);
    EspLink_SendAck(seq, "INFO", extra);
}

static void Cmd_TelemetryCtrl(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    if ((strcmp(arg, "ON") == 0) || (strcmp(arg, "1") == 0))
    {
        Telemetry_SetEnabled(1U);
        EspLink_SendAck(seq, "TEL", "EN=1");
    }
    else if ((strcmp(arg, "OFF") == 0) || (strcmp(arg, "0") == 0))
    {
        Telemetry_SetEnabled(0U);
        EspLink_SendAck(seq, "TEL", "EN=0");
    }
    else if (strcmp(arg, "NOW") == 0)
    {
        EspLink_SendAck(seq, "TEL", "NOW");
        Telemetry_ForceSendNow();
    }
    else
    {
        EspLink_SendNak(seq, "TEL", ESP_ERR_BAD_ARG, "EXPECT_ON_OFF_NOW");
    }
}

static void Cmd_OtaEnter(uint32_t seq, const char *arg, uint32_t now)
{
    uint32_t req_baud = ESP_UART_BAUD;
    if ((arg != NULL) && (arg[0] != '\0'))
    {
        int32_t parsed = 0;
        const char *endp = NULL;
        if ((ParseIntStrict(arg, &parsed, &endp) == 0U) || (*endp != '\0') ||
            (parsed <= 0) || (IsSupportedOtaBaud((uint32_t)parsed) == 0U))
        {
            EspLink_SendNak(seq, "OTA_ENTER", ESP_ERR_BAD_ARG, "BAD_BAUD");
            return;
        }
        req_baud = (uint32_t)parsed;
    }

    /* 1. 最高安全优先级：急停三台电机并冲刷串口确保停稳 */
    MotionCmd_t estop_cmd = { .type = MOTION_CMD_ESTOP, .from_remote = 1U };
    (void)Motion_DispatchCmd(&estop_cmd, now);
    (void)BspUart_FlushTx(BSP_UART_M1, 20U);
    (void)BspUart_FlushTx(BSP_UART_M2, 20U);
    (void)BspUart_FlushTx(BSP_UART_M3, 20U);
    HAL_Delay(20U);

    /* 2. 关闭周期遥测，避免重启前夹杂异步遥测帧干扰 ESP32 切换二进制模式 */
    Telemetry_SetEnabled(0U);

    /* 3. 回复确认帧与跳转事件，并等待 USART2 彻底发完 */
    char extra[32];
    (void)snprintf(extra, sizeof(extra), "BAUD=%lu", (unsigned long)req_baud);
    EspLink_SendAck(seq, "OTA_ENTER", extra);
    EspLink_SendEvent("OTA_REBOOT", "ENTERING_BL");
    (void)BspUart_FlushTx(BSP_UART_ESP, 100U);
    HAL_Delay(15U);

    /* 4. 写跨软复位 RAM 信箱并执行系统软复位进入 Bootloader (0x08000000) */
    BootMailbox_WriteRequest(BOOT_REASON_APP_CMD, req_baud);
    __DSB();
    NVIC_SystemReset();
    for (;;)
    {
    }
}

/* ======================== 运动控制命令处理 ======================== */

static void Cmd_Estop(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_ESTOP };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "ESTOP", st);
}

static void Cmd_Stop(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_STOP_ALL };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "STOP", st);
}

static void Cmd_Enable(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};
    if ((strcmp(arg, "1") == 0) || (strcmp(arg, "ON") == 0))
    {
        cmd.type     = MOTION_CMD_ENABLE_SET;
        cmd.param_u8 = 1U;
    }
    else if ((strcmp(arg, "0") == 0) || (strcmp(arg, "OFF") == 0))
    {
        cmd.type     = MOTION_CMD_ENABLE_SET;
        cmd.param_u8 = 0U;
    }
    else if (strcmp(arg, "TOGGLE") == 0)
    {
        cmd.type = MOTION_CMD_ENABLE_TOGGLE;
    }
    else
    {
        EspLink_SendNak(seq, "EN", ESP_ERR_BAD_ARG, "EXPECT_1_0_TOGGLE");
        return;
    }

    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "EN", st);
}

static void Cmd_Hold(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};

    if ((strcmp(arg, "STOP") == 0) || (strcmp(arg, "0") == 0))
    {
        cmd.type = MOTION_CMD_REM_HOLD_STOP;
        HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
        if ((seq != 0U) || (st != HAL_OK))
        {
            ReplyMotionStatus(seq, "HOLD", st);
        }
        return;
    }

    CoordHoldDir_t d = COORD_HOLD_NONE;
    const char *rpm_sep = strchr(arg, ',');
    float parsed_ux = 0.0f;
    float parsed_uy = 0.0f;

    if ((arg[0] == 'V') && (arg[1] == ','))
    {
        const char *next1 = NULL;
        float ux = 0.0f;
        if ((ParseFloatStrict(arg + 2, &ux, &next1) != 0U) && (next1 != NULL) && (*next1 == ','))
        {
            const char *next2 = NULL;
            float uy = 0.0f;
            if (ParseFloatStrict(next1 + 1, &uy, &next2) != 0U)
            {
                rpm_sep = ((next2 != NULL) && (*next2 == ',')) ? next2 : NULL;
                float len = sqrtf(ux * ux + uy * uy);
                if (len > 0.1f)
                {
                    parsed_ux = ux / len;
                    parsed_uy = uy / len;
                    d = COORD_HOLD_VEC;
                }
            }
        }
    }
    else if ((strncmp(arg, "UL", 2) == 0) || (strncmp(arg, "LU", 2) == 0)) d = COORD_HOLD_UL;
    else if ((strncmp(arg, "UR", 2) == 0) || (strncmp(arg, "RU", 2) == 0)) d = COORD_HOLD_UR;
    else if ((strncmp(arg, "DL", 2) == 0) || (strncmp(arg, "LD", 2) == 0)) d = COORD_HOLD_DL;
    else if ((strncmp(arg, "DR", 2) == 0) || (strncmp(arg, "RD", 2) == 0)) d = COORD_HOLD_DR;
    else if (arg[0] == 'U')                                                d = COORD_HOLD_UP;
    else if (arg[0] == 'D')                                                d = COORD_HOLD_DOWN;
    else if (arg[0] == 'L')                                                d = COORD_HOLD_LEFT;
    else if (arg[0] == 'R')                                                d = COORD_HOLD_RIGHT;

    if (rpm_sep != NULL)
    {
        int32_t rpm_in = 0;
        if ((ParseIntStrict(rpm_sep + 1, &rpm_in, NULL) == 0U) ||
            (rpm_in < 8) || (rpm_in > (int32_t)CIRCLE_MAX_RPM))
        {
            EspLink_SendNak(seq, "HOLD", ESP_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        cmd.rpm = (uint16_t)rpm_in;
    }

    if ((d == COORD_HOLD_NONE) && (cmd.rpm == 0U))
    {
        EspLink_SendNak(seq, "HOLD", ESP_ERR_BAD_ARG, "BAD_DIR");
        return;
    }

    cmd.type     = MOTION_CMD_REM_HOLD_SET;
    cmd.hold_dir = d;
    cmd.x        = parsed_ux;
    cmd.y        = parsed_uy;
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    /* 高频摇杆/长按在 seq==0 且成功时静默，避免刷屏占带宽 */
    if ((seq != 0U) || (st != HAL_OK))
    {
        ReplyMotionStatus(seq, "HOLD", st);
    }
}

static void Cmd_ZHold(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};

    if ((strcmp(arg, "STOP") == 0) || (strcmp(arg, "0") == 0))
    {
        cmd.type = MOTION_CMD_Z_HOLD_STOP;
        HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
        if ((seq != 0U) || (st != HAL_OK))
        {
            ReplyMotionStatus(seq, "Z_HOLD", st);
        }
        return;
    }

    ZHoldDir_t zd = Z_HOLD_NONE;
    if ((arg[0] == 'U') || (arg[0] == 'F'))      zd = Z_HOLD_UP;
    else if ((arg[0] == 'D') || (arg[0] == 'R')) zd = Z_HOLD_DOWN;

    const char *rpm_sep = strchr(arg, ',');
    if (rpm_sep != NULL)
    {
        int32_t rpm_in = 0;
        if ((ParseIntStrict(rpm_sep + 1, &rpm_in, NULL) == 0U) ||
            (rpm_in < 8) || (rpm_in > (int32_t)Z_HOLD_MAX_RPM))
        {
            EspLink_SendNak(seq, "Z_HOLD", ESP_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        cmd.rpm = (uint16_t)rpm_in;
    }

    if ((zd == Z_HOLD_NONE) && (cmd.rpm == 0U))
    {
        EspLink_SendNak(seq, "Z_HOLD", ESP_ERR_BAD_ARG, "BAD_DIR");
        return;
    }

    cmd.type  = MOTION_CMD_Z_HOLD_SET;
    cmd.z_dir = zd;
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if ((seq != 0U) || (st != HAL_OK))
    {
        ReplyMotionStatus(seq, "Z_HOLD", st);
    }
}

static void Cmd_ZZero(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_Z_ZERO };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "Z_ZERO", st);
}

static void Cmd_GotoPreset(uint32_t seq, const char *cname, float x, float y, uint16_t rpm, uint32_t now)
{
    MotionCmd_t cmd = {
        .type = MOTION_CMD_GOTO_ABS,
        .x    = x,
        .y    = y,
        .rpm  = rpm
    };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, cname, st);
}

static void Cmd_GotoZero(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    Cmd_GotoPreset(seq, "GOTO_ZERO", 0.0f, 0.0f, 80U, now);
}

static void Cmd_GotoCenter(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    Cmd_GotoPreset(seq, "GOTO_CENTER", 0.5f * COREXY_MAX_X_MM, 0.5f * COREXY_MAX_Y_MM, 85U, now);
}

static void Cmd_GotoMax(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    Cmd_GotoPreset(seq, "GOTO_MAX", COREXY_MAX_X_MM, COREXY_MAX_Y_MM, 85U, now);
}

static void Cmd_GotoXMax(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    Cmd_GotoPreset(seq, "GOTO_XMAX", COREXY_MAX_X_MM, snap.y_mm, 85U, now);
}

static void Cmd_GotoYMax(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    Cmd_GotoPreset(seq, "GOTO_YMAX", snap.x_mm, COREXY_MAX_Y_MM, 85U, now);
}

static void Cmd_GotoAbs(uint32_t seq, const char *arg, uint32_t now)
{
    const char *next = NULL;
    float tx = 0.0f;
    float ty = 0.0f;
    if ((ParseFloatStrict(arg, &tx, &next) == 0U) || (next == NULL) || (*next != ','))
    {
        EspLink_SendNak(seq, "GOTO", ESP_ERR_BAD_ARG, "EXPECT_X_Y");
        return;
    }

    const char *next2 = NULL;
    if (ParseFloatStrict(next + 1, &ty, &next2) == 0U)
    {
        EspLink_SendNak(seq, "GOTO", ESP_ERR_BAD_ARG, "BAD_Y");
        return;
    }

    uint16_t rpm = 80U;
    if ((next2 != NULL) && (*next2 == ','))
    {
        int32_t r = 0;
        if ((ParseIntStrict(next2 + 1, &r, NULL) == 0U) || (r < 8) || (r > (int32_t)CIRCLE_MAX_RPM))
        {
            EspLink_SendNak(seq, "GOTO", ESP_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        rpm = (uint16_t)r;
    }

    Cmd_GotoPreset(seq, "GOTO", tx, ty, rpm, now);
}

static void Cmd_StepRel(uint32_t seq, const char *arg, uint32_t now)
{
    const char *next = NULL;
    float dx = 0.0f;
    float dy = 0.0f;
    if ((ParseFloatStrict(arg, &dx, &next) == 0U) || (next == NULL) || (*next != ','))
    {
        EspLink_SendNak(seq, "STEP", ESP_ERR_BAD_ARG, "EXPECT_DX_DY");
        return;
    }

    const char *next2 = NULL;
    if (ParseFloatStrict(next + 1, &dy, &next2) == 0U)
    {
        EspLink_SendNak(seq, "STEP", ESP_ERR_BAD_ARG, "BAD_DY");
        return;
    }

    uint16_t rpm = 65U;
    if ((next2 != NULL) && (*next2 == ','))
    {
        int32_t r = 0;
        if ((ParseIntStrict(next2 + 1, &r, NULL) == 0U) || (r < 8) || (r > (int32_t)CIRCLE_MAX_RPM))
        {
            EspLink_SendNak(seq, "STEP", ESP_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        rpm = (uint16_t)r;
    }

    MotionCmd_t cmd = {
        .type = MOTION_CMD_GOTO_REL,
        .x    = dx,
        .y    = dy,
        .rpm  = rpm
    };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "STEP", st);
}

static void Cmd_XyZero(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = {
        .type     = MOTION_CMD_SET_ZERO,
        .param_u8 = (uint8_t)ZERO_MODE_XY
    };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "XY_ZERO", st);
}

static void Cmd_SetZero(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};
    if (strcmp(arg, "Z") == 0)
    {
        cmd.type = MOTION_CMD_Z_ZERO;
        HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
        if (st == HAL_OK)
        {
            EspLink_SendAck(seq, "SET_ZERO", "MODE=Z");
        }
        else
        {
            ReplyMotionStatus(seq, "SET_ZERO", st);
        }
        return;
    }

    cmd.type = MOTION_CMD_SET_ZERO;
    if (strcmp(arg, "X") == 0)          cmd.param_u8 = (uint8_t)ZERO_MODE_X;
    else if (strcmp(arg, "Y") == 0)     cmd.param_u8 = (uint8_t)ZERO_MODE_Y;
    else if (strcmp(arg, "XY") == 0)    cmd.param_u8 = (uint8_t)ZERO_MODE_XY;
    else if (strcmp(arg, "ALL") == 0)   cmd.param_u8 = (uint8_t)ZERO_MODE_ALL;
    else if (strcmp(arg, "CLEAR") == 0) cmd.param_u8 = (uint8_t)ZERO_MODE_CLEAR;
    else
    {
        EspLink_SendNak(seq, "SET_ZERO", ESP_ERR_BAD_ARG, "EXPECT_XY_X_Y_Z_ALL_CLEAR");
        return;
    }

    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if (st == HAL_OK)
    {
        char extra[24];
        (void)snprintf(extra, sizeof(extra), "MODE=%s", arg);
        EspLink_SendAck(seq, "SET_ZERO", extra);
    }
    else
    {
        ReplyMotionStatus(seq, "SET_ZERO", st);
    }
}

static void Cmd_Demo(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};
    if (strcmp(arg, "STOP") == 0)
    {
        cmd.type = MOTION_CMD_DEMO_STOP;
        HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
        ReplyMotionStatus(seq, "DEMO", st);
        return;
    }

    if (strncmp(arg, "START", 5) == 0)
    {
        DemoShape_t shape = Motion_GetSelectedShape();
        const char *comma = strchr(arg, ',');
        if (comma != NULL)
        {
            int32_t idx = 0;
            if ((ParseIntStrict(comma + 1, &idx, NULL) == 0U) ||
                (idx < 0) || (idx >= (int32_t)DEMO_SHAPE_COUNT))
            {
                EspLink_SendNak(seq, "DEMO", ESP_ERR_BAD_ARG, "BAD_SHAPE");
                return;
            }
            shape = (DemoShape_t)idx;
            Motion_SetSelectedShape(shape);
        }
        cmd.type  = MOTION_CMD_DEMO_START;
        cmd.shape = shape;
        HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
        ReplyMotionStatus(seq, "DEMO", st);
        return;
    }

    EspLink_SendNak(seq, "DEMO", ESP_ERR_BAD_ARG, "EXPECT_START_STOP");
}

static void Cmd_Shape(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    if (snap.demo_phase != DEMO_IDLE)
    {
        EspLink_SendNak(seq, "SHAPE", ESP_ERR_BUSY, "DEMO_RUNNING");
        return;
    }

    int32_t idx = 0;
    if ((ParseIntStrict(arg, &idx, NULL) == 0U) || (idx < 0) || (idx >= (int32_t)DEMO_SHAPE_COUNT))
    {
        EspLink_SendNak(seq, "SHAPE", ESP_ERR_BAD_ARG, "RANGE_0_6");
        return;
    }

    Motion_SetSelectedShape((DemoShape_t)idx);
    char extra[16];
    (void)snprintf(extra, sizeof(extra), "SHAPE=%ld", (long)idx);
    EspLink_SendAck(seq, "SHAPE", extra);
}

/* ======================== 命令路由表 ======================== */

static const EspCmdRoute_t s_cmd_routes[] = {
    /* 系统、诊断与 OTA 入口 */
    { "PING",        "PING",        1U, Cmd_Ping          },
    { "VER",         "VER",         1U, Cmd_Ver           },
    { "INFO",        "INFO",        1U, Cmd_Info          },
    { "TEL=",        "TEL",         0U, Cmd_TelemetryCtrl },
    { "OTA_ENTER",   "OTA_ENTER",   1U, Cmd_OtaEnter      },
    { "OTA_ENTER=",  "OTA_ENTER",   0U, Cmd_OtaEnter      },
    { "BOOT",        "OTA_ENTER",   1U, Cmd_OtaEnter      },

    /* 急停、常规停与锁轴使能 */
    { "ESTOP",       "ESTOP",       1U, Cmd_Estop         },
    { "STOP",        "STOP",        1U, Cmd_Stop          },
    { "GOTO_STOP",   "STOP",        1U, Cmd_Stop          },
    { "EN=",         "EN",          0U, Cmd_Enable        },

    /* XY 连续/摇杆移动与 Z 轴丝杆 */
    { "HOLD=",       "HOLD",        0U, Cmd_Hold          },
    { "Z_HOLD=",     "Z_HOLD",      0U, Cmd_ZHold         },
    { "Z_ZERO",      "Z_ZERO",      1U, Cmd_ZZero         },

    /* 定点、软件设零与图形演示 */
    { "XY_ZERO",     "XY_ZERO",     1U, Cmd_XyZero        },
    { "SET_ZERO=",   "SET_ZERO",    0U, Cmd_SetZero       },
    { "GOTO_ZERO",   "GOTO_ZERO",   1U, Cmd_GotoZero      },
    { "GOTO_CENTER", "GOTO_CENTER", 1U, Cmd_GotoCenter    },
    { "GOTO_XMAX",   "GOTO_XMAX",   1U, Cmd_GotoXMax      },
    { "GOTO_YMAX",   "GOTO_YMAX",   1U, Cmd_GotoYMax      },
    { "GOTO_MAX",    "GOTO_MAX",    1U, Cmd_GotoMax       },
    { "GOTO=",       "GOTO",        0U, Cmd_GotoAbs       },
    { "STEP=",       "STEP",        0U, Cmd_StepRel       },
    { "DEMO=",       "DEMO",        0U, Cmd_Demo          },
    { "SHAPE=",      "SHAPE",       0U, Cmd_Shape         }
};

/* 解析一行文本命令（支持 $CMD,<seq>,<OP>*CS、$CMD,<OP>*CS、$<OP>*CS 与调试裸文本） */
static void HandleLine(char *raw_line, uint32_t now)
{
    while ((*raw_line != '\0') && isspace((unsigned char)*raw_line)) raw_line++;
    size_t len = strlen(raw_line);
    while ((len > 0U) && isspace((unsigned char)raw_line[len - 1U])) raw_line[--len] = '\0';
    if (len == 0U)
    {
        return;
    }

    char *body = raw_line;
    if (body[0] == '$')
    {
        body++;
        char *star = strrchr(body, '*');
        if (star != NULL)
        {
            *star = '\0';
            uint8_t recv_cs = 0U;
            if (ParseHexByteStrict(star + 1, &recv_cs) == 0U)
            {
                EspLink_SendNak(0U, "FRAME", ESP_ERR_BAD_CS, "BAD_CS_FMT");
                return;
            }
            uint8_t calc_cs = EspLink_CalcXor(body, strlen(body));
            if (calc_cs != recv_cs)
            {
                EspLink_SendNak(0U, "FRAME", ESP_ERR_BAD_CS, "BAD_CS");
                return;
            }
        }
    }

    size_t blen = strlen(body);
    if (blen >= sizeof(s_upper_buf))
    {
        blen = sizeof(s_upper_buf) - 1U;
    }
    for (size_t i = 0U; i < blen; i++)
    {
        s_upper_buf[i] = (char)toupper((unsigned char)body[i]);
    }
    s_upper_buf[blen] = '\0';

    const char *p = s_upper_buf;
    uint32_t seq  = 0U;

    /* 剥离可选 "CMD," 前缀 */
    if (strncmp(p, "CMD,", 4) == 0)
    {
        p += 4;
    }

    /* 解析可选纯数字序列号 "<seq>,"（如 CMD,42,GOTO=100,50） */
    if (isdigit((unsigned char)p[0]))
    {
        const char *q = p;
        while (isdigit((unsigned char)*q)) q++;
        if (*q == ',')
        {
            seq = (uint32_t)strtoul(p, NULL, 10);
            p   = q + 1;
        }
    }

    Motion_MarkUserInteracted();

    const size_t route_cnt = sizeof(s_cmd_routes) / sizeof(s_cmd_routes[0]);
    for (size_t i = 0U; i < route_cnt; i++)
    {
        const EspCmdRoute_t *r = &s_cmd_routes[i];
        size_t plen = strlen(r->prefix);
        if (r->exact_match != 0U)
        {
            if (strcmp(p, r->prefix) == 0)
            {
                r->handler(seq, "", now);
                return;
            }
        }
        else
        {
            if (strncmp(p, r->prefix, plen) == 0)
            {
                r->handler(seq, p + plen, now);
                return;
            }
        }
    }

    EspLink_SendNak(seq, "CMD", ESP_ERR_UNKNOWN_CMD, "UNKNOWN");
}

/* ======================== 对外生命周期与轮询接口 ======================== */

void EspLink_Init(void)
{
    s_line_len        = 0U;
    s_last_rx_byte_ms = HAL_GetTick();
}

void EspLink_ProcessRx(uint32_t now)
{
    BspUart_EnsureRxArmed(BSP_UART_ESP);

    uint8_t b = 0U;
    while (BspUart_ReadByte(BSP_UART_ESP, &b) != 0U)
    {
        char c = (char)b;
        s_last_rx_byte_ms = now;

        if ((c == '\n') || (c == '\r'))
        {
            if (s_line_len > 0U)
            {
                s_line_buf[s_line_len] = '\0';
                HandleLine(s_line_buf, now);
                s_line_len = 0U;
            }
        }
        else if (s_line_len < (ESP_LINE_MAX_LEN - 1U))
        {
            s_line_buf[s_line_len++] = c;
        }
        else
        {
            s_line_len = 0U;
        }
    }

    if ((s_line_len > 0U) && ((now - s_last_rx_byte_ms) >= 60U))
    {
        s_line_buf[s_line_len] = '\0';
        HandleLine(s_line_buf, now);
        s_line_len = 0U;
    }
}
