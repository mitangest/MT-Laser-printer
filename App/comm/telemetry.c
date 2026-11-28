/**
  ******************************************************************************
  * @file    telemetry.c
  * @brief   ESP32-B 异步遥测帧打包、速度估算与节流上报实现
  ******************************************************************************
  */

#include "telemetry.h"
#include "app_config.h"
#include "bsp_input.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "esp_link.h"
#include "motion_manager.h"
#include <math.h>
#include <stdio.h>
#include <string.h>

static TelemetryUiHooks_t s_ui_hooks;
static volatile uint8_t   s_urgent         = 0U;
static uint32_t           s_last_tx_tick   = 0U;
static uint32_t           s_vel_tick       = 0U;
static float              s_vel_prev_x     = 0.0f;
static float              s_vel_prev_y     = 0.0f;
static float              s_rt_vx_mms      = 0.0f;
static float              s_rt_vy_mms      = 0.0f;
static float              s_rt_spd_mms     = 0.0f;
static uint16_t           s_rt_rpm_est     = 0U;

/* 使用静态缓冲区，避免在 1KB 主栈上分配大数组 */
static char s_body_buf[224];
static char s_tx_buf[256];

static void FormatFixed1(char *buf, size_t sz, float val)
{
    int32_t v10 = CoreXYKin_RoundToInt32(val * 10.0f);
    if (v10 < 0)
    {
        int32_t a = -v10;
        (void)snprintf(buf, sz, "-%ld.%ld", (long)(a / 10), (long)(a % 10));
    }
    else
    {
        (void)snprintf(buf, sz, "%ld.%ld", (long)(v10 / 10), (long)(v10 % 10));
    }
}

void Telemetry_Init(const TelemetryUiHooks_t *ui_hooks)
{
    memset(&s_ui_hooks, 0, sizeof(s_ui_hooks));
    if (ui_hooks != NULL)
    {
        s_ui_hooks = *ui_hooks;
    }
    s_urgent       = 1U;
    s_last_tx_tick = 0U;
    s_vel_tick     = HAL_GetTick();
    s_vel_prev_x   = 0.0f;
    s_vel_prev_y   = 0.0f;
    s_rt_vx_mms    = 0.0f;
    s_rt_vy_mms    = 0.0f;
    s_rt_spd_mms   = 0.0f;
    s_rt_rpm_est   = 0U;
}

void Telemetry_RequestUrgent(void)
{
    s_urgent = 1U;
}

void Telemetry_Tick(uint32_t now)
{
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);

    uint8_t motion_busy = ((snap.hold_dir != COORD_HOLD_NONE) ||
                           (snap.z_hold_dir != Z_HOLD_NONE) ||
                           (snap.goto_active != 0U)) ? 1U : 0U;

    uint32_t base_int = (motion_busy != 0U) ? ESP_TELEM_MOTION_MS : ESP_TELEM_INTERVAL_MS;
    uint32_t interval = (s_urgent != 0U) ? ESP_TELEM_URGENT_MIN_MS : base_int;

    if ((now - s_last_tx_tick) < interval)
    {
        return;
    }
    if (BspUart_IsTxReady(BSP_UART_ESP) == 0U)
    {
        return;
    }

    uint32_t v_dt = now - s_vel_tick;
    if (v_dt >= 20U)
    {
        uint8_t homing_busy = ((snap.homing_state != HOMING_IDLE) &&
                               (snap.homing_state != HOMING_DONE)) ? 1U : 0U;
        if (homing_busy != 0U)
        {
            if (snap.homing_state == HOMING_X_FAST)
            {
                s_rt_vx_mms  = -((float)HOMING_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = -s_rt_vx_mms;
                s_rt_rpm_est = HOMING_RPM;
            }
            else if (snap.homing_state == HOMING_X_SLOW)
            {
                s_rt_vx_mms  = -((float)HOMING_SLOW_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = -s_rt_vx_mms;
                s_rt_rpm_est = HOMING_SLOW_RPM;
            }
            else if (snap.homing_state == HOMING_Y_FAST)
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = -((float)HOMING_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_spd_mms = -s_rt_vy_mms;
                s_rt_rpm_est = HOMING_RPM;
            }
            else if (snap.homing_state == HOMING_Y_SLOW)
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = -((float)HOMING_SLOW_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_spd_mms = -s_rt_vy_mms;
                s_rt_rpm_est = HOMING_SLOW_RPM;
            }
            else
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = 0.0f;
                s_rt_rpm_est = 0U;
            }
        }
        else
        {
            s_rt_vx_mms  = ((snap.x_mm - s_vel_prev_x) * 1000.0f) / (float)v_dt;
            s_rt_vy_mms  = ((snap.y_mm - s_vel_prev_y) * 1000.0f) / (float)v_dt;
            s_rt_spd_mms = sqrtf(s_rt_vx_mms * s_rt_vx_mms + s_rt_vy_mms * s_rt_vy_mms);
            if (s_rt_spd_mms < 0.2f)
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = 0.0f;
                s_rt_rpm_est = 0U;
            }
            else if (snap.rt_rpm != 0U)
            {
                s_rt_rpm_est = snap.rt_rpm;
            }
            else if (snap.demo_phase != DEMO_IDLE)
            {
                s_rt_rpm_est = (uint16_t)((s_rt_spd_mms * 60.0f) / COREXY_BELT_MM_PER_REV + 0.5f);
            }
            else
            {
                s_rt_rpm_est = 0U;
            }
        }

        s_vel_prev_x = snap.x_mm;
        s_vel_prev_y = snap.y_mm;
        s_vel_tick   = now;
    }

    uint16_t out_rpm = (snap.rt_rpm != 0U) ? snap.rt_rpm : s_rt_rpm_est;

    UiMenu_t cur_menu = (s_ui_hooks.get_cur_menu != NULL) ? s_ui_hooks.get_cur_menu() : UI_MENU_COORD;
    DemoShape_t shape = (s_ui_hooks.get_demo_cursor != NULL) ? s_ui_hooks.get_demo_cursor() : snap.demo_shape;

    char sx[16], sy[16], svx[16], svy[16], sspd[16], szt[16];
    FormatFixed1(sx,   sizeof(sx),   snap.x_mm);
    FormatFixed1(sy,   sizeof(sy),   snap.y_mm);
    FormatFixed1(svx,  sizeof(svx),  s_rt_vx_mms);
    FormatFixed1(svy,  sizeof(svy),  s_rt_vy_mms);
    FormatFixed1(sspd, sizeof(sspd), s_rt_spd_mms);
    FormatFixed1(szt,  sizeof(szt),  snap.z_turns);

    const char *zs_str = (snap.z_hold_dir == Z_HOLD_UP) ? "UP" :
                         ((snap.z_hold_dir == Z_HOLD_DOWN) ? "DN" : "IDLE");

    int blen = snprintf(
        s_body_buf, sizeof(s_body_buf),
        "CXY,X=%s,Y=%s,VX=%s,VY=%s,SPD=%s,RPM=%u,EN=%u,ORG=%u,XH=%u,YH=%u,LX=%u,LY=%u,MENU=%u,STATE=%s,SHAPE=%u,KEY=%02X,LASTK=%u,KSEQ=%lu,ZT=%s,ZS=%s",
        sx, sy, svx, svy, sspd,
        (unsigned)out_rpm,
        (unsigned)snap.locked,
        (unsigned)snap.origin_valid,
        (unsigned)snap.x_homed_ok,
        (unsigned)snap.y_homed_ok,
        (unsigned)snap.limit_x_trig,
        (unsigned)snap.limit_y_trig,
        (unsigned)cur_menu,
        (snap.state_code != NULL) ? snap.state_code : "IDLE",
        (unsigned)shape,
        (unsigned)BspInput_GetKeyMask(),
        (unsigned)BspInput_GetLastKeyNum(),
        (unsigned long)BspInput_GetKeySeq(),
        szt,
        zs_str
    );

    if ((blen > 0) && ((size_t)blen < sizeof(s_body_buf)))
    {
        uint8_t cs = EspLink_CalcXor(s_body_buf, (size_t)blen);
        int flen   = snprintf(s_tx_buf, sizeof(s_tx_buf), "$%s*%02X\r\n", s_body_buf, (unsigned)cs);
        if ((flen > 0) && ((size_t)flen < sizeof(s_tx_buf)))
        {
            if (BspUart_SendAsyncIT(BSP_UART_ESP, (const uint8_t *)s_tx_buf, (uint16_t)flen) == HAL_OK)
            {
                s_last_tx_tick = now;
                s_urgent       = 0U;
            }
        }
    }
}
