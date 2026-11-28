/**
  ******************************************************************************
  * @file    motion_homing.c
  * @brief   二段式高精度限位回零状态机实现（40RPM 快找 -> 退 3.2mm -> 8RPM 慢触）
  ******************************************************************************
  */

#include "motion_homing.h"
#include "app_config.h"
#include "bsp_input.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_motor.h"
#include <string.h>

#define HOME_MODE_COUNT             3U

typedef struct
{
    HomingState_t state;
    uint8_t       is_boot_homing;
    uint8_t       boot_online_mask;
    uint32_t      boot_force_start_ms;
    uint32_t      boot_last_probe_ms;
    uint8_t       is_xy_seq;
    uint8_t       backoff_tries;
    uint32_t      wait_ms;
} HomingCtx_t;

static HomingCtx_t   s_home;
static HomingHooks_t s_hooks;

static void HookEnableAll(uint8_t en)
{
    if (s_hooks.enable_all != NULL) s_hooks.enable_all(en);
}

static void HookEstopAll(void)
{
    if (s_hooks.estop_all != NULL) s_hooks.estop_all();
}

static void HookSetToast(const char *msg)
{
    if (s_hooks.set_toast != NULL) s_hooks.set_toast(msg);
}

static void HookRequestMenu(UiMenu_t menu, uint8_t sub_idx, uint8_t wait_release)
{
    if (s_hooks.request_menu != NULL) s_hooks.request_menu(menu, sub_idx, wait_release);
}

static void HookMarkUiDirty(uint8_t immediate)
{
    if (s_hooks.mark_ui_dirty != NULL) s_hooks.mark_ui_dirty(immediate);
}

static void HookNotifyUrgent(void)
{
    if (s_hooks.notify_urgent != NULL) s_hooks.notify_urgent();
}

static void FinishXYZeroOrigin(void)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    uint8_t was_boot      = s_home.is_boot_homing;

    kin->cur_x_mm = 0.0f;
    kin->cur_y_mm = 0.0f;
    CoreXYKin_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    HAL_Delay(4U);

    kin->last_disp_x_mm10 = 0;
    kin->last_disp_y_mm10 = 0;
    kin->origin_valid     = 1U;
    s_home.is_boot_homing = 0U;
    s_home.state          = HOMING_IDLE;

    HookRequestMenu(UI_MENU_COORD, 0U, 1U);
    HookSetToast((was_boot != 0U) ? "自动校准完!已置0" : "校准完成!已置00");
    HookNotifyUrgent();
}

void MotionHoming_Init(const HomingHooks_t *hooks)
{
    memset(&s_home, 0, sizeof(s_home));
    memset(&s_hooks, 0, sizeof(s_hooks));
    if (hooks != NULL)
    {
        s_hooks = *hooks;
    }
}

void MotionHoming_StartBootAuto(uint32_t now)
{
    s_home.is_boot_homing      = 1U;
    s_home.is_xy_seq           = 1U;
    s_home.backoff_tries       = 0U;
    s_home.state               = HOMING_BOOT_WAIT;
    s_home.wait_ms             = now + 600U;
    s_home.boot_force_start_ms = now + 1400U;
    s_home.boot_last_probe_ms  = now;
    s_home.boot_online_mask    = 0U;

    HookRequestMenu(UI_MENU_HOME, 2U, 0U);
    HookMarkUiDirty(0U);
}

void MotionHoming_StartMode(uint8_t mode_idx, uint32_t now)
{
    if (mode_idx >= HOME_MODE_COUNT)
    {
        mode_idx = 2U;
    }

    s_home.is_boot_homing = 0U;
    s_home.backoff_tries  = 0U;
    HookRequestMenu(UI_MENU_HOME, mode_idx, 0U);

    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    if ((m1->enabled == 0U) || (m2->enabled == 0U))
    {
        HookEnableAll(1U);
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        HAL_Delay(4U);
    }

    if ((mode_idx == 0U) || (mode_idx == 2U))
    {
        s_home.is_xy_seq = (mode_idx == 2U) ? 1U : 0U;
        if (BspInput_IsLimitXTriggered() != 0U)
        {
            s_home.state   = HOMING_X_BACKOFF_START;
            s_home.wait_ms = now + 20U;
            HookMarkUiDirty(0U);
        }
        else
        {
            s_home.state = HOMING_X_FAST;
            HookMarkUiDirty(0U);
            (void)Emm42Motor_SetVelocity(MOTOR_1, 0U, HOMING_RPM, HOMING_ACC);
            (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
            Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
            Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
        }
    }
    else
    {
        s_home.is_xy_seq = 0U;
        if (BspInput_IsLimitYTriggered() != 0U)
        {
            s_home.state   = HOMING_Y_BACKOFF_START;
            s_home.wait_ms = now + 20U;
            HookMarkUiDirty(0U);
        }
        else
        {
            s_home.state = HOMING_Y_FAST;
            HookMarkUiDirty(0U);
            (void)Emm42Motor_SetVelocity(MOTOR_1, 1U, HOMING_RPM, HOMING_ACC);
            (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
            Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
            Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
        }
    }

    HookNotifyUrgent();
}

void MotionHoming_Abort(uint32_t now, uint8_t schedule_reanchor)
{
    s_home.is_boot_homing = 0U;
    s_home.state          = HOMING_IDLE;
    if (schedule_reanchor != 0U)
    {
        CoreXYKin_ScheduleReanchorAfterEstop(now);
    }
}

void MotionHoming_ClearDoneFlag(void)
{
    if (s_home.state == HOMING_DONE)
    {
        s_home.state = HOMING_IDLE;
    }
}

void MotionHoming_Update(uint32_t now)
{
    CoreXYKinState_t   *kin = CoreXYKin_GetStateMut();
    const MotorState_t *m1  = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2  = Emm42Motor_GetState(MOTOR_2);
    uint8_t lim_x           = BspInput_IsLimitXTriggered();
    uint8_t lim_y           = BspInput_IsLimitYTriggered();

    switch (s_home.state)
    {
    case HOMING_BOOT_WAIT:
        if ((now - s_home.boot_last_probe_ms) >= 200U)
        {
            s_home.boot_last_probe_ms = now;
            if (m1->cfg_valid == 0U) (void)Emm42Motor_ReadConfig(MOTOR_1);
            if (m2->cfg_valid == 0U) (void)Emm42Motor_ReadConfig(MOTOR_2);
        }

        if (((int32_t)(now - s_home.wait_ms) >= 0) &&
            (((m1->online != 0U) && (m2->online != 0U)) ||
             ((int32_t)(now - s_home.boot_force_start_ms) >= 0)))
        {
            s_home.boot_online_mask = (uint8_t)(((m1->online != 0U) ? 1U : 0U) |
                                                ((m2->online != 0U) ? 2U : 0U));
            s_home.boot_last_probe_ms = now;

            HookEnableAll(1U);
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            HAL_Delay(6U);

            s_home.backoff_tries = 0U;
            s_home.is_xy_seq     = 1U;

            if (lim_x != 0U)
            {
                s_home.state   = HOMING_X_BACKOFF_START;
                s_home.wait_ms = HAL_GetTick() + 20U;
                HookMarkUiDirty(0U);
            }
            else
            {
                s_home.state = HOMING_X_FAST;
                HookMarkUiDirty(0U);
                (void)Emm42Motor_SetVelocity(MOTOR_1, 0U, HOMING_RPM, HOMING_ACC);
                (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
                Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
                Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
            }
        }
        break;

    case HOMING_X_FAST:
        if (lim_x != 0U)
        {
            HookEstopAll();
            s_home.backoff_tries = 0U;
            s_home.state         = HOMING_X_BACKOFF_START;
            s_home.wait_ms       = now + HOMING_FAST_SETTLE_MS;
            HookMarkUiDirty(0U);
        }
        else if ((s_home.is_boot_homing != 0U) && (s_home.boot_online_mask != 3U))
        {
            /* 兼容先插 USB 供电、几秒后再开 24V 电机电源：双电机上电后自动补发锁轴与找零 */
            uint8_t cur_mask = (uint8_t)(((m1->online != 0U) ? 1U : 0U) |
                                         ((m2->online != 0U) ? 2U : 0U));
            if (cur_mask == 3U)
            {
                s_home.boot_online_mask = 3U;
                HAL_Delay(40U);
                Emm42Motor_ClearEnabledFlag(MOTOR_1);
                Emm42Motor_ClearEnabledFlag(MOTOR_2);
                HookEnableAll(1U);
                (void)BspUart_FlushTx(BSP_UART_M1, 5U);
                (void)BspUart_FlushTx(BSP_UART_M2, 5U);
                HAL_Delay(6U);
                (void)Emm42Motor_SetVelocity(MOTOR_1, 0U, HOMING_RPM, HOMING_ACC);
                (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
                Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
                Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
            }
            else if ((now - s_home.boot_last_probe_ms) >= 500U)
            {
                s_home.boot_last_probe_ms = now;
                if (m1->online == 0U) (void)Emm42Motor_ReadConfig(MOTOR_1);
                if (m2->online == 0U) (void)Emm42Motor_ReadConfig(MOTOR_2);
            }
        }
        break;

    case HOMING_X_BACKOFF_START:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            float backoff_deg = (HOMING_BACKOFF_MM / COREXY_BELT_MM_PER_REV) * 360.0f;
            s_home.backoff_tries++;
            s_home.state   = HOMING_X_BACKOFF_WAIT;
            s_home.wait_ms = now + HOMING_BACKOFF_WAIT_MS;
            HookMarkUiDirty(0U);
            (void)CoreXYKin_DualMoveAngleDeg(1U, backoff_deg, 1U, backoff_deg,
                                             HOMING_BACKOFF_RPM, HOMING_ACC);
        }
        break;

    case HOMING_X_BACKOFF_WAIT:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            if (lim_x == 0U)
            {
                s_home.state = HOMING_X_SLOW;
                HookMarkUiDirty(0U);
                (void)Emm42Motor_SetVelocity(MOTOR_1, 0U, HOMING_SLOW_RPM, 0U);
                (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_SLOW_RPM, 0U);
                Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
                Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
            }
            else if (s_home.backoff_tries < HOMING_BACKOFF_MAX_TRIES)
            {
                s_home.state   = HOMING_X_BACKOFF_START;
                s_home.wait_ms = now;
            }
            else
            {
                HookEstopAll();
                CoreXYKin_ScheduleReanchorAfterEstop(now);
                s_home.is_boot_homing = 0U;
                s_home.state          = HOMING_IDLE;
                HookSetToast("X未释放!查开关");
            }
        }
        break;

    case HOMING_X_SLOW:
        if (lim_x != 0U)
        {
            HookEstopAll();
            kin->x_homed_ok = 1U;
            if (s_home.is_xy_seq != 0U)
            {
                s_home.state   = HOMING_XY_WAIT_Y;
                s_home.wait_ms = now + HOMING_XY_SETTLE_MS;
            }
            else
            {
                s_home.state   = HOMING_SETTLE_X_DONE;
                s_home.wait_ms = now + HOMING_ZERO_SETTLE_MS;
            }
            HookMarkUiDirty(0U);
        }
        break;

    case HOMING_XY_WAIT_Y:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            s_home.backoff_tries = 0U;
            if (lim_y != 0U)
            {
                s_home.state   = HOMING_Y_BACKOFF_START;
                s_home.wait_ms = now + 20U;
                HookMarkUiDirty(0U);
            }
            else
            {
                s_home.state = HOMING_Y_FAST;
                HookMarkUiDirty(0U);
                (void)Emm42Motor_SetVelocity(MOTOR_1, 1U, HOMING_RPM, HOMING_ACC);
                (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
                Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
                Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
            }
        }
        break;

    case HOMING_Y_FAST:
        if (lim_y != 0U)
        {
            HookEstopAll();
            s_home.backoff_tries = 0U;
            s_home.state         = HOMING_Y_BACKOFF_START;
            s_home.wait_ms       = now + HOMING_FAST_SETTLE_MS;
            HookMarkUiDirty(0U);
        }
        break;

    case HOMING_Y_BACKOFF_START:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            float backoff_deg = (HOMING_BACKOFF_MM / COREXY_BELT_MM_PER_REV) * 360.0f;
            s_home.backoff_tries++;
            s_home.state   = HOMING_Y_BACKOFF_WAIT;
            s_home.wait_ms = now + HOMING_BACKOFF_WAIT_MS;
            HookMarkUiDirty(0U);
            (void)CoreXYKin_DualMoveAngleDeg(0U, backoff_deg, 1U, backoff_deg,
                                             HOMING_BACKOFF_RPM, HOMING_ACC);
        }
        break;

    case HOMING_Y_BACKOFF_WAIT:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            if (lim_y == 0U)
            {
                s_home.state = HOMING_Y_SLOW;
                HookMarkUiDirty(0U);
                (void)Emm42Motor_SetVelocity(MOTOR_1, 1U, HOMING_SLOW_RPM, 0U);
                (void)Emm42Motor_SetVelocity(MOTOR_2, 0U, HOMING_SLOW_RPM, 0U);
                Emm42Motor_SetRunningFlag(MOTOR_1, 1U);
                Emm42Motor_SetRunningFlag(MOTOR_2, 1U);
            }
            else if (s_home.backoff_tries < HOMING_BACKOFF_MAX_TRIES)
            {
                s_home.state   = HOMING_Y_BACKOFF_START;
                s_home.wait_ms = now;
            }
            else
            {
                HookEstopAll();
                CoreXYKin_ScheduleReanchorAfterEstop(now);
                s_home.is_boot_homing = 0U;
                s_home.state          = HOMING_IDLE;
                HookSetToast("Y未释放!查开关");
            }
        }
        break;

    case HOMING_Y_SLOW:
        if (lim_y != 0U)
        {
            HookEstopAll();
            kin->y_homed_ok = 1U;
            s_home.state    = (s_home.is_xy_seq != 0U) ? HOMING_SETTLE_XY_DONE : HOMING_SETTLE_Y_DONE;
            s_home.wait_ms  = now + HOMING_ZERO_SETTLE_MS;
            HookMarkUiDirty(0U);
        }
        break;

    case HOMING_SETTLE_XY_DONE:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            FinishXYZeroOrigin();
        }
        break;

    case HOMING_SETTLE_X_DONE:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            kin->cur_x_mm = 0.0f;
            CoreXYKin_SyncZeroAnchorHere();
            (void)CoreXYKin_CheckCoordDispChanged();
            if (kin->y_homed_ok != 0U)
            {
                kin->origin_valid = 1U;
            }
            s_home.is_boot_homing = 0U;
            s_home.state          = HOMING_IDLE;
            HookRequestMenu(UI_MENU_COORD, 0U, 1U);
            HookSetToast("X校准完!X已置0");
            HookNotifyUrgent();
        }
        break;

    case HOMING_SETTLE_Y_DONE:
        if ((int32_t)(now - s_home.wait_ms) >= 0)
        {
            kin->cur_y_mm = 0.0f;
            CoreXYKin_SyncZeroAnchorHere();
            (void)CoreXYKin_CheckCoordDispChanged();
            if (kin->x_homed_ok != 0U)
            {
                kin->origin_valid = 1U;
            }
            s_home.is_boot_homing = 0U;
            s_home.state          = HOMING_IDLE;
            HookRequestMenu(UI_MENU_COORD, 0U, 1U);
            HookSetToast("Y校准完!Y已置0");
            HookNotifyUrgent();
        }
        break;

    case HOMING_IDLE:
    case HOMING_DONE:
    default:
        break;
    }
}

uint8_t MotionHoming_IsBusy(void)
{
    return ((s_home.state != HOMING_IDLE) && (s_home.state != HOMING_DONE)) ? 1U : 0U;
}

HomingState_t MotionHoming_GetState(void)
{
    return s_home.state;
}

uint8_t MotionHoming_IsXYSeq(void)
{
    return s_home.is_xy_seq;
}

uint8_t MotionHoming_IsBootHoming(void)
{
    return s_home.is_boot_homing;
}
