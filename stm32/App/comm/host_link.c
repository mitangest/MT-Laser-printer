/**
  ******************************************************************************
  * @file    host_link.c
  * @brief   USB Host <-> STM32 (CDC) 规范文本协议解析、ACK/NAK/EVT 响应与 OTA 跳转实现
  ******************************************************************************
  */

#include "host_link.h"
#include "app_buzzer.h"
#include "app_config.h"
#include "app_nvm.h"
#include "app_os.h"
#include "app_rgb.h"
#include "app_types.h"
#include "boot_shared.h"
#include "bsp_reserved_io.h"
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
    uint8_t         exact_match; /* 1=全字匹配, 0=前缀匹配 */
    HostCmdHandler_t handler;
} HostCmdRoute_t;

static char s_frame_tx_buf[HOST_FRAME_CAPACITY];
static char s_resp_body_buf[312];
static char s_cached_response[HOST_FRAME_CAPACITY];
static size_t s_cached_length;
static HostRx_t s_rx;
static HostSequence_t s_sequence;
static uint8_t s_handling;
static uint8_t s_session_ready;
static volatile uint8_t s_job_session_active;
static uint32_t s_last_command_ms;

/* 轻量纯整数定点格式化（兼容 newlib-nano 无 _printf_float 链接环境，支持 1/2/4 位小数） */
static void FormatFixed(char *buf, size_t sz, float val, uint8_t decimals)
{
    if ((buf == NULL) || (sz == 0U))
    {
        return;
    }
    if (!isfinite(val))
    {
        val = 0.0f;
    }
    int32_t scale = 10;
    if (decimals == 2U)      scale = 100;
    else if (decimals == 4U) scale = 10000;

    float scaled_f = val * (float)scale;
    int32_t scaled = (scaled_f >= 0.0f) ? (int32_t)(scaled_f + 0.5f) : (int32_t)(scaled_f - 0.5f);
    uint8_t neg = (scaled < 0) ? 1U : 0U;
    uint32_t mag = neg ? (uint32_t)(-scaled) : (uint32_t)scaled;
    uint32_t ip = mag / (uint32_t)scale;
    uint32_t fp = mag % (uint32_t)scale;

    if (decimals == 4U)
    {
        (void)snprintf(buf, sz, "%s%lu.%04lu", neg ? "-" : "", (unsigned long)ip, (unsigned long)fp);
    }
    else if (decimals == 2U)
    {
        (void)snprintf(buf, sz, "%s%lu.%02lu", neg ? "-" : "", (unsigned long)ip, (unsigned long)fp);
    }
    else
    {
        (void)snprintf(buf, sz, "%s%lu.%lu", neg ? "-" : "", (unsigned long)ip, (unsigned long)fp);
    }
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
    AppOs_LockHostTx();
    size_t len = HostProto_Encode(s_frame_tx_buf, sizeof(s_frame_tx_buf), payload);
    uint8_t ok = 0U;
    if (len != 0U) {
        if (s_handling && (!strncmp(payload, "ACK,", 4) || !strncmp(payload, "NAK,", 4))) {
            memcpy(s_cached_response, s_frame_tx_buf, len);
            s_cached_length = len;
        }
        ok = BspUsbCdc_SendAsync((const uint8_t *)s_frame_tx_buf, (uint16_t)len);
    }
    AppOs_UnlockHostTx();
    return ok;
}

void HostLink_SendAck(uint32_t seq, const char *cmd_name, const char *extra_kv)
{
    AppOs_LockHostTx();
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
    AppOs_UnlockHostTx();
}

void HostLink_SendNak(uint32_t seq, const char *cmd_name, HostErrCode_t err, const char *reason)
{
    AppOs_LockHostTx();
    const char *cname = (cmd_name != NULL) ? cmd_name : "CMD";
    const char *rstr  = (reason != NULL) ? reason : "ERR";
    (void)snprintf(s_resp_body_buf, sizeof(s_resp_body_buf), "NAK,%lu,%s,%u,%s",
                   (unsigned long)seq, cname, (unsigned)err, rstr);
    (void)HostLink_SendFrame(s_resp_body_buf);
    AppOs_UnlockHostTx();
}

void HostLink_SendEvent(const char *event_code, const char *detail)
{
    AppOs_LockHostTx();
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
    AppOs_UnlockHostTx();
}

static HAL_StatusTypeDef DispatchMotion(const MotionCmd_t *cmd, uint32_t now)
{
    if ((cmd->type != MOTION_CMD_ESTOP) &&
        (cmd->type != MOTION_CMD_STOP_ALL) &&
        (cmd->type != MOTION_CMD_GOTO_STOP))
    {
        AppRgb_ClearEstop();
    }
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
    char s_pitch[8], s_mx[8], s_my[8];
    FormatFixed(s_pitch, sizeof(s_pitch), Z_LEAD_MM_PER_REV, 1U);
    FormatFixed(s_mx,    sizeof(s_mx),    COREXY_MAX_X_MM,   1U);
    FormatFixed(s_my,    sizeof(s_my),    COREXY_MAX_Y_MM,   1U);
    char extra[320];
    (void)snprintf(extra, sizeof(extra),
                   "HW=STM32F407VE,FW=%s,PROTO=%u,USB=1,BL=1,APP_MAX=458752,HB_MS=1000,LIM=1,LASER=1,FAN=1,RGB=1,TEMP=1,Z_CUR=1,XY_OC=1,NVM=1,Z_PITCH=%s,MAX_X=%s,MAX_Y=%s,APP_ADDR=0x%08lX,PRINT=1,PQUEUE=%u,PVER=3,AIM=1,RASTER=1,RQUEUE=%u,SKEW=1,MPID=1,MDRV=1,SHZ=1,RY=1,RLAG=1,G8=1,R45=1,JOB=1,BUZZ=1",
                   APP_FW_VERSION_STR,
                   (unsigned)HOST_PROTO_VERSION,
                   s_pitch,
                   s_mx,
                   s_my,
                   (unsigned long)APP_FLASH_BASE,
                   (unsigned)PRINT_QUEUE_CAPACITY,
                   (unsigned)RASTER_QUEUE_CAP);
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
    /* 1. 最高安全优先级：中止打印、强制关光、急停三台电机并冲刷串口确保停稳 */
    (void)BspReservedIO_SetLaserDuty(0U);
    HostLink_ClearJobSession();
    AppBuzzer_NotifyStop();
    Motion_PrintAbort();
    MotionCmd_t estop_cmd = { .type = MOTION_CMD_ESTOP, .from_remote = 1U };
    (void)Motion_DispatchCmd(&estop_cmd, now);
    (void)BspUart_FlushTx(BSP_UART_M1, 20U);
    (void)BspUart_FlushTx(BSP_UART_M2, 20U);
    (void)BspUart_FlushTx(BSP_UART_M3, 20U);
    HAL_Delay(20U);

    /* 2. 关闭周期遥测，冻结其余任务并关闭预留输出，避免重启前夹杂异步遥测帧 */
    Telemetry_SetEnabled(0U);
    AppOs_EnterOtaResetLockdown();

    HostLink_SendAck(seq, "OTA_ENTER", "TRANSPORT=USB,PID=5741");
    HostLink_SendEvent("OTA_REBOOT", "ENTERING_BL");
    (void)BspUsbCdc_FlushTx(150U);
    /* 留出 25 ms 给主机 cdc_acm 完整取走 ACK 与 OTA_REBOOT 事件 */
    HAL_Delay(25U);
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
    /* 急停最高安全优先级：先强制关光、停止蜂鸣器、清除任务会话、锁存 WS2812B 全红警示，再停三轴电机 */
    (void)BspReservedIO_SetLaserDuty(0U);
    HostLink_ClearJobSession();
    AppBuzzer_NotifyStop();
    AppRgb_SetEstopActive(1U);
    MotionCmd_t cmd = { .type = MOTION_CMD_ESTOP };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    Telemetry_RequestUrgent();
    ReplyMotionStatus(seq, "ESTOP", st);
}

static void Cmd_Stop(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    /* 常规停止同样立即关光，保留排烟风扇状态以便停机后继续排烟 */
    (void)BspReservedIO_SetLaserDuty(0U);
    MotionCmd_t cmd = { .type = MOTION_CMD_STOP_ALL };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    Telemetry_RequestUrgent();
    ReplyMotionStatus(seq, "STOP", st);
}

static void Cmd_Fan(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    uint8_t next_en = 0U;
    if ((strcmp(arg, "1") == 0) || (strcmp(arg, "ON") == 0))
    {
        next_en = 1U;
    }
    else if ((strcmp(arg, "0") == 0) || (strcmp(arg, "OFF") == 0))
    {
        next_en = 0U;
    }
    else if (strcmp(arg, "TOGGLE") == 0)
    {
        next_en = (BspReservedIO_GetFanEnable() != 0U) ? 0U : 1U;
    }
    else
    {
        HostLink_SendNak(seq, "FAN", HOST_ERR_BAD_ARG, "EXPECT_1_0_TOGGLE");
        return;
    }

    if (BspReservedIO_SetFanEnable(next_en) != HAL_OK)
    {
        HostLink_SendNak(seq, "FAN", HOST_ERR_REJECTED, "IO_NOT_READY");
        return;
    }

    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "FAN", (next_en != 0U) ? "EN=1" : "EN=0");
}

static void Cmd_Laser(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    int32_t permille = 0;
    if (strcmp(arg, "OFF") == 0)
    {
        permille = 0;
    }
    else if ((ParseIntStrict(arg, &permille, NULL) == 0U) ||
             (permille < 0) ||
             (permille > (int32_t)BSP_RESERVED_DUTY_MAX))
    {
        HostLink_SendNak(seq, "LASER", HOST_ERR_BAD_ARG, "EXPECT_0_1000");
        return;
    }

    if ((permille > 0) && (Motion_PrintIsActive() != 0U))
    {
        HostLink_SendNak(seq, "LASER", HOST_ERR_BUSY, "PRINT_ACTIVE");
        return;
    }
    if ((permille > 0) && (Motion_IsOverTemp() != 0U))
    {
        HostLink_SendNak(seq, "LASER", HOST_ERR_REJECTED, "OVER_TEMP");
        return;
    }

    Motion_ClearAim();
    if (BspReservedIO_SetLaserDuty((uint16_t)permille) != HAL_OK)
    {
        HostLink_SendNak(seq, "LASER", HOST_ERR_REJECTED, "IO_NOT_READY");
        return;
    }
    if (permille > 0)
    {
        AppRgb_ClearEstop();
    }

    char extra[24];
    (void)snprintf(extra, sizeof(extra), "PWR=%ld", (long)permille);
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "LASER", extra);
}

static uint8_t ParseByteStrict(const char *s, uint8_t *out_val, const char **end_out)
{
    int32_t v = 0;
    if ((ParseIntStrict(s, &v, end_out) == 0U) || (v < 0) || (v > 255))
    {
        return 0U;
    }
    *out_val = (uint8_t)v;
    return 1U;
}

static void Cmd_Rgb(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    if (strcmp(arg, "OFF") == 0)
    {
        AppRgb_SetOff();
    }
    else if (strcmp(arg, "RESUME") == 0)
    {
        AppRgb_ClearEstop();
    }
    else if (strcmp(arg, "AUTO") == 0)
    {
        AppRgb_SetAuto(0U, 0U);
    }
    else if (strncmp(arg, "AUTO,", 5U) == 0)
    {
        uint8_t bri = 0U;
        if (ParseByteStrict(arg + 5U, &bri, NULL) == 0U)
        {
            HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
            return;
        }
        AppRgb_SetAuto(1U, bri);
    }
    else if (strncmp(arg, "BRI,", 4U) == 0)
    {
        uint8_t bri = 0U;
        if (ParseByteStrict(arg + 4U, &bri, NULL) == 0U)
        {
            HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
            return;
        }
        AppRgb_SetBrightness(bri);
    }
    else if ((strncmp(arg, "SOLID,", 6U) == 0) || (strncmp(arg, "BREATH,", 7U) == 0))
    {
        AppRgbMode_t mode = (arg[0] == 'B') ? APP_RGB_MODE_BREATH : APP_RGB_MODE_SOLID;
        const char  *p    = (arg[0] == 'B') ? (arg + 7U) : (arg + 6U);
        const char  *next = NULL;
        uint8_t r = 0U, g = 0U, b = 0U, bri = 0U, has_bri = 0U;

        if ((ParseByteStrict(p, &r, &next) == 0U) || (next == NULL) || (*next != ','))
        {
            HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
            return;
        }
        if ((ParseByteStrict(next + 1U, &g, &next) == 0U) || (next == NULL) || (*next != ','))
        {
            HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
            return;
        }
        if (ParseByteStrict(next + 1U, &b, &next) == 0U)
        {
            HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
            return;
        }
        if (*next == ',')
        {
            if (ParseByteStrict(next + 1U, &bri, NULL) == 0U)
            {
                HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
                return;
            }
            has_bri = 1U;
        }
        else if (*next != '\0')
        {
            HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
            return;
        }
        AppRgb_SetManual(mode, r, g, b, has_bri, bri);
    }
    else
    {
        HostLink_SendNak(seq, "RGB", HOST_ERR_BAD_ARG, "BAD_RGB_ARG");
        return;
    }

    AppRgbSnapshot_t rs;
    AppRgb_GetSnapshot(&rs);
    char extra[72];
    (void)snprintf(extra, sizeof(extra), "MODE=%s,HEX=%02X%02X%02X,BRI=%u,OVR=%s",
                   AppRgb_ModeName(rs.mode),
                   (unsigned)rs.eff_r, (unsigned)rs.eff_g, (unsigned)rs.eff_b,
                   (unsigned)rs.brightness,
                   AppRgb_OverrideName(rs.override_state));
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "RGB", extra);
}

static void Cmd_Buzz(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    if ((strcmp(arg, "ALARM") == 0) || (strcmp(arg, "ON") == 0) || (strcmp(arg, "1") == 0))
    {
        AppBuzzer_NotifyAlarm();
        HostLink_SendAck(seq, "BUZZ", "MODE=ALARM");
    }
    else if ((strcmp(arg, "BEEP") == 0) || (strcmp(arg, "SHORT") == 0))
    {
        AppBuzzer_NotifyShortBeep();
        HostLink_SendAck(seq, "BUZZ", "MODE=BEEP");
    }
    else if ((strcmp(arg, "OFF") == 0) || (strcmp(arg, "0") == 0) || (strcmp(arg, "STOP") == 0))
    {
        AppBuzzer_NotifyStop();
        HostLink_SendAck(seq, "BUZZ", "MODE=OFF");
    }
    else
    {
        HostLink_SendNak(seq, "BUZZ", HOST_ERR_BAD_ARG, "EXPECT_ALARM_BEEP_OFF");
    }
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
        ReplyMotionStatus(seq, "HOLD", st);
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
            (rpm_in < 8) || (rpm_in > (int32_t)MOTION_MAX_RPM))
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
    ReplyMotionStatus(seq, "HOLD", st);
}

static void Cmd_ZHold(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = {0};

    if ((strcmp(arg, "STOP") == 0) || (strcmp(arg, "0") == 0))
    {
        cmd.type = MOTION_CMD_Z_HOLD_STOP;
        HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
        ReplyMotionStatus(seq, "Z_HOLD", st);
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
    ReplyMotionStatus(seq, "Z_HOLD", st);
}

static void Cmd_ZZero(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    MotionCmd_t cmd = { .type = MOTION_CMD_Z_ZERO };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    ReplyMotionStatus(seq, "Z_ZERO", st);
}

static void FormatZCfgSummary(char *buf, size_t sz, const ZCurrentConfig_t *cfg,
                              const XYOvercurrentConfig_t *xy_cfg, uint8_t saved_nvm)
{
    char s_hback[16], s_pmax[16], s_pret[16], s_pitch[16], s_skew[16];
    FormatFixed(s_hback, sizeof(s_hback), cfg->home_backoff_mm,  1U);
    FormatFixed(s_pmax,  sizeof(s_pmax),  cfg->probe_max_mm,     1U);
    FormatFixed(s_pret,  sizeof(s_pret),  cfg->probe_retract_mm, 1U);
    FormatFixed(s_pitch, sizeof(s_pitch), Z_LEAD_MM_PER_REV,     1U);

    int32_t skew_e4 = (xy_cfg->skew_e5 >= 0)
                          ? (((int32_t)xy_cfg->skew_e5 + 5) / 10)
                          : (((int32_t)xy_cfg->skew_e5 - 5) / 10);
    uint8_t  sk_neg = (skew_e4 < 0) ? 1U : 0U;
    uint32_t sk_mag = sk_neg ? (uint32_t)(-skew_e4) : (uint32_t)skew_e4;
    (void)snprintf(s_skew, sizeof(s_skew), "%s%lu.%04lu",
                   sk_neg ? "-" : "",
                   (unsigned long)(sk_mag / 10000UL),
                   (unsigned long)(sk_mag % 10000UL));

    uint16_t rbl_cmm = (uint16_t)((xy_cfg->raster_bl_um + 5U) / 10U);
    if (rbl_cmm > 300U) rbl_cmm = 300U;

    (void)snprintf(buf, sz,
                   "HRPM=%u,HMA=%u,HMS=%u,HSLR=%u,HTMO=%lu,HBACK=%s,PRPM=%u,PMA=%u,PMS=%u,PMAX=%s,PRET=%s,XYMA=%u,XYMS=%u,PITCH=%s,NVM=%u,SKEW=%s,SHZ=%u.%u,RLAG=%u.%u,RBL=%u.%02u",
                   (unsigned)cfg->home_rpm,
                   (unsigned)cfg->home_sl_ma,
                   (unsigned)cfg->home_sl_ms,
                   (unsigned)cfg->home_sl_rpm,
                   (unsigned long)cfg->home_timeout_ms,
                   s_hback,
                   (unsigned)cfg->probe_rpm,
                   (unsigned)cfg->probe_ma,
                   (unsigned)cfg->probe_ms,
                   s_pmax,
                   s_pret,
                   (unsigned)xy_cfg->oc_ma,
                   (unsigned)xy_cfg->oc_ms,
                   s_pitch,
                   (unsigned)saved_nvm,
                   s_skew,
                   (unsigned)(xy_cfg->shaper_hz_x10 / 10U),
                   (unsigned)(xy_cfg->shaper_hz_x10 % 10U),
                   (unsigned)(xy_cfg->raster_lag_x10 / 10U),
                   (unsigned)(xy_cfg->raster_lag_x10 % 10U),
                   (unsigned)(rbl_cmm / 100U),
                   (unsigned)(rbl_cmm % 100U));
}

static void Cmd_ZHome(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    /* Z 轴向上碰撞回零前强制关光，防止带光运动 */
    (void)BspReservedIO_SetLaserDuty(0U);

    MotionCmd_t cmd = { .type = MOTION_CMD_Z_HOME };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if (st == HAL_OK)
    {
        ZCurrentConfig_t cfg;
        Motion_GetZConfig(&cfg);
        char extra[64];
        (void)snprintf(extra, sizeof(extra), "RPM=%u,MA=%u,MS=%u",
                       (unsigned)cfg.home_rpm,
                       (unsigned)cfg.home_sl_ma,
                       (unsigned)cfg.home_sl_ms);
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "Z_HOME", extra);
    }
    else
    {
        ReplyMotionStatus(seq, "Z_HOME", st);
    }
}

static void Cmd_ZProbe(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    /* 向下接触测高功能已取消，强制关光并明确拒绝旧命令 */
    (void)BspReservedIO_SetLaserDuty(0U);
    HostLink_SendNak(seq, "Z_PROBE", HOST_ERR_REJECTED, "PROBE_DISABLED");
}

static void Cmd_ZCfg(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    ZCurrentConfig_t cfg;
    XYOvercurrentConfig_t xy_cfg;
    Motion_GetZConfig(&cfg);
    Motion_GetXYOvercurrentConfig(&xy_cfg);
    uint8_t saved_nvm = AppNvm_HasValidRecord();

    if ((arg != NULL) && (arg[0] != '\0'))
    {
        ZCurrentConfig_t prev_z = cfg;
        const char *p = arg;
        while (*p != '\0')
        {
            const char *eq = strchr(p, '=');
            if ((eq == NULL) || (eq == p))
            {
                HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "BAD_Z_CFG");
                return;
            }
            size_t klen = (size_t)(eq - p);
            const char *val_str = eq + 1;
            const char *next = NULL;

            if ((klen == 5U && strncmp(p, "HBACK", 5U) == 0) ||
                (klen == 4U && strncmp(p, "PMAX", 4U) == 0) ||
                (klen == 4U && strncmp(p, "PRET", 4U) == 0) ||
                (klen == 4U && strncmp(p, "SKEW", 4U) == 0) ||
                (klen == 4U && strncmp(p, "RLAG", 4U) == 0) ||
                (klen == 3U && strncmp(p, "RBL", 3U) == 0) ||
                (klen == 3U && strncmp(p, "SHZ", 3U) == 0))
            {
                float fval = 0.0f;
                if (ParseFloatStrict(val_str, &fval, &next) == 0U)
                {
                    HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "BAD_Z_CFG_VAL");
                    return;
                }
                if (klen == 5U)                       cfg.home_backoff_mm  = fval;
                else if (strncmp(p, "PMAX", 4U) == 0) cfg.probe_max_mm     = fval;
                else if (strncmp(p, "PRET", 4U) == 0) cfg.probe_retract_mm = fval;
                else if (strncmp(p, "RLAG", 4U) == 0)
                {
                    float scaled = fval * 10.0f;
                    if (!isfinite(scaled) || (scaled < -0.5f) ||
                        (scaled > (float)XY_RASTER_LAG_MAX_X10 + 0.5f))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    int32_t lag_i = (int32_t)(scaled + 0.5f);
                    if ((lag_i < 0) || (lag_i > (int32_t)XY_RASTER_LAG_MAX_X10))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    xy_cfg.raster_lag_x10 = (uint16_t)lag_i;
                }
                else if (klen == 3U && strncmp(p, "RBL", 3U) == 0)
                {
                    float scaled = fval * 1000.0f;
                    if (!isfinite(scaled) || (scaled < -0.5f) ||
                        (scaled > (float)XY_RASTER_BL_MAX_UM + 0.5f))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    int32_t bl_i = (int32_t)(scaled + 0.5f);
                    if ((bl_i < 0) || (bl_i > (int32_t)XY_RASTER_BL_MAX_UM))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    xy_cfg.raster_bl_um = (uint16_t)bl_i;
                }
                else if (klen == 3U)
                {
                    float scaled = fval * 10.0f;
                    if (!isfinite(scaled) || (scaled < (float)XY_SHAPER_HZ_MIN_X10 - 0.5f) ||
                        (scaled > (float)XY_SHAPER_HZ_MAX_X10 + 0.5f))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    int32_t shz_i = (int32_t)(scaled + 0.5f);
                    if ((shz_i < (int32_t)XY_SHAPER_HZ_MIN_X10) || (shz_i > (int32_t)XY_SHAPER_HZ_MAX_X10))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    xy_cfg.shaper_hz_x10 = (uint16_t)shz_i;
                }
                else
                {
                    float scaled = fval * 100000.0f;
                    if (!isfinite(scaled) || (scaled < (float)XY_SKEW_MIN_E5 - 0.5f) || (scaled > (float)XY_SKEW_MAX_E5 + 0.5f))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    int32_t skew_i = (scaled >= 0.0f) ? (int32_t)(scaled + 0.5f) : (int32_t)(scaled - 0.5f);
                    if ((skew_i < XY_SKEW_MIN_E5) || (skew_i > XY_SKEW_MAX_E5))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    xy_cfg.skew_e5 = (int16_t)skew_i;
                }
            }
            else
            {
                int32_t ival = 0;
                if ((ParseIntStrict(val_str, &ival, &next) == 0U) ||
                    ((next != NULL) && (*next != '\0') && (*next != ',')))
                {
                    HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "BAD_Z_CFG_VAL");
                    return;
                }
                if (klen == 4U && strncmp(p, "HTMO", 4U) == 0)
                {
                    if ((ival < 0) || (ival > 60000))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    cfg.home_timeout_ms = (uint32_t)ival;
                }
                else
                {
                    if ((ival < 0) || (ival > 65535))
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
                        return;
                    }
                    if (klen == 4U && strncmp(p, "HRPM", 4U) == 0)      cfg.home_rpm    = (uint16_t)ival;
                    else if (klen == 3U && strncmp(p, "HMA", 3U) == 0)  cfg.home_sl_ma  = (uint16_t)ival;
                    else if (klen == 3U && strncmp(p, "HMS", 3U) == 0)  cfg.home_sl_ms  = (uint16_t)ival;
                    else if (klen == 4U && strncmp(p, "HSLR", 4U) == 0) cfg.home_sl_rpm = (uint16_t)ival;
                    else if (klen == 4U && strncmp(p, "PRPM", 4U) == 0) cfg.probe_rpm   = (uint16_t)ival;
                    else if (klen == 3U && strncmp(p, "PMA", 3U) == 0)  cfg.probe_ma    = (uint16_t)ival;
                    else if (klen == 3U && strncmp(p, "PMS", 3U) == 0)  cfg.probe_ms    = (uint16_t)ival;
                    else if (klen == 4U && strncmp(p, "XYMA", 4U) == 0) xy_cfg.oc_ma    = (uint16_t)ival;
                    else if (klen == 4U && strncmp(p, "XYMS", 4U) == 0) xy_cfg.oc_ms    = (uint16_t)ival;
                    else
                    {
                        HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "UNKNOWN_Z_KEY");
                        return;
                    }
                }
            }

            if ((next == NULL) || (*next == '\0'))
            {
                break;
            }
            if (*next != ',')
            {
                HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "BAD_Z_CFG");
                return;
            }
            p = next + 1;
            if (*p == '\0')
            {
                HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "BAD_Z_CFG");
                return;
            }
        }

        if (Motion_ValidateXYOvercurrentConfig(&xy_cfg) == 0U)
        {
            HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
            return;
        }
        HAL_StatusTypeDef st = Motion_SetZConfig(&cfg);
        if (st == HAL_BUSY)
        {
            HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BUSY, "Z_BUSY");
            return;
        }
        if (st != HAL_OK)
        {
            HostLink_SendNak(seq, "Z_CFG", HOST_ERR_BAD_ARG, "Z_CFG_RANGE");
            return;
        }
        HAL_StatusTypeDef xyst = Motion_SetXYOvercurrentConfig(&xy_cfg);
        if (xyst != HAL_OK)
        {
            (void)Motion_SetZConfig(&prev_z);
            HostLink_SendNak(seq, "Z_CFG", (xyst == HAL_BUSY) ? HOST_ERR_BUSY : HOST_ERR_BAD_ARG,
                             (xyst == HAL_BUSY) ? "XY_BUSY" : "Z_CFG_RANGE");
            return;
        }
        Motion_GetZConfig(&cfg);
        Motion_GetXYOvercurrentConfig(&xy_cfg);
        saved_nvm = AppNvm_SaveThresholds(&cfg, &xy_cfg);
    }

    char extra[280];
    FormatZCfgSummary(extra, sizeof(extra), &cfg, &xy_cfg, saved_nvm);
    HostLink_SendAck(seq, "Z_CFG", extra);
}

static void FormatPidSummary(char *buf, size_t sz, const MotorPidSnapshot_t *s)
{
    (void)snprintf(buf, sz,
                   "M1MS=%u,M2MS=%u,M1V=%u,M1KP=%lu,M1KI=%lu,M1KD=%lu,M2V=%u,M2KP=%lu,M2KI=%lu,M2KD=%lu",
                   (unsigned)s->m1_microsteps,
                   (unsigned)s->m2_microsteps,
                   (unsigned)s->m1_pid_valid,
                   (unsigned long)s->m1_kp,
                   (unsigned long)s->m1_ki,
                   (unsigned long)s->m1_kd,
                   (unsigned)s->m2_pid_valid,
                   (unsigned long)s->m2_kp,
                   (unsigned long)s->m2_ki,
                   (unsigned long)s->m2_kd);
}

static void Cmd_MPid(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    MotorPidSnapshot_t snap;
    memset(&snap, 0, sizeof(snap));

    if ((arg == NULL) || (arg[0] == '\0'))
    {
        HAL_StatusTypeDef st = Motion_ReadXYPid(&snap);
        if (st == HAL_BUSY)
        {
            HostLink_SendNak(seq, "MPID", HOST_ERR_BUSY, "XY_BUSY");
            return;
        }
        char extra[160];
        FormatPidSummary(extra, sizeof(extra), &snap);
        HostLink_SendAck(seq, "MPID", extra);
        return;
    }

    /* 解析 MPID=KP=30000,KI=50,KD=45000[,SAVE=0|1][,M=1|2|XY] */
    uint8_t  mask = 0x03U;
    uint8_t  save = 0U;
    uint8_t  has_kp = 0U, has_ki = 0U, has_kd = 0U;
    uint32_t kp = 0UL, ki = 0UL, kd = 0UL;
    const char *p = arg;
    while (*p != '\0')
    {
        const char *eq = strchr(p, '=');
        if ((eq == NULL) || (eq == p))
        {
            HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "BAD_MPID_ARG");
            return;
        }
        size_t klen = (size_t)(eq - p);
        const char *val_str = eq + 1;
        const char *next = NULL;

        if ((klen == 1U) && (*p == 'M'))
        {
            if (strncmp(val_str, "XY", 2U) == 0)
            {
                mask = 0x03U;
                next = val_str + 2;
            }
            else if (*val_str == '1')
            {
                mask = 0x01U;
                next = val_str + 1;
            }
            else if (*val_str == '2')
            {
                mask = 0x02U;
                next = val_str + 1;
            }
            else
            {
                HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "BAD_MPID_TARGET");
                return;
            }
        }
        else
        {
            int32_t ival = 0;
            if ((ParseIntStrict(val_str, &ival, &next) == 0U) ||
                ((next != NULL) && (*next != '\0') && (*next != ',')))
            {
                HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "BAD_MPID_VAL");
                return;
            }
            if ((klen == 2U) && (strncmp(p, "KP", 2U) == 0))
            {
                if ((ival < 1000) || (ival > 200000)) { HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "MPID_RANGE"); return; }
                kp = (uint32_t)ival;
                has_kp = 1U;
            }
            else if ((klen == 2U) && (strncmp(p, "KI", 2U) == 0))
            {
                if ((ival < 0) || (ival > 10000)) { HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "MPID_RANGE"); return; }
                ki = (uint32_t)ival;
                has_ki = 1U;
            }
            else if ((klen == 2U) && (strncmp(p, "KD", 2U) == 0))
            {
                if ((ival < 0) || (ival > 200000)) { HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "MPID_RANGE"); return; }
                kd = (uint32_t)ival;
                has_kd = 1U;
            }
            else if ((klen == 4U) && (strncmp(p, "SAVE", 4U) == 0))
            {
                if ((ival != 0) && (ival != 1)) { HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "MPID_RANGE"); return; }
                save = (uint8_t)ival;
            }
            else
            {
                HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "UNKNOWN_MPID_KEY");
                return;
            }
        }

        if ((next == NULL) || (*next == '\0')) break;
        if (*next != ',') { HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "BAD_MPID_ARG"); return; }
        p = next + 1;
        if (*p == '\0') { HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "BAD_MPID_ARG"); return; }
    }

    if ((has_kp == 0U) || (has_ki == 0U) || (has_kd == 0U))
    {
        HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "MISSING_PID_FIELD");
        return;
    }

    HAL_StatusTypeDef st = Motion_SetXYPid(mask, save, kp, ki, kd, &snap);
    if (st == HAL_BUSY)
    {
        HostLink_SendNak(seq, "MPID", HOST_ERR_BUSY, "XY_BUSY");
        return;
    }
    if (st != HAL_OK)
    {
        HostLink_SendNak(seq, "MPID", HOST_ERR_BAD_ARG, "MPID_TX_FAIL");
        return;
    }

    char extra[160];
    FormatPidSummary(extra, sizeof(extra), &snap);
    HostLink_SendAck(seq, "MPID", extra);
}

static void FormatDrvSummary(char *buf, size_t sz, const MotorDrvSnapshot_t *s)
{
    (void)snprintf(buf, sz,
                   "M1CV=%u,M1FW=%u,M1HW=%u,M1PM=%u,M1MS=%u,M1IP=%u,M1OM=%u,M1LM=%u,M1PW=%u,"
                   "M2CV=%u,M2FW=%u,M2HW=%u,M2PM=%u,M2MS=%u,M2IP=%u,M2OM=%u,M2LM=%u,M2PW=%u",
                   (unsigned)s->m1_cfg_valid,
                   (unsigned)(s->m1_ver_valid ? s->m1_fw_ver : 0U),
                   (unsigned)(s->m1_ver_valid ? s->m1_hw_ver : 0U),
                   (unsigned)s->m1_pul_mode,
                   (unsigned)s->m1_microsteps,
                   (unsigned)s->m1_mstep_interp,
                   (unsigned)s->m1_open_ma,
                   (unsigned)s->m1_limit_ma,
                   (unsigned)s->m1_pos_win_ddeg,
                   (unsigned)s->m2_cfg_valid,
                   (unsigned)(s->m2_ver_valid ? s->m2_fw_ver : 0U),
                   (unsigned)(s->m2_ver_valid ? s->m2_hw_ver : 0U),
                   (unsigned)s->m2_pul_mode,
                   (unsigned)s->m2_microsteps,
                   (unsigned)s->m2_mstep_interp,
                   (unsigned)s->m2_open_ma,
                   (unsigned)s->m2_limit_ma,
                   (unsigned)s->m2_pos_win_ddeg);
}

static void Cmd_MDrv(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    MotorDrvSnapshot_t snap;
    memset(&snap, 0, sizeof(snap));

    if ((arg == NULL) || (arg[0] == '\0'))
    {
        HAL_StatusTypeDef st = Motion_ReadXYDrvConfig(&snap);
        if (st == HAL_BUSY)
        {
            HostLink_SendNak(seq, "MDRV", HOST_ERR_BUSY, "XY_BUSY");
            return;
        }
        char extra[224];
        FormatDrvSummary(extra, sizeof(extra), &snap);
        HostLink_SendAck(seq, "MDRV", extra);
        return;
    }

    uint8_t  has_ms = 0U, has_mode = 0U;
    uint16_t mstep = 0U, open_ma = 0U;
    uint8_t  mode_closed = 1U, save = 0U;
    const char *p = arg;
    while (*p != '\0')
    {
        const char *eq = strchr(p, '=');
        if ((eq == NULL) || (eq == p))
        {
            HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "BAD_MDRV_ARG");
            return;
        }
        size_t klen = (size_t)(eq - p);
        const char *val_str = eq + 1;
        const char *next = NULL;

        if ((klen == 4U) && (strncmp(p, "MODE", 4U) == 0))
        {
            if (strncmp(val_str, "OPEN", 4U) == 0)
            {
                mode_closed = 0U;
                next = val_str + 4;
                has_mode = 1U;
            }
            else if (strncmp(val_str, "CLOSED", 6U) == 0)
            {
                mode_closed = 1U;
                next = val_str + 6;
                has_mode = 1U;
            }
            else
            {
                HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "BAD_MDRV_MODE");
                return;
            }
        }
        else
        {
            int32_t ival = 0;
            if ((ParseIntStrict(val_str, &ival, &next) == 0U) ||
                ((next != NULL) && (*next != '\0') && (*next != ',')))
            {
                HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "BAD_MDRV_VAL");
                return;
            }
            if ((klen == 2U) && (strncmp(p, "MS", 2U) == 0))
            {
                if ((ival != 8) && (ival != 16) && (ival != 32) && (ival != 64) && (ival != 128))
                {
                    HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "MDRV_RANGE");
                    return;
                }
                mstep = (uint16_t)ival;
                has_ms = 1U;
            }
            else if ((klen == 3U) && (strncmp(p, "OMA", 3U) == 0))
            {
                if ((ival < 400) || (ival > 1800))
                {
                    HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "MDRV_RANGE");
                    return;
                }
                open_ma = (uint16_t)ival;
            }
            else if ((klen == 4U) && (strncmp(p, "SAVE", 4U) == 0))
            {
                if ((ival != 0) && (ival != 1))
                {
                    HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "MDRV_RANGE");
                    return;
                }
                save = (uint8_t)ival;
            }
            else
            {
                HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "UNKNOWN_MDRV_KEY");
                return;
            }
        }

        if ((next == NULL) || (*next == '\0')) break;
        if (*next != ',') { HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "BAD_MDRV_ARG"); return; }
        p = next + 1;
        if (*p == '\0') { HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "BAD_MDRV_ARG"); return; }
    }

    if ((has_ms == has_mode) || ((has_ms != 0U) && (open_ma != 0U)))
    {
        HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "BAD_MDRV_OP");
        return;
    }

    HAL_StatusTypeDef st = (has_ms != 0U)
                               ? Motion_SetXYMicrostep(mstep, save, &snap)
                               : Motion_SetXYLoopMode(mode_closed, open_ma, save, &snap);
    if (st == HAL_BUSY)
    {
        HostLink_SendNak(seq, "MDRV", HOST_ERR_BUSY, "XY_BUSY");
        return;
    }
    if (st != HAL_OK)
    {
        HostLink_SendNak(seq, "MDRV", HOST_ERR_BAD_ARG, "MDRV_TX_FAIL");
        return;
    }

    char extra[224];
    FormatDrvSummary(extra, sizeof(extra), &snap);
    HostLink_SendAck(seq, "MDRV", extra);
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

/* GOTO and STEP share syntax and validation; preserve command-specific defaults/errors. */
static void Cmd_MoveXY(uint32_t seq, const char *arg, uint32_t now, uint8_t relative)
{
    const char *name = relative ? "STEP" : "GOTO";
    MotionCmd_t cmd = {
        .type = relative ? MOTION_CMD_GOTO_REL : MOTION_CMD_GOTO_ABS,
        .rpm = relative ? 65U : 80U
    };
    const char *next;
    if (!ParseFloatStrict(arg, &cmd.x, &next) || *next != ',') {
        HostLink_SendNak(seq, name, HOST_ERR_BAD_ARG, relative ? "EXPECT_DX_DY" : "EXPECT_X_Y");
        return;
    }
    if (!ParseFloatStrict(next + 1, &cmd.y, &next)) {
        HostLink_SendNak(seq, name, HOST_ERR_BAD_ARG, relative ? "BAD_DY" : "BAD_Y");
        return;
    }
    if (*next == ',') {
        int32_t rpm;
        if (!ParseIntStrict(next + 1, &rpm, NULL) || rpm < 8 || rpm > (int32_t)MOTION_MAX_RPM) {
            HostLink_SendNak(seq, name, HOST_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        cmd.rpm = (uint16_t)rpm;
    }
    ReplyMotionStatus(seq, name, DispatchMotion(&cmd, now));
}

static void Cmd_GotoAbs(uint32_t seq, const char *arg, uint32_t now)
{
    Cmd_MoveXY(seq, arg, now, 0U);
}

static void Cmd_StepRel(uint32_t seq, const char *arg, uint32_t now)
{
    Cmd_MoveXY(seq, arg, now, 1U);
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

static void Cmd_Home(uint32_t seq, const char *arg, uint32_t now)
{
    if (strcmp(arg, "Z") == 0)
    {
        /* Z 轴向上碰撞回零前强制关光，防止带光寻零 */
        (void)BspReservedIO_SetLaserDuty(0U);
        MotionCmd_t zcmd = { .type = MOTION_CMD_Z_HOME };
        HAL_StatusTypeDef zst = DispatchMotion(&zcmd, now);
        if (zst == HAL_OK)
        {
            Telemetry_RequestUrgent();
            HostLink_SendAck(seq, "HOME", "AXES=Z");
        }
        else
        {
            ReplyMotionStatus(seq, "HOME", zst);
        }
        return;
    }

    HomeAxes_t axes = HOME_AXES_XYZ;
    const char *label = "XYZ";
    if ((arg[0] == '\0') || (strcmp(arg, "XYZ") == 0) || (strcmp(arg, "ALL") == 0))
    {
        axes  = HOME_AXES_XYZ;
        label = "XYZ";
    }
    else if (strcmp(arg, "XY") == 0)
    {
        axes  = HOME_AXES_XY;
        label = "XY";
    }
    else if (strcmp(arg, "X") == 0)
    {
        axes  = HOME_AXES_X;
        label = "X";
    }
    else if (strcmp(arg, "Y") == 0)
    {
        axes  = HOME_AXES_Y;
        label = "Y";
    }
    else
    {
        HostLink_SendNak(seq, "HOME", HOST_ERR_BAD_ARG, "EXPECT_XYZ_XY_X_Y_Z");
        return;
    }

    /* 回零前强制关光，防止带光寻零 */
    (void)BspReservedIO_SetLaserDuty(0U);

    MotionCmd_t cmd = {
        .type     = MOTION_CMD_HOME,
        .param_u8 = (uint8_t)axes
    };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if (st == HAL_OK)
    {
        char extra[24];
        (void)snprintf(extra, sizeof(extra), "AXES=%s", label);
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "HOME", extra);
    }
    else
    {
        ReplyMotionStatus(seq, "HOME", st);
    }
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

/* ======================== 5% 弱光瞄准、Z 精准定位与实时打印队列命令 ======================== */

static uint8_t ParseU32Field(const char **pp, uint32_t *out_val, uint8_t require_comma)
{
    int32_t v = 0;
    const char *next = NULL;
    if ((pp == NULL) || (*pp == NULL) || (out_val == NULL) ||
        (ParseIntStrict(*pp, &v, &next) == 0U) || (v < 0) || (next == NULL))
    {
        return 0U;
    }
    if (require_comma != 0U)
    {
        if (*next != ',') return 0U;
        *pp = next + 1;
    }
    else
    {
        if ((*next != '\0') && (*next != ',')) return 0U;
        *pp = next;
    }
    *out_val = (uint32_t)v;
    return 1U;
}

static uint8_t ParseI32Field(const char **pp, int32_t *out_val, uint8_t require_comma)
{
    int32_t v = 0;
    const char *next = NULL;
    if ((pp == NULL) || (*pp == NULL) || (out_val == NULL) ||
        (ParseIntStrict(*pp, &v, &next) == 0U) || (next == NULL))
    {
        return 0U;
    }
    if (require_comma != 0U)
    {
        if (*next != ',') return 0U;
        *pp = next + 1;
    }
    else
    {
        if ((*next != '\0') && (*next != ',')) return 0U;
        *pp = next;
    }
    *out_val = v;
    return 1U;
}

static void ReplyPrintResultError(uint32_t seq, const char *cmd_name, PrintResult_t res)
{
    switch (res)
    {
        case PRINT_RESULT_QUEUE_FULL:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_BUSY, "QUEUE_FULL");
            break;
        case PRINT_RESULT_BUSY:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_BUSY, "PRINT_BUSY");
            break;
        case PRINT_RESULT_SEQUENCE:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_BAD_ARG, "SEG_CONFLICT");
            break;
        case PRINT_RESULT_BAD_ARGUMENT:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_BAD_ARG, "BAD_PRINT_ARG");
            break;
        case PRINT_RESULT_UNSUPPORTED:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_BAD_ARG, "UNSUPPORTED_SEG");
            break;
        case PRINT_RESULT_INTERLOCK:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_REJECTED, "INTERLOCK");
            break;
        case PRINT_RESULT_BAD_STATE:
        default:
            HostLink_SendNak(seq, cmd_name, HOST_ERR_REJECTED, "BAD_STATE");
            break;
    }
}

static void Cmd_Aim(uint32_t seq, const char *arg, uint32_t now)
{
    MotionCmd_t cmd = { .type = MOTION_CMD_AIM_SET, .from_remote = 1U };
    if ((strcmp(arg, "OFF") == 0) || (strcmp(arg, "0") == 0))
    {
        cmd.param_u8 = 0U;
        cmd.rpm      = 0U;
        HAL_StatusTypeDef st = Motion_DispatchCmd(&cmd, now);
        if (st == HAL_OK)
        {
            Telemetry_RequestUrgent();
            HostLink_SendAck(seq, "AIM", "EN=0,PWR=0");
        }
        else
        {
            ReplyMotionStatus(seq, "AIM", st);
        }
        return;
    }

    uint16_t permille = AIM_DEFAULT_PERMILLE;
    if (strcmp(arg, "ON") == 0)
    {
        permille = AIM_DEFAULT_PERMILLE;
    }
    else if (strncmp(arg, "ON,", 3U) == 0)
    {
        int32_t p = 0;
        if ((ParseIntStrict(arg + 3U, &p, NULL) == 0U) ||
            (p < (int32_t)AIM_MIN_PERMILLE) || (p > (int32_t)AIM_MAX_PERMILLE))
        {
            HostLink_SendNak(seq, "AIM", HOST_ERR_BAD_ARG, "EXPECT_5_50");
            return;
        }
        permille = (uint16_t)p;
    }
    else
    {
        HostLink_SendNak(seq, "AIM", HOST_ERR_BAD_ARG, "EXPECT_ON_OFF");
        return;
    }

    cmd.param_u8 = 1U;
    cmd.rpm      = permille;
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if (st == HAL_OK)
    {
        char extra[32];
        (void)snprintf(extra, sizeof(extra), "EN=1,PWR=%u", (unsigned)permille);
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "AIM", extra);
    }
    else if (st == HAL_BUSY)
    {
        HostLink_SendNak(seq, "AIM", HOST_ERR_BUSY, "AIM_BUSY");
    }
    else
    {
        HostLink_SendNak(seq, "AIM", HOST_ERR_REJECTED, "AIM_INTERLOCK");
    }
}

static void Cmd_ZGoto(uint32_t seq, const char *arg, uint32_t now)
{
    float z_mm = 0.0f;
    const char *next = NULL;
    if ((ParseFloatStrict(arg, &z_mm, &next) == 0U) ||
        (next == NULL) || ((*next != '\0') && (*next != ',')))
    {
        HostLink_SendNak(seq, "Z_GOTO", HOST_ERR_BAD_ARG, "BAD_Z");
        return;
    }

    uint16_t rpm = 40U;
    if (*next == ',')
    {
        int32_t rpm_in = 0;
        if ((ParseIntStrict(next + 1, &rpm_in, NULL) == 0U) || (rpm_in < 8) || (rpm_in > 150))
        {
            HostLink_SendNak(seq, "Z_GOTO", HOST_ERR_BAD_ARG, "BAD_RPM");
            return;
        }
        rpm = (uint16_t)rpm_in;
    }

    if ((z_mm > 0.001f) || (z_mm < -(Z_MAX_DOWN_MM + 0.001f)))
    {
        HostLink_SendNak(seq, "Z_GOTO", HOST_ERR_BAD_ARG, "Z_RANGE");
        return;
    }

    if (BspReservedIO_GetLaserDuty() != 0U)
    {
        HostLink_SendNak(seq, "Z_GOTO", HOST_ERR_REJECTED, "LASER_ON");
        return;
    }

    MotionCmd_t cmd = {
        .type = MOTION_CMD_Z_GOTO,
        .x    = z_mm,
        .rpm  = rpm
    };
    HAL_StatusTypeDef st = DispatchMotion(&cmd, now);
    if (st == HAL_OK)
    {
        char s_z[16];
        FormatFixed(s_z, sizeof(s_z), z_mm, 2U);
        char extra[40];
        (void)snprintf(extra, sizeof(extra), "Z=%s,RPM=%u", s_z, (unsigned)rpm);
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "Z_GOTO", extra);
    }
    else if (st == HAL_BUSY)
    {
        HostLink_SendNak(seq, "Z_GOTO", HOST_ERR_BUSY, "MOTION_BUSY");
    }
    else
    {
        HostLink_SendNak(seq, "Z_GOTO", HOST_ERR_REJECTED, "Z_NOT_HOMED");
    }
}

static void Cmd_PrintBegin(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL, total_seg = 0UL, min_pwr = 0UL;
    uint8_t has_min_pwr = 0U;

    if ((ParseU32Field(&p, &job_id, 1U) == 0U) ||
        (ParseU32Field(&p, &total_seg, 0U) == 0U) ||
        (job_id == 0UL) || (total_seg == 0UL))
    {
        HostLink_SendNak(seq, "PRINT_BEGIN", HOST_ERR_BAD_ARG, "BAD_BEGIN_ARG");
        return;
    }
    if (*p == ',')
    {
        p++;
        if ((ParseU32Field(&p, &min_pwr, 0U) == 0U) || (*p != '\0') || (min_pwr > 1000UL))
        {
            HostLink_SendNak(seq, "PRINT_BEGIN", HOST_ERR_BAD_ARG, "BAD_MIN_PWR");
            return;
        }
        has_min_pwr = 1U;
    }
    else if (*p != '\0')
    {
        HostLink_SendNak(seq, "PRINT_BEGIN", HOST_ERR_BAD_ARG, "BAD_BEGIN_ARG");
        return;
    }

    PrintJob_t job = { .job_id = job_id, .total_segments = total_seg };
    PrintResult_t res = Motion_PrintBegin(&job);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "PRINT_BEGIN", res);
        return;
    }
    if (has_min_pwr != 0U)
    {
        (void)Motion_PrintSetMinPower((uint16_t)min_pwr);
    }

    AppRgb_ClearEstop();
    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    int32_t cx_um = (int32_t)lroundf(snap.x_mm * 1000.0f);
    int32_t cy_um = (int32_t)lroundf(snap.y_mm * 1000.0f);
    int32_t cz_um = (int32_t)lroundf(snap.z_mm * 1000.0f);
    char extra[112];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,CAP=%u,FREE=%lu,ST=%s,X=%ld,Y=%ld,Z=%ld",
                   (unsigned long)pst.job_id, (unsigned)PRINT_QUEUE_CAPACITY,
                   (unsigned long)pst.queue_free, PrintControl_StateName(pst.state),
                   (long)cx_um, (long)cy_um, (long)cz_um);
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "PRINT_BEGIN", extra);
}

static void Cmd_PrintMinPwr(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL, min_pwr = 0UL;
    if ((ParseU32Field(&p, &job_id, 1U) == 0U) ||
        (ParseU32Field(&p, &min_pwr, 0U) == 0U) ||
        (*p != '\0') || (job_id == 0UL) || (min_pwr > 1000UL))
    {
        HostLink_SendNak(seq, "PRINT_MIN_PWR", HOST_ERR_BAD_ARG, "BAD_MIN_PWR");
        return;
    }

    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    if ((pst.state != PRINT_STATE_BUFFERING) && (pst.state != PRINT_STATE_RUNNING) &&
        (pst.state != PRINT_STATE_PAUSING)   && (pst.state != PRINT_STATE_PAUSED))
    {
        ReplyPrintResultError(seq, "PRINT_MIN_PWR", PRINT_RESULT_BAD_STATE);
        return;
    }
    if (pst.job_id != job_id)
    {
        ReplyPrintResultError(seq, "PRINT_MIN_PWR", PRINT_RESULT_SEQUENCE);
        return;
    }

    PrintResult_t res = Motion_PrintSetMinPower((uint16_t)min_pwr);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "PRINT_MIN_PWR", res);
        return;
    }
    char extra[48];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,MIN=%lu",
                   (unsigned long)job_id, (unsigned long)min_pwr);
    HostLink_SendAck(seq, "PRINT_MIN_PWR", extra);
}

static void Cmd_PrintSeg(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL, seg1 = 0UL;
    if ((ParseU32Field(&p, &job_id, 1U) == 0U) ||
        (ParseU32Field(&p, &seg1, 1U) == 0U) ||
        (job_id == 0UL) || (seg1 == 0UL))
    {
        HostLink_SendNak(seq, "PRINT_SEG", HOST_ERR_BAD_ARG, "BAD_SEG_ARG");
        return;
    }

    PrintSegment_t segs[3];
    uint8_t seg_cnt = 0U;
    for (uint8_t k = 0U; k < 3U; k++)
    {
        int32_t x_um = 0, y_um = 0, z_um = 0;
        uint32_t feed = 0UL, laser = 0UL, fan = 0UL;
        if ((ParseI32Field(&p, &x_um, 1U) == 0U) ||
            (ParseI32Field(&p, &y_um, 1U) == 0U) ||
            (ParseI32Field(&p, &z_um, 1U) == 0U) ||
            (ParseU32Field(&p, &feed, 1U) == 0U) ||
            (ParseU32Field(&p, &laser, 1U) == 0U) ||
            (ParseU32Field(&p, &fan, 0U) == 0U) ||
            (laser > 1000UL) || (fan > 1000UL))
        {
            HostLink_SendNak(seq, "PRINT_SEG", HOST_ERR_BAD_ARG, "BAD_SEG_ARG");
            return;
        }

        segs[k].job_id         = job_id;
        segs[k].segment_id     = seg1 + (uint32_t)k;
        segs[k].x_um           = x_um;
        segs[k].y_um           = y_um;
        segs[k].z_um           = z_um;
        segs[k].feed_um_s      = feed;
        segs[k].laser_permille = (uint16_t)laser;
        segs[k].fan_permille   = (uint16_t)fan;
        seg_cnt++;

        if (*p == '\0')
        {
            break;
        }
        if (*p != ',')
        {
            HostLink_SendNak(seq, "PRINT_SEG", HOST_ERR_BAD_ARG, "BAD_SEG_ARG");
            return;
        }
        p++;
        if ((k == 2U) || (*p == '\0'))
        {
            HostLink_SendNak(seq, "PRINT_SEG", HOST_ERR_BAD_ARG, "BAD_SEG_COUNT");
            return;
        }
    }

    /* 批量入队前原子校验剩余空间，避免 3 段批只写入一半返回 QUEUE_FULL */
    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    if ((pst.job_id == job_id) &&
        ((pst.state == PRINT_STATE_BUFFERING) || (pst.state == PRINT_STATE_RUNNING) ||
         (pst.state == PRINT_STATE_PAUSING)   || (pst.state == PRINT_STATE_PAUSED)))
    {
        uint32_t new_cnt = 0U;
        for (uint8_t k = 0U; k < seg_cnt; k++)
        {
            if (segs[k].segment_id > pst.accepted_segment_id)
            {
                new_cnt++;
            }
        }
        if (new_cnt > pst.queue_free)
        {
            HostLink_SendNak(seq, "PRINT_SEG", HOST_ERR_BUSY, "QUEUE_FULL");
            return;
        }
    }

    for (uint8_t k = 0U; k < seg_cnt; k++)
    {
        PrintResult_t res = Motion_PrintSubmit(&segs[k]);
        if (res != PRINT_RESULT_OK)
        {
            ReplyPrintResultError(seq, "PRINT_SEG", res);
            return;
        }
    }

    Motion_PrintGetStatus(&pst);
    char extra[64];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,ACC=%lu,FREE=%lu",
                   (unsigned long)pst.job_id,
                   (unsigned long)pst.accepted_segment_id,
                   (unsigned long)pst.queue_free);
    HostLink_SendAck(seq, "PRINT_SEG", extra);
}

static void Cmd_PrintStart(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL;
    if ((ParseU32Field(&p, &job_id, 0U) == 0U) || (*p != '\0') || (job_id == 0UL))
    {
        HostLink_SendNak(seq, "PRINT_START", HOST_ERR_BAD_ARG, "BAD_JOB_ID");
        return;
    }

    PrintStatus_t prev_pst;
    Motion_PrintGetStatus(&prev_pst);
    PrintResult_t res = Motion_PrintStart(job_id);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "PRINT_START", res);
        return;
    }
    if ((prev_pst.state == PRINT_STATE_BUFFERING) && (s_job_session_active == 0U))
    {
        AppBuzzer_NotifyPrintStart();
    }
    AppRgb_ClearEstop();
    char extra[40];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,ST=RUN", (unsigned long)job_id);
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "PRINT_START", extra);
}

static void Cmd_PrintPause(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL;
    if ((ParseU32Field(&p, &job_id, 0U) == 0U) || (*p != '\0') || (job_id == 0UL))
    {
        HostLink_SendNak(seq, "PRINT_PAUSE", HOST_ERR_BAD_ARG, "BAD_JOB_ID");
        return;
    }

    PrintResult_t res = Motion_PrintPause(job_id);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "PRINT_PAUSE", res);
        return;
    }
    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    char extra[48];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,ST=%s",
                   (unsigned long)job_id, PrintControl_StateName(pst.state));
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "PRINT_PAUSE", extra);
}

static void Cmd_PrintResume(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL;
    if ((ParseU32Field(&p, &job_id, 0U) == 0U) || (*p != '\0') || (job_id == 0UL))
    {
        HostLink_SendNak(seq, "PRINT_RESUME", HOST_ERR_BAD_ARG, "BAD_JOB_ID");
        return;
    }

    PrintResult_t res = Motion_PrintResume(job_id);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "PRINT_RESUME", res);
        return;
    }
    AppRgb_ClearEstop();
    char extra[40];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,ST=RUN", (unsigned long)job_id);
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "PRINT_RESUME", extra);
}

static void Cmd_PrintFin(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL;
    if ((ParseU32Field(&p, &job_id, 0U) == 0U) || (*p != '\0') || (job_id == 0UL))
    {
        HostLink_SendNak(seq, "PRINT_FIN", HOST_ERR_BAD_ARG, "BAD_JOB_ID");
        return;
    }

    PrintResult_t res = Motion_PrintFinishInput(job_id);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "PRINT_FIN", res);
        return;
    }
    char extra[40];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,CLOSED=1", (unsigned long)job_id);
    HostLink_SendAck(seq, "PRINT_FIN", extra);
}

static void Cmd_PrintAbort(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    (void)BspReservedIO_SetLaserDuty(0U);
    HostLink_ClearJobSession();
    AppBuzzer_NotifyStop();
    Motion_PrintAbort();
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "PRINT_ABORT", "ST=ABORTED");
}

static void Cmd_PrintStat(uint32_t seq, const char *arg, uint32_t now)
{
    (void)arg;
    (void)now;
    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    char extra[128];
    (void)snprintf(extra, sizeof(extra),
                   "ST=%s,JOB=%lu,ACC=%lu,ACT=%lu,DONE=%lu,FREE=%lu,CLOSED=%u,FLT=%lu",
                   PrintControl_StateName(pst.state),
                   (unsigned long)pst.job_id,
                   (unsigned long)pst.accepted_segment_id,
                   (unsigned long)pst.active_segment_id,
                   (unsigned long)pst.completed_segment_id,
                   (unsigned long)pst.queue_free,
                   (unsigned)pst.input_closed,
                   (unsigned long)pst.fault_code);
    HostLink_SendAck(seq, "PRINT_STAT", extra);
}

/* ======================== 硬件光栅扫描引擎命令 (ENG_BEGIN/ROW/CONT/FIN) ======================== */

static void Cmd_EngBegin(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL, total_rows = 0UL, rpm = 0UL, max_pm = 0UL;
    uint32_t overscan_um = 0UL, backlash_um = 0UL, sweep_mode = 0UL, scan_axis = 0UL;

    if ((ParseU32Field(&p, &job_id, 1U) == 0U) ||
        (ParseU32Field(&p, &total_rows, 1U) == 0U) ||
        (ParseU32Field(&p, &rpm, 1U) == 0U) ||
        (ParseU32Field(&p, &max_pm, 1U) == 0U) ||
        (ParseU32Field(&p, &overscan_um, 1U) == 0U) ||
        (ParseU32Field(&p, &backlash_um, 0U) == 0U))
    {
        HostLink_SendNak(seq, "ENG_BEGIN", HOST_ERR_BAD_ARG, "BAD_ENG_ARG");
        return;
    }
    if (*p == ',')
    {
        p++;
        if ((ParseU32Field(&p, &sweep_mode, 0U) == 0U) || (sweep_mode > 1UL))
        {
            HostLink_SendNak(seq, "ENG_BEGIN", HOST_ERR_BAD_ARG, "BAD_ENG_MODE");
            return;
        }
        if (*p == ',')
        {
            p++;
            if ((ParseU32Field(&p, &scan_axis, 0U) == 0U) || (*p != '\0') ||
                (scan_axis > (uint32_t)RASTER_AXIS_D135))
            {
                HostLink_SendNak(seq, "ENG_BEGIN", HOST_ERR_BAD_ARG, "BAD_ENG_AXIS");
                return;
            }
        }
        else if (*p != '\0')
        {
            HostLink_SendNak(seq, "ENG_BEGIN", HOST_ERR_BAD_ARG, "BAD_ENG_MODE");
            return;
        }
    }
    else if (*p != '\0')
    {
        HostLink_SendNak(seq, "ENG_BEGIN", HOST_ERR_BAD_ARG, "BAD_ENG_ARG");
        return;
    }

    RasterSessionCfg_t cfg = {
        .job_id       = job_id,
        .total_rows   = total_rows,
        .rpm          = (uint16_t)rpm,
        .max_permille = (uint16_t)max_pm,
        .overscan_um  = overscan_um,
        .backlash_um  = backlash_um,
        .sweep_mode   = (uint8_t)sweep_mode,
        .scan_axis    = (uint8_t)scan_axis
    };
    PrintStatus_t prev_pst;
    Motion_PrintGetStatus(&prev_pst);
    uint8_t is_idempotent = ((prev_pst.state == PRINT_STATE_BUFFERING) &&
                             (prev_pst.job_id == job_id)) ? 1U : 0U;
    PrintResult_t res = Motion_RasterBegin(&cfg);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "ENG_BEGIN", res);
        return;
    }
    if ((is_idempotent == 0U) && (s_job_session_active == 0U))
    {
        AppBuzzer_NotifyPrintStart();
    }

    AppRgb_ClearEstop();
    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    int32_t cx_um = (int32_t)lroundf(snap.x_mm * 1000.0f);
    int32_t cy_um = (int32_t)lroundf(snap.y_mm * 1000.0f);
    int32_t cz_um = (int32_t)lroundf(snap.z_mm * 1000.0f);
    char extra[112];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,CAP=%u,FREE=%lu,ST=%s,X=%ld,Y=%ld,Z=%ld",
                   (unsigned long)pst.job_id, (unsigned)RASTER_QUEUE_CAP,
                   (unsigned long)pst.queue_free, PrintControl_StateName(pst.state),
                   (long)cx_um, (long)cy_um, (long)cz_um);
    Telemetry_RequestUrgent();
    HostLink_SendAck(seq, "ENG_BEGIN", extra);
}

static void Cmd_EngRow(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL, row_id = 0UL, pw_um = 0UL, npix = 0UL, dir = 0UL;
    int32_t y_um = 0, x0_um = 0;

    if ((ParseU32Field(&p, &job_id, 1U) == 0U) ||
        (ParseU32Field(&p, &row_id, 1U) == 0U) ||
        (ParseI32Field(&p, &y_um, 1U) == 0U) ||
        (ParseI32Field(&p, &x0_um, 1U) == 0U) ||
        (ParseU32Field(&p, &pw_um, 1U) == 0U) ||
        (ParseU32Field(&p, &npix, 1U) == 0U) ||
        (ParseU32Field(&p, &dir, 1U) == 0U) ||
        (npix > (uint32_t)RASTER_MAX_ROW_PX) ||
        (dir > 1UL))
    {
        HostLink_SendNak(seq, "ENG_ROW", HOST_ERR_BAD_ARG, "BAD_ROW_ARG");
        return;
    }

    uint8_t fmt = 0U;
    if ((p[0] == 'B') && (p[1] == ','))
    {
        fmt = (uint8_t)RASTER_FMT_BINARY_1BIT;
        p += 2;
    }
    else if ((p[0] == 'G') && (p[1] == ','))
    {
        fmt = (uint8_t)RASTER_FMT_GRAY_4BIT;
        p += 2;
    }
    else if ((p[0] == '8') && (p[1] == ','))
    {
        fmt = (uint8_t)RASTER_FMT_GRAY_8BIT;
        p += 2;
    }
    else
    {
        HostLink_SendNak(seq, "ENG_ROW", HOST_ERR_BAD_ARG, "BAD_ROW_FMT");
        return;
    }

    RasterRowHeader_t hdr = {
        .job_id = job_id,
        .row_id = row_id,
        .y_um   = y_um,
        .x0_um  = x0_um,
        .pw_um  = pw_um,
        .npix   = (uint16_t)npix,
        .dir    = (uint8_t)dir,
        .fmt    = fmt
    };
    uint8_t row_done = 0U;
    uint16_t rx_px   = 0U;
    PrintResult_t res = Motion_RasterSubmitRow(&hdr, p, &row_done, &rx_px);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "ENG_ROW", res);
        return;
    }

    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    char extra[80];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,ROW=%lu,DONE_ROW=%u,RCV=%u,ACC=%lu,FREE=%lu",
                   (unsigned long)job_id, (unsigned long)row_id,
                   (unsigned)row_done, (unsigned)rx_px,
                   (unsigned long)pst.accepted_segment_id,
                   (unsigned long)pst.queue_free);
    HostLink_SendAck(seq, "ENG_ROW", extra);
}

static void Cmd_EngCont(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL, row_id = 0UL, off_px = 0UL;

    if ((ParseU32Field(&p, &job_id, 1U) == 0U) ||
        (ParseU32Field(&p, &row_id, 1U) == 0U) ||
        (ParseU32Field(&p, &off_px, 1U) == 0U) ||
        (off_px >= (uint32_t)RASTER_MAX_ROW_PX) ||
        (*p == '\0'))
    {
        HostLink_SendNak(seq, "ENG_CONT", HOST_ERR_BAD_ARG, "BAD_CONT_ARG");
        return;
    }

    uint8_t row_done = 0U;
    uint16_t rx_px   = 0U;
    PrintResult_t res = Motion_RasterSubmitRowCont(job_id, row_id, (uint16_t)off_px, p, &row_done, &rx_px);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "ENG_CONT", res);
        return;
    }

    PrintStatus_t pst;
    Motion_PrintGetStatus(&pst);
    char extra[80];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,ROW=%lu,DONE_ROW=%u,RCV=%u,ACC=%lu,FREE=%lu",
                   (unsigned long)job_id, (unsigned long)row_id,
                   (unsigned)row_done, (unsigned)rx_px,
                   (unsigned long)pst.accepted_segment_id,
                   (unsigned long)pst.queue_free);
    HostLink_SendAck(seq, "ENG_CONT", extra);
}

static void Cmd_EngFin(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    const char *p = arg;
    uint32_t job_id = 0UL;
    if ((ParseU32Field(&p, &job_id, 0U) == 0U) || (*p != '\0') || (job_id == 0UL))
    {
        HostLink_SendNak(seq, "ENG_FIN", HOST_ERR_BAD_ARG, "BAD_JOB_ID");
        return;
    }

    PrintResult_t res = Motion_RasterFinishInput(job_id);
    if (res != PRINT_RESULT_OK)
    {
        ReplyPrintResultError(seq, "ENG_FIN", res);
        return;
    }
    char extra[40];
    (void)snprintf(extra, sizeof(extra), "JOB=%lu,CLOSED=1", (unsigned long)job_id);
    HostLink_SendAck(seq, "ENG_FIN", extra);
}

/* ======================== 打印任务级会话控制 (JOB=START/END/ABORT) ======================== */

static void Cmd_Job(uint32_t seq, const char *arg, uint32_t now)
{
    (void)now;
    if (strcmp(arg, "START") == 0)
    {
        uint8_t was_active = s_job_session_active;
        s_job_session_active = 1U;
        AppRgb_ClearEstop();
        AppRgb_SetJobActive(1U);
        if (was_active == 0U)
        {
            /* 整打印任务仅在启动时发出唯一一次 0.5 s 开始提示音 */
            AppBuzzer_NotifyPrintStart();
        }
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "JOB", "ST=START");
    }
    else if (strcmp(arg, "END") == 0)
    {
        uint8_t was_active = s_job_session_active;
        s_job_session_active = 0U;
        AppRgb_SetJobActive(0U);
        if (was_active != 0U)
        {
            /* 整打印任务全部阶段完成后发出唯一一次 0.5 s 完成提示音 */
            AppBuzzer_NotifyPrintDone();
        }
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "JOB", "ST=END");
    }
    else if (strcmp(arg, "ABORT") == 0)
    {
        HostLink_ClearJobSession();
        AppBuzzer_NotifyStop();
        Telemetry_RequestUrgent();
        HostLink_SendAck(seq, "JOB", "ST=ABORT");
    }
    else
    {
        HostLink_SendNak(seq, "JOB", HOST_ERR_BAD_ARG, "EXPECT_START_END_ABORT");
    }
}

/* ======================== 命令路由表 ======================== */

static const HostCmdRoute_t s_cmd_routes[] = {
    /* 系统、诊断与 OTA 入口 */
    { "PING",        1U, Cmd_Ping          },
    { "VER",         1U, Cmd_Ver           },
    { "INFO",        1U, Cmd_Info          },
    { "TEL=",        0U, Cmd_TelemetryCtrl },
    { "OTA_ENTER",   1U, Cmd_OtaEnter      },
    { "BOOT",        1U, Cmd_OtaEnter      },

    /* 急停、常规停、锁轴使能与风扇/激光/氛围灯控制 */
    { "ESTOP",       1U, Cmd_Estop         },
    { "STOP",        1U, Cmd_Stop          },
    { "GOTO_STOP",   1U, Cmd_Stop          },
    { "EN=",         0U, Cmd_Enable        },
    { "FAN=",        0U, Cmd_Fan           },
    { "LASER=",      0U, Cmd_Laser         },
    { "AIM=",        0U, Cmd_Aim           },
    { "RGB=",        0U, Cmd_Rgb           },
    { "BUZZ=",       0U, Cmd_Buzz          },

    /* XY 连续/摇杆移动与 Z 轴丝杆（含向上碰撞回零、精准定位与在线参数） */
    { "HOLD=",       0U, Cmd_Hold          },
    { "Z_HOLD=",     0U, Cmd_ZHold         },
    { "Z_GOTO=",     0U, Cmd_ZGoto         },
    { "Z_ZERO",      1U, Cmd_ZZero         },
    { "Z_HOME",      1U, Cmd_ZHome         },
    { "Z_PROBE",     1U, Cmd_ZProbe        },
    { "Z_CFG",       1U, Cmd_ZCfg          },
    { "Z_CFG=",      0U, Cmd_ZCfg          },
    { "MPID",        1U, Cmd_MPid          },
    { "MPID=",       0U, Cmd_MPid          },
    { "MDRV",        1U, Cmd_MDrv          },
    { "MDRV=",       0U, Cmd_MDrv          },

    /* 实时打印队列与流控命令 */
    { "JOB=",          0U, Cmd_Job         },
    { "PRINT_BEGIN=",  0U, Cmd_PrintBegin  },
    { "PRINT_MIN_PWR=", 0U, Cmd_PrintMinPwr },
    { "PRINT_SEG=",    0U, Cmd_PrintSeg    },
    { "PRINT_START=",  0U, Cmd_PrintStart  },
    { "PRINT_PAUSE=",  0U, Cmd_PrintPause  },
    { "PRINT_RESUME=", 0U, Cmd_PrintResume },
    { "PRINT_FIN=",    0U, Cmd_PrintFin    },
    { "PRINT_ABORT",   1U, Cmd_PrintAbort  },
    { "PRINT_STAT",    1U, Cmd_PrintStat   },

    /* 硬件光栅扫描引擎命令（16 行静态缓冲 + 1 kHz 亚像素调光） */
    { "ENG_BEGIN=",    0U, Cmd_EngBegin    },
    { "ENG_ROW=",      0U, Cmd_EngRow      },
    { "ENG_CONT=",     0U, Cmd_EngCont     },
    { "ENG_FIN=",      0U, Cmd_EngFin      },

    /* 定点、自动回零与软件设零 */
    { "HOME",        1U, Cmd_Home          },
    { "HOME=",       0U, Cmd_Home          },
    { "XY_ZERO",     1U, Cmd_XyZero        },
    { "SET_ZERO=",   0U, Cmd_SetZero       },
    { "GOTO_ZERO",   1U, Cmd_GotoZero      },
    { "GOTO_CENTER", 1U, Cmd_GotoCenter    },
    { "GOTO_XMAX",   1U, Cmd_GotoXMax      },
    { "GOTO_YMAX",   1U, Cmd_GotoYMax      },
    { "GOTO_MAX",    1U, Cmd_GotoMax       },
    { "GOTO=",       0U, Cmd_GotoAbs       },
    { "STEP=",       0U, Cmd_StepRel       },
};

/* Protocol v3: one outstanding command, strictly increasing sequence numbers.
 * Only the most recent response is replayed; older commands never run again. */
static void StopHostMotion(void)
{
    (void)BspReservedIO_SetLaserDuty(0U);
    HostLink_ClearJobSession();
    AppBuzzer_NotifyStop();
    AppRgb_SetEstopActive(1U);
    Motion_ClearAim();
    if (Motion_PrintIsActive() != 0U)
    {
        Motion_PrintNotifyFault(PRINT_FAULT_LINK_LOST, "LINK_LOST");
    }
    MotionCmd_t cmd = { .type = MOTION_CMD_ESTOP, .from_remote = 1U };
    (void)Motion_DispatchCmd(&cmd, HAL_GetTick());
}

uint8_t HostLink_IsSessionReady(void)
{
    return s_session_ready;
}

uint8_t HostLink_IsJobSessionActive(void)
{
    return s_job_session_active;
}

void HostLink_ClearJobSession(void)
{
    s_job_session_active = 0U;
    AppRgb_SetJobActive(0U);
}

static void ResetSession(void)
{
    AppOs_LockHostTx();
    memset(&s_rx, 0, sizeof(s_rx));
    memset(&s_sequence, 0, sizeof(s_sequence));
    s_cached_length = 0U;
    s_session_ready = 0U;
    s_handling = 0U;
    AppOs_UnlockHostTx();
    HostLink_ClearJobSession();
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
    if (!s_session_ready && strcmp(command, "HELLO") && strcmp(command, "ESTOP")) {
        HostLink_SendNak(seq, "SESSION", HOST_ERR_REJECTED, "HELLO_REQUIRED");
        return;
    }
    HostSequenceResult_t order = HostProto_Sequence(&s_sequence, seq, command);
    if (order != HOST_SEQ_NEW && !strcmp(command, "ESTOP")) StopHostMotion();
    if (order == HOST_SEQ_DUPLICATE) {
        AppOs_LockHostTx();
        if (s_cached_length) (void)BspUsbCdc_SendAsync((const uint8_t *)s_cached_response, (uint16_t)s_cached_length);
        AppOs_UnlockHostTx();
        return;
    }
    if (order != HOST_SEQ_NEW) {
        HostLink_SendNak(seq, "SEQ", HOST_ERR_BAD_ARG, order == HOST_SEQ_STALE ? "STALE_SEQ" : "SEQ_CONFLICT");
        return;
    }
    AppOs_LockHostTx();
    s_cached_length = 0U;
    s_handling = 1U;
    AppOs_UnlockHostTx();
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
    AppOs_LockHostTx();
    s_handling = 0U;
    AppOs_UnlockHostTx();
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
        BspReservedIO_AllOff();
        StopHostMotion();
        ResetSession();
    }
    if (BspUsbCdc_ConsumeConnectEvent()) {
        ResetSession();
        HostLink_SendEvent("CONNECTED", "PROTO=3,HELLO_REQUIRED");
    }
    if (BspUsbCdc_ConsumeRxFault()) {
        BspReservedIO_AllOff();
        StopHostMotion();
        s_rx.length = 0U;
        s_rx.discard = 1U;
        s_session_ready = 0U;
        Telemetry_SetEnabled(0U);
        HostLink_SendEvent("RX_OVERFLOW", "HELLO_REQUIRED");
    }
    if (s_session_ready && (uint32_t)(now - s_last_command_ms) >= HOST_HEARTBEAT_TIMEOUT_MS) {
        BspReservedIO_AllOff();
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
