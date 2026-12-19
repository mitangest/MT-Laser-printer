/**
  ******************************************************************************
  * @file    telemetry.c
  * @brief   USB 异步遥测帧打包（@3,TEL,...*CRC16\r\n）、速度估算与节流上报实现
  ******************************************************************************
  */

#include "telemetry.h"
#include "app_config.h"
#include "app_os.h"
#include "app_rgb.h"
#include "bsp_reserved_io.h"
#include "bsp_sht4x.h"
#include "bsp_usb_cdc.h"
#include "corexy_kinematics.h"
#include "host_link.h"
#include "motion_manager.h"
#include "print_control.h"
#include <math.h>
#include <stdio.h>
#include <string.h>

static volatile uint8_t s_urgent       = 0U;
static volatile uint8_t s_enabled      = 0U;
static uint32_t         s_last_tx_tick = 0U;
static uint32_t         s_vel_tick     = 0U;
static float            s_vel_prev_x   = 0.0f;
static float            s_vel_prev_y   = 0.0f;
static float            s_rt_vx_mms    = 0.0f;
static float            s_rt_vy_mms    = 0.0f;
static float            s_rt_spd_mms   = 0.0f;
static uint16_t         s_rt_rpm_est   = 0U;

static char s_body_buf[304];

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

static void UpdateVelocityEstimate(const MotionSnapshot_t *snap, uint32_t now)
{
    uint32_t v_dt = now - s_vel_tick;
    if (v_dt < 20U)
    {
        return;
    }

    s_rt_vx_mms  = ((snap->x_mm - s_vel_prev_x) * 1000.0f) / (float)v_dt;
    s_rt_vy_mms  = ((snap->y_mm - s_vel_prev_y) * 1000.0f) / (float)v_dt;
    s_rt_spd_mms = sqrtf(s_rt_vx_mms * s_rt_vx_mms + s_rt_vy_mms * s_rt_vy_mms);
    if (s_rt_spd_mms < 0.2f)
    {
        s_rt_vx_mms  = 0.0f;
        s_rt_vy_mms  = 0.0f;
        s_rt_spd_mms = 0.0f;
        s_rt_rpm_est = 0U;
    }
    else if (snap->rt_rpm != 0U)
    {
        s_rt_rpm_est = snap->rt_rpm;
    }
    else
    {
        s_rt_rpm_est = 0U;
    }

    s_vel_prev_x = snap->x_mm;
    s_vel_prev_y = snap->y_mm;
    s_vel_tick   = now;
}

static uint8_t SendTelemetrySnapshot(const MotionSnapshot_t *snap, uint32_t now)
{
    AppOs_LockTelemetry();
    UpdateVelocityEstimate(snap, now);
    uint16_t out_rpm = (snap->rt_rpm != 0U) ? snap->rt_rpm : s_rt_rpm_est;

    char sx[16], sy[16], svx[16], svy[16], sspd[16], szt[16], szm[16], szc[12], szp[16], sm1c[12], sm2c[12];
    FormatFixed1(sx,   sizeof(sx),   snap->x_mm);
    FormatFixed1(sy,   sizeof(sy),   snap->y_mm);
    FormatFixed1(svx,  sizeof(svx),  s_rt_vx_mms);
    FormatFixed1(svy,  sizeof(svy),  s_rt_vy_mms);
    FormatFixed1(sspd, sizeof(sspd), s_rt_spd_mms);
    FormatFixed1(szt,  sizeof(szt),  snap->z_turns);
    FormatFixed1(szm,  sizeof(szm),  snap->z_mm);

    if (snap->z_current_valid != 0U)
    {
        (void)snprintf(szc, sizeof(szc), "%u", (unsigned)snap->z_current_ma);
    }
    else
    {
        (void)snprintf(szc, sizeof(szc), "NA");
    }

    if (snap->z_probe_valid != 0U)
    {
        FormatFixed1(szp, sizeof(szp), snap->z_probe_mm);
    }
    else
    {
        (void)snprintf(szp, sizeof(szp), "NA");
    }

    if (snap->m1_current_valid != 0U)
    {
        (void)snprintf(sm1c, sizeof(sm1c), "%u", (unsigned)snap->m1_current_ma);
    }
    else
    {
        (void)snprintf(sm1c, sizeof(sm1c), "NA");
    }

    if (snap->m2_current_valid != 0U)
    {
        (void)snprintf(sm2c, sizeof(sm2c), "%u", (unsigned)snap->m2_current_ma);
    }
    else
    {
        (void)snprintf(sm2c, sizeof(sm2c), "NA");
    }

    const char *zs_str = "IDLE";
    if (snap->z_op_mode == Z_OP_HOME)
    {
        zs_str = "HOME";
    }
    else if (snap->z_op_mode == Z_OP_GOTO)
    {
        zs_str = "GOTO";
    }
    else if (snap->z_hold_dir == Z_HOLD_UP)
    {
        zs_str = "UP";
    }
    else if (snap->z_hold_dir == Z_HOLD_DOWN)
    {
        zs_str = "DN";
    }

    AppRgbSnapshot_t rgb;
    AppRgb_GetSnapshot(&rgb);

    BspSht4xReading_t sht;
    BspSht4x_GetReading(&sht);
    char stemp[16];
    char srh[16];
    if (sht.valid != 0U)
    {
        if (sht.temp_deci_c < 0)
        {
            int32_t a = -(int32_t)sht.temp_deci_c;
            (void)snprintf(stemp, sizeof(stemp), "-%ld.%ld", (long)(a / 10), (long)(a % 10));
        }
        else
        {
            (void)snprintf(stemp, sizeof(stemp), "%ld.%ld",
                           (long)(sht.temp_deci_c / 10), (long)(sht.temp_deci_c % 10));
        }

        int32_t rh10 = (int32_t)sht.rh_deci_pct;
        if (rh10 < 0)
        {
            rh10 = 0;
        }
        else if (rh10 > 1000)
        {
            rh10 = 1000;
        }
        (void)snprintf(srh, sizeof(srh), "%ld.%ld", (long)(rh10 / 10), (long)(rh10 % 10));
    }
    else
    {
        (void)snprintf(stemp, sizeof(stemp), "NA");
        (void)snprintf(srh, sizeof(srh), "NA");
    }

    const char *pr_str = PrintControl_StateName((PrintState_t)snap->print_state);
    uint8_t pr_detailed = ((snap->print_state == (uint8_t)PRINT_STATE_BUFFERING) ||
                           (snap->print_state == (uint8_t)PRINT_STATE_RUNNING)   ||
                           (snap->print_state == (uint8_t)PRINT_STATE_PAUSING)   ||
                           (snap->print_state == (uint8_t)PRINT_STATE_PAUSED)    ||
                           (snap->print_state == (uint8_t)PRINT_STATE_FAULT)) ? 1U : 0U;
    char sprint[64];
    if (pr_detailed != 0U)
    {
        (void)snprintf(sprint, sizeof(sprint), "PR=%s,PJ=%lu,PA=%lu,PC=%lu,PF=%lu,AIM=%u",
                       pr_str,
                       (unsigned long)snap->print_job_id,
                       (unsigned long)snap->print_accepted,
                       (unsigned long)snap->print_completed,
                       (unsigned long)snap->print_queue_free,
                       (unsigned)snap->aim_active);
    }
    else
    {
        (void)snprintf(sprint, sizeof(sprint), "PR=%s,AIM=%u",
                       pr_str,
                       (unsigned)snap->aim_active);
    }

    int blen = snprintf(
        s_body_buf, sizeof(s_body_buf),
        "TEL,X=%s,Y=%s,VX=%s,VY=%s,SPD=%s,RPM=%u,EN=%u,ORG=%u,XH=%u,YH=%u,XL=%u,YL=%u,STATE=%s,ZT=%s,ZM=%s,ZS=%s,ZH=%u,ZC=%s,ZP=%s,M1C=%s,M2C=%s,LASER=%u,FAN=%u,RGB=%s-%02X%02X%02X-%u-%s,TEMP=%s,%s,RH=%s",
        sx, sy, svx, svy, sspd,
        (unsigned)out_rpm,
        (unsigned)snap->locked,
        (unsigned)snap->origin_valid,
        (unsigned)snap->x_homed_ok,
        (unsigned)snap->y_homed_ok,
        (unsigned)snap->x_limit_hit,
        (unsigned)snap->y_limit_hit,
        (snap->state_code != NULL) ? snap->state_code : "IDLE",
        szt,
        szm,
        zs_str,
        (unsigned)snap->z_homed_ok,
        szc,
        szp,
        sm1c,
        sm2c,
        (unsigned)BspReservedIO_GetLaserDuty(),
        (unsigned)BspReservedIO_GetFanEnable(),
        AppRgb_ModeName(rgb.mode),
        (unsigned)rgb.eff_r,
        (unsigned)rgb.eff_g,
        (unsigned)rgb.eff_b,
        (unsigned)rgb.brightness,
        AppRgb_OverrideName(rgb.override_state),
        stemp,
        sprint,
        srh
    );

    uint8_t sent = 0U;
    if ((blen > 0) && ((size_t)blen < sizeof(s_body_buf)))
    {
        if (HostLink_SendFrame(s_body_buf) != 0U)
        {
            s_last_tx_tick = now;
            s_urgent       = 0U;
            sent           = 1U;
        }
    }
    AppOs_UnlockTelemetry();
    return sent;
}

void Telemetry_Init(void)
{
    s_urgent       = 1U;
    s_enabled      = 0U;
    s_last_tx_tick = 0U;
    s_vel_tick     = HAL_GetTick();
    s_vel_prev_x   = 0.0f;
    s_vel_prev_y   = 0.0f;
    s_rt_vx_mms    = 0.0f;
    s_rt_vy_mms    = 0.0f;
    s_rt_spd_mms   = 0.0f;
    s_rt_rpm_est   = 0U;
}

void Telemetry_SetEnabled(uint8_t enabled)
{
    s_enabled = (enabled != 0U) ? 1U : 0U;
}

uint8_t Telemetry_IsEnabled(void)
{
    return s_enabled;
}

void Telemetry_RequestUrgent(void)
{
    s_urgent = 1U;
}

void Telemetry_ForceSendNow(void)
{
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    (void)SendTelemetrySnapshot(&snap, HAL_GetTick());
}

void Telemetry_Tick(uint32_t now)
{
    if (s_enabled == 0U)
    {
        return;
    }

    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);

    uint8_t motion_busy = ((snap.hold_dir != COORD_HOLD_NONE) ||
                           (snap.z_active != 0U) ||
                           (snap.goto_active != 0U) ||
                           (snap.homing_active != 0U) ||
                           (snap.mode == MOTION_MODE_PRINT)) ? 1U : 0U;

    uint32_t base_int = (motion_busy != 0U) ? HOST_TELEM_MOTION_MS : HOST_TELEM_INTERVAL_MS;
    uint32_t interval = (s_urgent != 0U) ? HOST_TELEM_URGENT_MIN_MS : base_int;

    if ((now - s_last_tx_tick) < interval)
    {
        return;
    }
    if (BspUsbCdc_IsTxReady() == 0U)
    {
        return;
    }

    (void)SendTelemetrySnapshot(&snap, now);
}
