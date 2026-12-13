/**
  ******************************************************************************
  * @file    z_axis_ctrl.c
  * @brief   电机 3（Z 轴 12 mm/圈）100Hz 角度环、向上 Emm42 0x9A 碰撞回零与向下 0x27 电流测高实现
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

typedef enum
{
    Z_PH_IDLE = 0U,
    /* 向上碰撞回零（Emm42 内置 0x9A 模式 2） */
    Z_PH_HOME_CFG_WAIT,
    Z_PH_HOME_WAIT,
    Z_PH_HOME_SETTLE,
    Z_PH_HOME_BACKOFF,
    Z_PH_HOME_FINAL_SETTLE,
    /* 向下测料板高度（STM32 主动 0x27 相电流检测） */
    Z_PH_PROBE_PREP,
    Z_PH_PROBE_SEEK,
    Z_PH_PROBE_SETTLE,
    Z_PH_PROBE_RETRACT,
    Z_PH_PROBE_FINAL_SETTLE
} ZPhase_t;

typedef struct
{
    ZAxisHooks_t     hooks;
    ZCurrentConfig_t cfg;

    /* 远程按住升降状态 */
    ZHoldDir_t hold_dir;
    ZHoldDir_t rem_dir;
    uint32_t   rem_expire_ms;
    uint16_t   rem_rpm;
    uint8_t    sent_any_step;
    uint32_t   last_step_tick;
    uint32_t   last_dt_ms;
    float      last_dturns;

    /* Z 轴位置与标定状态（12.0 mm / 圈） */
    float      cur_turns;
    float      anchor_turns;
    int32_t    last_cmd_abs_p;
    uint8_t    z_homed_ok;
    uint8_t    wait_release;
    uint8_t    probe_valid;
    float      last_probe_turns;
    float      last_probe_mm;

    /* 周期相电流轮询节拍 */
    uint32_t   last_cur_poll_ms;

    /* 向上回零 / 向下测高共享状态机上下文 */
    ZPhase_t   phase;
    uint32_t   op_start_ms;
    uint32_t   phase_start_ms;
    uint32_t   last_op_tick_ms;
    uint32_t   last_poll_ms;
    uint8_t    poll_toggle;
    uint16_t   peak_ma;

    /* 0x9A 回零追踪 */
    uint32_t   base_cmd_seq;
    uint32_t   last_org_seq;
    uint32_t   last_org_rx_ms;
    uint16_t   org_rx_cnt;
    uint8_t    seen_homing_busy;

    /* 0x27 下探与回退追踪 */
    uint32_t   last_cur_seq;
    uint32_t   last_cur_rx_ms;
    uint8_t    over_active;
    uint32_t   over_since_ms;
    float      first_hit_turns;
    float      traveled_mm;
} ZAxisCtx_t;

static ZAxisCtx_t s_z;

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
            HAL_Delay(3U);
        }
    }
}

static uint8_t IsHomePhase(ZPhase_t ph)
{
    return ((ph >= Z_PH_HOME_CFG_WAIT) && (ph <= Z_PH_HOME_FINAL_SETTLE)) ? 1U : 0U;
}

static uint8_t IsProbePhase(ZPhase_t ph)
{
    return ((ph >= Z_PH_PROBE_PREP) && (ph <= Z_PH_PROBE_FINAL_SETTLE)) ? 1U : 0U;
}

/* 向驱动器发出指定增量圈数的绝对脉冲目标（d_turns > 0 上升，d_turns < 0 下降） */
static uint8_t StepDeltaTurns(float d_turns, uint16_t z_rpm, uint32_t dt_ms)
{
    if (z_rpm < 8U) z_rpm = 8U;
    if (z_rpm > Z_HOLD_MAX_RPM) z_rpm = Z_HOLD_MAX_RPM;

    float prev_turns = s_z.cur_turns;
    s_z.cur_turns   += d_turns;

    uint32_t ppr3   = Emm42Motor_GetPulsesPerRev(MOTOR_3);
    float rel_turns = s_z.cur_turns - s_z.anchor_turns;
    if (fabsf(rel_turns) > 50000.0f)
    {
        /* 极长连续单向旋转保护：超过 5 万圈自动重锚定防 32 位脉冲溢出 */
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

/* 向驱动器发出单步绝对脉冲目标（sign > 0 上升，sign < 0 下降） */
static uint8_t StepDelta(float sign, uint16_t z_rpm, uint32_t dt_ms)
{
    if (z_rpm < 8U) z_rpm = 8U;
    if (z_rpm > Z_HOLD_MAX_RPM) z_rpm = Z_HOLD_MAX_RPM;
    float d_turns = sign * (((float)z_rpm * (float)dt_ms) / 60000.0f);
    return StepDeltaTurns(d_turns, z_rpm, dt_ms);
}

static uint8_t StepManualHold(uint32_t dt_ms)
{
    if (s_z.hold_dir == Z_HOLD_NONE)
    {
        return 0U;
    }

    uint16_t cur_rpm = s_z.rem_rpm;
    if (cur_rpm < 8U) cur_rpm = 8U;
    if (cur_rpm > Z_HOLD_MAX_RPM) cur_rpm = Z_HOLD_MAX_RPM;

    if ((s_z.hold_dir == Z_HOLD_UP) && (s_z.z_homed_ok != 0U))
    {
        /* 已校准顶部原点保护：严禁超过 Z=0.0 mm（向上越界） */
        float rem_mm = -s_z.cur_turns * Z_LEAD_MM_PER_REV;
        if (rem_mm <= 0.005f)
        {
            s_z.cur_turns    = 0.0f;
            s_z.hold_dir     = Z_HOLD_NONE;
            s_z.rem_dir      = Z_HOLD_NONE;
            s_z.last_dt_ms   = 0U;
            s_z.last_dturns  = 0.0f;
            s_z.wait_release = 1U;
            NotifyEvent("SOFT_LIMIT", "Z_ORIGIN");
            NotifyUrgent();
            return 0U;
        }
        if (rem_mm < Z_ORIGIN_SLOW_ZONE_MM)
        {
            uint16_t lim_rpm = cur_rpm;
            if (rem_mm <= 0.5f)
            {
                lim_rpm = Z_ORIGIN_SLOW_MIN_RPM;
            }
            else if (cur_rpm > Z_ORIGIN_SLOW_MIN_RPM)
            {
                float ratio = (rem_mm - 0.5f) / (Z_ORIGIN_SLOW_ZONE_MM - 0.5f);
                lim_rpm = (uint16_t)((float)Z_ORIGIN_SLOW_MIN_RPM +
                                     ratio * (float)(cur_rpm - Z_ORIGIN_SLOW_MIN_RPM) + 0.5f);
            }
            if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
        }

        float d_turns = ((float)cur_rpm * (float)dt_ms) / 60000.0f;
        uint8_t hit_top = 0U;
        if ((s_z.cur_turns + d_turns) >= 0.0f)
        {
            d_turns = -s_z.cur_turns;
            hit_top = 1U;
        }

        uint8_t ok = StepDeltaTurns(d_turns, cur_rpm, dt_ms);
        if ((ok != 0U) && (hit_top != 0U))
        {
            s_z.cur_turns    = 0.0f;
            s_z.hold_dir     = Z_HOLD_NONE;
            s_z.rem_dir      = Z_HOLD_NONE;
            s_z.last_dt_ms   = 0U;
            s_z.last_dturns  = 0.0f;
            s_z.wait_release = 1U;
            NotifyEvent("SOFT_LIMIT", "Z_ORIGIN");
            NotifyUrgent();
        }
        return ok;
    }

    float sign = (s_z.hold_dir == Z_HOLD_UP) ? 1.0f : -1.0f;
    return StepDelta(sign, cur_rpm, dt_ms);
}

static void StopHomingDriverNow(void)
{
    /* 先发 0x9C 退出驱动内置回零，冲刷 4 字节后再发 0xFE 立即刹停，避免覆盖发送队列 */
    (void)Emm42Motor_InterruptOrigin(MOTOR_3);
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    (void)Emm42Motor_EmergencyStop(MOTOR_3);
}

static void FailHome(const char *reason)
{
    StopHomingDriverNow();
    s_z.phase = Z_PH_IDLE;
    NotifyEvent("Z_HOME_FAIL", reason);
    NotifyUrgent();
}

static void FailProbe(const char *reason)
{
    (void)Emm42Motor_EmergencyStop(MOTOR_3);
    s_z.phase = Z_PH_IDLE;
    NotifyEvent("Z_PROBE_FAIL", reason);
    NotifyUrgent();
}

/* 检查 0x27 下探相电流（同时在 1 ms SafetyTick 与 10 ms ControlTick 调用，实现毫秒级触碰急停） */
static uint8_t EvaluateProbeCurrent(uint32_t now)
{
    if (s_z.phase != Z_PH_PROBE_SEEK)
    {
        return 0U;
    }

    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if (st == NULL)
    {
        return 0U;
    }

    if (st->stall_protect_flag != 0U)
    {
        FailProbe("STALL_PROT");
        return 1U;
    }

    if (st->phase_current_seq != s_z.last_cur_seq)
    {
        s_z.last_cur_seq   = st->phase_current_seq;
        s_z.last_cur_rx_ms = now;

        uint16_t ma = st->phase_current_ma;
        if ((uint32_t)(now - s_z.phase_start_ms) >= Z_PROBE_BLANK_MS)
        {
            if (ma > s_z.peak_ma)
            {
                s_z.peak_ma = ma;
            }
            if (ma >= s_z.cfg.probe_ma)
            {
                if (s_z.over_active == 0U)
                {
                    s_z.over_active     = 1U;
                    s_z.over_since_ms   = now;
                    s_z.first_hit_turns = s_z.cur_turns;
                }
                if ((uint32_t)(now - s_z.over_since_ms) >= (uint32_t)s_z.cfg.probe_ms)
                {
                    /* 确认触碰料板：立即急停并锁存首触位置，进入稳定与安全回退阶段 */
                    (void)Emm42Motor_EmergencyStop(MOTOR_3);
                    s_z.cur_turns        = s_z.first_hit_turns;
                    s_z.last_probe_turns = s_z.first_hit_turns;
                    s_z.last_probe_mm    = s_z.first_hit_turns * Z_LEAD_MM_PER_REV;
                    s_z.probe_valid      = 1U;
                    s_z.phase            = Z_PH_PROBE_SETTLE;
                    s_z.phase_start_ms   = now;
                    NotifyUrgent();
                    return 1U;
                }
            }
            else
            {
                s_z.over_active = 0U;
            }
        }
    }

    return 0U;
}

static void CompleteHome(void)
{
    s_z.cur_turns   = 0.0f;
    s_z.z_homed_ok  = 1U;
    s_z.probe_valid = 0U;
    ZAxis_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    s_z.phase = Z_PH_IDLE;

    char detail[48];
    (void)snprintf(detail, sizeof(detail), "Z=0.0,MA=%u", (unsigned)s_z.peak_ma);
    NotifyEvent("Z_HOME_DONE", detail);
    NotifyUrgent();
}

static void CompleteProbe(void)
{
    ZAxis_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M3, 5U);
    s_z.phase = Z_PH_IDLE;

    char sz[16], st[16], sret[16], detail[80];
    FormatFixed1(sz,   sizeof(sz),   s_z.last_probe_mm);
    FormatFixed1(st,   sizeof(st),   s_z.last_probe_turns);
    FormatFixed1(sret, sizeof(sret), s_z.cfg.probe_retract_mm);
    (void)snprintf(detail, sizeof(detail), "Z=%s,T=%s,MA=%u,RET=%s,ZH=%u",
                   sz, st, (unsigned)s_z.peak_ma, sret, (unsigned)s_z.z_homed_ok);
    NotifyEvent("Z_PROBE_DONE", detail);
    NotifyUrgent();
}

static void UpdateHomeStateMachine(uint32_t now)
{
    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if (st == NULL)
    {
        FailHome("NO_MOTOR");
        return;
    }

    if ((uint32_t)(now - s_z.op_start_ms) >= (s_z.cfg.home_timeout_ms + 1500UL))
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
        if ((cfg_acked != 0U) || ((uint32_t)(now - s_z.phase_start_ms) >= 40U))
        {
            s_z.base_cmd_seq     = st->origin_cmd_seq;
            s_z.last_org_seq     = st->origin_flags_seq;
            s_z.last_org_rx_ms   = now;
            s_z.org_rx_cnt       = 0U;
            s_z.seen_homing_busy = 0U;
            s_z.poll_toggle      = 0U;
            s_z.last_poll_ms     = now;
            s_z.phase_start_ms   = now;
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
            ((uint32_t)(now - st->phase_current_tick) <= Z_CUR_STALE_MS) &&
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
                     (((uint32_t)(now - s_z.phase_start_ms) >= Z_HOME_START_GRACE_MS) &&
                      (s_z.org_rx_cnt >= 2U)))
            {
                s_z.phase          = Z_PH_HOME_SETTLE;
                s_z.phase_start_ms = now;
                NotifyUrgent();
                return;
            }
        }
        else if ((uint32_t)(now - s_z.last_org_rx_ms) >= Z_HOME_OFFLINE_MS)
        {
            FailHome("OFFLINE");
            return;
        }

        /* 每 40 ms 交替轮询 0x3B 回零标志与 0x27 实时相电流，确保帧间充分串口空闲间隔 */
        if (((uint32_t)(now - s_z.last_poll_ms) >= Z_HOME_POLL_MS) &&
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
        if ((uint32_t)(now - s_z.phase_start_ms) >= Z_HOME_SETTLE_MS)
        {
            s_z.cur_turns = 0.0f;
            ZAxis_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);

            if (s_z.cfg.home_backoff_mm > 0.05f)
            {
                s_z.phase           = Z_PH_HOME_BACKOFF;
                s_z.phase_start_ms  = now;
                s_z.last_op_tick_ms = now;
                s_z.traveled_mm     = 0.0f;
            }
            else
            {
                CompleteHome();
            }
        }
        return;

    case Z_PH_HOME_BACKOFF:
    {
        if (s_z.traveled_mm >= s_z.cfg.home_backoff_mm)
        {
            s_z.phase          = Z_PH_HOME_FINAL_SETTLE;
            s_z.phase_start_ms = now;
            return;
        }
        uint32_t dt = now - s_z.last_op_tick_ms;
        if (dt < COORD_HOLD_DT_MS)
        {
            return;
        }
        if (dt > 30U)
        {
            dt = COORD_HOLD_DT_MS;
        }
        s_z.last_op_tick_ms = now;
        if (StepDelta(-1.0f, Z_HOME_BACKOFF_RPM, dt) != 0U)
        {
            s_z.traveled_mm += ((float)Z_HOME_BACKOFF_RPM * Z_LEAD_MM_PER_REV * (float)dt) / 60000.0f;
        }
        return;
    }

    case Z_PH_HOME_FINAL_SETTLE:
        if ((uint32_t)(now - s_z.phase_start_ms) >= Z_HOME_SETTLE_MS)
        {
            CompleteHome();
        }
        return;

    default:
        s_z.phase = Z_PH_IDLE;
        return;
    }
}

static void UpdateProbeStateMachine(uint32_t now)
{
    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    if (st == NULL)
    {
        FailProbe("NO_MOTOR");
        return;
    }

    if ((uint32_t)(now - s_z.op_start_ms) >= Z_PROBE_TIMEOUT_MS)
    {
        FailProbe("TIMEOUT");
        return;
    }

    switch (s_z.phase)
    {
    case Z_PH_PROBE_PREP:
        if (st->stall_protect_flag != 0U)
        {
            FailProbe("STALL_PROT");
            return;
        }
        if (st->phase_current_seq != s_z.last_cur_seq)
        {
            /* 首帧 0x27 电流有效返回：确认电机在线后再启动向下探高，防盲撞 */
            s_z.last_cur_seq    = st->phase_current_seq;
            s_z.last_cur_rx_ms  = now;
            s_z.phase           = Z_PH_PROBE_SEEK;
            s_z.phase_start_ms  = now;
            s_z.last_op_tick_ms = now;
            s_z.poll_toggle     = 0U;
            s_z.over_active     = 0U;
            s_z.peak_ma         = 0U;
            s_z.first_hit_turns = s_z.cur_turns;
            s_z.traveled_mm     = 0.0f;
            NotifyUrgent();
            return;
        }
        if ((uint32_t)(now - s_z.phase_start_ms) >= 350U)
        {
            FailProbe("OFFLINE");
            return;
        }
        if (((uint32_t)(now - s_z.last_poll_ms) >= 50U) && (BspUart_IsTxReady(BSP_UART_M3) != 0U))
        {
            s_z.last_poll_ms = now;
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
        }
        return;

    case Z_PH_PROBE_SEEK:
    {
        if (EvaluateProbeCurrent(now) != 0U)
        {
            return;
        }
        if ((uint32_t)(now - s_z.last_cur_rx_ms) >= Z_PROBE_CUR_TIMEOUT_MS)
        {
            FailProbe("CUR_TIMEOUT");
            return;
        }
        if (s_z.traveled_mm >= s_z.cfg.probe_max_mm)
        {
            FailProbe("MAX_TRAVEL");
            return;
        }

        uint32_t dt = now - s_z.last_op_tick_ms;
        if (dt < COORD_HOLD_DT_MS)
        {
            return;
        }
        s_z.last_op_tick_ms = now;
        s_z.poll_toggle ^= 1U;

        /* 10 ms 奇偶交错：奇数拍发 20 ms 步长下探 0xFD，偶数拍发 0x27 读相电流，彻底避免背靠背粘包 */
        if (s_z.poll_toggle == 1U)
        {
            if (StepDelta(-1.0f, s_z.cfg.probe_rpm, Z_PROBE_STEP_DT_MS) != 0U)
            {
                s_z.traveled_mm += ((float)s_z.cfg.probe_rpm * Z_LEAD_MM_PER_REV * (float)Z_PROBE_STEP_DT_MS) / 60000.0f;
            }
        }
        else if (BspUart_IsTxReady(BSP_UART_M3) != 0U)
        {
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
        }
        return;
    }

    case Z_PH_PROBE_SETTLE:
        if ((uint32_t)(now - s_z.phase_start_ms) >= Z_PROBE_SETTLE_MS)
        {
            ZAxis_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M3, 5U);

            if (s_z.cfg.probe_retract_mm > 0.05f)
            {
                s_z.phase           = Z_PH_PROBE_RETRACT;
                s_z.phase_start_ms  = now;
                s_z.last_op_tick_ms = now;
                s_z.traveled_mm     = 0.0f;
            }
            else
            {
                CompleteProbe();
            }
        }
        return;

    case Z_PH_PROBE_RETRACT:
    {
        if ((s_z.traveled_mm >= s_z.cfg.probe_retract_mm) ||
            ((s_z.z_homed_ok != 0U) && (s_z.cur_turns >= -0.0005f)))
        {
            if ((s_z.z_homed_ok != 0U) && (s_z.cur_turns > 0.0f))
            {
                s_z.cur_turns = 0.0f;
            }
            s_z.phase          = Z_PH_PROBE_FINAL_SETTLE;
            s_z.phase_start_ms = now;
            return;
        }
        uint32_t dt = now - s_z.last_op_tick_ms;
        if (dt < COORD_HOLD_DT_MS)
        {
            return;
        }
        if (dt > 30U)
        {
            dt = COORD_HOLD_DT_MS;
        }
        s_z.last_op_tick_ms = now;
        float d_turns = ((float)Z_PROBE_RETRACT_RPM * (float)dt) / 60000.0f;
        if ((s_z.z_homed_ok != 0U) && ((s_z.cur_turns + d_turns) > 0.0f))
        {
            d_turns = -s_z.cur_turns;
        }
        if (StepDeltaTurns(d_turns, Z_PROBE_RETRACT_RPM, dt) != 0U)
        {
            s_z.traveled_mm += d_turns * Z_LEAD_MM_PER_REV;
        }
        return;
    }

    case Z_PH_PROBE_FINAL_SETTLE:
        if ((uint32_t)(now - s_z.phase_start_ms) >= 60U)
        {
            CompleteProbe();
        }
        return;

    default:
        s_z.phase = Z_PH_IDLE;
        return;
    }
}

/* ======================== 公共生命周期与接口 ======================== */

void ZAxis_Init(const ZAxisHooks_t *hooks)
{
    memset(&s_z, 0, sizeof(s_z));
    if (hooks != NULL)
    {
        s_z.hooks = *hooks;
    }
    s_z.rem_rpm = Z_HOLD_DEFAULT_RPM;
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
        if (dir == Z_HOLD_DOWN)
        {
            s_z.wait_release = 0U;
        }
        s_z.rem_dir       = dir;
        s_z.rem_expire_ms = now + REM_HOLD_WATCHDOG_MS;
    }
    else
    {
        s_z.rem_dir      = Z_HOLD_NONE;
        s_z.wait_release = 0U;
    }
    return HAL_OK;
}

void ZAxis_StopRemote(void)
{
    s_z.rem_dir      = Z_HOLD_NONE;
    s_z.wait_release = 0U;
}

HAL_StatusTypeDef ZAxis_Zero(void)
{
    if ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE))
    {
        return HAL_BUSY;
    }

    s_z.rem_dir      = Z_HOLD_NONE;
    s_z.hold_dir     = Z_HOLD_NONE;
    s_z.cur_turns    = 0.0f;
    s_z.z_homed_ok   = 1U;
    s_z.wait_release = 0U;
    s_z.probe_valid  = 0U;
    ZAxis_SyncZeroAnchorHere();
    return HAL_OK;
}

void ZAxis_ClearHomed(void)
{
    s_z.z_homed_ok   = 0U;
    s_z.wait_release = 0U;
}

HAL_StatusTypeDef ZAxis_StartHome(uint32_t now)
{
    if ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE))
    {
        return HAL_BUSY;
    }

    s_z.rem_dir     = Z_HOLD_NONE;
    s_z.z_homed_ok  = 0U;
    s_z.probe_valid = 0U;
    EnsureEnabledAndAnchored();

    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    s_z.base_cmd_seq   = (st != NULL) ? st->origin_cmd_seq : 0UL;
    s_z.op_start_ms    = now;
    s_z.phase_start_ms = now;
    s_z.peak_ma        = 0U;

    /* 写入驱动 RAM 回零参数 (svF=0 不擦写 Flash)：多圈无限位碰撞回零、向上方向 (logical_dir=1) */
    if (Emm42Motor_ModifyOriginConfig(MOTOR_3, 0U, EMM_ORIGIN_MODE_SENLESS, 1U,
                                      s_z.cfg.home_rpm, s_z.cfg.home_timeout_ms,
                                      s_z.cfg.home_sl_rpm, s_z.cfg.home_sl_ma,
                                      s_z.cfg.home_sl_ms, 0U) != HAL_OK)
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

HAL_StatusTypeDef ZAxis_StartProbe(uint32_t now)
{
    if ((s_z.phase != Z_PH_IDLE) || (s_z.hold_dir != Z_HOLD_NONE))
    {
        return HAL_BUSY;
    }

    s_z.rem_dir = Z_HOLD_NONE;
    EnsureEnabledAndAnchored();

    const MotorState_t *st = Emm42Motor_GetState(MOTOR_3);
    s_z.last_cur_seq   = (st != NULL) ? st->phase_current_seq : 0UL;
    s_z.op_start_ms    = now;
    s_z.phase_start_ms = now;
    s_z.last_poll_ms   = now;
    s_z.peak_ma        = 0U;
    s_z.over_active    = 0U;
    s_z.traveled_mm    = 0.0f;
    s_z.phase          = Z_PH_PROBE_PREP;

    /* 立即发出首帧 0x27 相电流查询，确认在线后再开始下探 */
    (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);

    char smax[16], detail[64];
    FormatFixed1(smax, sizeof(smax), s_z.cfg.probe_max_mm);
    (void)snprintf(detail, sizeof(detail), "RPM=%u,MA=%u,MS=%u,MAX=%s",
                   (unsigned)s_z.cfg.probe_rpm,
                   (unsigned)s_z.cfg.probe_ma,
                   (unsigned)s_z.cfg.probe_ms,
                   smax);
    NotifyEvent("Z_PROBE_START", detail);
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

void ZAxis_AbortAll(uint32_t now, uint8_t send_estop, const char *reason)
{
    ZPhase_t prev_phase = s_z.phase;
    ZAxis_LatchAbortPosition(now);
    s_z.hold_dir = Z_HOLD_NONE;
    s_z.rem_dir  = Z_HOLD_NONE;
    s_z.phase    = Z_PH_IDLE;

    if (IsHomePhase(prev_phase) != 0U)
    {
        (void)Emm42Motor_InterruptOrigin(MOTOR_3);
        (void)BspUart_FlushTx(BSP_UART_M3, 5U);
        if (send_estop != 0U)
        {
            (void)Emm42Motor_EmergencyStop(MOTOR_3);
        }
        if (reason != NULL)
        {
            NotifyEvent("Z_HOME_ABORT", reason);
        }
        NotifyUrgent();
    }
    else if (IsProbePhase(prev_phase) != 0U)
    {
        if (send_estop != 0U)
        {
            (void)Emm42Motor_EmergencyStop(MOTOR_3);
        }
        if (reason != NULL)
        {
            NotifyEvent("Z_PROBE_ABORT", reason);
        }
        NotifyUrgent();
    }
    else if (send_estop != 0U)
    {
        (void)Emm42Motor_EmergencyStop(MOTOR_3);
    }
}

void ZAxis_SafetyTick(uint32_t now)
{
    if (s_z.phase == Z_PH_PROBE_SEEK)
    {
        (void)EvaluateProbeCurrent(now);
    }
}

void ZAxis_Update(uint32_t now)
{
    if ((s_z.rem_dir != Z_HOLD_NONE) && ((int32_t)(now - s_z.rem_expire_ms) >= 0))
    {
        s_z.rem_dir = Z_HOLD_NONE;
    }

    /* 1. 优先推进自动向上碰撞回零或向下电流测高状态机 */
    if (IsHomePhase(s_z.phase) != 0U)
    {
        UpdateHomeStateMachine(now);
        return;
    }
    if (IsProbePhase(s_z.phase) != 0U)
    {
        UpdateProbeStateMachine(now);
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
                (void)StepManualHold(COORD_HOLD_DT_MS);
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

        /* 手动升降期间每隔 80 ms 让出 1 拍发 0x27 读相电流，下拍自动补齐 dt_ms，零粘包且实时显示空载电流 */
        if (((uint32_t)(now - s_z.last_cur_poll_ms) >= Z_CUR_POLL_JOG_MS) &&
            (BspUart_IsTxReady(BSP_UART_M3) != 0U))
        {
            s_z.last_cur_poll_ms = now;
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
            return;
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

        (void)StepManualHold(dt_ms);
        return;
    }

    if (want == Z_HOLD_NONE)
    {
        s_z.wait_release = 0U;
        /* 空闲状态下 5 Hz 低负载轮询 Z 轴相电流，方便上位机实时监控 */
        if (((uint32_t)(now - s_z.last_cur_poll_ms) >= Z_CUR_POLL_IDLE_MS) &&
            (BspUart_IsTxReady(BSP_UART_M3) != 0U))
        {
            s_z.last_cur_poll_ms = now;
            (void)Emm42Motor_ReadPhaseCurrent(MOTOR_3);
        }
        return;
    }

    if (s_z.wait_release != 0U)
    {
        return;
    }

    /* 已校准顶部原点起步拦截：位于或高于 0.0 mm 时禁止继续上升，但允许向下脱离 */
    if ((want == Z_HOLD_UP) && (s_z.z_homed_ok != 0U) && (s_z.cur_turns >= -0.0005f))
    {
        s_z.cur_turns    = 0.0f;
        s_z.rem_dir      = Z_HOLD_NONE;
        s_z.wait_release = 1U;
        NotifyEvent("SOFT_LIMIT", "Z_ORIGIN");
        NotifyUrgent();
        return;
    }

    EnsureEnabledAndAnchored();

    s_z.hold_dir       = want;
    s_z.sent_any_step  = 0U;
    s_z.last_dt_ms     = 0U;
    s_z.last_dturns    = 0.0f;
    s_z.last_step_tick = now;
    NotifyUrgent();
}

ZHoldDir_t ZAxis_GetHoldDir(void)
{
    return s_z.hold_dir;
}

ZOpMode_t ZAxis_GetOpMode(void)
{
    if (IsHomePhase(s_z.phase) != 0U) return Z_OP_HOME;
    if (IsProbePhase(s_z.phase) != 0U) return Z_OP_PROBE;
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
    if ((uint32_t)(now - st->phase_current_tick) > Z_CUR_STALE_MS)
    {
        return 0U;
    }
    if (out_ma != NULL)
    {
        *out_ma = st->phase_current_ma;
    }
    return 1U;
}

uint8_t ZAxis_GetLastProbeMm(float *out_mm, float *out_turns)
{
    if (s_z.probe_valid == 0U)
    {
        return 0U;
    }
    if (out_mm != NULL)
    {
        *out_mm = s_z.last_probe_mm;
    }
    if (out_turns != NULL)
    {
        *out_turns = s_z.last_probe_turns;
    }
    return 1U;
}
