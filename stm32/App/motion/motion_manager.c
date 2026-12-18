/**
  ******************************************************************************
  * @file    motion_manager.c
  * @brief   统一运动状态机仲裁器、CoordHold 长按/摇杆引擎与运动命令分发实现
  ******************************************************************************
  */

#include "motion_manager.h"
#include "app_config.h"
#include "app_os.h"
#include "bsp_reserved_io.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_motor.h"
#include "emm42_proto.h"
#include "homing_ctrl.h"
#include "motion_traj.h"
#include "print_control.h"
#include "raster_engine.h"
#include "z_axis_ctrl.h"
#include <math.h>
#include <stdio.h>
#include <string.h>

/* ======================== 内部运行状态结构体 ======================== */

typedef struct
{
    MotionHooks_t  hooks;
    uint8_t        all_enabled;
    uint8_t        user_touched_enable;

    /* 远程八向 / 摇杆 360° 向量长按状态（含软启动斜坡与 25 ms 前瞻收口） */
    CoordHoldDir_t hold_dir;
    uint8_t        coord_wait_release;
    uint8_t        hold_sent_any_step;
    uint32_t       hold_last_step_tick;
    uint32_t       hold_last_dt_ms;
    float          hold_last_dx_mm;
    float          hold_last_dy_mm;
    float          hold_ramp_rpm;
    float          hold_lead_dx_mm;
    float          hold_lead_dy_mm;
    uint16_t       hold_last_cmd_rpm;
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

    /* 一键回零串联阶段（0=空闲, 1=先Z向上碰撞回零, 2=再XY限位回零） */
    uint8_t               home_xyz_stage;

    /* XY 双电机（M1/M2）实时相电流与过流防撞保护状态 */
    XYOvercurrentConfig_t xy_oc_cfg;
    uint32_t              last_ctrl_tick_ms;
    uint32_t              last_xy_cur_poll_ms;
    uint8_t               xy_moving_prev;
    uint32_t              xy_move_start_ms;
    uint8_t               xy_oc_active;
    uint32_t              xy_oc_since_ms;
    uint32_t              last_m1_cur_seq;
    uint32_t              last_m2_cur_seq;

    /* 40W 弱光瞄准模式（AIM=ON, 5..50 千分比, 30 s 静止自动关光） */
    uint8_t               aim_active;
    uint16_t              aim_permille;
    uint32_t              aim_last_act_ms;

    /* SHT4x 舱温过温保护状态（> 55.0 °C 停光报警强排风，<= 50.0 °C 回滞解除） */
    volatile uint8_t      over_temp_latched;
    int16_t               last_temp_deci_c;
    uint32_t              last_ot_evt_ms;

    /* 双打印引擎协同（0=矢量 PrintControl，1=光栅 RasterEngine）与远离原点 20 ms 抗 EMI 限位确认 */
    uint8_t               last_print_engine;
    uint8_t               print_lim_emi_active;
    uint32_t              print_lim_emi_since_ms;

    /* 保活与配置重试计时器 */
    uint32_t       last_guard_tick;
    uint32_t       last_cfg_retry_tick;
} MotionMgrCtx_t;

static MotionMgrCtx_t s_mgr;

static void SetAllEnable(uint8_t enable);
static void ToggleAllEnable(void);
static void ResetHoldMotionState(uint8_t clear_remote);
static void LatchAllAbortPositions(uint32_t now);
static void Bridge_StopXYMotors(void);

/* ======================== Hook 转发辅助 ======================== */

static void HookNotifyEvent(const char *code, const char *detail)
{
    if (s_mgr.hooks.notify_event != NULL)
    {
        s_mgr.hooks.notify_event(code, detail);
    }
}

static void HookNotifyUrgent(void)
{
    if (s_mgr.hooks.notify_urgent != NULL)
    {
        s_mgr.hooks.notify_urgent();
    }
}

static void HookLaserOff(void)
{
    if (s_mgr.hooks.set_laser != NULL)
    {
        s_mgr.hooks.set_laser(0U);
    }
    else if (s_mgr.hooks.laser_off != NULL)
    {
        s_mgr.hooks.laser_off();
    }
}

static void HookSetLaser(uint16_t permille)
{
    if ((permille == 0U) || (s_mgr.over_temp_latched != 0U))
    {
        HookLaserOff();
        return;
    }
    if (s_mgr.hooks.set_laser != NULL)
    {
        s_mgr.hooks.set_laser(permille);
    }
}

static void HookSetFan(uint8_t enabled)
{
    if (s_mgr.hooks.set_fan != NULL)
    {
        s_mgr.hooks.set_fan((enabled != 0U) ? 1U : 0U);
    }
}

static void CancelAimLocked(uint8_t turn_off_laser)
{
    if (s_mgr.aim_active != 0U)
    {
        s_mgr.aim_active   = 0U;
        s_mgr.aim_permille = 0U;
        if (turn_off_laser != 0U)
        {
            HookLaserOff();
        }
    }
    else if (turn_off_laser != 0U)
    {
        HookLaserOff();
    }
}

static uint8_t GetMotorLiveCurrentMa(MotorId_t id, uint32_t now, uint16_t *out_ma)
{
    const MotorState_t *st = Emm42Motor_GetState(id);
    if ((st == NULL) || (st->phase_current_valid == 0U))
    {
        return 0U;
    }
    if ((uint32_t)(now - st->phase_current_tick) > XY_CUR_STALE_MS)
    {
        return 0U;
    }
    if (out_ma != NULL)
    {
        *out_ma = st->phase_current_ma;
    }
    return 1U;
}

static uint8_t AnyPrintActive(void)
{
    return ((PrintControl_IsActive() != 0U) || (RasterEngine_IsActive() != 0U)) ? 1U : 0U;
}

static uint8_t AnyPrintExecuting(void)
{
    return ((PrintControl_IsExecuting() != 0U) || (RasterEngine_IsExecuting() != 0U)) ? 1U : 0U;
}

/* 1 ms 高频 XY 双电机过流防撞检测：防止限位开关失效或机架/夹具碰撞损坏电机与同步带 */
static void EvaluateXYOvercurrent(uint32_t now)
{
    uint8_t xy_moving = ((Homing_IsActive() != 0U) ||
                         (MotionTraj_IsGotoActive() != 0U) ||
                         (AnyPrintExecuting() != 0U) ||
                         (s_mgr.hold_dir != COORD_HOLD_NONE)) ? 1U : 0U;

    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);

    if (xy_moving == 0U)
    {
        s_mgr.xy_moving_prev = 0U;
        s_mgr.xy_oc_active   = 0U;
        return;
    }

    if (s_mgr.xy_moving_prev == 0U)
    {
        s_mgr.xy_moving_prev   = 1U;
        s_mgr.xy_move_start_ms = now;
        s_mgr.xy_oc_active     = 0U;
        s_mgr.last_m1_cur_seq  = (m1 != NULL) ? m1->phase_current_seq : 0UL;
        s_mgr.last_m2_cur_seq  = (m2 != NULL) ? m2->phase_current_seq : 0UL;
        return;
    }

    uint8_t stall_prot = (((m1 != NULL) && (m1->stall_protect_flag != 0U)) ||
                          ((m2 != NULL) && (m2->stall_protect_flag != 0U))) ? 1U : 0U;
    uint8_t has_new_sample = (((m1 != NULL) && (m1->phase_current_seq != s_mgr.last_m1_cur_seq)) ||
                              ((m2 != NULL) && (m2->phase_current_seq != s_mgr.last_m2_cur_seq))) ? 1U : 0U;

    if ((stall_prot == 0U) && (has_new_sample == 0U))
    {
        return;
    }

    if (m1 != NULL) s_mgr.last_m1_cur_seq = m1->phase_current_seq;
    if (m2 != NULL) s_mgr.last_m2_cur_seq = m2->phase_current_seq;

    uint16_t m1_ma = 0U, m2_ma = 0U;
    uint8_t m1_ok = GetMotorLiveCurrentMa(MOTOR_1, now, &m1_ma);
    uint8_t m2_ok = GetMotorLiveCurrentMa(MOTOR_2, now, &m2_ma);
    uint16_t peak_ma = (m1_ok ? m1_ma : 0U);
    if ((m2_ok != 0U) && (m2_ma > peak_ma))
    {
        peak_ma = m2_ma;
    }

    uint8_t tripped = 0U;
    if (stall_prot != 0U)
    {
        tripped = 1U;
    }
    else if ((uint32_t)(now - s_mgr.xy_move_start_ms) >= XY_OC_BLANK_MS)
    {
        if (peak_ma >= s_mgr.xy_oc_cfg.oc_ma)
        {
            if (s_mgr.xy_oc_active == 0U)
            {
                s_mgr.xy_oc_active   = 1U;
                s_mgr.xy_oc_since_ms = now;
            }
            if ((uint32_t)(now - s_mgr.xy_oc_since_ms) >= (uint32_t)s_mgr.xy_oc_cfg.oc_ms)
            {
                tripped = 1U;
            }
        }
        else
        {
            s_mgr.xy_oc_active = 0U;
        }
    }

    if (tripped == 0U)
    {
        return;
    }

    /* 触发 XY 过流防撞急停：立刻关激光、急停双电机、中止当前运动/回零/打印并上报事件 */
    CancelAimLocked(1U);
    HookLaserOff();
    uint8_t was_homing = Homing_IsActive();
    uint8_t was_vec    = PrintControl_IsActive();
    uint8_t was_ras    = RasterEngine_IsActive();
    LatchAllAbortPositions(now);
    Bridge_StopXYMotors();
    if (was_vec != 0U)
    {
        PrintControl_NotifyFault(PRINT_FAULT_XY_OVERCURRENT, "XY_OVERCURRENT");
    }
    if (was_ras != 0U)
    {
        RasterEngine_NotifyFault(PRINT_FAULT_XY_OVERCURRENT, "XY_OVERCURRENT");
    }
    MotionTraj_GotoForceIdle();
    ResetHoldMotionState(1U);
    s_mgr.coord_wait_release = 1U;
    s_mgr.home_xyz_stage     = 0U;
    s_mgr.xy_moving_prev     = 0U;
    s_mgr.xy_oc_active       = 0U;

    if (was_homing != 0U)
    {
        Homing_Abort(0U, NULL);
        HookNotifyEvent("HOME_FAIL", "XY_OVERCURRENT");
    }

    char detail[56];
    (void)snprintf(detail, sizeof(detail), "XY,MA=%u,M1=%u,M2=%u",
                   (unsigned)peak_ma, (unsigned)(m1_ok ? m1_ma : 0U), (unsigned)(m2_ok ? m2_ma : 0U));
    HookNotifyEvent("OVERCURRENT", detail);
    HookNotifyUrgent();
}

/* ======================== 内部状态清理与坐标锁存 ======================== */

static void ResetHoldMotionState(uint8_t clear_remote)
{
    s_mgr.hold_dir          = COORD_HOLD_NONE;
    s_mgr.hold_ux           = 0.0f;
    s_mgr.hold_uy           = 0.0f;
    s_mgr.hold_last_dt_ms   = 0U;
    s_mgr.hold_last_dx_mm   = 0.0f;
    s_mgr.hold_last_dy_mm   = 0.0f;
    s_mgr.hold_ramp_rpm     = 0.0f;
    s_mgr.hold_lead_dx_mm   = 0.0f;
    s_mgr.hold_lead_dy_mm   = 0.0f;
    s_mgr.hold_last_cmd_rpm = 0U;
    s_mgr.rt_rpm            = 0U;
    if (clear_remote != 0U)
    {
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
    }
}

/* 急停/中止瞬间按当前已走时间比例反推真实停靠坐标，防丢步漂移 */
static void LatchAllAbortPositions(uint32_t now)
{
    if (MotionTraj_IsGotoActive() != 0U)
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
    }

    ZAxis_LatchAbortPosition(now);
}

/* 确保 XY 双电机已解除堵转、完成使能与绝对零点锚定（并留足 Emm42 上电使能稳定窗） */
static void EnsureCoreXYEnabledAndAnchored(void)
{
    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    uint8_t has_stall      = (((m1 != NULL) && (m1->stall_protect_flag != 0U)) ||
                              ((m2 != NULL) && (m2->stall_protect_flag != 0U))) ? 1U : 0U;
    uint8_t was_disabled   = (((m1 == NULL) || (m1->enabled == 0U)) ||
                              ((m2 == NULL) || (m2->enabled == 0U))) ? 1U : 0U;

    if (has_stall != 0U)
    {
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        HAL_Delay(3U);
        if ((m1 != NULL) && (m1->stall_protect_flag != 0U)) (void)Emm42Motor_ClearStall(MOTOR_1);
        if ((m2 != NULL) && (m2->stall_protect_flag != 0U)) (void)Emm42Motor_ClearStall(MOTOR_2);
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        CoreXYKin_NoteTx(HAL_GetTick());
        HAL_Delay(3U);
    }

    if (was_disabled != 0U)
    {
        CoreXYKin_SyncZeroAnchorHere();
        HAL_Delay(3U);
        (void)Emm42Motor_EnableDirect(MOTOR_1, 1U);
        (void)Emm42Motor_EnableDirect(MOTOR_2, 1U);
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        CoreXYKin_NoteTx(HAL_GetTick());
        s_mgr.all_enabled = 1U;
        /* 留足 15 ms 供 Emm42 V5.0 使能锁相并回复 01 F3 02 6B，避免后续 0x0A/0xFD 被拒 */
        HAL_Delay(15U);
    }
}

static void ForceReenableCoreXY(void)
{
    Emm42Motor_ClearEnabledFlag(MOTOR_1);
    Emm42Motor_ClearEnabledFlag(MOTOR_2);
    EnsureCoreXYEnabledAndAnchored();
}

static void Bridge_SnapshotXYPosAck(uint32_t *m1_seq, uint32_t *m2_seq)
{
    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    if (m1_seq != NULL) *m1_seq = (m1 != NULL) ? m1->pos_ack_seq : 0UL;
    if (m2_seq != NULL) *m2_seq = (m2 != NULL) ? m2->pos_ack_seq : 0UL;
}

static uint8_t Bridge_CheckXYPosAck(uint32_t m1_base, uint32_t m2_base, uint8_t *out_rejected)
{
    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    uint8_t mask = 0U;
    uint8_t rej  = 0U;

    if ((m1 != NULL) && (m1->pos_ack_seq != m1_base))
    {
        if (m1->pos_ack_status == EMM_STATUS_OK) mask |= 0x01U;
        else rej = 1U;
    }
    if ((m2 != NULL) && (m2->pos_ack_seq != m2_base))
    {
        if (m2->pos_ack_status == EMM_STATUS_OK) mask |= 0x02U;
        else rej = 1U;
    }
    if (out_rejected != NULL) *out_rejected = rej;
    return mask;
}

/* ======================== 下属子模块回调桥接 ======================== */

static void Bridge_UpdateRtRpm(uint16_t rpm)
{
    s_mgr.rt_rpm = rpm;
}

static void Bridge_StopXYMotors(void)
{
    (void)Emm42Motor_EmergencyStop(MOTOR_1);
    (void)Emm42Motor_EmergencyStop(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
}

static uint8_t Bridge_CheckCommonPrintInterlock(void)
{
    const CoreXYKinState_t *kin = CoreXYKin_GetState();
    if ((kin->x_homed_ok == 0U) || (kin->y_homed_ok == 0U) || (ZAxis_IsHomed() == 0U))
    {
        return 0U;
    }
    if (s_mgr.over_temp_latched != 0U)
    {
        return 0U;
    }
    if ((Homing_IsActive() != 0U) || (s_mgr.home_xyz_stage != 0U) ||
        (MotionTraj_IsGotoActive() != 0U) || (s_mgr.hold_dir != COORD_HOLD_NONE) ||
        (ZAxis_IsActive() != 0U))
    {
        return 0U;
    }
    return 1U;
}

static uint8_t Bridge_PrintCheckInterlock(void)
{
    if (RasterEngine_IsActive() != 0U)
    {
        return 0U;
    }
    return Bridge_CheckCommonPrintInterlock();
}

static uint8_t Bridge_RasterCheckInterlock(void)
{
    if (PrintControl_IsActive() != 0U)
    {
        return 0U;
    }
    return Bridge_CheckCommonPrintInterlock();
}

static void Bridge_PrintGetCurrentPosUm(int32_t *x_um, int32_t *y_um, int32_t *z_um)
{
    const CoreXYKinState_t *kin = CoreXYKin_GetState();
    if (x_um != NULL) *x_um = CoreXYKin_RoundToInt32(kin->cur_x_mm * 1000.0f);
    if (y_um != NULL) *y_um = CoreXYKin_RoundToInt32(kin->cur_y_mm * 1000.0f);
    if (z_um != NULL) *z_um = CoreXYKin_RoundToInt32(ZAxis_GetCurrentMm() * 1000.0f);
}

static void Bridge_PrintSyncPosMM(float cur_x_mm, float cur_y_mm)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    kin->cur_x_mm = cur_x_mm;
    kin->cur_y_mm = cur_y_mm;
}

static uint8_t Bridge_PrintMoveXY(float cur_x_mm, float cur_y_mm,
                                  float look_x_mm, float look_y_mm,
                                  uint16_t rpm, uint8_t force_send)
{
    EnsureCoreXYEnabledAndAnchored();
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    kin->cur_x_mm = cur_x_mm;
    kin->cur_y_mm = cur_y_mm;
    return (CoreXYKin_MoveToAbsTargetMM(look_x_mm, look_y_mm, rpm, 0U, force_send) == HAL_OK) ? 1U : 0U;
}

static uint8_t Bridge_PrintMoveXYCurve(float target_x_mm, float target_y_mm,
                                       uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    EnsureCoreXYEnabledAndAnchored();
    return (CoreXYKin_MoveToAbsTargetMM(target_x_mm, target_y_mm, rpm, acc, force_send) == HAL_OK) ? 1U : 0U;
}

static uint8_t Bridge_PrintIsXYInPosition(void)
{
    return ((Emm42Motor_IsInPosition(MOTOR_1) != 0U) &&
            (Emm42Motor_IsInPosition(MOTOR_2) != 0U)) ? 1U : 0U;
}

static void Bridge_PrintPollXYFlags(void)
{
    if ((BspUart_IsTxReady(BSP_UART_M1) != 0U) && (BspUart_IsTxReady(BSP_UART_M2) != 0U))
    {
        (void)Emm42Motor_ReadStatusFlagsAsync(MOTOR_1);
        (void)Emm42Motor_ReadStatusFlagsAsync(MOTOR_2);
        CoreXYKin_NoteTx(HAL_GetTick());
    }
}

static uint32_t Bridge_PrintGetLastCurveMs(void)
{
    return CoreXYKin_GetLastCurveMoveMs();
}

static void Bridge_SetLaserIsr(uint16_t permille)
{
    if ((permille == 0U) || (s_mgr.over_temp_latched != 0U))
    {
        (void)BspReservedIO_SetLaserDuty(0U);
        return;
    }
    (void)BspReservedIO_SetLaserDuty(permille);
}

static uint8_t Bridge_PrintStartZGoto(float z_mm, uint16_t rpm, uint32_t now_ms)
{
    return (ZAxis_GotoMm(z_mm, rpm, now_ms) == HAL_OK) ? 1U : 0U;
}

static uint8_t Bridge_PrintIsZBusy(void)
{
    return ZAxis_IsActive();
}

static void Bridge_PrintStopAllMotors(uint32_t now_ms)
{
    Bridge_StopXYMotors();
    ZAxis_AbortAll(now_ms, 1U, NULL);
    CoreXYKin_SyncCmdAbsPulsesToCurrent();
}

static void Bridge_ZEvent(const char *code, const char *detail)
{
    HookNotifyEvent(code, detail);
    if ((s_mgr.home_xyz_stage == 1U) && (code != NULL))
    {
        if (strcmp(code, "Z_HOME_DONE") == 0)
        {
            s_mgr.home_xyz_stage = 2U;
            if (Homing_Start(HOME_AXES_XY, HAL_GetTick()) != HAL_OK)
            {
                s_mgr.home_xyz_stage = 0U;
                HookNotifyEvent("HOME_FAIL", "XY_START_ERR");
                HookNotifyUrgent();
            }
        }
        else if (strcmp(code, "Z_HOME_FAIL") == 0)
        {
            s_mgr.home_xyz_stage = 0U;
            HookNotifyEvent("HOME_FAIL", (detail != NULL) ? detail : "Z_FAIL");
            HookNotifyUrgent();
        }
        else if (strcmp(code, "Z_HOME_ABORT") == 0)
        {
            s_mgr.home_xyz_stage = 0U;
            HookNotifyEvent("HOME_ABORT", (detail != NULL) ? detail : "STOP");
            HookNotifyUrgent();
        }
    }
}

static void Bridge_HomeEvent(const char *code, const char *detail)
{
    if ((s_mgr.home_xyz_stage == 2U) && (code != NULL))
    {
        if (strcmp(code, "HOME_START") == 0)
        {
            return; /* 一键回零起点已发 HOME_START,XYZ，避免重复播报 */
        }
        if (strcmp(code, "HOME_DONE") == 0)
        {
            s_mgr.home_xyz_stage = 0U;
            HookNotifyEvent("HOME_DONE", "XYZ");
            return;
        }
        if ((strcmp(code, "HOME_FAIL") == 0) || (strcmp(code, "HOME_ABORT") == 0))
        {
            s_mgr.home_xyz_stage = 0U;
        }
    }
    HookNotifyEvent(code, detail);
}

static void NotifySoftLimitEvent(uint8_t x_min, uint8_t y_min, uint8_t x_max, uint8_t y_max)
{
    if ((x_min != 0U) && (y_min != 0U))      HookNotifyEvent("SOFT_LIMIT", "XY_MIN");
    else if ((x_max != 0U) && (y_max != 0U)) HookNotifyEvent("SOFT_LIMIT", "XY_MAX");
    else if (x_min != 0U)                    HookNotifyEvent("SOFT_LIMIT", "X_MIN");
    else if (y_min != 0U)                    HookNotifyEvent("SOFT_LIMIT", "Y_MIN");
    else if (x_max != 0U)                    HookNotifyEvent("SOFT_LIMIT", "X_MAX");
    else if (y_max != 0U)                    HookNotifyEvent("SOFT_LIMIT", "Y_MAX");
}

/* ======================== CoordHold 长按与 360° 摇杆引擎 ======================== */

static uint8_t CoordHold_StepOnce(uint32_t dt_ms, uint8_t use_lookahead)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    uint16_t base_rpm     = (s_mgr.rem_hold_dir != COORD_HOLD_NONE) ? s_mgr.rem_hold_rpm : COORD_HOLD_RPM;
    if (base_rpm < 8U) base_rpm = 8U;
    if (base_rpm > MOTION_MAX_RPM) base_rpm = MOTION_MAX_RPM;
    uint16_t target_rpm = base_rpm;

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    /* 已标定软件原点后，靠近 0.0 mm 下限或 MAX 上限前 6.0 mm 内自动线性平滑降速 */
    if ((s_mgr.hold_ux < -0.05f) && (kin->x_homed_ok != 0U) && (kin->cur_x_mm < COORD_SLOW_ZONE_MM))
    {
        uint16_t lim_rpm = target_rpm;
        if (kin->cur_x_mm <= 0.8f)
        {
            lim_rpm = COORD_SLOW_MIN_RPM;
        }
        else if (base_rpm > COORD_SLOW_MIN_RPM)
        {
            float ratio = (kin->cur_x_mm - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)((float)COORD_SLOW_MIN_RPM + ratio * (float)(base_rpm - COORD_SLOW_MIN_RPM) + 0.5f);
        }
        if (lim_rpm < target_rpm) target_rpm = lim_rpm;
    }

    if ((s_mgr.hold_uy < -0.05f) && (kin->y_homed_ok != 0U) && (kin->cur_y_mm < COORD_SLOW_ZONE_MM))
    {
        uint16_t lim_rpm = target_rpm;
        if (kin->cur_y_mm <= 0.8f)
        {
            lim_rpm = COORD_SLOW_MIN_RPM;
        }
        else if (base_rpm > COORD_SLOW_MIN_RPM)
        {
            float ratio = (kin->cur_y_mm - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)((float)COORD_SLOW_MIN_RPM + ratio * (float)(base_rpm - COORD_SLOW_MIN_RPM) + 0.5f);
        }
        if (lim_rpm < target_rpm) target_rpm = lim_rpm;
    }

    if ((s_mgr.hold_ux > 0.05f) && (kin->x_homed_ok != 0U) && ((COREXY_MAX_X_MM - kin->cur_x_mm) < COORD_SLOW_ZONE_MM))
    {
        float rem        = COREXY_MAX_X_MM - kin->cur_x_mm;
        uint16_t lim_rpm = target_rpm;
        if (rem <= 0.8f)
        {
            lim_rpm = 10U;
        }
        else if (base_rpm > 10U)
        {
            float ratio = (rem - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)(10.0f + ratio * (float)(base_rpm - 10U) + 0.5f);
        }
        if (lim_rpm < target_rpm) target_rpm = lim_rpm;
    }

    if ((s_mgr.hold_uy > 0.05f) && (kin->y_homed_ok != 0U) && ((COREXY_MAX_Y_MM - kin->cur_y_mm) < COORD_SLOW_ZONE_MM))
    {
        float rem        = COREXY_MAX_Y_MM - kin->cur_y_mm;
        uint16_t lim_rpm = target_rpm;
        if (rem <= 0.8f)
        {
            lim_rpm = 10U;
        }
        else if (base_rpm > 10U)
        {
            float ratio = (rem - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm     = (uint16_t)(10.0f + ratio * (float)(base_rpm - 10U) + 0.5f);
        }
        if (lim_rpm < target_rpm) target_rpm = lim_rpm;
    }
#endif

    /* 软件软启动斜坡：从 HOLD_RAMP_START_RPM (12 RPM) 按 0.6 RPM/ms 平滑爬坡至目标转速 */
    if (s_mgr.hold_sent_any_step == 0U)
    {
        s_mgr.hold_ramp_rpm = ((float)target_rpm < HOLD_RAMP_START_RPM)
                                  ? (float)target_rpm
                                  : HOLD_RAMP_START_RPM;
    }
    else if (s_mgr.hold_ramp_rpm < (float)target_rpm)
    {
        s_mgr.hold_ramp_rpm += HOLD_RAMP_RATE_RPM_PER_MS * (float)dt_ms;
        if (s_mgr.hold_ramp_rpm > (float)target_rpm)
        {
            s_mgr.hold_ramp_rpm = (float)target_rpm;
        }
    }
    else
    {
        s_mgr.hold_ramp_rpm = (float)target_rpm;
    }

    uint16_t cur_rpm = (uint16_t)(s_mgr.hold_ramp_rpm + 0.5f);
    if (cur_rpm < 8U) cur_rpm = 8U;
    if (cur_rpm > target_rpm) cur_rpm = target_rpm;
    s_mgr.rt_rpm = cur_rpm;

    float step_mm = ((float)cur_rpm * COREXY_BELT_MM_PER_REV * (float)dt_ms) / 60000.0f;
    float dx_mm   = step_mm * s_mgr.hold_ux;
    float dy_mm   = step_mm * s_mgr.hold_uy;

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    uint8_t clamp_x_min = 0U;
    uint8_t clamp_y_min = 0U;
    uint8_t clamp_x_max = 0U;
    uint8_t clamp_y_max = 0U;

    if (kin->x_homed_ok != 0U)
    {
        if (dx_mm < 0.0f)
        {
            if (kin->cur_x_mm <= 0.005f)
            {
                kin->cur_x_mm = 0.0f;
                dx_mm         = 0.0f;
                clamp_x_min   = 1U;
            }
            else if ((kin->cur_x_mm + dx_mm) < 0.0f)
            {
                dx_mm = -kin->cur_x_mm;
            }
        }
        else if (dx_mm > 0.0f)
        {
            float rem_x = COREXY_MAX_X_MM - kin->cur_x_mm;
            if (rem_x <= 0.005f)
            {
                kin->cur_x_mm = COREXY_MAX_X_MM;
                dx_mm         = 0.0f;
                clamp_x_max   = 1U;
            }
            else if (dx_mm > rem_x)
            {
                dx_mm = rem_x;
            }
        }
    }

    if (kin->y_homed_ok != 0U)
    {
        if (dy_mm < 0.0f)
        {
            if (kin->cur_y_mm <= 0.005f)
            {
                kin->cur_y_mm = 0.0f;
                dy_mm         = 0.0f;
                clamp_y_min   = 1U;
            }
            else if ((kin->cur_y_mm + dy_mm) < 0.0f)
            {
                dy_mm = -kin->cur_y_mm;
            }
        }
        else if (dy_mm > 0.0f)
        {
            float rem_y = COREXY_MAX_Y_MM - kin->cur_y_mm;
            if ((rem_y != rem_y) || (rem_y <= 0.005f))
            {
                kin->cur_y_mm = COREXY_MAX_Y_MM;
                dy_mm         = 0.0f;
                clamp_y_max   = 1U;
            }
            else if (dy_mm > rem_y)
            {
                dy_mm = rem_y;
            }
        }
    }

    if ((fabsf(dx_mm) <= 0.0005f) && (fabsf(dy_mm) <= 0.0005f))
    {
        (void)CoreXYKin_MoveToAbsCurrentMM(COORD_SLOW_MIN_RPM, 0U, 0U);
        ResetHoldMotionState(1U);
        s_mgr.coord_wait_release = 1U;
        NotifySoftLimitEvent(clamp_x_min, clamp_y_min, clamp_x_max, clamp_y_max);
        HookNotifyUrgent();
        return 0U;
    }
#endif

    float prev_x_mm = kin->cur_x_mm;
    float prev_y_mm = kin->cur_y_mm;
    kin->cur_x_mm  += dx_mm;
    kin->cur_y_mm  += dy_mm;

    /* 按 CoreXY 双轴合成行程计算精确主导电机转速（移除 1.12x+2 暴力超速） */
    float max_m_mm = fabsf(dx_mm - dy_mm);
    float m2_mm    = fabsf(dx_mm + dy_mm);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    float req_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f) / (float)dt_ms;
    uint16_t cmd_rpm = (uint16_t)(req_rpm_f + 0.5f);
    if (cmd_rpm < 6U)   cmd_rpm = 6U;
    if (cmd_rpm > 260U) cmd_rpm = 260U;

    /* 25 ms 连续前瞻缓冲：驱动目标超前当前规划位置，严格钳位在已校准软限位 [0, MAX] 内 */
    float look_x = kin->cur_x_mm;
    float look_y = kin->cur_y_mm;
    if (use_lookahead != 0U)
    {
        float lead_mm = ((float)cur_rpm * COREXY_BELT_MM_PER_REV * (float)MOTION_LOOKAHEAD_MS) / 60000.0f;
        look_x += lead_mm * s_mgr.hold_ux;
        look_y += lead_mm * s_mgr.hold_uy;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
        if (kin->x_homed_ok != 0U)
        {
            if (look_x < 0.0f) look_x = 0.0f;
            if (look_x > COREXY_MAX_X_MM) look_x = COREXY_MAX_X_MM;
        }
        if (kin->y_homed_ok != 0U)
        {
            if (look_y < 0.0f) look_y = 0.0f;
            if (look_y > COREXY_MAX_Y_MM) look_y = COREXY_MAX_Y_MM;
        }
#endif
    }

    uint8_t force_tx = (use_lookahead == 0U) ? 1U : 0U;
    if (CoreXYKin_MoveToAbsTargetMM(look_x, look_y, cmd_rpm, 0U, force_tx) == HAL_OK)
    {
        s_mgr.hold_sent_any_step = 1U;
        s_mgr.hold_last_dt_ms    = dt_ms;
        s_mgr.hold_last_dx_mm    = dx_mm;
        s_mgr.hold_last_dy_mm    = dy_mm;
        s_mgr.hold_lead_dx_mm    = look_x - kin->cur_x_mm;
        s_mgr.hold_lead_dy_mm    = look_y - kin->cur_y_mm;
        s_mgr.hold_last_cmd_rpm  = cmd_rpm;
        return 1U;
    }

    kin->cur_x_mm = prev_x_mm;
    kin->cur_y_mm = prev_y_mm;
    return 0U;
}

static void CoordHold_Update(uint32_t now)
{
    /* 远程看门狗到期自动复位防飞车 */
    if ((s_mgr.rem_hold_dir != COORD_HOLD_NONE) && ((int32_t)(now - s_mgr.rem_hold_expire_ms) >= 0))
    {
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
    }

    /* 未处于 GOTO 或回零模式时响应远程八向或 360° 向量长按 */
    if ((MotionTraj_IsGotoActive() != 0U) || (Homing_IsActive() != 0U))
    {
        return;
    }

    CoordHoldDir_t want = s_mgr.rem_hold_dir;

    float want_ux = 0.0f;
    float want_uy = 0.0f;
    CoreXYKin_DirToUnitVec(want, s_mgr.rem_hold_ux, s_mgr.rem_hold_uy, &want_ux, &want_uy);

    if (s_mgr.hold_dir != COORD_HOLD_NONE)
    {
        if (want == COORD_HOLD_NONE)
        {
            /* 若极短点按 (<10ms) 尚未发步，补 1 个微步便于 0.1mm 级微调 */
            if (s_mgr.hold_sent_any_step == 0U)
            {
                (void)CoordHold_StepOnce(COORD_HOLD_DT_MS, 0U);
            }
            else
            {
                /* 松手平滑收口：顺延一小段正向收口距（严格钳位软限位），零回抽、零坐标漂移 */
                CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
                uint32_t elapsed_ms   = (uint32_t)(now - s_mgr.hold_last_step_tick);
                float coast_frac      = 0.5f;
                if (elapsed_ms > (MOTION_LOOKAHEAD_MS / 2U))
                {
                    coast_frac = (float)(elapsed_ms + 3U) / (float)MOTION_LOOKAHEAD_MS;
                    if (coast_frac > 1.0f) coast_frac = 1.0f;
                }
                float settle_x = kin->cur_x_mm + (s_mgr.hold_lead_dx_mm * coast_frac);
                float settle_y = kin->cur_y_mm + (s_mgr.hold_lead_dy_mm * coast_frac);
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
                if (kin->x_homed_ok != 0U)
                {
                    if (settle_x < 0.0f) settle_x = 0.0f;
                    if (settle_x > COREXY_MAX_X_MM) settle_x = COREXY_MAX_X_MM;
                }
                if (kin->y_homed_ok != 0U)
                {
                    if (settle_y < 0.0f) settle_y = 0.0f;
                    if (settle_y > COREXY_MAX_Y_MM) settle_y = COREXY_MAX_Y_MM;
                }
#endif
                kin->cur_x_mm = settle_x;
                kin->cur_y_mm = settle_y;
                uint16_t settle_rpm = (s_mgr.hold_last_cmd_rpm >= 8U) ? s_mgr.hold_last_cmd_rpm : 12U;
                (void)CoreXYKin_MoveToAbsCurrentMM(settle_rpm, 0U, 1U);
            }

            ResetHoldMotionState(0U);
            HookNotifyUrgent();
            return;
        }

        /* 支持 360° 无极摇杆丝滑换向 */
        if ((want != s_mgr.hold_dir) ||
            (fabsf(want_ux - s_mgr.hold_ux) > 0.01f) ||
            (fabsf(want_uy - s_mgr.hold_uy) > 0.01f))
        {
            float dot = (s_mgr.hold_ux * want_ux) + (s_mgr.hold_uy * want_uy);
            CoordHoldDir_t prev_oct = CoreXYKin_NearestOctant(s_mgr.hold_ux, s_mgr.hold_uy);
            CoordHoldDir_t new_oct  = CoreXYKin_NearestOctant(want_ux, want_uy);
            s_mgr.hold_dir = want;
            s_mgr.hold_ux  = want_ux;
            s_mgr.hold_uy  = want_uy;
            if (dot < 0.0f)
            {
                s_mgr.hold_ramp_rpm = HOLD_RAMP_START_RPM;
            }
            if ((want != COORD_HOLD_VEC) || (new_oct != prev_oct))
            {
                HookNotifyUrgent();
            }
        }

        uint32_t dt_ms = now - s_mgr.hold_last_step_tick;
        if (dt_ms < 8U)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
        s_mgr.hold_last_step_tick = now;
        (void)CoordHold_StepOnce(dt_ms, 1U);
        return;
    }

    /* 当前静止：处理远程长按/摇杆起步 */
    if (want == COORD_HOLD_NONE)
    {
        s_mgr.coord_wait_release = 0U;
        return;
    }

    if (s_mgr.coord_wait_release != 0U)
    {
        return;
    }

    /* 硬限位起步拦截：已触发左(X-)或上(Y-)限位时禁止继续向限位方向移动，但允许向 +X/+Y 脱离 */
    {
        uint8_t hx_blk = ((Homing_IsXLimitTriggered() != 0U) && (want_ux < -0.05f)) ? 1U : 0U;
        uint8_t hy_blk = ((Homing_IsYLimitTriggered() != 0U) && (want_uy < -0.05f)) ? 1U : 0U;
        if ((hx_blk != 0U) || (hy_blk != 0U))
        {
            s_mgr.rem_hold_dir       = COORD_HOLD_NONE;
            s_mgr.coord_wait_release = 1U;
            HookNotifyEvent("HARD_LIMIT", (hx_blk && hy_blk) ? "XY_MIN" : (hx_blk ? "X_MIN" : "Y_MIN"));
            HookNotifyUrgent();
            return;
        }
    }

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    {
        const CoreXYKinState_t *kin = CoreXYKin_GetState();
        uint8_t x_min_blk  = ((kin->x_homed_ok != 0U) && (want_ux < -0.05f) && (kin->cur_x_mm <= 0.005f)) ? 1U : 0U;
        uint8_t y_min_blk  = ((kin->y_homed_ok != 0U) && (want_uy < -0.05f) && (kin->cur_y_mm <= 0.005f)) ? 1U : 0U;
        uint8_t x_max_blk  = ((kin->x_homed_ok != 0U) && (want_ux > 0.05f)  && (kin->cur_x_mm >= (COREXY_MAX_X_MM - 0.005f))) ? 1U : 0U;
        uint8_t y_max_blk  = ((kin->y_homed_ok != 0U) && (want_uy > 0.05f)  && (kin->cur_y_mm >= (COREXY_MAX_Y_MM - 0.005f))) ? 1U : 0U;
        uint8_t x_can_move = ((fabsf(want_ux) > 0.05f) && (x_min_blk == 0U) && (x_max_blk == 0U)) ? 1U : 0U;
        uint8_t y_can_move = ((fabsf(want_uy) > 0.05f) && (y_min_blk == 0U) && (y_max_blk == 0U)) ? 1U : 0U;
        if ((x_can_move == 0U) && (y_can_move == 0U))
        {
            s_mgr.rem_hold_dir       = COORD_HOLD_NONE;
            s_mgr.coord_wait_release = 1U;
            NotifySoftLimitEvent(x_min_blk, y_min_blk, x_max_blk, y_max_blk);
            return;
        }
    }
#endif

    s_mgr.user_touched_enable = 1U;
    EnsureCoreXYEnabledAndAnchored();
    now = HAL_GetTick();

    s_mgr.hold_dir            = want;
    s_mgr.hold_ux             = want_ux;
    s_mgr.hold_uy             = want_uy;
    s_mgr.hold_sent_any_step  = 0U;
    s_mgr.hold_last_dt_ms     = 0U;
    s_mgr.hold_last_dx_mm     = 0.0f;
    s_mgr.hold_last_dy_mm     = 0.0f;
    s_mgr.hold_ramp_rpm       = HOLD_RAMP_START_RPM;
    s_mgr.hold_lead_dx_mm     = 0.0f;
    s_mgr.hold_lead_dy_mm     = 0.0f;
    s_mgr.hold_last_cmd_rpm   = 0U;
    s_mgr.hold_last_step_tick = now;
    HookNotifyUrgent();
}

/* ======================== 状态编码与快照生成 ======================== */

static const char *ComputeStateCode(void)
{
    if (AnyPrintActive() != 0U)                                    return "PRINT";
    if ((Homing_IsActive() != 0U) || (s_mgr.home_xyz_stage != 0U)) return "HOMING";
    if (MotionTraj_IsGotoActive() != 0U)                           return "GOTO";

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

    s_mgr.rem_hold_rpm            = COORD_HOLD_RPM;
    s_mgr.xy_oc_cfg.oc_ma          = XY_OC_DEFAULT_MA;
    s_mgr.xy_oc_cfg.oc_ms          = XY_OC_DEFAULT_MS;
    s_mgr.xy_oc_cfg.skew_e5        = XY_SKEW_DEFAULT_E5;
    s_mgr.xy_oc_cfg.shaper_hz_x10  = XY_SHAPER_HZ_DEFAULT_X10;
    s_mgr.xy_oc_cfg.raster_lag_x10 = XY_RASTER_LAG_DEFAULT_X10;
    s_mgr.xy_oc_cfg.raster_bl_um   = XY_RASTER_BL_DEFAULT_UM;
    s_mgr.user_touched_enable     = 1U;
    s_mgr.last_guard_tick     = HAL_GetTick();
    s_mgr.last_cfg_retry_tick = s_mgr.last_guard_tick;
    s_mgr.last_ctrl_tick_ms   = s_mgr.last_guard_tick;

    CoreXYKin_Init();
    ZAxisHooks_t z_hooks = {
        .notify_event  = Bridge_ZEvent,
        .notify_urgent = HookNotifyUrgent
    };
    ZAxis_Init(&z_hooks);

    TrajHooks_t t_hooks = {
        .ensure_enabled_anchored = EnsureCoreXYEnabledAndAnchored,
        .notify_event            = HookNotifyEvent,
        .notify_urgent           = HookNotifyUrgent,
        .update_rt_rpm           = Bridge_UpdateRtRpm
    };
    MotionTraj_Init(&t_hooks);

    HomingHooks_t h_hooks = {
        .ensure_enabled_anchored = EnsureCoreXYEnabledAndAnchored,
        .force_reenable_xy       = ForceReenableCoreXY,
        .stop_xy_motors          = Bridge_StopXYMotors,
        .snapshot_xy_pos_ack     = Bridge_SnapshotXYPosAck,
        .check_xy_pos_ack        = Bridge_CheckXYPosAck,
        .notify_event            = Bridge_HomeEvent,
        .notify_urgent           = HookNotifyUrgent,
        .update_rt_rpm           = Bridge_UpdateRtRpm
    };
    Homing_Init(&h_hooks);

    PrintControlHooks_t p_hooks = {
        .check_interlock    = Bridge_PrintCheckInterlock,
        .get_current_pos_um = Bridge_PrintGetCurrentPosUm,
        .move_xy_abs        = Bridge_PrintMoveXY,
        .start_z_goto       = Bridge_PrintStartZGoto,
        .is_z_busy          = Bridge_PrintIsZBusy,
        .stop_all_motors    = Bridge_PrintStopAllMotors,
        .set_laser          = HookSetLaser,
        .set_fan            = HookSetFan,
        .update_rt_rpm      = Bridge_UpdateRtRpm,
        .notify_event       = HookNotifyEvent,
        .notify_urgent      = HookNotifyUrgent,
        .sync_pos_mm        = Bridge_PrintSyncPosMM,
        .move_xy_curve      = Bridge_PrintMoveXYCurve,
        .is_xy_in_position  = Bridge_PrintIsXYInPosition,
        .poll_xy_flags      = Bridge_PrintPollXYFlags,
        .set_laser_isr      = Bridge_SetLaserIsr,
        .get_last_curve_ms  = Bridge_PrintGetLastCurveMs
    };
    PrintControl_SetHooks(&p_hooks);
    PrintControl_Init();
    PrintControl_SetShaperFreqHz((float)s_mgr.xy_oc_cfg.shaper_hz_x10 * 0.1f);
    RasterEngine_SetShaperFreqHz((float)s_mgr.xy_oc_cfg.shaper_hz_x10 * 0.1f);
    PrintControl_SetPhaseLagMs((float)s_mgr.xy_oc_cfg.raster_lag_x10 * 0.1f);
    RasterEngine_SetPhaseLagMs((float)s_mgr.xy_oc_cfg.raster_lag_x10 * 0.1f);
    PrintControl_SetMechBacklashMm((float)s_mgr.xy_oc_cfg.raster_bl_um * 0.001f);
    RasterEngine_SetMechBacklashMm((float)s_mgr.xy_oc_cfg.raster_bl_um * 0.001f);

    RasterHooks_t r_hooks = {
        .check_interlock    = Bridge_RasterCheckInterlock,
        .get_current_pos_um = Bridge_PrintGetCurrentPosUm,
        .sync_pos_mm        = Bridge_PrintSyncPosMM,
        .move_xy_curve      = Bridge_PrintMoveXYCurve,
        .is_xy_in_position  = Bridge_PrintIsXYInPosition,
        .poll_xy_flags      = Bridge_PrintPollXYFlags,
        .stop_all_motors    = Bridge_PrintStopAllMotors,
        .set_laser          = HookSetLaser,
        .set_laser_isr      = Bridge_SetLaserIsr,
        .set_fan            = HookSetFan,
        .update_rt_rpm      = Bridge_UpdateRtRpm,
        .notify_event        = HookNotifyEvent,
        .notify_urgent       = HookNotifyUrgent,
        .get_skew_xy         = CoreXYKin_GetSkewXY,
        .snapshot_xy_pos_ack = Bridge_SnapshotXYPosAck,
        .check_xy_pos_ack    = Bridge_CheckXYPosAck
    };
    RasterEngine_SetHooks(&r_hooks);
    RasterEngine_Init();
}

void Motion_SafetyTick(uint32_t now)
{
    AppOs_LockMotion();
#if defined(__arm__) || defined(__thumb__)
    {
        /* 防止等待互斥锁期间 HAL_GetTick() 前进导致陈旧 now 触发状态机无符号时间下溢 */
        uint32_t fresh_now = HAL_GetTick();
        if ((int32_t)(fresh_now - now) > 0)
        {
            now = fresh_now;
        }
    }
#endif

    /* 1 ms 高频采样 PB1(X)/PB0(Y) 限位开关并监控 Z 轴与 XY 过流防撞 */
    Homing_SafetyTick(now);
    ZAxis_SafetyTick(now);
    EvaluateXYOvercurrent(now);

    /* 非回零期间的硬限位碰撞防护：打印远离原点 (>6 mm) 时启用 20 ms 抗强激光 EMI 确认，近原点即时响应 */
    if (Homing_IsActive() == 0U)
    {
        uint8_t xl = Homing_IsXLimitTriggered();
        uint8_t yl = Homing_IsYLimitTriggered();
        if (AnyPrintExecuting() != 0U)
        {
            if ((xl != 0U) || (yl != 0U))
            {
                const CoreXYKinState_t *kin = CoreXYKin_GetState();
                uint8_t away_from_origin = ((kin->cur_x_mm > 6.0f) && (kin->cur_y_mm > 6.0f)) ? 1U : 0U;
                uint8_t trip_now = (away_from_origin == 0U) ? 1U : 0U;
                if (away_from_origin != 0U)
                {
                    if (s_mgr.print_lim_emi_active == 0U)
                    {
                        s_mgr.print_lim_emi_active   = 1U;
                        s_mgr.print_lim_emi_since_ms = now;
                    }
                    else if ((uint32_t)(now - s_mgr.print_lim_emi_since_ms) >= 20U)
                    {
                        trip_now = 1U;
                    }
                }
                if (trip_now != 0U)
                {
                    s_mgr.print_lim_emi_active = 0U;
                    CancelAimLocked(1U);
                    HookLaserOff();
                    const char *lim_str = (xl && yl) ? "HARD_LIMIT_XY" : (xl ? "HARD_LIMIT_X" : "HARD_LIMIT_Y");
                    if (PrintControl_IsActive() != 0U) PrintControl_NotifyFault(PRINT_FAULT_HARD_LIMIT, lim_str);
                    if (RasterEngine_IsActive() != 0U) RasterEngine_NotifyFault(PRINT_FAULT_HARD_LIMIT, lim_str);
                    HookNotifyEvent("HARD_LIMIT", (xl && yl) ? "XY_MIN" : (xl ? "X_MIN" : "Y_MIN"));
                    HookNotifyUrgent();
                }
            }
            else
            {
                s_mgr.print_lim_emi_active = 0U;
            }
        }
        else
        {
            s_mgr.print_lim_emi_active = 0U;
        }
        if (s_mgr.hold_dir != COORD_HOLD_NONE)
        {
            uint8_t hx = ((xl != 0U) && (s_mgr.hold_ux < -0.05f)) ? 1U : 0U;
            uint8_t hy = ((yl != 0U) && (s_mgr.hold_uy < -0.05f)) ? 1U : 0U;
            if ((hx != 0U) || (hy != 0U))
            {
                CancelAimLocked(1U);
                LatchAllAbortPositions(now);
                ResetHoldMotionState(1U);
                Bridge_StopXYMotors();
                s_mgr.coord_wait_release = 1U;
                HookNotifyEvent("HARD_LIMIT", (hx && hy) ? "XY_MIN" : (hx ? "X_MIN" : "Y_MIN"));
                HookNotifyUrgent();
            }
        }
        if (MotionTraj_IsGotoActive() != 0U)
        {
            uint8_t hx = ((xl != 0U) && (MotionTraj_IsMovingNegX() != 0U)) ? 1U : 0U;
            uint8_t hy = ((yl != 0U) && (MotionTraj_IsMovingNegY() != 0U)) ? 1U : 0U;
            if ((hx != 0U) || (hy != 0U))
            {
                CancelAimLocked(1U);
                LatchAllAbortPositions(now);
                MotionTraj_GotoForceIdle();
                Bridge_StopXYMotors();
                HookNotifyEvent("HARD_LIMIT", (hx && hy) ? "XY_MIN" : (hx ? "X_MIN" : "Y_MIN"));
                HookNotifyUrgent();
            }
        }
    }

    /* 40W 弱光瞄准 30 s 静止自动关光看门狗 */
    if (s_mgr.aim_active != 0U)
    {
        if ((s_mgr.hold_dir != COORD_HOLD_NONE) ||
            (MotionTraj_IsGotoActive() != 0U) ||
            (ZAxis_IsActive() != 0U))
        {
            s_mgr.aim_last_act_ms = now;
        }
        else if ((uint32_t)(now - s_mgr.aim_last_act_ms) >= AIM_IDLE_TIMEOUT_MS)
        {
            CancelAimLocked(1U);
            HookNotifyEvent("AIM_TIMEOUT", "IDLE_30S");
            HookNotifyUrgent();
        }
    }

    uint8_t xy_moving = ((Homing_IsActive() != 0U) ||
                         (MotionTraj_IsGotoActive() != 0U) ||
                         (AnyPrintExecuting() != 0U) ||
                         (s_mgr.hold_dir != COORD_HOLD_NONE)) ? 1U : 0U;

    /* XY 双电机 (USART6/USART3) 相电流 0x27 中点轮询：
     *   - 光栅高速扫描行内与 0x3A 到位查询期间主动让道，行间稳态窗恢复轮询；
     *   - 矢量单次长目标 0xFD 运动期间采用 80 ms (12.5 Hz) 非谐波低扰动间隔，且 0xFD 起步后 20 ms 内静默，
     *     既彻底错开 9.7 Hz 机械模态避免 2:1 谐波扰动，又保证长直线撞机时 <=360 ms 触发 XY 过流急停；
     *   - 普通长按/GOTO/回零期间在两次 10 ms 运动拍正中点（偏移 4~6 ms）且距最近 0xFD >=4 ms 时发送。
     */
    uint8_t xy_poll_yield = ((RasterEngine_IsSweeping() != 0U) ||
                             (RasterEngine_IsPollingFlags() != 0U) ||
                             (PrintControl_IsPollingFlags() != 0U)) ? 1U : 0U;
    uint8_t ss_curve_moving = ((PrintControl_IsSingleShotMoving() != 0U) ||
                               (RasterEngine_IsRapidMoving() != 0U)) ? 1U : 0U;
    uint32_t xy_tx_guard  = (ss_curve_moving != 0U) ? 20U : 4U;
    uint32_t xy_poll_iv   = (ss_curve_moving != 0U) ? XY_CUR_POLL_PRINT_MS : XY_CUR_POLL_MOTION_MS;
    uint8_t xy_tx_clear = ((CoreXYKin_HasTxTimestamp() == 0U) ||
                           ((uint32_t)(now - CoreXYKin_GetLastTxMs()) >= xy_tx_guard)) ? 1U : 0U;
    if ((xy_moving != 0U) && (xy_poll_yield == 0U))
    {
        uint32_t ctrl_offset = (uint32_t)(now - s_mgr.last_ctrl_tick_ms);
        if ((ctrl_offset >= 4U) && (ctrl_offset <= 6U) && (xy_tx_clear != 0U) &&
            ((uint32_t)(now - s_mgr.last_xy_cur_poll_ms) >= xy_poll_iv) &&
            (BspUart_IsTxReady(BSP_UART_M1) != 0U) &&
            (BspUart_IsTxReady(BSP_UART_M2) != 0U))
        {
            s_mgr.last_xy_cur_poll_ms = now;
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_1);
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_2);
            CoreXYKin_NoteTx(now);
        }
    }
    else if ((xy_moving == 0U) && (s_mgr.home_xyz_stage == 0U) && (xy_tx_clear != 0U) &&
             ((uint32_t)(now - s_mgr.last_xy_cur_poll_ms) >= XY_CUR_POLL_IDLE_MS) &&
             (BspUart_IsTxReady(BSP_UART_M1) != 0U) &&
             (BspUart_IsTxReady(BSP_UART_M2) != 0U))
    {
        s_mgr.last_xy_cur_poll_ms = now;
        (void)Emm42Motor_ReadPhaseCurrent(MOTOR_1);
        (void)Emm42Motor_ReadPhaseCurrent(MOTOR_2);
        CoreXYKin_NoteTx(now);
    }

    /* 急停停稳后的编码器重锚定 */
    CoreXYKin_ProcessPendingReanchor(now, (xy_moving == 0U) ? 1U : 0U);
    AppOs_UnlockMotion();
}

void Motion_ControlTick(uint32_t now)
{
    AppOs_LockMotion();
#if defined(__arm__) || defined(__thumb__)
    {
        /* 获锁后刷新实时时间戳，彻底消除跨任务持锁造成 Z_GOTO / 回零状态机陈旧 now 下溢 */
        uint32_t fresh_now = HAL_GetTick();
        if ((int32_t)(fresh_now - now) > 0)
        {
            now = fresh_now;
        }
    }
#endif
    s_mgr.last_ctrl_tick_ms = now;

    /* 每个 10 ms 周期运动状态机必执行（0x27 轮询已迁至 5 ms 串口空闲中点，运动 0 丢拍） */
    PrintControl_Tick(now);
    RasterEngine_Tick(now);
    Homing_Update(now);
    CoordHold_Update(now);
    MotionTraj_GotoUpdate(now);
    ZAxis_Update(now);
    AppOs_UnlockMotion();
}

void Motion_KeepAliveTick(uint32_t now)
{
    AppOs_LockMotion();
    if ((s_mgr.user_touched_enable == 0U) && (s_mgr.all_enabled == 0U))
    {
        if ((now - s_mgr.last_guard_tick) >= BOOT_DISABLE_GUARD_MS)
        {
            s_mgr.last_guard_tick = now;
            SetAllEnable(0U);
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
    else if ((MotionTraj_IsGotoActive() == 0U) &&
             (Homing_IsActive() == 0U) &&
             (AnyPrintActive() == 0U) &&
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
    AppOs_UnlockMotion();
}

/* ======================== 单写者命令分发实现 ======================== */

static HAL_StatusTypeDef DispatchCmdLocked(const MotionCmd_t *cmd, uint32_t now)
{
    if (cmd == NULL)
    {
        return HAL_ERROR;
    }

    s_mgr.user_touched_enable = 1U;

    switch (cmd->type)
    {
    case MOTION_CMD_ESTOP:
    {
        const CoreXYKinState_t *kin = CoreXYKin_GetState();

        CancelAimLocked(1U);
        HookLaserOff();
        if (PrintControl_IsActive() != 0U)
        {
            PrintControl_Abort();
        }
        if (RasterEngine_IsActive() != 0U)
        {
            RasterEngine_Abort();
        }
        LatchAllAbortPositions(now);
        Homing_Abort(1U, "ESTOP");
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ZAxis_AbortAll(now, 0U, "ESTOP");
        s_mgr.home_xyz_stage = 0U;

        (void)Emm42Motor_EmergencyStop(MOTOR_1);
        (void)Emm42Motor_EmergencyStop(MOTOR_2);
        (void)Emm42Motor_EmergencyStop(MOTOR_3);

        /* 已标定软件原点时保留电机硬件磁编码器零点基准，仅未标定时延迟重锚定 */
        if ((kin->x_homed_ok == 0U) && (kin->y_homed_ok == 0U))
        {
            CoreXYKin_ScheduleReanchorAfterEstop(now);
        }
        else
        {
            CoreXYKin_ClearPendingReanchor();
        }

        HookNotifyUrgent();
        HookNotifyEvent("ESTOP", (cmd->from_remote != 0U) ? "REMOTE" : "LOCAL");
        return HAL_OK;
    }

    case MOTION_CMD_STOP_ALL:
        CancelAimLocked(1U);
        HookLaserOff();
        if (PrintControl_IsActive() != 0U)
        {
            PrintControl_Abort();
        }
        if (RasterEngine_IsActive() != 0U)
        {
            RasterEngine_Abort();
        }
        LatchAllAbortPositions(now);
        if (Homing_IsActive() != 0U)
        {
            Homing_Abort(1U, "STOP");
        }
        MotionTraj_GotoStop();
        ResetHoldMotionState(1U);
        Bridge_StopXYMotors();
        if ((CoreXYKin_GetState()->x_homed_ok == 0U) && (CoreXYKin_GetState()->y_homed_ok == 0U))
        {
            CoreXYKin_ScheduleReanchorAfterEstop(now);
        }
        if (ZAxis_IsAutoOpActive() != 0U)
        {
            ZAxis_AbortAll(now, 1U, "STOP");
        }
        else
        {
            /* 显式 STOP 指令对 Z 轴执行硬件强停（0x9C + 3ms IDLE + 0xFE + 排程重锚定），
             * 确保任何失步或孤儿回零/下探状态均能被常规停止可靠刹停，不再只能依赖急停 */
            ZAxis_ForceHardwareStop(now);
        }
        s_mgr.home_xyz_stage = 0U;
        if (cmd->from_remote != 0U)
        {
            HookNotifyUrgent();
        }
        return HAL_OK;

    case MOTION_CMD_ENABLE_SET:
        if (AnyPrintActive() != 0U) return HAL_BUSY;
        if (cmd->param_u8 == 0U) CancelAimLocked(1U);
        Homing_Abort(1U, "DISABLE");
        MotionTraj_GotoForceIdle();
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
        ZAxis_AbortAll(now, 0U, "DISABLE");
        s_mgr.home_xyz_stage = 0U;
        SetAllEnable(cmd->param_u8);
        HookNotifyUrgent();
        return HAL_OK;

    case MOTION_CMD_ENABLE_TOGGLE:
        if (AnyPrintActive() != 0U) return HAL_BUSY;
        CancelAimLocked(1U);
        LatchAllAbortPositions(now);
        Homing_Abort(1U, "DISABLE");
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ZAxis_AbortAll(now, 0U, "DISABLE");
        s_mgr.home_xyz_stage = 0U;
        s_mgr.coord_wait_release = 1U;
        ToggleAllEnable();
        HookNotifyUrgent();
        return HAL_OK;

    case MOTION_CMD_SET_ZERO:
    {
        if ((AnyPrintActive() != 0U) ||
            (MotionTraj_IsGotoActive() != 0U) ||
            (Homing_IsActive() != 0U) ||
            (ZAxis_IsAutoOpActive() != 0U) ||
            (s_mgr.hold_dir != COORD_HOLD_NONE))
        {
            return HAL_BUSY;
        }

        CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
        ZeroMode_t zmode = (ZeroMode_t)cmd->param_u8;

        if (zmode == ZERO_MODE_CLEAR)
        {
            kin->x_homed_ok          = 0U;
            kin->y_homed_ok          = 0U;
            kin->origin_valid        = 0U;
            s_mgr.coord_wait_release = 0U;
            ZAxis_ClearHomed();
            HookNotifyEvent("ORIGIN_CLEARED", "XYZ");
            HookNotifyUrgent();
            return HAL_OK;
        }

        if ((zmode == ZERO_MODE_X) || (zmode == ZERO_MODE_XY) || (zmode == ZERO_MODE_ALL))
        {
            kin->cur_x_mm   = 0.0f;
            kin->x_homed_ok = 1U;
        }
        if ((zmode == ZERO_MODE_Y) || (zmode == ZERO_MODE_XY) || (zmode == ZERO_MODE_ALL))
        {
            kin->cur_y_mm   = 0.0f;
            kin->y_homed_ok = 1U;
        }
        kin->origin_valid = ((kin->x_homed_ok != 0U) && (kin->y_homed_ok != 0U)) ? 1U : 0U;

        CoreXYKin_SyncZeroAnchorHere();
        (void)BspUart_FlushTx(BSP_UART_M1, 5U);
        (void)BspUart_FlushTx(BSP_UART_M2, 5U);
        (void)CoreXYKin_CheckCoordDispChanged();

        if (zmode == ZERO_MODE_ALL)
        {
            (void)ZAxis_Zero();
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        }

        s_mgr.coord_wait_release = 0U;
        const char *detail = (zmode == ZERO_MODE_X)   ? "X" :
                             (zmode == ZERO_MODE_Y)   ? "Y" :
                             (zmode == ZERO_MODE_ALL) ? "ALL" : "XY";
        HookNotifyEvent("ORIGIN_SET", detail);
        HookNotifyUrgent();
        return HAL_OK;
    }

    case MOTION_CMD_GOTO_ABS:
    {
        if ((AnyPrintActive() != 0U) || (Homing_IsActive() != 0U) || (ZAxis_IsAutoOpActive() != 0U)) return HAL_BUSY;
        HAL_StatusTypeDef ret = MotionTraj_GotoStart(cmd->x, cmd->y, cmd->rpm);
        if (ret == HAL_OK)
        {
            ResetHoldMotionState(1U);
            if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        }
        return ret;
    }

    case MOTION_CMD_GOTO_REL:
    {
        if ((AnyPrintActive() != 0U) || (Homing_IsActive() != 0U) || (ZAxis_IsAutoOpActive() != 0U)) return HAL_BUSY;
        const CoreXYKinState_t *kin = CoreXYKin_GetState();
        HAL_StatusTypeDef ret = MotionTraj_GotoStart(kin->cur_x_mm + cmd->x, kin->cur_y_mm + cmd->y, cmd->rpm);
        if (ret == HAL_OK)
        {
            ResetHoldMotionState(1U);
            if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        }
        return ret;
    }

    case MOTION_CMD_GOTO_STOP:
        if (AnyPrintActive() != 0U) return HAL_BUSY;
        if (Homing_IsActive() != 0U)
        {
            Homing_Abort(1U, "STOP");
            Bridge_StopXYMotors();
        }
        MotionTraj_GotoStop();
        s_mgr.coord_wait_release = 1U;
        if (cmd->from_remote != 0U)
        {
            HookNotifyUrgent();
        }
        return HAL_OK;

    case MOTION_CMD_REM_HOLD_SET:
    {
        if ((AnyPrintActive() != 0U) || (MotionTraj_IsGotoActive() != 0U) ||
            (Homing_IsActive() != 0U) || (ZAxis_IsAutoOpActive() != 0U))
        {
            return HAL_BUSY;
        }
        if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        uint8_t state_changed = 0U;
        if ((cmd->rpm >= 8U) && (cmd->rpm <= MOTION_MAX_RPM))
        {
            if (cmd->rpm != s_mgr.rem_hold_rpm)
            {
                state_changed      = 1U;
                s_mgr.rem_hold_rpm = cmd->rpm;
            }
        }
        if (cmd->hold_dir != COORD_HOLD_NONE)
        {
            if ((cmd->hold_dir != s_mgr.rem_hold_dir) ||
                ((cmd->hold_dir == COORD_HOLD_VEC) &&
                 ((fabsf(cmd->x - s_mgr.rem_hold_ux) > 0.01f) ||
                  (fabsf(cmd->y - s_mgr.rem_hold_uy) > 0.01f))))
            {
                state_changed = 1U;
            }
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
            s_mgr.rem_hold_dir       = cmd->hold_dir;
            s_mgr.rem_hold_expire_ms = now + REM_HOLD_WATCHDOG_MS;
        }
        /* 纯同方向同转速 HOLD 续租不触发紧急遥测，降低互斥锁争抢 */
        if ((cmd->from_remote != 0U) && (state_changed != 0U))
        {
            HookNotifyUrgent();
        }
        return HAL_OK;
    }

    case MOTION_CMD_REM_HOLD_STOP:
    {
        if (AnyPrintActive() != 0U) return HAL_BUSY;
        uint8_t was_active = (s_mgr.rem_hold_dir != COORD_HOLD_NONE) ? 1U : 0U;
        s_mgr.rem_hold_dir = COORD_HOLD_NONE;
        if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        if ((cmd->from_remote != 0U) && (was_active != 0U))
        {
            HookNotifyUrgent();
        }
        return HAL_OK;
    }

    case MOTION_CMD_Z_HOLD_SET:
    {
        if ((AnyPrintActive() != 0U) || (Homing_IsActive() != 0U))
        {
            return HAL_BUSY;
        }
        if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        ZHoldDir_t prev_dir = Z_HOLD_NONE;
        uint16_t   prev_rpm = 0U;
        ZAxis_GetRemoteTarget(&prev_dir, &prev_rpm);

        HAL_StatusTypeDef ret = ZAxis_SetRemoteHold(cmd->z_dir, cmd->rpm, now);
        if ((ret == HAL_OK) && (cmd->from_remote != 0U))
        {
            ZHoldDir_t new_dir = Z_HOLD_NONE;
            uint16_t   new_rpm = 0U;
            ZAxis_GetRemoteTarget(&new_dir, &new_rpm);
            if ((new_dir != prev_dir) || (new_rpm != prev_rpm))
            {
                HookNotifyUrgent();
            }
        }
        return ret;
    }

    case MOTION_CMD_Z_HOLD_STOP:
    {
        if (AnyPrintActive() != 0U) return HAL_BUSY;
        ZHoldDir_t prev_dir = Z_HOLD_NONE;
        ZAxis_GetRemoteTarget(&prev_dir, NULL);
        ZAxis_StopRemote();
        if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        if ((cmd->from_remote != 0U) && (prev_dir != Z_HOLD_NONE))
        {
            HookNotifyUrgent();
        }
        return HAL_OK;
    }

    case MOTION_CMD_Z_ZERO:
    {
        if (AnyPrintActive() != 0U) return HAL_BUSY;
        HAL_StatusTypeDef ret = ZAxis_Zero();
        if ((ret == HAL_OK) && (cmd->from_remote != 0U))
        {
            HookNotifyUrgent();
        }
        return ret;
    }

    case MOTION_CMD_HOME:
        if ((AnyPrintActive() != 0U) ||
            (MotionTraj_IsGotoActive() != 0U) ||
            (Homing_IsActive() != 0U) ||
            (s_mgr.home_xyz_stage != 0U) ||
            (s_mgr.hold_dir != COORD_HOLD_NONE) ||
            (ZAxis_IsActive() != 0U))
        {
            return HAL_BUSY;
        }
        CancelAimLocked(1U);
        if ((HomeAxes_t)cmd->param_u8 == HOME_AXES_XYZ)
        {
            /* 一键回零校准：安全顺序先 Z 向上碰撞回零清空台面，完成后自动衔接 X -> Y 限位回零 */
            s_mgr.home_xyz_stage = 1U;
            HAL_StatusTypeDef zret = ZAxis_StartHome(now);
            if (zret != HAL_OK)
            {
                s_mgr.home_xyz_stage = 0U;
                return zret;
            }
            HookNotifyEvent("HOME_START", "XYZ");
            HookNotifyUrgent();
            return HAL_OK;
        }
        return Homing_Start((HomeAxes_t)cmd->param_u8, now);

    case MOTION_CMD_Z_HOME:
        if ((AnyPrintActive() != 0U) ||
            (MotionTraj_IsGotoActive() != 0U) ||
            (Homing_IsActive() != 0U) ||
            (s_mgr.hold_dir != COORD_HOLD_NONE) ||
            (ZAxis_IsActive() != 0U))
        {
            return HAL_BUSY;
        }
        CancelAimLocked(1U);
        return ZAxis_StartHome(now);

    case MOTION_CMD_Z_GOTO:
        if ((AnyPrintActive() != 0U) ||
            (MotionTraj_IsGotoActive() != 0U) ||
            (Homing_IsActive() != 0U) ||
            (s_mgr.home_xyz_stage != 0U) ||
            (s_mgr.hold_dir != COORD_HOLD_NONE) ||
            (ZAxis_IsActive() != 0U))
        {
            return HAL_BUSY;
        }
        if (s_mgr.aim_active != 0U) s_mgr.aim_last_act_ms = now;
        return ZAxis_GotoMm(cmd->x, cmd->rpm, now);

    case MOTION_CMD_AIM_SET:
        if (cmd->param_u8 == 0U)
        {
            CancelAimLocked(1U);
            HookNotifyUrgent();
            return HAL_OK;
        }
        if ((AnyPrintActive() != 0U) ||
            (Homing_IsActive() != 0U) ||
            (s_mgr.home_xyz_stage != 0U) ||
            (ZAxis_IsAutoOpActive() != 0U))
        {
            return HAL_BUSY;
        }
        {
            const CoreXYKinState_t *kin = CoreXYKin_GetState();
            if ((s_mgr.over_temp_latched != 0U) ||
                (kin->x_homed_ok == 0U) || (kin->y_homed_ok == 0U) || (ZAxis_IsHomed() == 0U) ||
                (cmd->rpm < AIM_MIN_PERMILLE) || (cmd->rpm > AIM_MAX_PERMILLE))
            {
                return HAL_ERROR;
            }
            s_mgr.aim_active      = 1U;
            s_mgr.aim_permille    = cmd->rpm;
            s_mgr.aim_last_act_ms = now;
            HookSetLaser(s_mgr.aim_permille);
            HookNotifyUrgent();
            return HAL_OK;
        }

    default:
        return HAL_ERROR;
    }
}

HAL_StatusTypeDef Motion_DispatchCmd(const MotionCmd_t *cmd, uint32_t now)
{
    AppOs_LockMotion();
#if defined(__arm__) || defined(__thumb__)
    {
        uint32_t fresh_now = HAL_GetTick();
        if ((int32_t)(fresh_now - now) > 0)
        {
            now = fresh_now;
        }
    }
#endif
    HAL_StatusTypeDef ret = DispatchCmdLocked(cmd, now);
    AppOs_UnlockMotion();
    return ret;
}

/* ======================== 状态协同与只读查询实现 ======================== */

void Motion_SetWaitRelease(void)
{
    AppOs_LockMotion();
    s_mgr.coord_wait_release = 1U;
    AppOs_UnlockMotion();
}

void Motion_MarkUserInteracted(void)
{
    AppOs_LockMotion();
    s_mgr.user_touched_enable = 1U;
    AppOs_UnlockMotion();
}

static MotionMode_t ComputeModeLocked(void)
{
    if (AnyPrintActive() != 0U) return MOTION_MODE_PRINT;
    if ((Homing_IsActive() != 0U) || (s_mgr.home_xyz_stage != 0U)) return MOTION_MODE_HOMING;
    if (MotionTraj_IsGotoActive() != 0U) return MOTION_MODE_GOTO;
    if (s_mgr.hold_dir != COORD_HOLD_NONE) return MOTION_MODE_JOG;
    return MOTION_MODE_IDLE;
}

MotionMode_t Motion_GetMode(void)
{
    AppOs_LockMotion();
    MotionMode_t mode = ComputeModeLocked();
    AppOs_UnlockMotion();
    return mode;
}

uint8_t Motion_IsAllEnabled(void)
{
    AppOs_LockMotion();
    uint8_t enabled = s_mgr.all_enabled;
    AppOs_UnlockMotion();
    return enabled;
}

void Motion_GetSnapshot(MotionSnapshot_t *out)
{
    if (out == NULL)
    {
        return;
    }

    AppOs_LockMotion();
    const CoreXYKinState_t *kin = CoreXYKin_GetState();
    uint32_t now = HAL_GetTick();

    out->mode            = ComputeModeLocked();
    out->goto_active     = MotionTraj_IsGotoActive();
    out->homing_active   = ((Homing_IsActive() != 0U) || (s_mgr.home_xyz_stage != 0U)) ? 1U : 0U;
    out->hold_dir        = s_mgr.hold_dir;
    out->hold_ux         = s_mgr.hold_ux;
    out->hold_uy         = s_mgr.hold_uy;
    out->z_hold_dir      = ZAxis_GetHoldDir();
    out->z_op_mode       = ZAxis_GetOpMode();
    out->z_active        = ZAxis_IsActive();
    out->x_mm            = kin->cur_x_mm;
    out->y_mm            = kin->cur_y_mm;
    out->z_turns         = ZAxis_GetCurrentTurns();
    out->z_mm            = ZAxis_GetCurrentMm();
    out->z_homed_ok      = ZAxis_IsHomed();
    out->z_current_ma    = 0U;
    out->z_current_valid = ZAxis_GetLiveCurrentMa(now, &out->z_current_ma);
    out->z_probe_mm       = 0.0f;
    out->z_probe_valid    = 0U;
    out->m1_current_ma    = 0U;
    out->m1_current_valid = GetMotorLiveCurrentMa(MOTOR_1, now, &out->m1_current_ma);
    out->m2_current_ma    = 0U;
    out->m2_current_valid = GetMotorLiveCurrentMa(MOTOR_2, now, &out->m2_current_ma);
    out->rt_rpm           = s_mgr.rt_rpm;
    out->locked          = ((s_mgr.all_enabled != 0U) || (Emm42Motor_IsAnyEnabled() != 0U)) ? 1U : 0U;
    out->origin_valid    = kin->origin_valid;
    out->x_homed_ok      = kin->x_homed_ok;
    out->y_homed_ok      = kin->y_homed_ok;
    out->x_limit_hit     = Homing_IsXLimitTriggered();
    out->y_limit_hit     = Homing_IsYLimitTriggered();
    out->aim_active      = s_mgr.aim_active;
    out->aim_permille    = s_mgr.aim_permille;
    out->over_temp       = s_mgr.over_temp_latched;
    {
        PrintStatus_t pst;
        if ((RasterEngine_IsActive() != 0U) ||
            ((PrintControl_IsActive() == 0U) && (s_mgr.last_print_engine == 1U)))
        {
            RasterEngine_GetPrintStatus(&pst);
        }
        else
        {
            PrintControl_GetStatus(&pst);
        }
        out->print_state      = (uint8_t)pst.state;
        out->print_job_id     = pst.job_id;
        out->print_accepted   = pst.accepted_segment_id;
        out->print_completed  = pst.completed_segment_id;
        out->print_queue_free = pst.queue_free;
        out->print_fault_code = pst.fault_code;
    }
    out->state_code      = ComputeStateCode();
    AppOs_UnlockMotion();
}

void Motion_GetZConfig(ZCurrentConfig_t *out_cfg)
{
    AppOs_LockMotion();
    ZAxis_GetConfig(out_cfg);
    AppOs_UnlockMotion();
}

HAL_StatusTypeDef Motion_SetZConfig(const ZCurrentConfig_t *cfg)
{
    AppOs_LockMotion();
    if (AnyPrintActive() != 0U)
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }
    HAL_StatusTypeDef ret = ZAxis_SetConfig(cfg);
    AppOs_UnlockMotion();
    return ret;
}

void Motion_GetXYOvercurrentConfig(XYOvercurrentConfig_t *out_cfg)
{
    if (out_cfg == NULL) return;
    AppOs_LockMotion();
    *out_cfg = s_mgr.xy_oc_cfg;
    AppOs_UnlockMotion();
}

uint8_t Motion_ValidateXYOvercurrentConfig(const XYOvercurrentConfig_t *cfg)
{
    if (cfg == NULL) return 0U;
    if ((cfg->oc_ma < XY_OC_MIN_MA) || (cfg->oc_ma > XY_OC_MAX_MA)) return 0U;
    if ((cfg->oc_ms < XY_OC_MIN_MS) || (cfg->oc_ms > XY_OC_MAX_MS)) return 0U;
    if ((cfg->skew_e5 < XY_SKEW_MIN_E5) || (cfg->skew_e5 > XY_SKEW_MAX_E5)) return 0U;
    if ((cfg->shaper_hz_x10 < XY_SHAPER_HZ_MIN_X10) || (cfg->shaper_hz_x10 > XY_SHAPER_HZ_MAX_X10)) return 0U;
    if (cfg->raster_lag_x10 > XY_RASTER_LAG_MAX_X10) return 0U;
    if (cfg->raster_bl_um > XY_RASTER_BL_MAX_UM) return 0U;
    return 1U;
}

HAL_StatusTypeDef Motion_SetXYOvercurrentConfig(const XYOvercurrentConfig_t *cfg)
{
    AppOs_LockMotion();
    if ((AnyPrintActive() != 0U) ||
        (Homing_IsActive() != 0U) || (s_mgr.home_xyz_stage != 0U) ||
        (MotionTraj_IsGotoActive() != 0U) || (s_mgr.hold_dir != COORD_HOLD_NONE))
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }
    if (Motion_ValidateXYOvercurrentConfig(cfg) == 0U)
    {
        AppOs_UnlockMotion();
        return HAL_ERROR;
    }
    s_mgr.xy_oc_cfg = *cfg;
    CoreXYKin_SetSkewXY((float)s_mgr.xy_oc_cfg.skew_e5 * 1e-5f);
    float shz = (float)s_mgr.xy_oc_cfg.shaper_hz_x10 * 0.1f;
    PrintControl_SetShaperFreqHz(shz);
    RasterEngine_SetShaperFreqHz(shz);
    PrintControl_SetPhaseLagMs((float)s_mgr.xy_oc_cfg.raster_lag_x10 * 0.1f);
    RasterEngine_SetPhaseLagMs((float)s_mgr.xy_oc_cfg.raster_lag_x10 * 0.1f);
    PrintControl_SetMechBacklashMm((float)s_mgr.xy_oc_cfg.raster_bl_um * 0.001f);
    RasterEngine_SetMechBacklashMm((float)s_mgr.xy_oc_cfg.raster_bl_um * 0.001f);
    AppOs_UnlockMotion();
    return HAL_OK;
}

static void FillPidSnapshotLocked(MotorPidSnapshot_t *out)
{
    if (out == NULL) return;
    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    out->m1_microsteps = (m1 != NULL) ? m1->microsteps : (uint16_t)MOTOR_MICROSTEPS;
    out->m2_microsteps = (m2 != NULL) ? m2->microsteps : (uint16_t)MOTOR_MICROSTEPS;
    out->m1_pid_valid  = (m1 != NULL) ? m1->pid_valid : 0U;
    out->m1_kp         = (m1 != NULL) ? m1->pid_kp : 0UL;
    out->m1_ki         = (m1 != NULL) ? m1->pid_ki : 0UL;
    out->m1_kd         = (m1 != NULL) ? m1->pid_kd : 0UL;
    out->m2_pid_valid  = (m2 != NULL) ? m2->pid_valid : 0U;
    out->m2_kp         = (m2 != NULL) ? m2->pid_kp : 0UL;
    out->m2_ki         = (m2 != NULL) ? m2->pid_ki : 0UL;
    out->m2_kd         = (m2 != NULL) ? m2->pid_kd : 0UL;
}

static uint8_t IsXYBusyLocked(void)
{
    return ((AnyPrintActive() != 0U) ||
            (Homing_IsActive() != 0U) || (s_mgr.home_xyz_stage != 0U) ||
            (MotionTraj_IsGotoActive() != 0U) || (s_mgr.hold_dir != COORD_HOLD_NONE)) ? 1U : 0U;
}

HAL_StatusTypeDef Motion_ReadXYPid(MotorPidSnapshot_t *out)
{
    if (out == NULL) return HAL_ERROR;
    AppOs_LockMotion();
    if (IsXYBusyLocked() != 0U)
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }

    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    uint32_t now = HAL_GetTick();
    if ((CoreXYKin_HasTxTimestamp() != 0U) && ((uint32_t)(now - CoreXYKin_GetLastTxMs()) < 4U))
    {
        HAL_Delay(4U);
    }

    (void)Emm42Motor_ReadPid(MOTOR_1);
    (void)Emm42Motor_ReadPid(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    FillPidSnapshotLocked(out);
    AppOs_UnlockMotion();
    return HAL_OK;
}

HAL_StatusTypeDef Motion_SetXYPid(uint8_t mask, uint8_t save_flash,
                                  uint32_t kp, uint32_t ki, uint32_t kd,
                                  MotorPidSnapshot_t *out)
{
    if ((mask == 0U) || ((mask & ~0x03U) != 0U)) return HAL_ERROR;
    if ((kp < 1000UL) || (kp > 200000UL) || (ki > 10000UL) || (kd > 200000UL))
    {
        return HAL_ERROR;
    }

    AppOs_LockMotion();
    if (IsXYBusyLocked() != 0U)
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }

    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    uint32_t now = HAL_GetTick();
    if ((CoreXYKin_HasTxTimestamp() != 0U) && ((uint32_t)(now - CoreXYKin_GetLastTxMs()) < 4U))
    {
        HAL_Delay(4U);
    }

    HAL_StatusTypeDef st = HAL_OK;
    if ((mask & 0x01U) != 0U)
    {
        if (Emm42Motor_ModifyPid(MOTOR_1, save_flash, kp, ki, kd) != HAL_OK)
        {
            st = HAL_ERROR;
        }
    }
    if ((mask & 0x02U) != 0U)
    {
        if (Emm42Motor_ModifyPid(MOTOR_2, save_flash, kp, ki, kd) != HAL_OK)
        {
            st = HAL_ERROR;
        }
    }
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    /* 回读实际生效的 PID 参数确认驱动已接收 */
    if ((mask & 0x01U) != 0U) (void)Emm42Motor_ReadPid(MOTOR_1);
    if ((mask & 0x02U) != 0U) (void)Emm42Motor_ReadPid(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    if (out != NULL)
    {
        FillPidSnapshotLocked(out);
    }
    AppOs_UnlockMotion();
    return st;
}

static void FillDrvSnapshotLocked(MotorDrvSnapshot_t *out)
{
    if (out == NULL) return;
    memset(out, 0, sizeof(*out));
    const MotorState_t *m1 = Emm42Motor_GetState(MOTOR_1);
    const MotorState_t *m2 = Emm42Motor_GetState(MOTOR_2);
    if (m1 != NULL)
    {
        out->m1_cfg_valid    = m1->cfg_valid;
        out->m1_ver_valid    = m1->ver_valid;
        out->m1_fw_ver       = m1->fw_ver;
        out->m1_hw_ver       = m1->hw_ver;
        out->m1_pul_mode     = m1->pul_mode;
        out->m1_microsteps   = m1->microsteps;
        out->m1_mstep_interp = m1->mstep_interp;
        out->m1_open_ma      = m1->open_current_ma;
        out->m1_limit_ma     = m1->limit_current_ma;
        out->m1_pos_win_ddeg = m1->pos_window_ddeg;
    }
    if (m2 != NULL)
    {
        out->m2_cfg_valid    = m2->cfg_valid;
        out->m2_ver_valid    = m2->ver_valid;
        out->m2_fw_ver       = m2->fw_ver;
        out->m2_hw_ver       = m2->hw_ver;
        out->m2_pul_mode     = m2->pul_mode;
        out->m2_microsteps   = m2->microsteps;
        out->m2_mstep_interp = m2->mstep_interp;
        out->m2_open_ma      = m2->open_current_ma;
        out->m2_limit_ma     = m2->limit_current_ma;
        out->m2_pos_win_ddeg = m2->pos_window_ddeg;
    }
}

static void GuardXYUartGapLocked(void)
{
    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    uint32_t now = HAL_GetTick();
    if ((CoreXYKin_HasTxTimestamp() != 0U) && ((uint32_t)(now - CoreXYKin_GetLastTxMs()) < 4U))
    {
        HAL_Delay(4U);
    }
}

HAL_StatusTypeDef Motion_ReadXYDrvConfig(MotorDrvSnapshot_t *out)
{
    if (out == NULL) return HAL_ERROR;
    AppOs_LockMotion();
    if ((IsXYBusyLocked() != 0U) || (ZAxis_IsActive() != 0U))
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }

    GuardXYUartGapLocked();
    (void)Emm42Motor_ReadConfig(MOTOR_1);
    (void)Emm42Motor_ReadConfig(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    GuardXYUartGapLocked();
    (void)Emm42Motor_ReadVersion(MOTOR_1);
    (void)Emm42Motor_ReadVersion(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(15U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    FillDrvSnapshotLocked(out);
    AppOs_UnlockMotion();
    return HAL_OK;
}

HAL_StatusTypeDef Motion_SetXYMicrostep(uint16_t mstep, uint8_t save_flash,
                                        MotorDrvSnapshot_t *out)
{
    if ((mstep != 8U) && (mstep != 16U) && (mstep != 32U) && (mstep != 64U) && (mstep != 128U))
    {
        return HAL_ERROR;
    }
    AppOs_LockMotion();
    if ((IsXYBusyLocked() != 0U) || (ZAxis_IsActive() != 0U))
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }

    GuardXYUartGapLocked();
    HAL_StatusTypeDef r1 = Emm42Motor_ModifyMicrostep(MOTOR_1, save_flash, mstep);
    HAL_StatusTypeDef r2 = Emm42Motor_ModifyMicrostep(MOTOR_2, save_flash, mstep);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    /* 强制重读双电机 0x42 刷新真实 microsteps 与 pulses_per_rev */
    GuardXYUartGapLocked();
    (void)Emm42Motor_ReadConfig(MOTOR_1);
    (void)Emm42Motor_ReadConfig(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    /* 切换细分后旧绝对脉冲与缩放基点作废：清除原点标定标志并原地重锚定，强制提示重新回零 */
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    kin->x_homed_ok   = 0U;
    kin->y_homed_ok   = 0U;
    kin->origin_valid = 0U;
    CoreXYKin_SyncZeroAnchorHere();

    if (out != NULL)
    {
        FillDrvSnapshotLocked(out);
    }

    char detail[32];
    (void)snprintf(detail, sizeof(detail), "MS=%u", (unsigned)mstep);
    HookNotifyEvent("MDRV_REHOME_REQ", detail);
    HookNotifyUrgent();

    AppOs_UnlockMotion();
    return ((r1 == HAL_OK) && (r2 == HAL_OK)) ? HAL_OK : HAL_ERROR;
}

HAL_StatusTypeDef Motion_SetXYLoopMode(uint8_t mode_closed, uint16_t open_ma,
                                       uint8_t save_flash, MotorDrvSnapshot_t *out)
{
    if ((open_ma != 0U) && ((open_ma < 400U) || (open_ma > 1800U)))
    {
        return HAL_ERROR;
    }
    AppOs_LockMotion();
    if ((IsXYBusyLocked() != 0U) || (ZAxis_IsActive() != 0U))
    {
        AppOs_UnlockMotion();
        return HAL_BUSY;
    }

    HAL_StatusTypeDef st = HAL_OK;
    if ((mode_closed == 0U) && (open_ma >= 400U) && (open_ma <= 1800U))
    {
        GuardXYUartGapLocked();
        if (Emm42Motor_ModifyOpenCurrent(MOTOR_1, save_flash, open_ma) != HAL_OK) st = HAL_ERROR;
        if (Emm42Motor_ModifyOpenCurrent(MOTOR_2, save_flash, open_ma) != HAL_OK) st = HAL_ERROR;
        CoreXYKin_NoteTx(HAL_GetTick());
        HAL_Delay(15U);
        Emm42Motor_ProcessAllRx(HAL_GetTick());
    }

    uint8_t hw_mode = (mode_closed != 0U) ? EMM_LOOP_MODE_CLOSED : EMM_LOOP_MODE_OPEN;
    GuardXYUartGapLocked();
    if (Emm42Motor_SwitchLoopMode(MOTOR_1, save_flash, hw_mode) != HAL_OK) st = HAL_ERROR;
    if (Emm42Motor_SwitchLoopMode(MOTOR_2, save_flash, hw_mode) != HAL_OK) st = HAL_ERROR;
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    /* 回读两台电机 0x42 确认实际控制模式与开环电流已生效 */
    GuardXYUartGapLocked();
    (void)Emm42Motor_ReadConfig(MOTOR_1);
    (void)Emm42Motor_ReadConfig(MOTOR_2);
    CoreXYKin_NoteTx(HAL_GetTick());
    HAL_Delay(20U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    if (out != NULL)
    {
        FillDrvSnapshotLocked(out);
    }
    AppOs_UnlockMotion();
    return st;
}

/* ======================== 实时打印队列与弱光/过温协同实现 ======================== */

PrintResult_t Motion_PrintBegin(const PrintJob_t *job)
{
    AppOs_LockMotion();
    CancelAimLocked(1U);
    PrintResult_t res = PrintControl_Begin(job);
    if (res == PRINT_RESULT_OK)
    {
        s_mgr.last_print_engine = 0U;
    }
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_PrintSubmit(const PrintSegment_t *segment)
{
    AppOs_LockMotion();
    PrintResult_t res = PrintControl_Submit(segment);
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_PrintStart(uint32_t job_id)
{
    AppOs_LockMotion();
    PrintResult_t res = PrintControl_Start(job_id);
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_PrintPause(uint32_t job_id)
{
    AppOs_LockMotion();
    PrintResult_t res = (RasterEngine_IsActive() != 0U)
                            ? RasterEngine_Pause(job_id)
                            : PrintControl_Pause(job_id);
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_PrintResume(uint32_t job_id)
{
    AppOs_LockMotion();
    PrintResult_t res = (RasterEngine_IsActive() != 0U)
                            ? RasterEngine_Resume(job_id)
                            : PrintControl_Resume(job_id);
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_PrintFinishInput(uint32_t job_id)
{
    AppOs_LockMotion();
    PrintResult_t res = PrintControl_FinishInput(job_id);
    AppOs_UnlockMotion();
    return res;
}

void Motion_PrintAbort(void)
{
    AppOs_LockMotion();
    CancelAimLocked(1U);
    PrintControl_Abort();
    RasterEngine_Abort();
    AppOs_UnlockMotion();
}

void Motion_PrintGetStatus(PrintStatus_t *out)
{
    AppOs_LockMotion();
    if ((RasterEngine_IsActive() != 0U) ||
        ((PrintControl_IsActive() == 0U) && (s_mgr.last_print_engine == 1U)))
    {
        RasterEngine_GetPrintStatus(out);
    }
    else
    {
        PrintControl_GetStatus(out);
    }
    AppOs_UnlockMotion();
}

PrintResult_t Motion_PrintSetMinPower(uint16_t min_power_permille)
{
    AppOs_LockMotion();
    PrintResult_t res = PrintControl_SetMinPower(min_power_permille);
    AppOs_UnlockMotion();
    return res;
}

void Motion_PrintNotifyFault(PrintFaultCode_t fault, const char *detail)
{
    AppOs_LockMotion();
    CancelAimLocked(1U);
    if (PrintControl_IsActive() != 0U) PrintControl_NotifyFault(fault, detail);
    if (RasterEngine_IsActive() != 0U) RasterEngine_NotifyFault(fault, detail);
    AppOs_UnlockMotion();
}

uint8_t Motion_PrintIsActive(void)
{
    AppOs_LockMotion();
    uint8_t active = AnyPrintActive();
    AppOs_UnlockMotion();
    return active;
}

PrintResult_t Motion_RasterBegin(const RasterSessionCfg_t *cfg)
{
    AppOs_LockMotion();
    CancelAimLocked(1U);
    PrintResult_t res = RasterEngine_Begin(cfg);
    if (res == PRINT_RESULT_OK)
    {
        s_mgr.last_print_engine = 1U;
    }
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_RasterSubmitRow(const RasterRowHeader_t *hdr, const char *hex_data,
                                     uint8_t *out_row_done, uint16_t *out_received_px)
{
    AppOs_LockMotion();
    PrintResult_t res = RasterEngine_SubmitRow(hdr, hex_data, out_row_done, out_received_px);
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_RasterSubmitRowCont(uint32_t job_id, uint32_t row_id, uint16_t offset_px,
                                         const char *hex_data,
                                         uint8_t *out_row_done, uint16_t *out_received_px)
{
    AppOs_LockMotion();
    PrintResult_t res = RasterEngine_SubmitRowCont(job_id, row_id, offset_px, hex_data,
                                                   out_row_done, out_received_px);
    AppOs_UnlockMotion();
    return res;
}

PrintResult_t Motion_RasterFinishInput(uint32_t job_id)
{
    AppOs_LockMotion();
    PrintResult_t res = RasterEngine_FinishInput(job_id);
    AppOs_UnlockMotion();
    return res;
}

void Motion_ClearAim(void)
{
    AppOs_LockMotion();
    if (s_mgr.aim_active != 0U)
    {
        s_mgr.aim_active   = 0U;
        s_mgr.aim_permille = 0U;
        HookNotifyUrgent();
    }
    AppOs_UnlockMotion();
}

void Motion_TouchAimActivity(uint32_t now)
{
    AppOs_LockMotion();
    if (s_mgr.aim_active != 0U)
    {
        s_mgr.aim_last_act_ms = now;
    }
    AppOs_UnlockMotion();
}

void Motion_UpdateTemperature(int16_t temp_deci_c, uint8_t valid, uint32_t now)
{
    if (valid == 0U)
    {
        return;
    }
    AppOs_LockMotion();
    s_mgr.last_temp_deci_c = temp_deci_c;
    if (temp_deci_c > OVER_TEMP_TRIP_DECI_C)
    {
        uint8_t first_trip = (s_mgr.over_temp_latched == 0U) ? 1U : 0U;
        s_mgr.over_temp_latched = 1U;
        CancelAimLocked(1U);
        HookLaserOff();
        HookSetFan(1U);
        if (PrintControl_IsActive() != 0U)
        {
            PrintControl_NotifyFault(PRINT_FAULT_OVER_TEMP, "OVER_TEMP");
        }
        if (RasterEngine_IsActive() != 0U)
        {
            RasterEngine_NotifyFault(PRINT_FAULT_OVER_TEMP, "OVER_TEMP");
        }
        if ((first_trip != 0U) || ((uint32_t)(now - s_mgr.last_ot_evt_ms) >= 5000UL))
        {
            s_mgr.last_ot_evt_ms = now;
            int32_t abs_t = (temp_deci_c < 0) ? -(int32_t)temp_deci_c : (int32_t)temp_deci_c;
            char detail[24];
            (void)snprintf(detail, sizeof(detail), "C=%s%ld.%ld",
                           (temp_deci_c < 0) ? "-" : "",
                           (long)(abs_t / 10), (long)(abs_t % 10));
            HookNotifyEvent("OVER_TEMP", detail);
            HookNotifyUrgent();
        }
    }
    else if ((s_mgr.over_temp_latched != 0U) && (temp_deci_c <= OVER_TEMP_CLEAR_DECI_C))
    {
        s_mgr.over_temp_latched = 0U;
        HookNotifyUrgent();
    }
    AppOs_UnlockMotion();
}

uint8_t Motion_IsOverTemp(void)
{
    AppOs_LockMotion();
    uint8_t ot = s_mgr.over_temp_latched;
    AppOs_UnlockMotion();
    return ot;
}

/* ======================== 内部电机使能与急停 ======================== */

static void SetAllEnable(uint8_t enable)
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
        Homing_Abort(0U, NULL);
        MotionTraj_GotoForceIdle();
        ResetHoldMotionState(1U);
        ZAxis_AbortAll(now, 0U, NULL);
        s_mgr.home_xyz_stage = 0U;
        CoreXYKin_ClearPendingReanchor();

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
}

static void ToggleAllEnable(void)
{
    if ((s_mgr.all_enabled != 0U) || (Emm42Motor_IsAnyEnabled() != 0U))
    {
        SetAllEnable(0U);
    }
    else
    {
        SetAllEnable(1U);
    }
}
