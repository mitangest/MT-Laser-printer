/**
  ******************************************************************************
  * @file    z_axis_ctrl.c
  * @brief   电机 3（Z 轴 12 mm/圈）100Hz 角度环、向上 Emm42 0x9A 碰撞回零与精准毫米定位实现
  ******************************************************************************
  */

#include "z_axis_ctrl.h"
#include "app_config.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_motor.h"
#include "emm42_proto.h"
#include <math.h>
#include <stdio.h>
#include <string.h>

#define Z_GOTO_CLEAR_GAP_MS         10U     /* 0x0A 清零与首帧 0xFD 之间留足 10 ms 隔离，防驱动丢帧 */
#define Z_GOTO_ACK_TIMEOUT_MS       60U     /* 0xFD 受理应答 (0x02) 超时重试门限 */
#define Z_GOTO_MAX_RETRIES          3U      /* 0xFD 丢帧或条件未满足时最大重试次数 */

typedef enum
{
    Z_PH_IDLE = 0U,
    /* 向上碰撞回零（Emm42 内置 0x9A 模式 2：粗触顶 -> 微退 -> 慢速二次轻触精校 -> 释放设零 -> 自动停靠 -1.0 mm 待机防过流位） */
    Z_PH_HOME_CFG_WAIT,
    Z_PH_HOME_WAIT,
    Z_PH_HOME_SETTLE,
    Z_PH_HOME_RETOUCH_BACKOFF,
    Z_PH_HOME_RETOUCH_SETTLE,
    Z_PH_HOME_BACKOFF,
    Z_PH_HOME_FINAL_SETTLE,
    Z_PH_HOME_PARK,
    Z_PH_HOME_PARK_SETTLE,
    /* 精准毫米绝对定位（单次曲线 0xFD + 0x02 应答确认重试 + 稳态窗） */
    Z_PH_GOTO,
    Z_PH_GOTO_SETTLE
} ZPhase_t;

typedef struct
{
    ZAxisHooks_t     hooks;
    ZCurrentConfig_t cfg;

    /* 远程按住升降状态（含软启动斜坡与 25 ms 前瞻收口） */
    ZHoldDir_t hold_dir;
    ZHoldDir_t rem_dir;
    uint32_t   rem_expire_ms;
    uint16_t   rem_rpm;
    uint8_t    sent_any_step;
    uint32_t   last_step_tick;
    uint32_t   last_dt_ms;
    float      last_dturns;
    float      hold_ramp_rpm;
    float      hold_lead_dturns;
    uint16_t   last_cmd_rpm;

    /* Z 轴位置与标定状态（12.0 mm / 圈） */
    float      cur_turns;
    float      anchor_turns;
    int32_t    last_cmd_abs_p;
    uint32_t   reanchor_after_stop_ms;
    uint8_t    z_homed_ok;
    ZHoldDir_t limit_block_dir;

    /* 周期相电流轮询节拍与 5 ms 中点调度时间戳 */
    uint32_t   last_cur_poll_ms;
    uint32_t   last_update_tick_ms;
    uint32_t   last_motion_tx_ms;
    uint8_t    has_motion_tx;

    /* 向上回零与 Z_GOTO 共享状态机上下文（单次长目标 0xFD + 曲线加减速） */
    ZPhase_t   phase;
    uint32_t   op_start_ms;
    uint32_t   phase_start_ms;
    uint32_t   last_poll_ms;
    uint8_t    poll_toggle;
    uint16_t   peak_ma;
    uint8_t    stage_cmd_sent;
    uint32_t   stage_cmd_ms;
    uint32_t   stage_expected_ms;
    float      stage_start_turns;
    float      stage_target_mm;
    float      traveled_mm;

    /* 0x9A 多触回零追踪 */
    uint32_t   base_cmd_seq;
    uint32_t   last_org_seq;
    uint32_t   last_org_rx_ms;
    uint16_t   org_rx_cnt;
    uint8_t    seen_homing_busy;
    uint8_t    home_round;
    uint32_t   home_seek_start_ms;
    uint32_t   home_last_seek_ms;

    /* Z_GOTO 精准毫米定位与 0xFD 应答确认重试状态 */
    float      goto_target_turns;
    uint16_t   goto_rpm;
    int8_t     goto_dir_sign;
    uint32_t   goto_ack_seq;
    uint8_t    goto_acked;
    uint8_t    goto_retries;
} ZAxisCtx_t;

static ZAxisCtx_t s_z;

/* 防无符号下溢的经过时间计算：即使跨任务获锁带来陈旧 now < start，也安全返回 0 而非 ~4.29e9 ms */
static uint32_t ElapsedMs(uint32_t now, uint32_t start)
{
    int32_t diff = (int32_t)(now - start);
    return (diff > 0) ? (uint32_t)diff : 0UL;
}

static uint32_t MonotonicNow(uint32_t base_now)
{
    uint32_t t = HAL_GetTick();
    return ((int32_t)(t - base_now) > 0) ? t : base_now;
}

static void NotifyUrgent(void)
{
    if (s_z.hooks.notify_urgent != NULL)
    {
        s_z.hooks.notify_urgent();
    }
}

static void NotifyEvent(const char *code, const char *detail)
{
    if (s_z.hooks.notify_event != NULL)
    {
        s_z.hooks.notify_event(code, detail);
    }
}

static void LoadDefaultConfig(ZCurrentConfig_t *cfg)
{
    cfg->home_rpm         = Z_HOME_DEFAULT_RPM;
    cfg->home_sl_rpm      = Z_HOME_DEFAULT_SL_RPM;
    cfg->home_sl_ma       = Z_HOME_DEFAULT_SL_MA;
    cfg->home_sl_ms       = Z_HOME_DEFAULT_SL_MS;
    cfg->home_timeout_ms  = Z_HOME_DEFAULT_TIMEOUT_MS;
    cfg->home_backoff_mm  = Z_HOME_DEFAULT_BACKOFF_MM;

    cfg->probe_rpm        = Z_PROBE_DEFAULT_RPM;
    cfg->probe_ma         = Z_PROBE_DEFAULT_MA;
    cfg->probe_ms         = Z_PROBE_DEFAULT_MS;
    cfg->probe_max_mm     = Z_PROBE_DEFAULT_MAX_MM;
    cfg->probe_retract_mm = Z_PROBE_DEFAULT_RETRACT_MM;
}

static void EnsureEnabledAndAnchored(void)
{
    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if (st != NULL)
    {
        if (st->stall_protect_flag != 0U)
        {
            (void)Emm42Motor_ClearStall(MOTOR_3);
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            HAL_Delay(3U);
        }
        if (st->enabled == 0U)
        {
            ZAxis_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            HAL_Delay(2U);
            (void)Emm42Motor_EnableDirect(MOTOR_3, 1U);
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            HAL_Delay(12U);
        }
    }
}

static uint8_t IsHomePhase(ZPhase_t ph)
{
    return ((ph >= Z_PH_HOME_CFG_WAIT) && (ph <= Z_PH_HOME_PARK_SETTLE)) ? 1U : 0U;
}

static uint8_t IsGotoPhase(ZPhase_t ph)
{
    return ((ph == Z_PH_GOTO) || (ph == Z_PH_GOTO_SETTLE)) ? 1U : 0U;
}

static float CalcZAccelCruiseDistMM(float elapsed_ms, uint16_t rpm, uint8_t acc)
{
    if ((elapsed_ms <= 0.0f) || (rpm == 0U))
    {
        return 0.0f;
    }
    float v_mm_ms = ((float)rpm * Z_LEAD_MM_PER_REV) / 60000.0f;
    if (acc == 0U)
    {
        return v_mm_ms * elapsed_ms;
    }
    float t_acc_ms = (float)(256U - (uint32_t)acc) * 0.05f * (float)rpm;
    if (elapsed_ms <= t_acc_ms)
    {
        return 0.5f * (v_mm_ms / t_acc_ms) * elapsed_ms * elapsed_ms;
    }
    return (0.5f * v_mm_ms * t_acc_ms) + (v_mm_ms * (elapsed_ms - t_acc_ms));
}

static uint32_t CalcZCurveMoveTimeMs(float dist_mm, uint16_t rpm, uint8_t acc)
{
    if ((dist_mm <= 0.0f) || (rpm == 0U))
    {
        return 0U;
    }
    float v_mm_ms = ((float)rpm * Z_LEAD_MM_PER_REV) / 60000.0f;
    float total_ms;
    if (acc == 0U)
    {
        total_ms = dist_mm / v_mm_ms;
    }
    else
    {
        float t_acc_ms = (float)(256U - (uint32_t)acc) * 0.05f * (float)rpm;
        if (dist_mm >= (v_mm_ms * t_acc_ms))
        {
            total_ms = (dist_mm / v_mm_ms) + t_acc_ms;
        }
        else
        {
            total_ms = 2.0f * sqrtf((dist_mm * t_acc_ms) / v_mm_ms);
        }
    }
    return (uint32_t)(total_ms + 0.5f);
}

/* 向驱动器发出指定绝对圈数目标的 0xFD 指令（不修改 s_z.cur_turns，供前瞻与单次长目标复用） */
static HAL_StatusTypeDef MoveToAbsTargetTurns(float target_turns, uint16_t z_rpm, uint8_t acc,
                                              uint8_t force_send, uint32_t now)
{
    if (z_rpm < 6U) z_rpm = 6U;
    if (z_rpm > Z_HOLD_MAX_RPM) z_rpm = Z_HOLD_MAX_RPM;

    /* 终极硬件发送兜底：已回零校准后，任意 0xFD 目标脉冲严格钳位在 [Z_MIN_LIMIT_TURNS (-56.0 mm), 0.0 mm] */
    if (s_z.z_homed_ok != 0U)
    {
        if (target_turns > 0.0f) target_turns = 0.0f;
        if (target_turns < Z_MIN_LIMIT_TURNS) target_turns = Z_MIN_LIMIT_TURNS;
    }

    uint32_t ppr3   = Emm42Motor_GetPulsesPerRev(MOTOR_3);
    float rel_turns = target_turns - s_z.anchor_turns;
    if (fabsf(rel_turns) > 50000.0f)
    {
        /* 极长连续单向旋转保护：超过 5 万圈自动重锚定防 32 位脉冲溢出 */
        ZAxis_SyncZeroAnchorHere();
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(2U);
        rel_turns = target_turns - s_z.anchor_turns;
    }

    int32_t target_p3 = CoreXYKin_RoundToInt32(rel_turns * (float)ppr3);
    int32_t dp3       = target_p3 - s_z.last_cmd_abs_p;
    if ((force_send == 0U) && (dp3 == 0))
    {
        return HAL_OK;
    }

    uint8_t  dir3 = (target_p3 > 0) ? 1U : 0U;
    uint32_t mag3 = (target_p3 >= 0) ? (uint32_t)target_p3 : (uint32_t)(-target_p3);

    HAL_StatusTypeDef ret = Emm42Motor_MovePulses(MOTOR_3, dir3, z_rpm, acc, mag3, 1U);
    if (ret == HAL_OK)
    {
        s_z.last_cmd_abs_p    = target_p3;
        s_z.last_motion_tx_ms = now;
        s_z.has_motion_tx     = 1U;
    }
    return ret;
}

static uint8_t StepManualHold(uint32_t dt_ms, uint8_t use_lookahead, uint32_t now)
{
    if (s_z.hold_dir == Z_HOLD_NONE)
    {
        return 0U;
    }

    uint16_t target_rpm = s_z.rem_rpm;
    if (target_rpm < 8U) target_rpm = 8U;
    if (target_rpm > Z_HOLD_MAX_RPM) target_rpm = Z_HOLD_MAX_RPM;

    if ((s_z.hold_dir == Z_HOLD_UP) && (s_z.z_homed_ok != 0U))
    {
        /* 已校准顶部原点保护：严禁超过 Z=0.0 mm（向上越界） */
        float rem_mm = -s_z.cur_turns * Z_LEAD_MM_PER_REV;
        if (rem_mm <= 0.005f)
        {
            s_z.cur_turns        = 0.0f;
            (void)MoveToAbsTargetTurns(0.0f, Z_ORIGIN_SLOW_MIN_RPM, 0U, 0U, now);
            s_z.hold_dir         = Z_HOLD_NONE;
            s_z.rem_dir          = Z_HOLD_NONE;
            s_z.last_dt_ms       = 0U;
            s_z.last_dturns      = 0.0f;
            s_z.hold_lead_dturns = 0.0f;
            s_z.hold_ramp_rpm    = 0.0f;
            s_z.limit_block_dir  = Z_HOLD_UP;
            NotifyEvent("SOFT_LIMIT", "Z_ORIGIN");
            NotifyUrgent();
            return 0U;
        }
        if (rem_mm < Z_ORIGIN_SLOW_ZONE_MM)
        {
            uint16_t lim_rpm = target_rpm;
            if (rem_mm <= 0.5f)
            {
                lim_rpm = Z_ORIGIN_SLOW_MIN_RPM;
            }
            else if (target_rpm > Z_ORIGIN_SLOW_MIN_RPM)
            {
                float ratio = (rem_mm - 0.5f) / (Z_ORIGIN_SLOW_ZONE_MM - 0.5f);
                lim_rpm = (uint16_t)((float)Z_ORIGIN_SLOW_MIN_RPM +
                                     ratio * (float)(target_rpm - Z_ORIGIN_SLOW_MIN_RPM) + 0.5f);
            }
            if (lim_rpm < target_rpm) target_rpm = lim_rpm;
        }
    }
    else if ((s_z.hold_dir == Z_HOLD_DOWN) && (s_z.z_homed_ok != 0U))
    {
        /* 已校准底板下限保护：回零后 Z 轴到底板最大距离 56.0 mm，严禁低于 Z=-56.0 mm */
        float rem_mm = (s_z.cur_turns - Z_MIN_LIMIT_TURNS) * Z_LEAD_MM_PER_REV;
        if (rem_mm <= 0.005f)
        {
            s_z.cur_turns        = Z_MIN_LIMIT_TURNS;
            (void)MoveToAbsTargetTurns(Z_MIN_LIMIT_TURNS, Z_ORIGIN_SLOW_MIN_RPM, 0U, 0U, now);
            s_z.hold_dir         = Z_HOLD_NONE;
            s_z.rem_dir          = Z_HOLD_NONE;
            s_z.last_dt_ms       = 0U;
            s_z.last_dturns      = 0.0f;
            s_z.hold_lead_dturns = 0.0f;
            s_z.hold_ramp_rpm    = 0.0f;
            s_z.limit_block_dir  = Z_HOLD_DOWN;
            NotifyEvent("SOFT_LIMIT", "Z_MIN");
            NotifyUrgent();
            return 0U;
        }
        if (rem_mm < Z_ORIGIN_SLOW_ZONE_MM)
        {
            uint16_t lim_rpm = target_rpm;
            if (rem_mm <= 0.5f)
            {
                lim_rpm = Z_ORIGIN_SLOW_MIN_RPM;
            }
            else if (target_rpm > Z_ORIGIN_SLOW_MIN_RPM)
            {
                float ratio = (rem_mm - 0.5f) / (Z_ORIGIN_SLOW_ZONE_MM - 0.5f);
                lim_rpm = (uint16_t)((float)Z_ORIGIN_SLOW_MIN_RPM +
                                     ratio * (float)(target_rpm - Z_ORIGIN_SLOW_MIN_RPM) + 0.5f);
            }
            if (lim_rpm < target_rpm) target_rpm = lim_rpm;
        }
    }

    /* 软件软启动斜坡：从 HOLD_RAMP_START_RPM (12 RPM) 按 0.6 RPM/ms 平滑爬坡至目标转速 */
    if (s_z.sent_any_step == 0U)
    {
        s_z.hold_ramp_rpm = ((float)target_rpm < HOLD_RAMP_START_RPM)
                                ? (float)target_rpm
                                : HOLD_RAMP_START_RPM;
    }
    else if (s_z.hold_ramp_rpm < (float)target_rpm)
    {
        s_z.hold_ramp_rpm += HOLD_RAMP_RATE_RPM_PER_MS * (float)dt_ms;
        if (s_z.hold_ramp_rpm > (float)target_rpm)
        {
            s_z.hold_ramp_rpm = (float)target_rpm;
        }
    }
    else
    {
        s_z.hold_ramp_rpm = (float)target_rpm;
    }

    uint16_t cur_rpm = (uint16_t)(s_z.hold_ramp_rpm + 0.5f);
    if (cur_rpm < 8U) cur_rpm = 8U;
    if (cur_rpm > target_rpm) cur_rpm = target_rpm;

    float sign    = (s_z.hold_dir == Z_HOLD_UP) ? 1.0f : -1.0f;
    float d_turns = sign * (((float)cur_rpm * (float)dt_ms) / 60000.0f);
    uint8_t hit_top    = 0U;
    uint8_t hit_bottom = 0U;
    if ((s_z.hold_dir == Z_HOLD_UP) && (s_z.z_homed_ok != 0U) && ((s_z.cur_turns + d_turns) >= 0.0f))
    {
        d_turns = -s_z.cur_turns;
        hit_top = 1U;
    }
    else if ((s_z.hold_dir == Z_HOLD_DOWN) && (s_z.z_homed_ok != 0U) &&
             ((s_z.cur_turns + d_turns) <= Z_MIN_LIMIT_TURNS))
    {
        d_turns    = Z_MIN_LIMIT_TURNS - s_z.cur_turns;
        hit_bottom = 1U;
    }

    float prev_turns = s_z.cur_turns;
    s_z.cur_turns   += d_turns;

    /* 25 ms 连续前瞻缓冲：驱动目标超前当前规划位置，严格钳位在 [Z=-56.0 mm, Z=0.0 mm] 安全区间内 */
    float look_turns = s_z.cur_turns;
    if ((use_lookahead != 0U) && (hit_top == 0U) && (hit_bottom == 0U))
    {
        float lead_turns = sign * (((float)cur_rpm * (float)MOTION_LOOKAHEAD_MS) / 60000.0f);
        look_turns       = s_z.cur_turns + lead_turns;
        if (s_z.z_homed_ok != 0U)
        {
            if (look_turns > 0.0f) look_turns = 0.0f;
            if (look_turns < Z_MIN_LIMIT_TURNS) look_turns = Z_MIN_LIMIT_TURNS;
        }
    }

    /* 精确转速匹配（移除 1.12x+2 暴力超速） */
    uint8_t force_tx = ((use_lookahead == 0U) || (hit_top != 0U) || (hit_bottom != 0U)) ? 1U : 0U;
    if (MoveToAbsTargetTurns(look_turns, cur_rpm, 0U, force_tx, now) == HAL_OK)
    {
        s_z.sent_any_step    = 1U;
        s_z.last_dt_ms       = dt_ms;
        s_z.last_dturns      = d_turns;
        s_z.hold_lead_dturns = look_turns - s_z.cur_turns;
        s_z.last_cmd_rpm     = cur_rpm;

        if ((hit_top != 0U) || (hit_bottom != 0U))
        {
            s_z.cur_turns        = (hit_top != 0U) ? 0.0f : Z_MIN_LIMIT_TURNS;
            s_z.hold_dir         = Z_HOLD_NONE;
            s_z.rem_dir          = Z_HOLD_NONE;
            s_z.last_dt_ms       = 0U;
            s_z.last_dturns      = 0.0f;
            s_z.hold_lead_dturns = 0.0f;
            s_z.hold_ramp_rpm    = 0.0f;
            s_z.limit_block_dir  = (hit_top != 0U) ? Z_HOLD_UP : Z_HOLD_DOWN;
            NotifyEvent("SOFT_LIMIT", (hit_top != 0U) ? "Z_ORIGIN" : "Z_MIN");
            NotifyUrgent();
        }
        return 1U;
    }

    s_z.cur_turns = prev_turns;
    return 0U;
}

static void StopHomingDriverNow(uint32_t now)
{
    /* 先等待前序帧发完并留 2 ms IDLE 间隙，避免 0x9C 因 TX 忙被丢弃或与前帧粘包；
     * 再发 0x9C 退出驱动内置回零，冲刷 4 字节并留足 3 ms IDLE 间隙（>34 字节时间），
     * 最后发 0xFE 立即刹停，彻底杜绝 UART5 上 0x9C+0xFE 粘包被驱动整帧丢弃 */
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    HAL_Delay(2U);
    (void)Emm42Motor_InterruptOrigin(MOTOR_3);
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    HAL_Delay(3U);
    (void)Emm42Motor_EmergencyStop(MOTOR_3);
    (void)now;
    ZAxis_ScheduleReanchor(HAL_GetTick());
}

static void FailHome(const char *reason)
{
    StopHomingDriverNow(HAL_GetTick());
    s_z.phase          = Z_PH_IDLE;
    s_z.stage_cmd_sent = 0U;
    NotifyEvent("Z_HOME_FAIL", reason);
    NotifyUrgent();
}

static void FailGoto(const char *reason)
{
    (void)Emm42Motor_EmergencyStop(MOTOR_3);
    ZAxis_ScheduleReanchor(HAL_GetTick());
    /* 0xFD 未获驱动器受理时绝不伪造已到达目标，恢复起步前坐标 */
    if (s_z.goto_acked == 0U)
    {
        s_z.cur_turns = s_z.stage_start_turns;
    }
    s_z.phase          = Z_PH_IDLE;
    s_z.stage_cmd_sent = 0U;
    s_z.goto_acked     = 0U;
    NotifyEvent("Z_GOTO_FAIL", (reason != NULL) ? reason : "FAIL");
    NotifyUrgent();
}

static uint16_t GetHomeRoundRpm(uint8_t round)
{
    if (round >= 2U)
    {
        return (s_z.cfg.home_rpm < Z_HOME_FINE_RPM) ? s_z.cfg.home_rpm : Z_HOME_FINE_RPM;
    }
    return s_z.cfg.home_rpm;
}

static uint16_t GetHomeRoundSlMs(uint8_t round)
{
    if (round >= 2U)
    {
        return (s_z.cfg.home_sl_ms < Z_HOME_FINE_MAX_MS) ? s_z.cfg.home_sl_ms : Z_HOME_FINE_MAX_MS;
    }
    return s_z.cfg.home_sl_ms;
}

static void CompleteHome(void)
{
    s_z.z_homed_ok = 1U;
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    s_z.phase = Z_PH_IDLE;

    float z_mm = s_z.cur_turns * Z_LEAD_MM_PER_REV;
    char detail[56];
    (void)snprintf(detail, sizeof(detail), "Z=%.1f,MA=%u,N=%u",
                   (double)z_mm, (unsigned)s_z.peak_ma, (unsigned)s_z.home_round);
    NotifyEvent("Z_HOME_DONE", detail);
    NotifyUrgent();
}

static void BeginHomePark(uint32_t now)
{
    /* 在回退释放位精准建立 Z=0.0 mm 原点与编码器锚定（保持 -56.0 mm 空底板标定零偏移） */
    s_z.cur_turns  = 0.0f;
    s_z.z_homed_ok = 1U;
    ZAxis_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    now = MonotonicNow(now);

    if (Z_IDLE_PARK_MM < -0.05f)
    {
        float park_dist_mm    = -Z_IDLE_PARK_MM;
        s_z.phase             = Z_PH_HOME_PARK;
        s_z.phase_start_ms    = now;
        s_z.stage_cmd_sent    = 0U;
        s_z.stage_start_turns = 0.0f;
        s_z.stage_target_mm   = park_dist_mm;
        s_z.stage_expected_ms = CalcZCurveMoveTimeMs(park_dist_mm, Z_HOME_PARK_RPM, HOME_CURVE_ACC);
        if (s_z.stage_expected_ms < 10U)
        {
            s_z.stage_expected_ms = 10U;
        }
        s_z.traveled_mm = 0.0f;
    }
    else
    {
        CompleteHome();
    }
}

static void UpdateHomeStateMachine(uint32_t now)
{
    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if (st == NULL)
    {
        FailHome("NO_MOTOR");
        return;
    }

    if (ElapsedMs(now, s_z.op_start_ms) >= ((s_z.cfg.home_timeout_ms * 2UL) + 4000UL))
    {
        FailHome("TIMEOUT");
        return;
    }

    switch (s_z.phase)
    {
    case Z_PH_HOME_CFG_WAIT:
    {
        if (st->origin_cmd_seq != s_z.base_cmd_seq)
        {
            if ((st->origin_cmd_code == EMM_CMD_MODIFY_ORIGIN_CFG) &&
                (st->origin_cmd_status != EMM_STATUS_OK))
            {
                FailHome("CFG_REJECTED");
                return;
            }
        }
        /* 等待 0x4C 参数落位后（确认收到 OK 或宽限 40 ms）立即触发 0x9A 模式 2 碰撞回零 */
        uint8_t cfg_acked = ((st->origin_cmd_seq != s_z.base_cmd_seq) &&
                             (st->origin_cmd_code == EMM_CMD_MODIFY_ORIGIN_CFG) &&
                             (st->origin_cmd_status == EMM_STATUS_OK)) ? 1U : 0U;
        if ((cfg_acked != 0U) || (ElapsedMs(now, s_z.phase_start_ms) >= 40U))
        {
            s_z.base_cmd_seq       = st->origin_cmd_seq;
            s_z.last_org_seq       = st->origin_flags_seq;
            s_z.last_org_rx_ms     = now;
            s_z.org_rx_cnt         = 0U;
            s_z.seen_homing_busy   = 0U;
            s_z.poll_toggle        = 0U;
            s_z.last_poll_ms       = now;
            s_z.phase_start_ms     = now;
            s_z.home_seek_start_ms = now;
            if (Emm42Motor_TriggerOrigin(MOTOR_3, EMM_ORIGIN_MODE_SENLESS, 0U) != HAL_OK)
            {
                FailHome("TX_ERR");
                return;
            }
            s_z.phase = Z_PH_HOME_WAIT;
            NotifyUrgent();
        }
        return;
    }

    case Z_PH_HOME_WAIT:
    {
        if ((st->origin_cmd_seq != s_z.base_cmd_seq) &&
            (st->origin_cmd_code == EMM_CMD_TRIGGER_ORIGIN) &&
            (st->origin_cmd_status != EMM_STATUS_OK))
        {
            FailHome("COND_ERR");
            return;
        }

        if ((st->phase_current_valid != 0U) &&
            (ElapsedMs(now, st->phase_current_tick) <= Z_CUR_STALE_MS) &&
            (st->phase_current_ma > s_z.peak_ma))
        {
            s_z.peak_ma = st->phase_current_ma;
        }

        if (st->origin_flags_seq != s_z.last_org_seq)
        {
            s_z.last_org_seq   = st->origin_flags_seq;
            s_z.last_org_rx_ms = now;
            s_z.org_rx_cnt++;

            if ((st->origin_flags & EMM_ORIGIN_FLAG_FAILED) != 0U)
            {
                FailHome("DRV_FAIL");
                return;
            }
            if ((st->origin_flags & EMM_ORIGIN_FLAG_HOMING) != 0U)
            {
                s_z.seen_homing_busy = 1U;
            }
            else if ((s_z.seen_homing_busy != 0U) ||
                     ((ElapsedMs(now, s_z.phase_start_ms) >= Z_HOME_START_GRACE_MS) &&
                      (s_z.org_rx_cnt >= 2U)))
            {
                s_z.home_last_seek_ms = ElapsedMs(now, s_z.home_seek_start_ms);
                s_z.phase             = Z_PH_HOME_SETTLE;
                s_z.phase_start_ms    = now;
                NotifyUrgent();
                return;
            }
        }
        else if (ElapsedMs(now, s_z.last_org_rx_ms) >= Z_HOME_OFFLINE_MS)
        {
            FailHome("OFFLINE");
            return;
        }

        /* 每 40 ms 交替轮询 0x3B 回零标志与 0x27 实时相电流，确保帧间充分串口空闲间隔 */
        if ((ElapsedMs(now, s_z.last_poll_ms) >= Z_HOME_POLL_MS) &&
            (BspUart_IsTxReady(BSP_UART_M3) != 0U))
        {
            s_z.last_poll_ms = now;
            if (s_z.poll_toggle == 0U)
            {
                (void)Emm42Motor_ReadOriginFlags(MOTOR_3);
            }
            else
            {
                (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
            }
            s_z.poll_toggle ^= 1U;
        }
        return;
    }

    case Z_PH_HOME_SETTLE:
        if (ElapsedMs(now, s_z.phase_start_ms) >= Z_HOME_SETTLE_MS)
        {
            s_z.cur_turns = 0.0f;
            ZAxis_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            now = MonotonicNow(now);

            /* 粗触顶后必须下退 3.0 mm 进行慢速二次轻触精校；
             * 若二次触顶耗时远超预期（说明首触半空卡滞误触），自动再补测 1 轮确认真顶零 */
            uint8_t need_retouch = 0U;
            if (s_z.home_round < 2U)
            {
                need_retouch = 1U;
            }
            else if (s_z.home_round < Z_HOME_MAX_TOUCHES)
            {
                uint16_t fine_rpm = GetHomeRoundRpm(s_z.home_round);
                float v_mm_ms     = ((float)fine_rpm * Z_LEAD_MM_PER_REV) / 60000.0f;
                uint32_t exp_ms   = (v_mm_ms > 1e-5f) ? (uint32_t)((Z_HOME_RETOUCH_MM / v_mm_ms) + 0.5f) : 1500U;
                if (s_z.home_last_seek_ms > (exp_ms + Z_HOME_RETOUCH_EXCESS_MS))
                {
                    need_retouch = 1U;
                }
            }

            if (need_retouch != 0U)
            {
                s_z.phase             = Z_PH_HOME_RETOUCH_BACKOFF;
                s_z.phase_start_ms    = now;
                s_z.stage_cmd_sent    = 0U;
                s_z.stage_start_turns = 0.0f;
                s_z.stage_target_mm   = Z_HOME_RETOUCH_MM;
                s_z.stage_expected_ms = CalcZCurveMoveTimeMs(Z_HOME_RETOUCH_MM,
                                                             Z_HOME_BACKOFF_RPM,
                                                             HOME_CURVE_ACC);
                s_z.traveled_mm       = 0.0f;
            }
            else if (s_z.cfg.home_backoff_mm > 0.05f)
            {
                s_z.phase             = Z_PH_HOME_BACKOFF;
                s_z.phase_start_ms    = now;
                s_z.stage_cmd_sent    = 0U;
                s_z.stage_start_turns = 0.0f;
                s_z.stage_target_mm   = s_z.cfg.home_backoff_mm;
                s_z.stage_expected_ms = CalcZCurveMoveTimeMs(s_z.cfg.home_backoff_mm,
                                                             Z_HOME_BACKOFF_RPM,
                                                             HOME_CURVE_ACC);
                s_z.traveled_mm       = 0.0f;
            }
            else
            {
                BeginHomePark(now);
            }
        }
        return;

    case Z_PH_HOME_RETOUCH_BACKOFF:
    {
        if (s_z.stage_cmd_sent == 0U)
        {
            if (ElapsedMs(now, s_z.phase_start_ms) >= Z_GOTO_CLEAR_GAP_MS)
            {
                float target_turns = -(s_z.stage_target_mm / Z_LEAD_MM_PER_REV);
                if (MoveToAbsTargetTurns(target_turns, Z_HOME_BACKOFF_RPM, HOME_CURVE_ACC, 1U, now) == HAL_OK)
                {
                    s_z.stage_cmd_sent = 1U;
                    s_z.stage_cmd_ms   = now;
                }
            }
            return;
        }
        float elapsed_ms = (float)ElapsedMs(now, s_z.stage_cmd_ms);
        float traveled   = CalcZAccelCruiseDistMM(elapsed_ms, Z_HOME_BACKOFF_RPM, HOME_CURVE_ACC);
        if (traveled > s_z.stage_target_mm)
        {
            traveled = s_z.stage_target_mm;
        }
        s_z.traveled_mm = traveled;
        s_z.cur_turns   = s_z.stage_start_turns - (traveled / Z_LEAD_MM_PER_REV);

        if (ElapsedMs(now, s_z.stage_cmd_ms) >= s_z.stage_expected_ms)
        {
            s_z.cur_turns      = s_z.stage_start_turns - (s_z.stage_target_mm / Z_LEAD_MM_PER_REV);
            s_z.stage_cmd_sent = 0U;
            s_z.phase          = Z_PH_HOME_RETOUCH_SETTLE;
            s_z.phase_start_ms = now;
        }
        return;
    }

    case Z_PH_HOME_RETOUCH_SETTLE:
        if (ElapsedMs(now, s_z.phase_start_ms) >= Z_HOME_SETTLE_MS)
        {
            s_z.home_round++;
            uint16_t fine_rpm = GetHomeRoundRpm(s_z.home_round);
            uint16_t fine_ms  = GetHomeRoundSlMs(s_z.home_round);
            s_z.base_cmd_seq   = st->origin_cmd_seq;
            s_z.phase_start_ms = now;
            if (Emm42Motor_ModifyOriginConfig(MOTOR_3, 0U, EMM_ORIGIN_MODE_SENLESS, 1U,
                                              fine_rpm, s_z.cfg.home_timeout_ms,
                                              s_z.cfg.home_sl_rpm, s_z.cfg.home_sl_ma,
                                              fine_ms, 0U) != HAL_OK)
            {
                FailHome("TX_ERR");
                return;
            }
            s_z.phase = Z_PH_HOME_CFG_WAIT;
            NotifyUrgent();
        }
        return;

    case Z_PH_HOME_BACKOFF:
    {
        if (s_z.stage_cmd_sent == 0U)
        {
            if (ElapsedMs(now, s_z.phase_start_ms) >= Z_GOTO_CLEAR_GAP_MS)
            {
                float target_turns = -(s_z.stage_target_mm / Z_LEAD_MM_PER_REV);
                if (MoveToAbsTargetTurns(target_turns, Z_HOME_BACKOFF_RPM, HOME_CURVE_ACC, 1U, now) == HAL_OK)
                {
                    s_z.stage_cmd_sent = 1U;
                    s_z.stage_cmd_ms   = now;
                }
            }
            return;
        }
        float elapsed_ms = (float)ElapsedMs(now, s_z.stage_cmd_ms);
        float traveled   = CalcZAccelCruiseDistMM(elapsed_ms, Z_HOME_BACKOFF_RPM, HOME_CURVE_ACC);
        if (traveled > s_z.stage_target_mm)
        {
            traveled = s_z.stage_target_mm;
        }
        s_z.traveled_mm = traveled;
        s_z.cur_turns   = s_z.stage_start_turns - (traveled / Z_LEAD_MM_PER_REV);

        if (ElapsedMs(now, s_z.stage_cmd_ms) >= s_z.stage_expected_ms)
        {
            s_z.cur_turns      = s_z.stage_start_turns - (s_z.stage_target_mm / Z_LEAD_MM_PER_REV);
            s_z.stage_cmd_sent = 0U;
            s_z.phase          = Z_PH_HOME_FINAL_SETTLE;
            s_z.phase_start_ms = now;
        }
        return;
    }

    case Z_PH_HOME_FINAL_SETTLE:
        if (ElapsedMs(now, s_z.phase_start_ms) >= Z_HOME_SETTLE_MS)
        {
            BeginHomePark(now);
        }
        return;

    case Z_PH_HOME_PARK:
    {
        if (s_z.stage_cmd_sent == 0U)
        {
            if (ElapsedMs(now, s_z.phase_start_ms) >= Z_GOTO_CLEAR_GAP_MS)
            {
                float target_turns = Z_IDLE_PARK_MM / Z_LEAD_MM_PER_REV;
                if (MoveToAbsTargetTurns(target_turns, Z_HOME_PARK_RPM, HOME_CURVE_ACC, 1U, now) == HAL_OK)
                {
                    s_z.stage_cmd_sent = 1U;
                    s_z.stage_cmd_ms   = now;
                }
            }
            return;
        }
        float elapsed_ms = (float)ElapsedMs(now, s_z.stage_cmd_ms);
        float traveled   = CalcZAccelCruiseDistMM(elapsed_ms, Z_HOME_PARK_RPM, HOME_CURVE_ACC);
        if (traveled > s_z.stage_target_mm)
        {
            traveled = s_z.stage_target_mm;
        }
        s_z.traveled_mm = traveled;
        s_z.cur_turns   = -(traveled / Z_LEAD_MM_PER_REV);

        if (ElapsedMs(now, s_z.stage_cmd_ms) >= s_z.stage_expected_ms)
        {
            s_z.cur_turns      = Z_IDLE_PARK_MM / Z_LEAD_MM_PER_REV;
            s_z.stage_cmd_sent = 0U;
            s_z.phase          = Z_PH_HOME_PARK_SETTLE;
            s_z.phase_start_ms = now;
        }
        return;
    }

    case Z_PH_HOME_PARK_SETTLE:
        if (ElapsedMs(now, s_z.phase_start_ms) >= Z_HOME_SETTLE_MS)
        {
            CompleteHome();
        }
        return;

    default:
        s_z.phase = Z_PH_IDLE;
        return;
    }
}

static void UpdateGotoStateMachine(uint32_t now)
{
    if (ElapsedMs(now, s_z.op_start_ms) >= (s_z.stage_expected_ms + 5000UL))
    {
        ZAxis_AbortAll(now, 1U, "Z_GOTO_TMO");
        return;
    }

    if (s_z.phase == Z_PH_GOTO)
    {
        const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
        if (s_z.stage_cmd_sent == 0U)
        {
            if ((ElapsedMs(now, s_z.phase_start_ms) >= Z_GOTO_CLEAR_GAP_MS) &&
                (BspUart_IsTxReady(BSP_UART_M3) != 0U))
            {
                s_z.goto_ack_seq = (st != NULL) ? st->pos_ack_seq : 0UL;
                s_z.goto_acked   = 0U;
                if (MoveToAbsTargetTurns(s_z.goto_target_turns, s_z.goto_rpm, HOME_CURVE_ACC, 1U, now) == HAL_OK)
                {
                    s_z.stage_cmd_sent = 1U;
                    s_z.stage_cmd_ms   = now;
                }
            }
            return;
        }

        /* 核验 Emm42 0xFD 受理应答（0x02），丢帧或 0xE2 自动清障重发，绝不静默假到位 */
        if ((s_z.goto_acked == 0U) && (st != NULL))
        {
            if (st->pos_ack_seq != s_z.goto_ack_seq)
            {
                if (st->pos_ack_status == EMM_STATUS_OK)
                {
                    s_z.goto_acked = 1U;
                }
                else
                {
                    if (s_z.goto_retries < Z_GOTO_MAX_RETRIES)
                    {
                        s_z.goto_retries++;
                        /* 收到 0xE2 条件未满足时强制清堵转并重新使能，避免驱动掉电重启导致状态不同步 */
                        (void)Emm42Motor_ClearStall(MOTOR_3);
                        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
                        HAL_Delay(3U);
                        (void)Emm42Motor_EnableDirect(MOTOR_3, 1U);
                        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
                        HAL_Delay(5U);
                        now = MonotonicNow(now);
                        s_z.stage_cmd_sent = 0U;
                        s_z.phase_start_ms = now;
                        return;
                    }
                    FailGoto("COND_ERR");
                    return;
                }
            }
            else if (ElapsedMs(now, s_z.stage_cmd_ms) >= Z_GOTO_ACK_TIMEOUT_MS)
            {
                if (s_z.goto_retries < Z_GOTO_MAX_RETRIES)
                {
                    s_z.goto_retries++;
                    EnsureEnabledAndAnchored();
                    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
                    now = MonotonicNow(now);
                    s_z.stage_cmd_sent = 0U;
                    s_z.phase_start_ms = now;
                    return;
                }
                FailGoto("NO_ACK");
                return;
            }
            else
            {
                return;
            }
        }

        float elapsed_ms = (float)ElapsedMs(now, s_z.stage_cmd_ms);
        float traveled   = CalcZAccelCruiseDistMM(elapsed_ms, s_z.goto_rpm, HOME_CURVE_ACC);
        if (traveled > s_z.stage_target_mm)
        {
            traveled = s_z.stage_target_mm;
        }
        s_z.cur_turns = s_z.stage_start_turns + (((float)s_z.goto_dir_sign * traveled) / Z_LEAD_MM_PER_REV);
        if (s_z.cur_turns > 0.0f) s_z.cur_turns = 0.0f;
        if (s_z.cur_turns < Z_MIN_LIMIT_TURNS) s_z.cur_turns = Z_MIN_LIMIT_TURNS;

        if (ElapsedMs(now, s_z.stage_cmd_ms) >= s_z.stage_expected_ms)
        {
            s_z.cur_turns      = s_z.goto_target_turns;
            s_z.stage_cmd_sent = 0U;
            s_z.phase          = Z_PH_GOTO_SETTLE;
            s_z.phase_start_ms = now;
        }
        return;
    }

    if (s_z.phase == Z_PH_GOTO_SETTLE)
    {
        if (ElapsedMs(now, s_z.phase_start_ms) >= 30U)
        {
            s_z.phase = Z_PH_IDLE;
            NotifyUrgent();
        }
        return;
    }

    s_z.phase = Z_PH_IDLE;
}

/* ======================== 公共生命周期与接口 ======================== */

void ZAxis_Init(const ZAxisHooks_t *hooks)
{
    memset(&s_z, 0, sizeof(s_z));
    if (hooks != NULL)
    {
        s_z.hooks = *hooks;
    }
    s_z.rem_rpm             = Z_HOLD_DEFAULT_RPM;
    s_z.last_update_tick_ms = HAL_GetTick();
    LoadDefaultConfig(&s_z.cfg);
}

HAL_StatusTypeDef ZAxis_SetRemoteHold(ZHoldDir_t dir, uint16_t rpm, uint32_t now)
{
    if (s_z.phase != Z_PH_IDLE)
    {
        return HAL_BUSY;
    }

    if ((rpm >= 8U) && (rpm <= Z_HOLD_MAX_RPM))
    {
        s_z.rem_rpm = rpm;
    }

    if (dir != Z_HOLD_NONE)
    {
        if (dir != s_z.limit_block_dir)
        {
            s_z.limit_block_dir = Z_HOLD_NONE;
        }
        s_z.rem_dir       = dir;
        s_z.rem_expire_ms = now + REM_HOLD_WATCHDOG_MS;
    }
    else
    {
        s_z.rem_dir         = Z_HOLD_NONE;
        s_z.limit_block_dir = Z_HOLD_NONE;
    }
    return HAL_OK;
}

void ZAxis_StopRemote(void)
{
    s_z.rem_dir         = Z_HOLD_NONE;
    s_z.limit_block_dir = Z_HOLD_NONE;
}

HAL_StatusTypeDef ZAxis_Zero(void)
{
    if ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE))
    {
        return HAL_BUSY;
    }

    s_z.rem_dir         = Z_HOLD_NONE;
    s_z.hold_dir        = Z_HOLD_NONE;
    s_z.cur_turns       = 0.0f;
    s_z.z_homed_ok      = 1U;
    s_z.limit_block_dir = Z_HOLD_NONE;
    ZAxis_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    HAL_Delay(3U);
    return HAL_OK;
}

void ZAxis_ClearHomed(void)
{
    s_z.z_homed_ok      = 0U;
    s_z.limit_block_dir = Z_HOLD_NONE;
}

HAL_StatusTypeDef ZAxis_StartHome(uint32_t now)
{
    if ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE))
    {
        return HAL_BUSY;
    }

    s_z.rem_dir     = Z_HOLD_NONE;
    s_z.z_homed_ok  = 0U;
    EnsureEnabledAndAnchored();

    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    s_z.base_cmd_seq       = (st != NULL) ? st->origin_cmd_seq : 0UL;
    s_z.op_start_ms        = now;
    s_z.phase_start_ms     = now;
    s_z.peak_ma            = 0U;
    s_z.home_round         = 1U;
    s_z.home_seek_start_ms = now;
    s_z.home_last_seek_ms  = 0U;

    /* 确保空闲 0x27 轮询已发送完毕并留出 IDLE 间隙，防止 0x4C 返回 HAL_BUSY */
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    if (ElapsedMs(HAL_GetTick(), s_z.last_cur_poll_ms) < 3U)
    {
        HAL_Delay(2U);
    }
    now = MonotonicNow(now);
    s_z.op_start_ms        = now;
    s_z.phase_start_ms     = now;
    s_z.home_seek_start_ms = now;

    /* 写入驱动 RAM 回零参数 (svF=0 不擦写 Flash)：第 1 轮粗触顶（向上 logical_dir=1） */
    if (Emm42Motor_ModifyOriginConfig(MOTOR_3, 0U, EMM_ORIGIN_MODE_SENLESS, 1U,
                                      GetHomeRoundRpm(1U), s_z.cfg.home_timeout_ms,
                                      s_z.cfg.home_sl_rpm, s_z.cfg.home_sl_ma,
                                      GetHomeRoundSlMs(1U), 0U) != HAL_OK)
    {
        return HAL_ERROR;
    }

    s_z.phase = Z_PH_HOME_CFG_WAIT;

    char detail[56];
    (void)snprintf(detail, sizeof(detail), "RPM=%u,MA=%u,MS=%u",
                   (unsigned)s_z.cfg.home_rpm,
                   (unsigned)s_z.cfg.home_sl_ma,
                   (unsigned)s_z.cfg.home_sl_ms);
    NotifyEvent("Z_HOME_START", detail);
    NotifyUrgent();
    return HAL_OK;
}

HAL_StatusTypeDef ZAxis_GotoMm(float z_mm, uint16_t rpm, uint32_t now)
{
    if ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE))
    {
        return HAL_BUSY;
    }
    if ((s_z.z_homed_ok == 0U) || !isfinite(z_mm) ||
        (z_mm > 0.001f) || (z_mm < -(Z_MAX_DOWN_MM + 0.001f)) ||
        (rpm < 8U) || (rpm > 150U))
    {
        return HAL_ERROR;
    }

    if (z_mm > 0.0f) z_mm = 0.0f;
    if (z_mm < -Z_MAX_DOWN_MM) z_mm = -Z_MAX_DOWN_MM;

    float target_turns = z_mm / Z_LEAD_MM_PER_REV;
    float cur_mm       = s_z.cur_turns * Z_LEAD_MM_PER_REV;
    float dist_mm      = fabsf(z_mm - cur_mm);
    uint32_t ppr3      = Emm42Motor_GetPulsesPerRev(MOTOR_3);
    int32_t delta_p    = CoreXYKin_RoundToInt32((target_turns - s_z.cur_turns) * (float)ppr3);
    if ((dist_mm < 0.01f) || (delta_p == 0))
    {
        s_z.cur_turns = target_turns;
        return HAL_OK;
    }

    s_z.rem_dir         = Z_HOLD_NONE;
    s_z.limit_block_dir = Z_HOLD_NONE;
    EnsureEnabledAndAnchored();
    ZAxis_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    now = MonotonicNow(now);

    s_z.goto_target_turns = target_turns;
    s_z.goto_rpm          = rpm;
    s_z.goto_dir_sign     = (target_turns >= s_z.cur_turns) ? 1 : -1;
    s_z.stage_start_turns = s_z.cur_turns;
    s_z.stage_target_mm   = dist_mm;
    s_z.stage_expected_ms = CalcZCurveMoveTimeMs(dist_mm, rpm, HOME_CURVE_ACC);
    if (s_z.stage_expected_ms < 10U)
    {
        s_z.stage_expected_ms = 10U;
    }
    s_z.stage_cmd_sent = 0U;
    s_z.goto_acked     = 0U;
    s_z.goto_retries   = 0U;
    s_z.op_start_ms    = now;
    s_z.phase_start_ms = now;
    s_z.phase          = Z_PH_GOTO;
    NotifyUrgent();
    return HAL_OK;
}

void ZAxis_GetConfig(ZCurrentConfig_t *out_cfg)
{
    if (out_cfg != NULL)
    {
        *out_cfg = s_z.cfg;
    }
}

uint8_t ZAxis_ValidateConfig(const ZCurrentConfig_t *cfg)
{
    if (cfg == NULL) return 0U;
    if ((cfg->home_rpm < Z_HOME_MIN_RPM) || (cfg->home_rpm > Z_HOME_MAX_RPM)) return 0U;
    if ((cfg->home_sl_rpm < Z_HOME_MIN_SL_RPM) || (cfg->home_sl_rpm > Z_HOME_MAX_SL_RPM)) return 0U;
    if ((cfg->home_sl_ma < Z_HOME_MIN_SL_MA) || (cfg->home_sl_ma > Z_HOME_MAX_SL_MA)) return 0U;
    if ((cfg->home_sl_ms < Z_HOME_MIN_SL_MS) || (cfg->home_sl_ms > Z_HOME_MAX_SL_MS)) return 0U;
    if ((cfg->home_timeout_ms < 2000UL) || (cfg->home_timeout_ms > 60000UL)) return 0U;
    if (!isfinite(cfg->home_backoff_mm) || (cfg->home_backoff_mm < 0.0f) ||
        (cfg->home_backoff_mm > Z_HOME_MAX_BACKOFF_MM)) return 0U;

    if ((cfg->probe_rpm < Z_PROBE_MIN_RPM) || (cfg->probe_rpm > Z_PROBE_MAX_RPM)) return 0U;
    if ((cfg->probe_ma < Z_PROBE_MIN_MA) || (cfg->probe_ma > Z_PROBE_MAX_MA)) return 0U;
    if ((cfg->probe_ms < Z_PROBE_MIN_MS) || (cfg->probe_ms > Z_PROBE_MAX_MS)) return 0U;
    if (!isfinite(cfg->probe_max_mm) || (cfg->probe_max_mm < Z_PROBE_MIN_MAX_MM) ||
        (cfg->probe_max_mm > Z_PROBE_MAX_MAX_MM)) return 0U;
    if (!isfinite(cfg->probe_retract_mm) || (cfg->probe_retract_mm < 0.0f) ||
        (cfg->probe_retract_mm > Z_PROBE_MAX_RETRACT_MM)) return 0U;

    return 1U;
}

HAL_StatusTypeDef ZAxis_SetConfig(const ZCurrentConfig_t *cfg)
{
    if (s_z.phase != Z_PH_IDLE)
    {
        return HAL_BUSY;
    }
    if (ZAxis_ValidateConfig(cfg) == 0U)
    {
        return HAL_ERROR;
    }
    s_z.cfg = *cfg;
    return HAL_OK;
}

void ZAxis_SyncZeroAnchorHere(void)
{
    uint32_t now = HAL_GetTick();
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    if ((ElapsedMs(now, s_z.last_cur_poll_ms) < 3U) ||
        ((s_z.has_motion_tx != 0U) && (ElapsedMs(now, s_z.last_motion_tx_ms) < 3U)))
    {
        HAL_Delay(2U);
    }
    if (Emm42Motor_ClearPosition(MOTOR_3) == HAL_OK)
    {
        s_z.last_motion_tx_ms      = HAL_GetTick();
        s_z.has_motion_tx          = 1U;
        s_z.anchor_turns           = s_z.cur_turns;
        s_z.last_cmd_abs_p         = 0;
        s_z.reanchor_after_stop_ms = 0U;
    }
}

void ZAxis_ScheduleReanchor(uint32_t now)
{
    uint32_t due = now + ESTOP_REANCHOR_DELAY_MS;
    s_z.reanchor_after_stop_ms = (due == 0U) ? 1U : due;
}

void ZAxis_LatchAbortPosition(uint32_t now)
{
    if (s_z.hold_dir == Z_HOLD_NONE)
    {
        return;
    }

    if (s_z.last_dt_ms > 0U)
    {
        uint32_t elapsed = ElapsedMs(now, s_z.last_step_tick);
        if (elapsed < s_z.last_dt_ms)
        {
            float undo_frac = (float)(s_z.last_dt_ms - elapsed) / (float)s_z.last_dt_ms;
            s_z.cur_turns -= s_z.last_dturns * undo_frac;
        }
        s_z.last_dt_ms  = 0U;
        s_z.last_dturns = 0.0f;
    }

    s_z.hold_lead_dturns = 0.0f;
    s_z.hold_ramp_rpm    = 0.0f;

    uint32_t ppr3 = Emm42Motor_GetPulsesPerRev(MOTOR_3);
    s_z.last_cmd_abs_p = CoreXYKin_RoundToInt32((s_z.cur_turns - s_z.anchor_turns) * (float)ppr3);
}

void ZAxis_AbortAll(uint32_t now, uint8_t send_estop, const char *reason)
{
    ZPhase_t prev_phase = s_z.phase;
    ZAxis_LatchAbortPosition(now);
    s_z.hold_dir         = Z_HOLD_NONE;
    s_z.rem_dir          = Z_HOLD_NONE;
    s_z.hold_lead_dturns = 0.0f;
    s_z.hold_ramp_rpm    = 0.0f;
    s_z.stage_cmd_sent   = 0U;
    s_z.phase            = Z_PH_IDLE;

    if (IsHomePhase(prev_phase) != 0U)
    {
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(2U);
        (void)Emm42Motor_InterruptOrigin(MOTOR_3);
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(3U); /* 保留 >34 字节串口 IDLE 间隙，防止 0x9C 与后续 0xFE 粘包被丢弃 */
        if (send_estop != 0U)
        {
            (void)Emm42Motor_EmergencyStop(MOTOR_3);
        }
        ZAxis_ScheduleReanchor(HAL_GetTick());
        if (reason != NULL)
        {
            NotifyEvent("Z_HOME_ABORT", reason);
        }
        NotifyUrgent();
    }
    else if (IsGotoPhase(prev_phase) != 0U)
    {
        if (send_estop != 0U)
        {
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);
            HAL_Delay(2U);
            (void)Emm42Motor_EmergencyStop(MOTOR_3);
        }
        ZAxis_ScheduleReanchor(HAL_GetTick());
        NotifyEvent("Z_GOTO_FAIL", (reason != NULL) ? reason : "ABORT");
        NotifyUrgent();
    }
    else if (send_estop != 0U)
    {
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        HAL_Delay(2U);
        (void)Emm42Motor_EmergencyStop(MOTOR_3);
        ZAxis_ScheduleReanchor(HAL_GetTick());
    }
    else
    {
        ZAxis_ScheduleReanchor(HAL_GetTick());
    }
}

/* 显式 STOP 硬件强停兜底：即使软件侧认为 Z 轴空闲或仅处于手动按住，也发 0x9C + 3ms IDLE + 0xFE 并排程重锚定 */
void ZAxis_ForceHardwareStop(uint32_t now)
{
    ZAxis_LatchAbortPosition(now);
    s_z.hold_dir         = Z_HOLD_NONE;
    s_z.rem_dir          = Z_HOLD_NONE;
    s_z.hold_lead_dturns = 0.0f;
    s_z.hold_ramp_rpm    = 0.0f;
    s_z.stage_cmd_sent   = 0U;
    s_z.phase            = Z_PH_IDLE;
    StopHomingDriverNow(now);
    NotifyUrgent();
}

void ZAxis_SafetyTick(uint32_t now)
{
    if (s_z.phase != Z_PH_IDLE)
    {
        return;
    }

    /* 急停/中止/强停停稳 45 ms 后自动清零 M3 编码器重锚定，彻底防止下次手动移动朝旧绝对坐标狂奔 */
    if ((s_z.reanchor_after_stop_ms != 0U) &&
        (s_z.hold_dir == Z_HOLD_NONE) &&
        ((int32_t)(now - s_z.reanchor_after_stop_ms) >= 0) &&
        (BspUart_IsTxReady(BSP_UART_M3) != 0U))
    {
        ZAxis_SyncZeroAnchorHere();
        return;
    }

    uint8_t tx_clear = ((s_z.has_motion_tx == 0U) ||
                        (ElapsedMs(now, s_z.last_motion_tx_ms) >= 4U)) ? 1U : 0U;

    if (s_z.hold_dir != Z_HOLD_NONE)
    {
        /* 手动升降期间在 10 ms 运动拍正中点（偏移 4~6 ms）发 0x27，0 丢拍且零粘包 */
        uint32_t upd_offset = ElapsedMs(now, s_z.last_update_tick_ms);
        if ((upd_offset >= 4U) && (upd_offset <= 6U) && (tx_clear != 0U) &&
            (ElapsedMs(now, s_z.last_cur_poll_ms) >= Z_CUR_POLL_JOG_MS) &&
            (BspUart_IsTxReady(BSP_UART_M3) != 0U))
        {
            s_z.last_cur_poll_ms = now;
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
        }
    }
    else
    {
        /* 空闲状态下 5 Hz 低负载轮询 Z 轴相电流 */
        if ((tx_clear != 0U) &&
            (ElapsedMs(now, s_z.last_cur_poll_ms) >= Z_CUR_POLL_IDLE_MS) &&
            (BspUart_IsTxReady(BSP_UART_M3) != 0U))
        {
            s_z.last_cur_poll_ms = now;
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
        }
    }
}

void ZAxis_Update(uint32_t now)
{
    s_z.last_update_tick_ms = now;

    if ((s_z.rem_dir != Z_HOLD_NONE) && ((int32_t)(now - s_z.rem_expire_ms) >= 0))
    {
        s_z.rem_dir = Z_HOLD_NONE;
    }

    /* 1. 优先推进自动向上碰撞回零或精准毫米定位状态机 */
    if (IsHomePhase(s_z.phase) != 0U)
    {
        UpdateHomeStateMachine(now);
        return;
    }
    if (IsGotoPhase(s_z.phase) != 0U)
    {
        UpdateGotoStateMachine(now);
        return;
    }

    /* 2. 手动按住升降模式 */
    ZHoldDir_t want = s_z.rem_dir;

    if (s_z.hold_dir != Z_HOLD_NONE)
    {
        if (want == Z_HOLD_NONE)
        {
            if (s_z.sent_any_step == 0U)
            {
                (void)StepManualHold(COORD_HOLD_DT_MS, 0U, now);
            }
            else
            {
                /* 松手平滑收口：顺延一小段正向收口距（严格钳位顶部原点 Z <= 0），零回抽、零漂移 */
                uint32_t elapsed_ms = ElapsedMs(now, s_z.last_step_tick);
                float coast_frac = 0.5f;
                if (elapsed_ms > (MOTION_LOOKAHEAD_MS / 2U))
                {
                    coast_frac = (float)(elapsed_ms + 3U) / (float)MOTION_LOOKAHEAD_MS;
                    if (coast_frac > 1.0f) coast_frac = 1.0f;
                }
                s_z.cur_turns += s_z.hold_lead_dturns * coast_frac;
                if (s_z.z_homed_ok != 0U)
                {
                    if (s_z.cur_turns > 0.0f) s_z.cur_turns = 0.0f;
                    if (s_z.cur_turns < Z_MIN_LIMIT_TURNS) s_z.cur_turns = Z_MIN_LIMIT_TURNS;
                }
                uint16_t settle_rpm = (s_z.last_cmd_rpm >= 8U) ? s_z.last_cmd_rpm : 12U;
                if (MoveToAbsTargetTurns(s_z.cur_turns, settle_rpm, 0U, 1U, now) != HAL_OK)
                {
                    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
                    HAL_Delay(2U);
                    if (MoveToAbsTargetTurns(s_z.cur_turns, settle_rpm, 0U, 1U, HAL_GetTick()) != HAL_OK)
                    {
                        (void)Emm42Motor_EmergencyStop(MOTOR_3);
                        ZAxis_ScheduleReanchor(HAL_GetTick());
                    }
                }
            }
            s_z.hold_dir         = Z_HOLD_NONE;
            s_z.last_dt_ms       = 0U;
            s_z.last_dturns      = 0.0f;
            s_z.hold_lead_dturns = 0.0f;
            s_z.hold_ramp_rpm    = 0.0f;
            NotifyUrgent();
            return;
        }

        if (want != s_z.hold_dir)
        {
            s_z.hold_dir      = want;
            s_z.hold_ramp_rpm = HOLD_RAMP_START_RPM;
            NotifyUrgent();
        }

        uint32_t dt_ms = ElapsedMs(now, s_z.last_step_tick);
        if (dt_ms < 8U)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
        s_z.last_step_tick = now;

        (void)StepManualHold(dt_ms, 1U, now);
        return;
    }

    if (want == Z_HOLD_NONE)
    {
        s_z.limit_block_dir = Z_HOLD_NONE;
        return;
    }

    if (want == s_z.limit_block_dir)
    {
        return;
    }

    /* 已校准顶部原点起步拦截：位于或高于 0.0 mm 时禁止继续上升，但允许向下脱离 */
    if ((want == Z_HOLD_UP) && (s_z.z_homed_ok != 0U) && (s_z.cur_turns >= -0.0005f))
    {
        s_z.cur_turns       = 0.0f;
        s_z.rem_dir         = Z_HOLD_NONE;
        s_z.limit_block_dir = Z_HOLD_UP;
        NotifyEvent("SOFT_LIMIT", "Z_ORIGIN");
        NotifyUrgent();
        return;
    }

    /* 已校准底板下限起步拦截：位于或低于 -56.0 mm 时禁止继续下降，但允许向上脱离 */
    if ((want == Z_HOLD_DOWN) && (s_z.z_homed_ok != 0U) &&
        (s_z.cur_turns <= (Z_MIN_LIMIT_TURNS + 0.0005f)))
    {
        s_z.cur_turns       = Z_MIN_LIMIT_TURNS;
        s_z.rem_dir         = Z_HOLD_NONE;
        s_z.limit_block_dir = Z_HOLD_DOWN;
        NotifyEvent("SOFT_LIMIT", "Z_MIN");
        NotifyUrgent();
        return;
    }

    EnsureEnabledAndAnchored();

    /* 每次从静止起步新的手动 Z 长按时先发送 0x0A 重锚定当前位置（保留 s_z.cur_turns 标定坐标）：
     * 首帧 0xFD 在下一拍（10 ms 后）发出，零阻塞且 100% 杜绝 M3 硬件编码器失步导致单向狂奔 */
    ZAxis_SyncZeroAnchorHere();
    now = MonotonicNow(now);
    s_z.last_update_tick_ms = now;

    s_z.hold_dir         = want;
    s_z.sent_any_step    = 0U;
    s_z.last_dt_ms       = 0U;
    s_z.last_dturns      = 0.0f;
    s_z.hold_ramp_rpm    = HOLD_RAMP_START_RPM;
    s_z.hold_lead_dturns = 0.0f;
    s_z.last_cmd_rpm     = 0U;
    s_z.last_step_tick   = now;
    NotifyUrgent();
}

ZHoldDir_t ZAxis_GetHoldDir(void)
{
    return s_z.hold_dir;
}

void ZAxis_GetRemoteTarget(ZHoldDir_t *out_dir, uint16_t *out_rpm)
{
    if (out_dir != NULL) *out_dir = s_z.rem_dir;
    if (out_rpm != NULL) *out_rpm = s_z.rem_rpm;
}

ZOpMode_t ZAxis_GetOpMode(void)
{
    if (IsHomePhase(s_z.phase) != 0U) return Z_OP_HOME;
    if (IsGotoPhase(s_z.phase) != 0U) return Z_OP_GOTO;
    if (s_z.hold_dir != Z_HOLD_NONE) return Z_OP_JOG;
    return Z_OP_IDLE;
}

float ZAxis_GetCurrentTurns(void)
{
    return s_z.cur_turns;
}

float ZAxis_GetCurrentMm(void)
{
    return s_z.cur_turns * Z_LEAD_MM_PER_REV;
}

uint8_t ZAxis_IsActive(void)
{
    return ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE)) ? 1U : 0U;
}

uint8_t ZAxis_IsAutoOpActive(void)
{
    return (s_z.phase != Z_PH_IDLE) ? 1U : 0U;
}

uint8_t ZAxis_IsHomed(void)
{
    return s_z.z_homed_ok;
}

uint8_t ZAxis_GetLiveCurrentMa(uint32_t now, uint16_t *out_ma)
{
    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if ((st == NULL) || (st->phase_current_valid == 0U))
    {
        return 0U;
    }
    if (ElapsedMs(now, st->phase_current_tick) > Z_CUR_STALE_MS)
    {
        return 0U;
    }
    if (out_ma != NULL)
    {
        *out_ma = st->phase_current_ma;
    }
    return 1U;
}
