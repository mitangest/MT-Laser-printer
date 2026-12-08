/**
  ******************************************************************************
  * @file    host_link.c
  * @brief   USB Host <-> STM32 (CDC) 规范文本协议解析、ACK/NAK/EVT 响应与 OTA 跳转实现
  ******************************************************************************
  */

#include "host_link.h"
#include "app_config.h"
#include "app_types.h"
#include "boot_shared.h"
#include "bsp_usb_cdc.h"
#include "host_protocol.h"
#include <errno.h>
#include <limits.h>
#include "bsp_uart_bus.h"
#include "motion_manager.h"
#include "telemetry.h"
#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef void (*HostCmdHandler_t)(uint32_t seq, const char *arg, uint32_t now);

typedef struct
{
    const char     *prefix;
    const char     *cmd_name;
    uint8_t         exact_match; /* 1=全字匹配, 0=前缀匹配 */
    HostCmdHandler_t handler;
} HostCmdRoute_t;

static char s_frame_tx_buf[HOST_FRAME_CAPACITY];
static char s_resp_body_buf[280];
static char s_cached_response[HOST_FRAME_CAPACITY];
static size_t s_cached_length;
static HostRx_t s_rx;
static HostSequence_t s_sequence;
static uint8_t s_handling;
static uint8_t s_session_ready;
static uint32_t s_last_command_ms;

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

    if ((has_digit == 0U) || !isfinite(val) || ((*s != '\0') && (*s != ',')))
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
    errno = 0;
    long v = strtol(s, &endptr, 10);
    if ((endptr == s) || (errno == ERANGE) || (v < INT32_MIN) || (v > INT32_MAX) || ((end_out == NULL) && (*endptr != '\0')))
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

uint8_t HostLink_SendFrame(const char *payload)
{
    size_t len = HostProto_Encode(s_frame_tx_buf, sizeof(s_frame_tx_buf), payload);
    if (!len) return 0U;
    if (s_handling && (!strncmp(payload, "ACK,", 4) || !strncmp(payload, "NAK,", 4))) {
        memcpy(s_cached_response, s_frame_tx_buf, len);
        s_cached_length = len;
    }
    return BspUsbCdc_SendAsync((const uint8_t *)s_frame_tx_buf, (uint16_t)len);
}

void HostLink_SendAck(uint32_t seq, const char *cmd_name, const char *extra_kv)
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
    (void)HostLink_SendFrame(s_resp_body_buf);
}

void HostLink_SendNak(uint32_t seq, const char *cmd_name, HostErrCode_t err, const char *reason)
{
    const char *cname = (cmd_name != NULL) ? cmd_name : "CMD";
    const char *rstr  = (reason != NULL) ? reason : "ERR";
    (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "NAK,%lu,%s,%u,%s",
                   (unsigned long)seq, cname, (unsigned)err, rstr);
    (void)HostLink_SendFrame(s_resp_body_buf);
}

void HostLink_SendEvent(const char *event_code, const char *detail)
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
    (void)HostLink_SendFrame(s_resp_body_buf);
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
        HostLink_SendAck(seq, cmd_name, NULL);
    }
    else if (st == HAL_BUSY)
    {
        HostLink_SendNak(seq, cmd_name, HOST_ERR_BUSY, "MOTION_BUSY");
    }
    else
    {
        HostLink_SendNak(seq, cmd_name, HOST_ERR_REJECTED, "MOTION_REJECTED");
    }
}

/* ======================== 系统、遥测与 OTA 命令处理 ======================== */

static void Cmd_Ping(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    char extra[48];
    (void)snprintf(extra, sizeof(extra), "UPTIME=%lu", (unsigned long)now);
    HostLink_SendAck(seq, "PING", extra);
}

static void Cmd_Ver(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    char extra[64];
    (void)snprintf(extra, sizeof(extra), "FW=%s,PROTO=%u",
                   APP_FW_VERSION_STR, (unsigned)HOST_PROTO_VERSION);
    HostLink_SendAck(seq, "VER", extra);
}

static void Cmd_Info(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    char extra[240];
    (void)snprintf(extra, sizeof(extra),
                   "HW=STM32F407VE,FW=%s,PROTO=%u,USB=1,BL=1,APP_MAX=458752,HB_MS=1000,LIM=0,MAX_X=%.1f,MAX_Y=%.1f,APP_ADDR=0x%08lX",
                   APP_FW_VERSION_STR,
                   (unsigned)HOST_PROTO_VERSION,
                   (double)COREXY_MAX_X_MM,
                   (double)COREXY_MAX_Y_MM,
                   (unsigned long)APP_FLASH_BASE);
    HostLink_SendAck(seq, "INFO", extra);
}

static void Cmd_TelemetryCtrl(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    if ((strcmp(arg, "ON") == 0) || (strcmp(arg, "1") == 0))
    {
        Telemetry_SetEnabled(1U);
        HostLink_SendAck(seq, "TEL", "EN=1");
    }
    else if ((strcmp(arg, "OFF") == 0) || (strcmp(arg, "0") == 0))
    {
        Telemetry_SetEnabled(0U);
        HostLink_SendAck(seq, "TEL", "EN=0");
    }
    else if (strcmp(arg, "NOW") == 0)
    {
        HostLink_SendAck(seq, "TEL", "NOW");
        Telemetry_ForceSendNow();
    }
    else
    {
        HostLink_SendNak(seq, "TEL", HOST_ERR_BAD_ARG, "EXPECT_ON_OFF_NOW");
    }
}

static void Cmd_OtaEnter(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    /* 1. 最高安全优先级：急停三台电机并冲刷串口确保停稳 */
    MotionCmd_t estop_cmd = { .type = MOTION_CMD_ESTOP, .from_remote = 1U };
    (void)Motion_DispatchCmd(&estop_cmd, now);
    (void)BspUart_FlushTx(BSP_UART_M1, 20U);
    (void)BspUart_FlushTx(BSP_UART_M2, 20U);
    (void)BspUart_FlushTx(BSP_UART_M3, 20U);
    HAL_Delay(20U);

    /* 2. 关闭周期遥测，避免重启前夹杂异步遥测帧干扰 USB 主机切换二进制模式 */
    Telemetry_SetEnabled(0U);

    HostLink_SendAck(seq, "OTA_ENTER", "TRANSPORT=USB,PID=5741");
    HostLink_SendEvent("OTA_REBOOT", "ENTERING_BL");
    (void)BspUsbCdc_FlushTx(150U);
    BspUsbCdc_DeInitForReset(40U);
    BootMailbox_WriteRequest(BOOT_REASON_APP_CMD, 0U);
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
        HostLink_SendNak(seq, "EN", HOST_ERR_BAD_ARG, "EXPECT_1_0_TOGGLE");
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
                float len = hypotf(ux, uy);
                if (isfinite(len) && len > 0.1f)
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

    if (d != COORD_HOLD_VEC) {
        size_t direction_len = rpm_sep ? (size_t)(rpm_sep - arg) : strlen(arg);
        if (direction_len != ((d >= COORD_HOLD_UL && d <= COORD_HOLD_DR) ? 2U : 1U)) d = COORD_HOLD_NONE;
    }
    if (rpm_sep != NULL)
    {
        int32_t rpm_in = 0;
        if ((ParseIntStrict(rpm_sep + 1, &rpm_in, NULL) == 0U) ||
            (rpm_in < 8) || (rpm_in > (int32_t)CIRCLE_MAX_RPM))
        {
            HostLink_SendNak(seq, "HOLD", HOST_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        cmd.rpm = (uint16_t)rpm_in;
    }

    if (d == COORD_HOLD_NONE)
    {
        HostLink_SendNak(seq, "HOLD", HOST_ERR_BAD_ARG, "BAD_DIR");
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
            HostLink_SendNak(seq, "Z_HOLD", HOST_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        cmd.rpm = (uint16_t)rpm_in;
    }

    if ((zd == Z_HOLD_NONE) || (arg[1] != '\0' && arg[1] != ','))
    {
        HostLink_SendNak(seq, "Z_HOLD", HOST_ERR_BAD_ARG, "BAD_DIR");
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
        HostLink_SendNak(seq, "GOTO", HOST_ERR_BAD_ARG, "EXPECT_X_Y");
        return;
    }

    const char *next2 = NULL;
    if (ParseFloatStrict(next + 1, &ty, &next2) == 0U)
    {
        HostLink_SendNak(seq, "GOTO", HOST_ERR_BAD_ARG, "BAD_Y");
        return;
    }

    uint16_t rpm = 80U;
    if ((next2 != NULL) && (*next2 == ','))
    {
        int32_t r = 0;
        if ((ParseIntStrict(next2 + 1, &r, NULL) == 0U) || (r < 8) || (r > (int32_t)CIRCLE_MAX_RPM))
        {
            HostLink_SendNak(seq, "GOTO", HOST_ERR_BAD_ARG, "BAD_RPM");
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
        HostLink_SendNak(seq, "STEP", HOST_ERR_BAD_ARG, "EXPECT_DX_DY");
        return;
    }

    const char *next2 = NULL;
    if (ParseFloatStrict(next + 1, &dy, &next2) == 0U)
    {
        HostLink_SendNak(seq, "STEP", HOST_ERR_BAD_ARG, "BAD_DY");
        return;
    }

    uint16_t rpm = 65U;
    if ((next2 != NULL) && (*next2 == ','))
    {
        int32_t r = 0;
        if ((ParseIntStrict(next2 + 1, &r, NULL) == 0U) || (r < 8) || (r > (int32_t)CIRCLE_MAX_RPM))
        {
            HostLink_SendNak(seq, "STEP", HOST_ERR_BAD_ARG, "BAD_RPM");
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
            HostLink_SendAck(seq, "SET_ZERO", "MODE=Z");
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
        HostLink_SendNak(seq, "SET_ZERO", HOST_ERR_BAD_ARG, "EXPECT_XY_X_Y_Z_ALL_CLEAR");
        return;
    }

    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if (st == HAL_OK)
    {
        char extra[24];
        (void)snprintf(extra, sizeof(extra), "MODE=%s", arg);
        HostLink_SendAck(seq, "SET_ZERO", extra);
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

    if ((strcmp(arg, "START") == 0) || (strncmp(arg, "START,", 6) == 0))
    {
        DemoShape_t shape = Motion_GetSelectedShape();
        const char *comma = strchr(arg, ',');
        if (comma != NULL)
        {
            int32_t idx = 0;
            if ((ParseIntStrict(comma + 1, &idx, NULL) == 0U) ||
                (idx < 0) || (idx >= (int32_t)DEMO_SHAPE_COUNT))
            {
                HostLink_SendNak(seq, "DEMO", HOST_ERR_BAD_ARG, "BAD_SHAPE");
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

    HostLink_SendNak(seq, "DEMO", HOST_ERR_BAD_ARG, "EXPECT_START_STOP");
}

static void Cmd_Shape(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    if (snap.demo_phase != DEMO_IDLE)
    {
        HostLink_SendNak(seq, "SHAPE", HOST_ERR_BUSY, "DEMO_RUNNING");
        return;
    }

    int32_t idx = 0;
    if ((ParseIntStrict(arg, &idx, NULL) == 0U) || (idx < 0) || (idx >= (int32_t)DEMO_SHAPE_COUNT))
    {
        HostLink_SendNak(seq, "SHAPE", HOST_ERR_BAD_ARG, "RANGE_0_6");
        return;
    }

    Motion_SetSelectedShape((DemoShape_t)idx);
    char extra[16];
    (void)snprintf(extra, sizeof(extra), "SHAPE=%ld", (long)idx);
    HostLink_SendAck(seq, "SHAPE", extra);
}

/* ======================== 命令路由表 ======================== */

static const HostCmdRoute_t s_cmd_routes[] = {
    /* 系统、诊断与 OTA 入口 */
    { "PING",        "PING",        1U, Cmd_Ping          },
    { "VER",         "VER",         1U, Cmd_Ver           },
    { "INFO",        "INFO",        1U, Cmd_Info          },
    { "TEL=",        "TEL",         0U, Cmd_TelemetryCtrl },
    { "OTA_ENTER",   "OTA_ENTER",   1U, Cmd_OtaEnter      },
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

/* Protocol v3: one outstanding command, strictly increasing sequence numbers.
 * Only the most recent response is replayed; older commands never run again. */
static void StopHostMotion(void)
{
    MotionCmd_t cmd = { .type = MOTION_CMD_ESTOP, .from_remote = 1U };
    (void)Motion_DispatchCmd(&cmd, HAL_GetTick());
}

static void ResetSession(void)
{
    memset(&s_rx, 0, sizeof(s_rx));
    memset(&s_sequence, 0, sizeof(s_sequence));
    s_cached_length = 0U;
    s_session_ready = 0U;
    s_handling = 0U;
    Telemetry_SetEnabled(0U);
}

static void HandleLine(char *line, uint32_t now)
{
    uint32_t seq;
    char *command;
    if (!HostProto_Decode(line, &seq, &command)) {
        HostLink_SendNak(0U, "FRAME", HOST_ERR_BAD_CS, "BAD_FRAME");
        return;
    }
    /* ESTOP remains available even before a handshake or after a timeout. */
    if (!strcmp(command, "ESTOP")) StopHostMotion();
    if (!s_session_ready && strcmp(command, "HELLO") && strcmp(command, "ESTOP")) {
        HostLink_SendNak(seq, "SESSION", HOST_ERR_REJECTED, "HELLO_REQUIRED");
        return;
    }
    HostSequenceResult_t order = HostProto_Sequence(&s_sequence, seq, command);
    if (order == HOST_SEQ_DUPLICATE) {
        if (s_cached_length) (void)BspUsbCdc_SendAsync((const uint8_t *)s_cached_response, (uint16_t)s_cached_length);
        return;
    }
    if (order != HOST_SEQ_NEW) {
        HostLink_SendNak(seq, "SEQ", HOST_ERR_BAD_ARG, order == HOST_SEQ_STALE ? "STALE_SEQ" : "SEQ_CONFLICT");
        return;
    }
    s_cached_length = 0U;
    s_handling = 1U;
    s_last_command_ms = now;
    if (!strcmp(command, "HELLO")) {
        s_session_ready = 1U;
        HostLink_SendAck(seq, "HELLO", "PROTO=3,CRC=CCITT_FALSE,WINDOW=1,HB_MS=1000,MAX_CMD=191,APP_MAX=458752");
    } else {
        Motion_MarkUserInteracted();
        size_t i;
        for (i = 0U; i < sizeof(s_cmd_routes) / sizeof(s_cmd_routes[0]); i++) {
            const HostCmdRoute_t *route = &s_cmd_routes[i];
            size_t n = strlen(route->prefix);
            if ((route->exact_match && !strcmp(command, route->prefix)) ||
                (!route->exact_match && !strncmp(command, route->prefix, n))) {
                route->handler(seq, route->exact_match ? "" : command + n, now);
                break;
            }
        }
        if (i == sizeof(s_cmd_routes) / sizeof(s_cmd_routes[0]))
            HostLink_SendNak(seq, "CMD", HOST_ERR_UNKNOWN_CMD, "UNKNOWN");
    }
    s_handling = 0U;
}

void HostLink_Init(void)
{
    ResetSession();
    s_last_command_ms = HAL_GetTick();
}

void HostLink_ProcessRx(uint32_t now)
{
    BspUsbCdc_Poll(now);
    if (BspUsbCdc_ConsumeDisconnectEvent()) {
        StopHostMotion();
        ResetSession();
    }
    if (BspUsbCdc_ConsumeConnectEvent()) {
        ResetSession();
        HostLink_SendEvent("CONNECTED", "PROTO=3,HELLO_REQUIRED");
    }
    if (BspUsbCdc_ConsumeRxFault()) {
        StopHostMotion();
        s_rx.length = 0U;
        s_rx.discard = 1U;
        s_session_ready = 0U;
        Telemetry_SetEnabled(0U);
        HostLink_SendEvent("RX_OVERFLOW", "HELLO_REQUIRED");
    }
    if (s_session_ready && (uint32_t)(now - s_last_command_ms) >= HOST_HEARTBEAT_TIMEOUT_MS) {
        StopHostMotion();
        s_session_ready = 0U;
        Telemetry_SetEnabled(0U);
        HostLink_SendEvent("LINK_TIMEOUT", "HELLO_REQUIRED");
    }
    HostProto_Expire(&s_rx, now);
    uint8_t byte;
    /* Bound work per scheduler iteration so a busy host cannot starve motion. */
    for (unsigned budget = 0U; budget < 512U && BspUsbCdc_ReadByte(&byte); budget++) {
        int result = HostProto_Feed(&s_rx, byte, now);
        if (result > 0) HandleLine(s_rx.line, now);
        else if (result < 0) HostLink_SendNak(0U, "FRAME", HOST_ERR_BAD_ARG, "DISCARDED_FRAME");
    }
}
