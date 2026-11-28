/**
  ******************************************************************************
  * @file    motion_manager.c
  * @brief   统一运动状态机仲裁器、CoordHold 长按/摇杆引擎与兼容外部控制 API 实现
  ******************************************************************************
  */

#include "motion_manager.h"
#include "app_config.h"
#include "bsp_input.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_ctrl.h"
#include "emm42_motor.h"
#include "motion_homing.h"
#include "motion_traj.h"
#include "z_axis_ctrl.h"
#include <math.h>
#include <string.h>

/* ======================== 内部运行状态结构体 ======================== */

typedef struct
{
    MotionHooks_t  hooks;
    uint8_t        all_enabled;
    uint8_t        user_touched_enable;
    uint8_t        coord_menu_active;

    /* 菜单 1 长按 / 摇杆 360° 向量状态 */
    CoordHoldDir_t hold_dir;
    uint8_t        coord_wait_release;
    uint8_t        hold_sent_any_step;
    uint32_t       hold_last_step_tick;
    uint32_t       hold_last_dt_ms;
    float          hold_last_dx_mm;
    float          hold_last_dy_mm;
    float          hold_ux;
    float          hold_uy;

    /* 上位机远程按住与看门狗状态 */
    CoordHoldDir_t rem_hold_dir;
    uint16_t       rem_hold_rpm;
    uint32_t       rem_hold_expire_ms;
    float          rem_hold_ux;
    float          rem_hold_uy;

    /* 实时转速估算（用于遥测上报） */
    uint16_t       rt_rpm;

    /* 单次点动防撞保护计时器 */
    uint32_t       neg_x_jog_guard_until_ms;
    uint32_t       pos_y_jog_guard_until_ms;
    uint32_t       pos_x_jog_guard_until_ms;
    uint32_t       neg_y_jog_guard_until_ms;
    uint32_t       jog_start_ms;
    uint32_t       jog_expected_ms;
    float          jog_delta_mm;

    /* 保活与配置重试计时器 */
    uint32_t       last_guard_tick;
    uint32_t       last_cfg_retry_tick;
} MotionMgrCtx_t;

static MotionMgrCtx_t s_mgr;

/* ======================== Hook 转发辅助 ======================== */

static void HookSetToast(const char *msg)
{
    if (s_mgr.hooks.set_toast != NULL)
    {
        s_mgr.hooks.set_toast(msg);
    }
}

static void HookRequestMenu(UiMenu_t menu, uint8_t sub_idx, uint8_t wait_release)
{
    s_mgr.coord_menu_active = (menu == UI_MENU_COORD) ? 1U : 0U;
    if (wait_release != 0U)
    {
        s_mgr.coord_wait_release = 1U;
    }
    if (s_mgr.hooks.request_menu != NULL)
    {
        s_mgr.hooks.request_menu(menu, sub_idx, wait_release);
    }
}

static void HookMarkUiDirty(uint8_t mode)
{
    if (s_mgr.hooks.mark_ui_dirty != NULL)
    {
        s_mgr.hooks.mark_ui_dirty(mode);
    }
}

static void HookNotifyUrgent(void)
{
    if (s_mgr.hooks.notify_urgent != NULL)
    {
        s_mgr.hooks.notify_urgent();
    }
}

static void NotifyCoordChanged(void)
{
    if (CoreXYKin_CheckCoordDispChanged() != 0U)
    {
        HookMarkUiDirty(1U); /* 仅坐标脏，受节流和慢触保护 */
    }
}

/* ======================== 内部状态清理与坐标锁存 ======================== */

static void ClearJogGuards(void)
{
    s_mgr.neg_x_jog_guard_until_ms = 0U;
    s_mgr.pos_y_jog_guard_until_ms = 0U;
    s_mgr.pos_x_jog_guard_until_ms = 0U;
    s_mgr.neg_y_jog_guard_until_ms = 0U;
    s_mgr.jog_expected_ms          = 0U;
}

static void ResetHoldMotionState(uint8_t clear_remote)
{
    s_mgr.hold_dir        = COORD_HOLD_NONE;
    s_mgr.hold_ux         = 0.0f;
    s_mgr.hold_uy         = 0.0f;
    s_mgr.hold_last_dt_ms = 0U;
    s_mgr.hold_last_dx_mm = 0.0f;
    s_mgr.hold_last_dy_mm = 0.0f;
    s_mgr.rt_rpm          = 0U;
    if (clear_remote != 0U)
    {
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
    }
}

/* 急停/中止瞬间按当前已走时间比例反推真实停靠坐标，防丢步漂移 */
static void LatchAllAbortPositions(uint32_t now)
{
    if (MotionTraj_IsDemoActive() != 0U)
    {
        MotionTraj_DemoLatchAbort(now);
    }
    else if (MotionTraj_IsGotoActive() != 0U)
    {
        MotionTraj_GotoLatchAbort(now);
    }
    else if (s_mgr.hold_dir != COORD_HOLD_NONE)
    {
        CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
        if (s_mgr.hold_last_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_mgr.hold_last_step_tick;
            if (elapsed < s_mgr.hold_last_dt_ms)
            {
                float undo_frac = (float)(s_mgr.hold_last_dt_ms - elapsed) / (float)s_mgr.hold_last_dt_ms;
                kin->cur_x_mm -= s_mgr.hold_last_dx_mm * undo_frac;
                kin->cur_y_mm -= s_mgr.hold_last_dy_mm * undo_frac;
            }
            s_mgr.hold_last_dt_ms = 0U;
            s_mgr.hold_last_dx_mm = 0.0f;
            s_mgr.hold_last_dy_mm = 0.0f;
        }
        CoreXYKin_SyncCmdAbsPulsesToCurrent();
        NotifyCoordChanged();
    }

    ZAxis_LatchAbortPosition(now);
}

/* 确保 XY 双电机已使能且完成绝对零点锚定 */
static void EnsureCoreXYEnabledAndAnchored(void)
{
    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    uint8_t was_disabled   = ((m1->enabled == 0U) || (m2->enabled == 0U)) ? 1U : 0U;

    if (was_disabled != 0U)
    {
        CoreXYKin_SyncZeroAnchorHere();
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        HAL_Delay(3U);
        (void)Emm42Motor_EnableDirect(MOTOR_1, 1U);
        (void)Emm42Motor_EnableDirect(MOTOR_2, 1U);
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        s_mgr.all_enabled = 1U;
        HookMarkUiDirty(0U);
        HAL_Delay(4U);
    }
}

/* ======================== 下属子模块回调桥接 ======================== */

static void Bridge_SetAllEnable(uint8_t en)
{
    Emm42_SetAllEnable(en);
}

static void Bridge_EstopAll(void)
{
    Emm42_EmergencyStopAll();
}

static void Bridge_SubMarkUiDirty(uint8_t immediate_flush)
{
    HookMarkUiDirty((immediate_flush != 0U) ? 2U : 0U);
}

static void Bridge_UpdateRtRpm(uint16_t rpm)
{
    s_mgr.rt_rpm = rpm;
}

/* ======================== CoordHold 长按与 360° 摇杆引擎 ======================== */

static uint8_t CoordHold_StepOnce(uint32_t dt_ms)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    uint16_t base_rpm     = (s_mgr.rem_hold_dir != COORD_HOLD_NONE) ? s_mgr.rem_hold_rpm : COORD_HOLD_RPM;
    if (base_rpm < 8U) base_rpm = 8U;
    if (base_rpm > CIRCLE_MAX_RPM) base_rpm = CIRCLE_MAX_RPM;
    uint16_t cur_rpm = base_rpm;

    /* 靠近已标定零点前 6.0 mm 内自动线性平滑降速至 8 RPM 缓触，支持任意角度斜向接近 */
    if ((s_mgr.hold_ux < -0.05f) && (kin->x_homed_ok != 0U) && (kin->cur_x_mm < COORD_SLOW_ZONE_MM))
    {
        uint16_t lim_rpm = cur_rpm;
        if (kin->cur_x_mm <= 0.8f)
        {
            lim_rpm = HOMING_SLOW_RPM;
        }
        else if (base_rpm > HOMING_SLOW_RPM)
        {
            float ratio = (kin->cur_x_mm - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)((float)HOMING_SLOW_RPM + ratio * (float)(base_rpm - HOMING_SLOW_RPM) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }

    if ((s_mgr.hold_uy < -0.05f) && (kin->y_homed_ok != 0U) && (kin->cur_y_mm < COORD_SLOW_ZONE_MM))
    {
        uint16_t lim_rpm = cur_rpm;
        if (kin->cur_y_mm <= 0.8f)
        {
            lim_rpm = HOMING_SLOW_RPM;
        }
        else if (base_rpm > HOMING_SLOW_RPM)
        {
            float ratio = (kin->cur_y_mm - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)((float)HOMING_SLOW_RPM + ratio * (float)(base_rpm - HOMING_SLOW_RPM) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if ((s_mgr.hold_ux > 0.05f) && ((COREXY_MAX_X_MM - kin->cur_x_mm) < COORD_SLOW_ZONE_MM))
    {
        float rem        = COREXY_MAX_X_MM - kin->cur_x_mm;
        uint16_t lim_rpm = cur_rpm;
        if (rem <= 0.8f)
        {
            lim_rpm = 10U;
        }
        else if (base_rpm > 10U)
        {
            float ratio = (rem - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)(10.0f + ratio * (float)(base_rpm - 10U) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }

    if ((s_mgr.hold_uy > 0.05f) && ((COREXY_MAX_Y_MM - kin->cur_y_mm) < COORD_SLOW_ZONE_MM))
    {
        float rem        = COREXY_MAX_Y_MM - kin->cur_y_mm;
        uint16_t lim_rpm = cur_rpm;
        if (rem <= 0.8f)
        {
            lim_rpm = 10U;
        }
        else if (base_rpm > 10U)
        {
            float ratio = (rem - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)(10.0f + ratio * (float)(base_rpm - 10U) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }
#endif

    s_mgr.rt_rpm = cur_rpm;

    float step_mm = ((float)cur_rpm * COREXY_BELT_MM_PER_REV * (float)dt_ms) / 60000.0f;
    float dx_mm   = step_mm * s_mgr.hold_ux;
    float dy_mm   = step_mm * s_mgr.hold_uy;

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    uint8_t clamp_x = 0U;
    uint8_t clamp_y = 0U;
    if (dx_mm > 0.0f)
    {
        float rem_x = COREXY_MAX_X_MM - kin->cur_x_mm;
        if (rem_x <= 0.005f)
        {
            kin->cur_x_mm = COREXY_MAX_X_MM;
            dx_mm         = 0.0f;
            clamp_x       = 1U;
        }
        else if (dx_mm > rem_x)
        {
            dx_mm = rem_x;
        }
    }
    if (dy_mm > 0.0f)
    {
        float rem_y = COREXY_MAX_Y_MM - kin->cur_y_mm;
        if ((rem_y != rem_y) || (rem_y <= 0.005f))
        {
            kin->cur_y_mm = COREXY_MAX_Y_MM;
            dy_mm         = 0.0f;
            clamp_y       = 1U;
        }
        else if (dy_mm > rem_y)
        {
            dy_mm = rem_y;
        }
    }

    if ((fabsf(dx_mm) <= 0.0005f) && (fabsf(dy_mm) <= 0.0005f))
    {
        ResetHoldMotionState(1U);
        s_mgr.coord_wait_release = 1U;
        NotifyCoordChanged();
        if ((clamp_x != 0U) && (clamp_y != 0U))
        {
            HookSetToast("已到右下上限!停");
        }
        else if (clamp_x != 0U)
        {
            HookSetToast("已到右上限!停");
        }
        else if (clamp_y != 0U)
        {
            HookSetToast("已到下上限!停");
        }
        return 0U;
    }
#endif

    float prev_x_mm = kin->cur_x_mm;
    float prev_y_mm = kin->cur_y_mm;
    kin->cur_x_mm  += dx_mm;
    kin->cur_y_mm  += dy_mm;

    /* 按 CoreXY 双轴合成行程计算主导电机转速，保持 360° 任意方向恒定线速度 */
    float max_m_mm = fabsf(dx_mm - dy_mm);
    float m2_mm    = fabsf(dx_mm + dy_mm);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    float req_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
    uint16_t cmd_rpm = (uint16_t)(req_rpm_f + 2.0f);
    if (cmd_rpm < 8U)   cmd_rpm = 8U;
    if (cmd_rpm > 260U) cmd_rpm = 260U;

    if (CoreXYKin_MoveToAbsCurrentMM(cmd_rpm, 0U, 0U) == HAL_OK)
    {
        s_mgr.hold_sent_any_step = 1U;
        s_mgr.hold_last_dt_ms    = dt_ms;
        s_mgr.hold_last_dx_mm    = dx_mm;
        s_mgr.hold_last_dy_mm    = dy_mm;
        NotifyCoordChanged();
        return 1U;
    }

    kin->cur_x_mm = prev_x_mm;
    kin->cur_y_mm = prev_y_mm;
    return 0U;
}

/* 1 ms 高频安全检查：长按期间一旦向 -X/-Y 触碰硬限位，立即毫秒级急停 */
static void CoordHold_CheckLimitSafety(uint32_t now)
{
    if (s_mgr.hold_dir == COORD_HOLD_NONE)
    {
        return;
    }

    uint8_t hit_x = ((s_mgr.hold_ux < -0.05f) && (BspInput_IsLimitXTriggered() != 0U)) ? 1U : 0U;
    uint8_t hit_y = ((s_mgr.hold_uy < -0.05f) && (BspInput_IsLimitYTriggered() != 0U)) ? 1U : 0U;
    if ((hit_x != 0U) || (hit_y != 0U))
    {
        Emm42_EmergencyStopAll();
        CoreXYKin_ScheduleReanchorAfterEstop(now);
        ResetHoldMotionState(1U);
        s_mgr.coord_wait_release = 1U;
        HookNotifyUrgent();
        HookSetToast("碰限位!已急停");
    }
}

static void CoordHold_Update(uint32_t now)
{
    /* 无论在哪个菜单，远程看门狗到期都要自动复位防飞车 */
    if ((s_mgr.rem_hold_dir != COORD_HOLD_NONE) && ((int32_t)(now - s_mgr.rem_hold_expire_ms) >= 0))
    {
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
    }

    /* 仅在菜单 1 激活且未处于回零/GOTO/演示模式下执行长按插补 */
    if ((s_mgr.coord_menu_active == 0U) ||
        (MotionHoming_IsBusy() != 0U) ||
        (MotionTraj_IsGotoActive() != 0U) ||
        (MotionTraj_IsDemoActive() != 0U))
    {
        return;
    }

    uint8_t k_up    = BspInput_IsKeyPressed(BSP_KEY_2);
    uint8_t k_down  = BspInput_IsKeyPressed(BSP_KEY_5);
    uint8_t k_left  = BspInput_IsKeyPressed(BSP_KEY_4);
    uint8_t k_right = BspInput_IsKeyPressed(BSP_KEY_6);
    uint8_t k_count = (uint8_t)(k_up + k_down + k_left + k_right);

    CoordHoldDir_t want     = COORD_HOLD_NONE;
    uint8_t        bad_keys = 0U;

    if (k_count > 0U)
    {
        if (((k_up != 0U) && (k_down != 0U)) || ((k_left != 0U) && (k_right != 0U)))
        {
            bad_keys = 1U;
        }
        else if ((k_up != 0U) && (k_left != 0U))     want = COORD_HOLD_UL;
        else if ((k_up != 0U) && (k_right != 0U))    want = COORD_HOLD_UR;
        else if ((k_down != 0U) && (k_left != 0U))   want = COORD_HOLD_DL;
        else if ((k_down != 0U) && (k_right != 0U))  want = COORD_HOLD_DR;
        else if (k_up != 0U)                         want = COORD_HOLD_UP;
        else if (k_down != 0U)                       want = COORD_HOLD_DOWN;
        else if (k_left != 0U)                       want = COORD_HOLD_LEFT;
        else if (k_right != 0U)                      want = COORD_HOLD_RIGHT;
    }
    else if (s_mgr.rem_hold_dir != COORD_HOLD_NONE)
    {
        want = s_mgr.rem_hold_dir;
    }

    float want_ux = 0.0f;
    float want_uy = 0.0f;
    CoreXYKin_DirToUnitVec(want, s_mgr.rem_hold_ux, s_mgr.rem_hold_uy, &want_ux, &want_uy);

    if (s_mgr.hold_dir != COORD_HOLD_NONE)
    {
        /* 先做硬限位检查（与 1ms SafetyTick 双保险） */
        CoordHold_CheckLimitSafety(now);
        if (s_mgr.hold_dir == COORD_HOLD_NONE)
        {
            return;
        }

        if (want == COORD_HOLD_NONE)
        {
            /* 若极短点按 (<10ms) 尚未发步，补 1 个微步便于 0.1mm 级微调 */
            if ((s_mgr.hold_sent_any_step == 0U) && (bad_keys == 0U))
            {
                (void)CoordHold_StepOnce(COORD_HOLD_DT_MS);
            }

            ResetHoldMotionState(0U);
            if (bad_keys != 0U)
            {
                s_mgr.coord_wait_release = 1U;
            }
            HookMarkUiDirty(0U);
            HookNotifyUrgent();
            return;
        }

        /* 支持 360° 无极摇杆或斜向双键丝滑换向 */
        if ((want != s_mgr.hold_dir) ||
            (fabsf(want_ux - s_mgr.hold_ux) > 0.01f) ||
            (fabsf(want_uy - s_mgr.hold_uy) > 0.01f))
        {
            if ((want_ux < -0.05f) && (BspInput_IsLimitXTriggered() != 0U))
            {
                ResetHoldMotionState(1U);
                s_mgr.coord_wait_release = 1U;
                HookNotifyUrgent();
                HookSetToast("左限位!禁继续左");
                return;
            }
            if ((want_uy < -0.05f) && (BspInput_IsLimitYTriggered() != 0U))
            {
                ResetHoldMotionState(1U);
                s_mgr.coord_wait_release = 1U;
                HookNotifyUrgent();
                HookSetToast("前限位!禁继续上");
                return;
            }

            CoordHoldDir_t prev_oct = CoreXYKin_NearestOctant(s_mgr.hold_ux, s_mgr.hold_uy);
            CoordHoldDir_t new_oct  = CoreXYKin_NearestOctant(want_ux, want_uy);
            s_mgr.hold_dir = want;
            s_mgr.hold_ux  = want_ux;
            s_mgr.hold_uy  = want_uy;
            if ((want != COORD_HOLD_VEC) || (new_oct != prev_oct))
            {
                HookMarkUiDirty(0U);
                HookNotifyUrgent();
            }
        }

        uint32_t dt_ms = now - s_mgr.hold_last_step_tick;
        if (dt_ms < COORD_HOLD_DT_MS)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
        s_mgr.hold_last_step_tick = now;
        (void)CoordHold_StepOnce(dt_ms);
        return;
    }

    /* 当前静止：处理按键/摇杆起步 */
    if ((want == COORD_HOLD_NONE) && (bad_keys == 0U))
    {
        s_mgr.coord_wait_release = 0U;
        return;
    }

    if ((s_mgr.coord_wait_release != 0U) || (bad_keys != 0U))
    {
        s_mgr.coord_wait_release = 1U;
        return;
    }

    if ((want_ux < -0.05f) && (BspInput_IsLimitXTriggered() != 0U))
    {
        s_mgr.rem_hold_dir       = COORD_HOLD_NONE;
        s_mgr.coord_wait_release = 1U;
        HookSetToast("左限位!禁继续左");
        return;
    }
    if ((want_uy < -0.05f) && (BspInput_IsLimitYTriggered() != 0U))
    {
        s_mgr.rem_hold_dir       = COORD_HOLD_NONE;
        s_mgr.coord_wait_release = 1U;
        HookSetToast("前限位!禁继续上");
        return;
    }

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    {
        const CoreXYKinState_t *kin = CoreXYKin_GetState();
        uint8_t x_blocked  = ((want_ux > 0.05f) && (kin->cur_x_mm >= (COREXY_MAX_X_MM - 0.005f))) ? 1U : 0U;
        uint8_t y_blocked  = ((want_uy > 0.05f) && (kin->cur_y_mm >= (COREXY_MAX_Y_MM - 0.005f))) ? 1U : 0U;
        uint8_t x_can_move = ((fabsf(want_ux) > 0.05f) && (x_blocked == 0U)) ? 1U : 0U;
        uint8_t y_can_move = ((fabsf(want_uy) > 0.05f) && (y_blocked == 0U)) ? 1U : 0U;
        if ((x_can_move == 0U) && (y_can_move == 0U))
        {
            s_mgr.rem_hold_dir       = COORD_HOLD_NONE;
            s_mgr.coord_wait_release = 1U;
            if ((x_blocked != 0U) && (y_blocked != 0U))
            {
                HookSetToast("已到右下上限!停");
            }
            else if (x_blocked != 0U)
            {
                HookSetToast("已到右上限!停");
            }
            else
            {
                HookSetToast("已到下上限!停");
            }
            return;
        }
    }
#endif

    s_mgr.user_touched_enable = 1U;
    EnsureCoreXYEnabledAndAnchored();

    s_mgr.hold_dir            = want;
    s_mgr.hold_ux             = want_ux;
    s_mgr.hold_uy             = want_uy;
    s_mgr.hold_sent_any_step  = 0U;
    s_mgr.hold_last_dt_ms     = 0U;
    s_mgr.hold_last_dx_mm     = 0.0f;
    s_mgr.hold_last_dy_mm     = 0.0f;
    s_mgr.hold_last_step_tick = HAL_GetTick();
    HookSetToast(NULL);
    HookMarkUiDirty(0U);
    HookNotifyUrgent();
}

/* ======================== 单次点动防撞保护检查 ======================== */

static void ProcessJogGuards(uint32_t now)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();

    if (s_mgr.neg_x_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_mgr.neg_x_jog_guard_until_ms) >= 0)
        {
            s_mgr.neg_x_jog_guard_until_ms = 0U;
        }
        else if (BspInput_IsLimitXTriggered() != 0U)
        {
            s_mgr.neg_x_jog_guard_until_ms = 0U;
            s_mgr.pos_y_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            if ((s_mgr.jog_expected_ms > 0U) && (s_mgr.jog_delta_mm > 0.0f))
            {
                uint32_t elapsed = now - s_mgr.jog_start_ms;
                if (elapsed < s_mgr.jog_expected_ms)
                {
                    kin->cur_x_mm += s_mgr.jog_delta_mm *
                                     ((float)(s_mgr.jog_expected_ms - elapsed) / (float)s_mgr.jog_expected_ms);
                    NotifyCoordChanged();
                }
                s_mgr.jog_expected_ms = 0U;
            }
            CoreXYKin_ScheduleReanchorAfterEstop(now);
            HookSetToast("碰限位!已急停");
        }
    }

    if (s_mgr.pos_y_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_mgr.pos_y_jog_guard_until_ms) >= 0)
        {
            s_mgr.pos_y_jog_guard_until_ms = 0U;
        }
        else if (BspInput_IsLimitYTriggered() != 0U)
        {
            s_mgr.pos_y_jog_guard_until_ms = 0U;
            s_mgr.neg_x_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            if ((s_mgr.jog_expected_ms > 0U) && (s_mgr.jog_delta_mm > 0.0f))
            {
                uint32_t elapsed = now - s_mgr.jog_start_ms;
                if (elapsed < s_mgr.jog_expected_ms)
                {
                    kin->cur_y_mm += s_mgr.jog_delta_mm *
                                     ((float)(s_mgr.jog_expected_ms - elapsed) / (float)s_mgr.jog_expected_ms);
                    NotifyCoordChanged();
                }
                s_mgr.jog_expected_ms = 0U;
            }
            CoreXYKin_ScheduleReanchorAfterEstop(now);
            HookSetToast("碰限位!已急停");
        }
    }

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_mgr.pos_x_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_mgr.pos_x_jog_guard_until_ms) >= 0)
        {
            s_mgr.pos_x_jog_guard_until_ms = 0U;
        }
        else if (kin->cur_x_mm > (COREXY_MAX_X_MM + 0.05f))
        {
            s_mgr.pos_x_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            CoreXYKin_ScheduleReanchorAfterEstop(now);
            HookSetToast("到右上限!已急停");
        }
    }

    if (s_mgr.neg_y_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_mgr.neg_y_jog_guard_until_ms) >= 0)
        {
            s_mgr.neg_y_jog_guard_until_ms = 0U;
        }
        else if (kin->cur_y_mm > (COREXY_MAX_Y_MM + 0.05f))
        {
            s_mgr.neg_y_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            CoreXYKin_ScheduleReanchorAfterEstop(now);
            HookSetToast("到下上限!已急停");
        }
    }
#endif
}

/* ======================== 状态编码与快照生成 ======================== */

static const char *ComputeStateCode(void)
{
    HomingState_t hs = MotionHoming_GetState();
    uint8_t xy_seq   = MotionHoming_IsXYSeq();

    if (hs == HOMING_BOOT_WAIT) return "HOME_BOOT";
    if ((hs == HOMING_X_FAST) ||
        (hs == HOMING_X_BACKOFF_START) ||
        (hs == HOMING_X_BACKOFF_WAIT) ||
        (hs == HOMING_X_SLOW) ||
        (hs == HOMING_SETTLE_X_DONE))
    {
        return (xy_seq != 0U) ? "HOME_XY" : "HOME_X";
    }
    if ((hs == HOMING_XY_WAIT_Y) ||
        (hs == HOMING_Y_FAST) ||
        (hs == HOMING_Y_BACKOFF_START) ||
        (hs == HOMING_Y_BACKOFF_WAIT) ||
        (hs == HOMING_Y_SLOW) ||
        (hs == HOMING_SETTLE_Y_DONE) ||
        (hs == HOMING_SETTLE_XY_DONE))
    {
        return (xy_seq != 0U) ? "HOME_XY" : "HOME_Y";
    }

    DemoPhase_t dp = MotionTraj_GetDemoPhase();
    if ((dp == DEMO_TO_CENTER) || (dp == DEMO_CENTER_SETTLE)) return "DEMO_CENTER";
    if ((dp == DEMO_RAMP_IN)   || (dp == DEMO_CRUISE))        return "DEMO_RUN";
    if (dp == DEMO_RAMP_OUT)                                  return "DEMO_STOP";

    if (MotionTraj_IsGotoActive() != 0U)                      return "GOTO";

    if (s_mgr.hold_dir != COORD_HOLD_NONE)
    {
        CoordHoldDir_t oct = (s_mgr.hold_dir == COORD_HOLD_VEC)
                                 ? CoreXYKin_NearestOctant(s_mgr.hold_ux, s_mgr.hold_uy)
                                 : s_mgr.hold_dir;
        if (oct == COORD_HOLD_UP)    return "JOG_U";
        if (oct == COORD_HOLD_DOWN)  return "JOG_D";
        if (oct == COORD_HOLD_LEFT)  return "JOG_L";
        if (oct == COORD_HOLD_RIGHT) return "JOG_R";
        if (oct == COORD_HOLD_UL)    return "JOG_UL";
        if (oct == COORD_HOLD_UR)    return "JOG_UR";
        if (oct == COORD_HOLD_DL)    return "JOG_DL";
        if (oct == COORD_HOLD_DR)    return "JOG_DR";
        return "JOG";
    }

    return "IDLE";
}

/* ======================== 生命周期与调度周期接口 ======================== */

void Motion_Init(const MotionHooks_t *hooks)
{
    memset(&s_mgr, 0, sizeof(s_mgr));
    if (hooks != NULL)
    {
        s_mgr.hooks = *hooks;
    }

    s_mgr.rem_hold_rpm        = COORD_HOLD_RPM;
    s_mgr.user_touched_enable = 1U;
    s_mgr.last_guard_tick     = HAL_GetTick();
    s_mgr.last_cfg_retry_tick = s_mgr.last_guard_tick;

    CoreXYKin_Init();
    ZAxis_Init();
    ZAxis_SetUrgentTelemCallback(HookNotifyUrgent);

    HomingHooks_t h_hooks = {
        .enable_all    = Bridge_SetAllEnable,
        .estop_all     = Bridge_EstopAll,
        .set_toast     = HookSetToast,
        .request_menu  = HookRequestMenu,
        .mark_ui_dirty = Bridge_SubMarkUiDirty,
        .notify_urgent = HookNotifyUrgent
    };
    MotionHoming_Init(&h_hooks);

    TrajHooks_t t_hooks = {
        .ensure_enabled_anchored = EnsureCoreXYEnabledAndAnchored,
        .estop_all               = Bridge_EstopAll,
        .set_toast               = HookSetToast,
        .mark_ui_dirty           = Bridge_SubMarkUiDirty,
        .notify_coord_changed    = NotifyCoordChanged,
        .notify_urgent           = HookNotifyUrgent,
        .update_rt_rpm           = Bridge_UpdateRtRpm
    };
    MotionTraj_Init(&t_hooks);
}

void Motion_StartBootHoming(uint32_t now)
{
    MotionHoming_StartBootAuto(now);
}

void Motion_SafetyTick(uint32_t now)
{
    uint8_t is_idle = ((MotionHoming_IsBusy() == 0U) &&
                       (MotionTraj_IsDemoActive() == 0U) &&
                       (MotionTraj_IsGotoActive() == 0U) &&
                       (s_mgr.hold_dir == COORD_HOLD_NONE)) ? 1U : 0U;

    /* 1. 急停停稳后的编码器重锚定 */
    CoreXYKin_ProcessPendingReanchor(now, is_idle);

    /* 2. 二段式限位回零状态机（1 ms 响应，确保 40/8 RPM 碰限位零过冲） */
    MotionHoming_Update(now);

    /* 3. 长按移动硬限位毫秒级保护 */
    CoordHold_CheckLimitSafety(now);

    /* 4. 定点 GOTO 与图形演示硬限位 1 ms 保护 */
    MotionTraj_GotoSafetyCheck(now);
    MotionTraj_DemoSafetyCheck(now);

    /* 5. 单次点动防撞保护计时器 */
    ProcessJogGuards(now);
}

void Motion_ControlTick(uint32_t now)
{
    CoordHold_Update(now);
    ZAxis_Update(now);
    MotionTraj_GotoUpdate(now);
    MotionTraj_DemoUpdate(now);
}

void Motion_KeepAliveTick(uint32_t now)
{
    if ((s_mgr.user_touched_enable == 0U) && (s_mgr.all_enabled == 0U))
    {
        if ((now - s_mgr.last_guard_tick) >= BOOT_DISABLE_GUARD_MS)
        {
            s_mgr.last_guard_tick = now;
            Emm42_SetAllEnable(0U);
            HAL_Delay(2U);

            for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
            {
                const MotorState_t *ms = Emm42Motor_GetState((MotorId_t)i);
                if ((ms != NULL) && (ms->cfg_valid == 0U))
                {
                    (void)Emm42Motor_ReadConfig((MotorId_t)i);
                }
            }
        }
    }
    else if ((MotionTraj_IsDemoActive() == 0U) &&
             (MotionTraj_IsGotoActive() == 0U) &&
             (MotionHoming_IsBusy() == 0U) &&
             (s_mgr.hold_dir == COORD_HOLD_NONE) &&
             (ZAxis_IsActive() == 0U) &&
             ((now - s_mgr.last_cfg_retry_tick) >= CFG_RETRY_INTERVAL_MS))
    {
        s_mgr.last_cfg_retry_tick = now;
        for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
        {
            const MotorState_t *ms = Emm42Motor_GetState((MotorId_t)i);
            if ((ms != NULL) && (ms->cfg_valid == 0U))
            {
                (void)Emm42Motor_ReadConfig((MotorId_t)i);
            }
        }
    }
}

/* ======================== 单写者命令分发实现 ======================== */

HAL_StatusTypeDef Motion_DispatchCmd(const MotionCmd_t *cmd, uint32_t now)
{
    if (cmd == NULL)
    {
        return HAL_ERROR;
    }

    s_mgr.user_touched_enable = 1U;
    if (cmd->from_remote != 0U)
    {
        HookNotifyUrgent();
    }

    switch (cmd->type)
    {
    case MOTION_CMD_ESTOP:
    {
        uint8_t was_homing = MotionHoming_IsBusy();
        const CoreXYKinState_t *kin = CoreXYKin_GetState();

        LatchAllAbortPositions(now);
        MotionHoming_Abort(now, 0U);
        MotionTraj_DemoForceIdle();
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ClearJogGuards();
        ZAxis_AbortAll(now, 0U);

        (void)Emm42Motor_EmergencyStop(MOTOR_1);
        (void)Emm42Motor_EmergencyStop(MOTOR_2);
        (void)Emm42Motor_EmergencyStop(MOTOR_3);

        /* 已校准状态下保留电机硬件磁编码器真实 (0,0) 原点，仅未标定时延迟重锚定 */
        if ((was_homing != 0U) || ((kin->x_homed_ok == 0U) && (kin->y_homed_ok == 0U)))
        {
            CoreXYKin_ScheduleReanchorAfterEstop(now);
        }
        else
        {
            CoreXYKin_ClearPendingReanchor();
        }

        HookMarkUiDirty(0U);
        HookNotifyUrgent();
        if (cmd->from_remote != 0U)
        {
            HookSetToast("上位机急停!");
        }
        return HAL_OK;
    }

    case MOTION_CMD_STOP_ALL:
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
        ZAxis_StopRemote();
        MotionTraj_GotoStop();
        if ((MotionTraj_GetDemoPhase() != DEMO_IDLE) &&
            (MotionTraj_GetDemoPhase() != DEMO_RAMP_OUT))
        {
            MotionTraj_DemoStop();
        }
        return HAL_OK;

    case MOTION_CMD_ENABLE_SET:
        MotionTraj_GotoForceIdle();
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
        ZAxis_StopRemote();
        Emm42_SetAllEnable(cmd->param_u8);
        HookNotifyUrgent();
        return HAL_OK;

    case MOTION_CMD_ENABLE_TOGGLE:
        LatchAllAbortPositions(now);
        MotionTraj_DemoForceIdle();
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ZAxis_AbortAll(now, 0U);
        if (MotionHoming_IsBusy() != 0U)
        {
            MotionHoming_Abort(now, 0U);
        }
        s_mgr.coord_wait_release = 1U;
        ClearJogGuards();
        Emm42_ToggleAllEnable();
        HookMarkUiDirty(0U);
        HookNotifyUrgent();
        return HAL_OK;

    case MOTION_CMD_HOME_START:
        if (MotionHoming_IsBusy() != 0U)
        {
            return HAL_BUSY;
        }
        MotionTraj_GotoForceIdle();
        MotionTraj_DemoForceIdle();
        ResetHoldMotionState(1U);
        ClearJogGuards();
        MotionHoming_StartMode(cmd->param_u8, now);
        return HAL_OK;

    case MOTION_CMD_HOME_ABORT:
        if (MotionHoming_IsBusy() != 0U)
        {
            MotionHoming_Abort(now, 1U);
            Emm42_EmergencyStopAll();
            HookSetToast(NULL);
            HookMarkUiDirty(0U);
            HookNotifyUrgent();
        }
        return HAL_OK;

    case MOTION_CMD_GOTO_ABS:
    {
        if ((MotionHoming_IsBusy() != 0U) || (MotionTraj_IsDemoActive() != 0U))
        {
            return HAL_BUSY;
        }
        HAL_StatusTypeDef ret = MotionTraj_GotoStart(cmd->x, cmd->y, cmd->rpm);
        if (ret == HAL_OK)
        {
            ResetHoldMotionState(1U);
            HookRequestMenu(UI_MENU_COORD, 0U, 0U);
        }
        return ret;
    }

    case MOTION_CMD_GOTO_REL:
    {
        if ((MotionHoming_IsBusy() != 0U) || (MotionTraj_IsDemoActive() != 0U))
        {
            return HAL_BUSY;
        }
        const CoreXYKinState_t *kin = CoreXYKin_GetState();
        HAL_StatusTypeDef ret = MotionTraj_GotoStart(kin->cur_x_mm + cmd->x, kin->cur_y_mm + cmd->y, cmd->rpm);
        if (ret == HAL_OK)
        {
            ResetHoldMotionState(1U);
            HookRequestMenu(UI_MENU_COORD, 0U, 0U);
        }
        return ret;
    }

    case MOTION_CMD_GOTO_STOP:
        MotionTraj_GotoStop();
        s_mgr.coord_wait_release = 1U;
        return HAL_OK;

    case MOTION_CMD_DEMO_START:
        if ((MotionHoming_IsBusy() != 0U) || (MotionTraj_IsDemoActive() != 0U))
        {
            return HAL_BUSY;
        }
        if (MotionTraj_DemoStart(cmd->shape) == 0U)
        {
            return HAL_ERROR;
        }
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ClearJogGuards();
        HookRequestMenu(UI_MENU_DEMO, (uint8_t)cmd->shape, 0U);
        return HAL_OK;

    case MOTION_CMD_DEMO_STOP:
        MotionTraj_DemoStop();
        return HAL_OK;

    case MOTION_CMD_REM_HOLD_SET:
        if ((MotionHoming_IsBusy() != 0U) ||
            (MotionTraj_IsDemoActive() != 0U) ||
            (MotionTraj_IsGotoActive() != 0U))
        {
            return HAL_BUSY;
        }
        if ((cmd->rpm >= 8U) && (cmd->rpm <= CIRCLE_MAX_RPM))
        {
            s_mgr.rem_hold_rpm = cmd->rpm;
        }
        if (cmd->hold_dir != COORD_HOLD_NONE)
        {
            /* 远程方向或 360° 向量变更时自动解除前一次软/硬限位互锁，允许直接驶离 */
            if ((cmd->hold_dir != s_mgr.rem_hold_dir) ||
                ((cmd->hold_dir == COORD_HOLD_VEC) &&
                 ((fabsf(cmd->x - s_mgr.rem_hold_ux) > 0.08f) ||
                  (fabsf(cmd->y - s_mgr.rem_hold_uy) > 0.08f))))
            {
                s_mgr.coord_wait_release = 0U;
            }
            if (cmd->hold_dir == COORD_HOLD_VEC)
            {
                s_mgr.rem_hold_ux = cmd->x;
                s_mgr.rem_hold_uy = cmd->y;
            }
            HookRequestMenu(UI_MENU_COORD, 0U, 0U);
            s_mgr.rem_hold_dir       = cmd->hold_dir;
            s_mgr.rem_hold_expire_ms = now + REM_HOLD_WATCHDOG_MS;
        }
        return HAL_OK;

    case MOTION_CMD_REM_HOLD_STOP:
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
        return HAL_OK;

    case MOTION_CMD_Z_HOLD_SET:
        ZAxis_SetRemoteHold(cmd->z_dir, cmd->rpm, now);
        return HAL_OK;

    case MOTION_CMD_Z_HOLD_STOP:
        ZAxis_StopRemote();
        return HAL_OK;

    case MOTION_CMD_Z_ZERO:
        ZAxis_Zero();
        return HAL_OK;

    default:
        return HAL_ERROR;
    }
}

/* ======================== UI 协同与只读查询实现 ======================== */

void Motion_SetCoordMenuActive(uint8_t active, uint8_t wait_release)
{
    s_mgr.coord_menu_active = (active != 0U) ? 1U : 0U;
    if (wait_release != 0U)
    {
        s_mgr.coord_wait_release = 1U;
    }
}

void Motion_SetWaitRelease(void)
{
    s_mgr.coord_wait_release = 1U;
}

void Motion_MarkUserInteracted(void)
{
    s_mgr.user_touched_enable = 1U;
}

void Motion_ClearHomingDoneFlag(void)
{
    MotionHoming_ClearDoneFlag();
}

MotionMode_t Motion_GetMode(void)
{
    if (MotionHoming_IsBusy() != 0U)     return MOTION_MODE_HOMING;
    if (MotionTraj_IsDemoActive() != 0U) return MOTION_MODE_DEMO;
    if (MotionTraj_IsGotoActive() != 0U) return MOTION_MODE_GOTO;
    if (s_mgr.hold_dir != COORD_HOLD_NONE) return MOTION_MODE_JOG;
    return MOTION_MODE_IDLE;
}

uint8_t Motion_IsBusyForMenuSwitch(void)
{
    return (Motion_GetMode() != MOTION_MODE_IDLE) ? 1U : 0U;
}

uint8_t Motion_IsAllEnabled(void)
{
    return s_mgr.all_enabled;
}

void Motion_GetSnapshot(MotionSnapshot_t *out)
{
    if (out == NULL)
    {
        return;
    }

    const CoreXYKinState_t *kin = CoreXYKin_GetState();

    out->mode             = Motion_GetMode();
    out->homing_state     = MotionHoming_GetState();
    out->homing_is_xy_seq = MotionHoming_IsXYSeq();
    out->is_boot_homing   = MotionHoming_IsBootHoming();
    out->demo_phase       = MotionTraj_GetDemoPhase();
    out->demo_shape       = MotionTraj_GetDemoShape();
    out->goto_active      = MotionTraj_IsGotoActive();
    out->hold_dir         = s_mgr.hold_dir;
    out->hold_ux          = s_mgr.hold_ux;
    out->hold_uy          = s_mgr.hold_uy;
    out->z_hold_dir       = ZAxis_GetHoldDir();
    out->x_mm             = kin->cur_x_mm;
    out->y_mm             = kin->cur_y_mm;
    out->z_turns          = ZAxis_GetCurrentTurns();
    out->rt_rpm           = s_mgr.rt_rpm;
    out->locked           = ((s_mgr.all_enabled != 0U) || (Emm42Motor_IsAnyEnabled() != 0U)) ? 1U : 0U;
    out->origin_valid     = kin->origin_valid;
    out->x_homed_ok       = kin->x_homed_ok;
    out->y_homed_ok       = kin->y_homed_ok;
    out->limit_x_trig     = BspInput_IsLimitXTriggered();
    out->limit_y_trig     = BspInput_IsLimitYTriggered();
    out->state_code       = ComputeStateCode();
}

/* ======================== 兼容原 emm42_ctrl.h 全量外部 API ======================== */

HAL_StatusTypeDef Emm42_MotorEnable(MotorId_t id, uint8_t enable)
{
    HAL_StatusTypeDef ret = Emm42Motor_Enable(id, enable);
    if (ret == HAL_OK)
    {
        s_mgr.all_enabled = Emm42Motor_IsAnyEnabled();
        HookMarkUiDirty(0U);
    }
    return ret;
}

HAL_StatusTypeDef Emm42_MotorMovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                        uint32_t pulses, uint8_t is_absolute)
{
    return Emm42Motor_MovePulses(id, dir, rpm, acc, pulses, is_absolute);
}

HAL_StatusTypeDef Emm42_MotorMoveAngleDeg(MotorId_t id, uint8_t dir, float angle_deg,
                                          uint16_t rpm, uint8_t acc, uint8_t is_absolute)
{
    return Emm42Motor_MoveAngleDeg(id, dir, angle_deg, rpm, acc, is_absolute);
}

HAL_StatusTypeDef Emm42_DualMoveAngleDeg(uint8_t dir1, float angle1_deg,
                                         uint8_t dir2, float angle2_deg,
                                         uint16_t rpm, uint8_t acc)
{
    return CoreXYKin_DualMoveAngleDeg(dir1, angle1_deg, dir2, angle2_deg, rpm, acc);
}

HAL_StatusTypeDef Emm42_MotorSetVelocity(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc)
{
    return Emm42Motor_SetVelocity(id, dir, rpm, acc);
}

HAL_StatusTypeDef Emm42_MotorStart(MotorId_t id)
{
    HAL_StatusTypeDef ret = Emm42Motor_Start(id);
    if (ret == HAL_OK)
    {
        s_mgr.all_enabled = 1U;
        HookMarkUiDirty(0U);
    }
    return ret;
}

HAL_StatusTypeDef Emm42_MotorStop(MotorId_t id)
{
    return Emm42Motor_Stop(id);
}

HAL_StatusTypeDef Emm42_MotorEmergencyStop(MotorId_t id)
{
    return Emm42Motor_EmergencyStop(id);
}

HAL_StatusTypeDef Emm42_MotorToggleRun(MotorId_t id)
{
    return Emm42Motor_ToggleRun(id);
}

HAL_StatusTypeDef Emm42_MotorReadStatusFlags(MotorId_t id) { return Emm42Motor_ReadStatusFlags(id); }
HAL_StatusTypeDef Emm42_MotorReadPosition(MotorId_t id)    { return Emm42Motor_ReadPosition(id); }
HAL_StatusTypeDef Emm42_MotorReadConfig(MotorId_t id)      { return Emm42Motor_ReadConfig(id); }
HAL_StatusTypeDef Emm42_MotorClearPosition(MotorId_t id)   { return Emm42Motor_ClearPosition(id); }
HAL_StatusTypeDef Emm42_MotorClearStall(MotorId_t id)      { return Emm42Motor_ClearStall(id); }

void Emm42_MotorSetTargetRPM(MotorId_t id, uint16_t rpm)         { Emm42Motor_SetTargetRPM(id, rpm); }
void Emm42_MotorSetDirection(MotorId_t id, uint8_t dir)          { Emm42Motor_SetDirection(id, dir); }
void Emm42_MotorSetProtocol(MotorId_t id, Emm42_Protocol_t proto){ Emm42Motor_SetProtocol(id, proto); }
const MotorState_t *Emm42_GetMotorState(MotorId_t id)            { return Emm42Motor_GetState(id); }

void Emm42_SetAllEnable(uint8_t enable)
{
    uint8_t en = (enable != 0U) ? 1U : 0U;

    if (en != 0U)
    {
        const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
        const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
        const MotorState_t *m3 = Emm42Motor_GetState(MOTOR_3);
        if ((m1->enabled == 0U) || (m2->enabled == 0U))
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            HAL_Delay(3U);
        }
        if (m3->enabled == 0U)
        {
            ZAxis_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            HAL_Delay(2U);
        }

        (void)Emm42Motor_EnableDirect(MOTOR_1, 1U);
        (void)Emm42Motor_EnableDirect(MOTOR_2, 1U);
        (void)Emm42Motor_EnableDirect(MOTOR_3, 1U);
    }
    else
    {
        uint32_t now = HAL_GetTick();
        LatchAllAbortPositions(now);
        MotionTraj_DemoForceIdle();
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ZAxis_AbortAll(now, 0U);
        CoreXYKin_ClearPendingReanchor();
        if (MotionHoming_IsBusy() != 0U)
        {
            MotionHoming_Abort(now, 0U);
        }

        if (Emm42Motor_IsAnyEnabled() != 0U)
        {
            (void)Emm42Motor_EmergencyStop(MOTOR_1);
            (void)Emm42Motor_EmergencyStop(MOTOR_2);
            (void)Emm42Motor_EmergencyStop(MOTOR_3);
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            HAL_Delay(2U);
        }

        (void)Emm42Motor_EnableDirect(MOTOR_1, 0U);
        (void)Emm42Motor_EnableDirect(MOTOR_2, 0U);
        (void)Emm42Motor_EnableDirect(MOTOR_3, 0U);
    }

    s_mgr.all_enabled = en;
    HookMarkUiDirty(0U);
}

void Emm42_ToggleAllEnable(void)
{
    if ((s_mgr.all_enabled != 0U) || (Emm42Motor_IsAnyEnabled() != 0U))
    {
        Emm42_SetAllEnable(0U);
    }
    else
    {
        Emm42_SetAllEnable(1U);
    }
}

void Emm42_StopAll(void)
{
    LatchAllAbortPositions(HAL_GetTick());
    MotionTraj_DemoForceIdle();
    MotionTraj_GotoForceIdle();
    s_mgr.rt_rpm = 0U;
    (void)Emm42Motor_Stop(MOTOR_1);
    (void)Emm42Motor_Stop(MOTOR_2);
    HookMarkUiDirty(0U);
}

void Emm42_EmergencyStopAll(void)
{
    uint32_t now = HAL_GetTick();
    const MotorState_t *m3 = Emm42Motor_GetState(MOTOR_3);
    uint8_t stop_m3 = ((ZAxis_IsActive() != 0U) || ((m3 != NULL) && (m3->running != 0U))) ? 1U : 0U;

    LatchAllAbortPositions(now);
    MotionTraj_DemoForceIdle();
    MotionTraj_GotoForceIdle();
    s_mgr.rt_rpm = 0U;
    (void)Emm42Motor_EmergencyStop(MOTOR_1);
    (void)Emm42Motor_EmergencyStop(MOTOR_2);
    if (stop_m3 != 0U)
    {
        ZAxis_AbortAll(now, 1U);
    }
    HookMarkUiDirty(0U);
}

uint8_t Emm42_IsAllEnabled(void)
{
    return s_mgr.all_enabled;
}

HAL_StatusTypeDef CoreXY_MoveLeftTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    if (BspInput_IsLimitXTriggered() != 0U) return HAL_ERROR;

    EnsureCoreXYEnabledAndAnchored();
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float prev_x_mm       = kin->cur_x_mm;
    float delta_mm        = turns * COREXY_BELT_MM_PER_REV;
    kin->cur_x_mm        -= delta_mm;

    uint32_t now                    = HAL_GetTick();
    s_mgr.jog_start_ms              = now;
    s_mgr.jog_expected_ms           = (uint32_t)((turns * 60000.0f) / (float)MOTOR_DEFAULT_RPM) + 120U;
    s_mgr.jog_delta_mm              = delta_mm;
    s_mgr.neg_x_jog_guard_until_ms  = now + s_mgr.jog_expected_ms + 250U;

    HAL_StatusTypeDef ret = CoreXYKin_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        NotifyCoordChanged();
    }
    else
    {
        kin->cur_x_mm                  = prev_x_mm;
        s_mgr.jog_expected_ms          = 0U;
        s_mgr.neg_x_jog_guard_until_ms = 0U;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveRightTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (kin->cur_x_mm >= (COREXY_MAX_X_MM - 0.01f))
    {
        return HAL_ERROR;
    }
#endif
    EnsureCoreXYEnabledAndAnchored();
    float prev_x_mm = kin->cur_x_mm;
    kin->cur_x_mm  += turns * COREXY_BELT_MM_PER_REV;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (kin->cur_x_mm > COREXY_MAX_X_MM)
    {
        kin->cur_x_mm = COREXY_MAX_X_MM;
    }
#endif
    HAL_StatusTypeDef ret = CoreXYKin_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        NotifyCoordChanged();
    }
    else
    {
        kin->cur_x_mm = prev_x_mm;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveBackTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (kin->cur_y_mm >= (COREXY_MAX_Y_MM - 0.01f))
    {
        return HAL_ERROR;
    }
#endif
    EnsureCoreXYEnabledAndAnchored();
    float prev_y_mm = kin->cur_y_mm;
    kin->cur_y_mm  += turns * COREXY_BELT_MM_PER_REV;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (kin->cur_y_mm > COREXY_MAX_Y_MM)
    {
        kin->cur_y_mm = COREXY_MAX_Y_MM;
    }
#endif
    HAL_StatusTypeDef ret = CoreXYKin_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        NotifyCoordChanged();
    }
    else
    {
        kin->cur_y_mm = prev_y_mm;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveFrontTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    if (BspInput_IsLimitYTriggered() != 0U) return HAL_ERROR;

    EnsureCoreXYEnabledAndAnchored();
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float prev_y_mm       = kin->cur_y_mm;
    float delta_mm        = turns * COREXY_BELT_MM_PER_REV;
    kin->cur_y_mm        -= delta_mm;

    uint32_t now                    = HAL_GetTick();
    s_mgr.jog_start_ms              = now;
    s_mgr.jog_expected_ms           = (uint32_t)((turns * 60000.0f) / (float)MOTOR_DEFAULT_RPM) + 120U;
    s_mgr.jog_delta_mm              = delta_mm;
    s_mgr.pos_y_jog_guard_until_ms  = now + s_mgr.jog_expected_ms + 250U;

    HAL_StatusTypeDef ret = CoreXYKin_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        NotifyCoordChanged();
    }
    else
    {
        kin->cur_y_mm                  = prev_y_mm;
        s_mgr.jog_expected_ms          = 0U;
        s_mgr.pos_y_jog_guard_until_ms = 0U;
    }
    return ret;
}

/* 兼容原语义：dx_mm > 0 向右 (+X)，dy_mm > 0 向前 (-Y，与工作台 Y 轴反向) */
HAL_StatusTypeDef CoreXY_MoveDeltaXY_MM(float dx_mm, float dy_mm, uint16_t rpm, uint8_t acc)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();

    if ((dx_mm < -0.01f) && (BspInput_IsLimitXTriggered() != 0U)) return HAL_ERROR;
    if ((dy_mm >  0.01f) && (BspInput_IsLimitYTriggered() != 0U)) return HAL_ERROR;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if ((dx_mm >  0.01f) && (kin->cur_x_mm >= COREXY_MAX_X_MM)) return HAL_ERROR;
    if ((dy_mm < -0.01f) && (kin->cur_y_mm >= COREXY_MAX_Y_MM)) return HAL_ERROR;
#endif

    EnsureCoreXYEnabledAndAnchored();
    float prev_x_mm = kin->cur_x_mm;
    float prev_y_mm = kin->cur_y_mm;
    kin->cur_x_mm  += dx_mm;
    kin->cur_y_mm  -= dy_mm;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (kin->cur_x_mm > COREXY_MAX_X_MM) kin->cur_x_mm = COREXY_MAX_X_MM;
    if (kin->cur_y_mm > COREXY_MAX_Y_MM) kin->cur_y_mm = COREXY_MAX_Y_MM;
#endif

    HAL_StatusTypeDef ret = CoreXYKin_MoveToAbsCurrentMM(rpm, acc, 0U);
    if (ret == HAL_OK)
    {
        NotifyCoordChanged();
        return HAL_OK;
    }

    kin->cur_x_mm = prev_x_mm;
    kin->cur_y_mm = prev_y_mm;
    return HAL_ERROR;
}

HAL_StatusTypeDef CoreXY_StartGotoMM(float target_x_mm, float target_y_mm, uint16_t max_rpm)
{
    MotionCmd_t cmd = {0};
    cmd.type = MOTION_CMD_GOTO_ABS;
    cmd.x    = target_x_mm;
    cmd.y    = target_y_mm;
    cmd.rpm  = max_rpm;
    return Motion_DispatchCmd(&cmd, HAL_GetTick());
}

void CoreXY_StopGoto(void)
{
    MotionTraj_GotoStop();
}

uint8_t CoreXY_IsGotoActive(void)
{
    return MotionTraj_IsGotoActive();
}

void CoreXY_DemoStart(DemoShape_t shape)
{
    MotionCmd_t cmd = {0};
    cmd.type  = MOTION_CMD_DEMO_START;
    cmd.shape = shape;
    (void)Motion_DispatchCmd(&cmd, HAL_GetTick());
}

void CoreXY_DemoStop(void)
{
    MotionTraj_DemoStop();
}

void CoreXY_DemoToggle(DemoShape_t shape)
{
    if ((MotionTraj_IsDemoActive() != 0U) && (MotionTraj_GetDemoPhase() != DEMO_RAMP_OUT))
    {
        CoreXY_DemoStop();
    }
    else if (MotionTraj_IsDemoActive() == 0U)
    {
        CoreXY_DemoStart(shape);
    }
}

uint8_t CoreXY_IsDemoActive(void)   { return MotionTraj_IsDemoActive(); }
void CoreXY_CircleStart(void)       { CoreXY_DemoStart(DEMO_SHAPE_CIRCLE); }
void CoreXY_CircleStop(void)        { CoreXY_DemoStop(); }
void CoreXY_CircleToggle(void)      { CoreXY_DemoToggle(DEMO_SHAPE_CIRCLE); }
uint8_t CoreXY_IsCircleActive(void) { return MotionTraj_IsDemoActive(); }

uint8_t CoreXY_IsLimitXTriggered(void) { return BspInput_IsLimitXTriggered(); }
uint8_t CoreXY_IsLimitYTriggered(void) { return BspInput_IsLimitYTriggered(); }

void CoreXY_GetCurrentPositionMM(float *out_x_mm, float *out_y_mm)
{
    const CoreXYKinState_t *kin = CoreXYKin_GetState();
    if (out_x_mm != NULL) *out_x_mm = kin->cur_x_mm;
    if (out_y_mm != NULL) *out_y_mm = kin->cur_y_mm;
}
