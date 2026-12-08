/**
  ******************************************************************************
  * @file    z_axis_ctrl.c
  * @brief   电机 3（Z 轴丝杆）100Hz 绝对脉冲角度环、看门狗防飞车与零点锚定实现
  ******************************************************************************
  */

#include "z_axis_ctrl.h"
#include "app_config.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_motor.h"
#include <math.h>
#include <string.h>

typedef struct
{
    ZHoldDir_t hold_dir;
    ZHoldDir_t rem_dir;
    uint32_t   rem_expire_ms;
    uint16_t   rem_rpm;
    uint8_t    sent_any_step;
    uint32_t   last_step_tick;
    uint32_t   last_dt_ms;
    float      last_dturns;
    float      cur_turns;
    float      anchor_turns;
    int32_t    last_cmd_abs_p;
} ZAxisCtx_t;

static ZAxisCtx_t            s_z;
static MotionUrgentTelemCb_t s_urgent_cb = NULL;

static void NotifyUrgent(void)
{
    if (s_urgent_cb != NULL)
    {
        s_urgent_cb();
    }
}

static void EnsureEnabledAndAnchored(void)
{
    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if ((st != NULL) && (st->enabled == 0U))
    {
        ZAxis_SyncZeroAnchorHere();
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(2U);
        (void)Emm42Motor_EnableDirect(MOTOR_3, 1U);
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(3U);
    }
}

static uint8_t StepOnce(uint32_t dt_ms)
{
    if (s_z.hold_dir == Z_HOLD_NONE)
    {
        return 0U;
    }

    uint16_t z_rpm = s_z.rem_rpm;
    if (z_rpm < 8U) z_rpm = 8U;
    if (z_rpm > Z_HOLD_MAX_RPM) z_rpm = Z_HOLD_MAX_RPM;

    float sign       = (s_z.hold_dir == Z_HOLD_UP) ? 1.0f : -1.0f;
    float d_turns    = sign * (((float)z_rpm * (float)dt_ms) / 60000.0f);
    float prev_turns = s_z.cur_turns;
    s_z.cur_turns   += d_turns;

    uint32_t ppr3 = Emm42Motor_GetPulsesPerRev(MOTOR_3);
    float rel_turns = s_z.cur_turns - s_z.anchor_turns;
    if (fabsf(rel_turns) > 50000.0f)
    {
        /* 极长连续单向旋转保护：超过 5 万圈自动重锚定防 32 位脉冲溢出，并等待驱动器清零落位 */
        ZAxis_SyncZeroAnchorHere();
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(2U);
        s_z.cur_turns = prev_turns + d_turns;
        rel_turns     = d_turns;
    }

    int32_t target_p3 = CoreXYKin_RoundToInt32(rel_turns * (float)ppr3);
    int32_t dp3       = target_p3 - s_z.last_cmd_abs_p;
    if (dp3 == 0)
    {
        return 1U;
    }

    uint8_t  dir3 = (target_p3 > 0) ? 1U : 0U;
    uint32_t mag3 = (target_p3 >= 0) ? (uint32_t)target_p3 : (uint32_t)(-target_p3);

    uint16_t cmd_rpm = (uint16_t)(((float)z_rpm * 1.12f) + 2.0f);
    if (cmd_rpm < 8U)   cmd_rpm = 8U;
    if (cmd_rpm > 350U) cmd_rpm = 350U;

    if (Emm42Motor_MovePulses(MOTOR_3, dir3, cmd_rpm, 0U, mag3, 1U) == HAL_OK)
    {
        s_z.last_cmd_abs_p = target_p3;
        s_z.sent_any_step  = 1U;
        s_z.last_dt_ms     = dt_ms;
        s_z.last_dturns    = d_turns;
        return 1U;
    }

    s_z.cur_turns = prev_turns;
    return 0U;
}

void ZAxis_Init(void)
{
    memset(&s_z, 0, sizeof(s_z));
    s_z.rem_rpm = Z_HOLD_DEFAULT_RPM;
}

void ZAxis_SetUrgentTelemCallback(MotionUrgentTelemCb_t cb)
{
    s_urgent_cb = cb;
}

void ZAxis_SetRemoteHold(ZHoldDir_t dir, uint16_t rpm, uint32_t now)
{
    if ((rpm >= 8U) && (rpm <= Z_HOLD_MAX_RPM))
    {
        s_z.rem_rpm = rpm;
    }

    if (dir != Z_HOLD_NONE)
    {
        s_z.rem_dir       = dir;
        s_z.rem_expire_ms = now + REM_HOLD_WATCHDOG_MS;
    }
    else
    {
        s_z.rem_dir = Z_HOLD_NONE;
    }
}

void ZAxis_StopRemote(void)
{
    s_z.rem_dir = Z_HOLD_NONE;
}

void ZAxis_Zero(void)
{
    s_z.rem_dir   = Z_HOLD_NONE;
    s_z.hold_dir  = Z_HOLD_NONE;
    s_z.cur_turns = 0.0f;
    ZAxis_SyncZeroAnchorHere();
}

void ZAxis_SyncZeroAnchorHere(void)
{
    (void)Emm42Motor_ClearPosition(MOTOR_3);
    s_z.anchor_turns   = s_z.cur_turns;
    s_z.last_cmd_abs_p = 0;
}

void ZAxis_LatchAbortPosition(uint32_t now)
{
    if (s_z.hold_dir == Z_HOLD_NONE)
    {
        return;
    }

    if (s_z.last_dt_ms > 0U)
    {
        uint32_t elapsed = now - s_z.last_step_tick;
        if (elapsed < s_z.last_dt_ms)
        {
            float undo_frac = (float)(s_z.last_dt_ms - elapsed) / (float)s_z.last_dt_ms;
            s_z.cur_turns -= s_z.last_dturns * undo_frac;
        }
        s_z.last_dt_ms  = 0U;
        s_z.last_dturns = 0.0f;
    }

    uint32_t ppr3 = Emm42Motor_GetPulsesPerRev(MOTOR_3);
    s_z.last_cmd_abs_p = CoreXYKin_RoundToInt32((s_z.cur_turns - s_z.anchor_turns) * (float)ppr3);
}

void ZAxis_AbortAll(uint32_t now, uint8_t send_estop)
{
    ZAxis_LatchAbortPosition(now);
    s_z.hold_dir = Z_HOLD_NONE;
    s_z.rem_dir  = Z_HOLD_NONE;
    if (send_estop != 0U)
    {
        (void)Emm42Motor_EmergencyStop(MOTOR_3);
    }
}

void ZAxis_Update(uint32_t now)
{
    if ((s_z.rem_dir != Z_HOLD_NONE) && ((int32_t)(now - s_z.rem_expire_ms) >= 0))
    {
        s_z.rem_dir = Z_HOLD_NONE;
    }

    ZHoldDir_t want = s_z.rem_dir;

    if (s_z.hold_dir != Z_HOLD_NONE)
    {
        if (want == Z_HOLD_NONE)
        {
            if (s_z.sent_any_step == 0U)
            {
                (void)StepOnce(COORD_HOLD_DT_MS);
            }
            s_z.hold_dir    = Z_HOLD_NONE;
            s_z.last_dt_ms  = 0U;
            s_z.last_dturns = 0.0f;
            NotifyUrgent();
            return;
        }

        if (want != s_z.hold_dir)
        {
            s_z.hold_dir = want;
            NotifyUrgent();
        }

        uint32_t dt_ms = now - s_z.last_step_tick;
        if (dt_ms < COORD_HOLD_DT_MS)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
        s_z.last_step_tick = now;

        (void)StepOnce(dt_ms);
        return;
    }

    if (want == Z_HOLD_NONE)
    {
        return;
    }

    EnsureEnabledAndAnchored();

    s_z.hold_dir       = want;
    s_z.sent_any_step  = 0U;
    s_z.last_dt_ms     = 0U;
    s_z.last_dturns    = 0.0f;
    s_z.last_step_tick = HAL_GetTick();
    NotifyUrgent();
}

ZHoldDir_t ZAxis_GetHoldDir(void)
{
    return s_z.hold_dir;
}

float ZAxis_GetCurrentTurns(void)
{
    return s_z.cur_turns;
}

uint8_t ZAxis_IsActive(void)
{
    return (s_z.hold_dir != Z_HOLD_NONE) ? 1U : 0U;
}
