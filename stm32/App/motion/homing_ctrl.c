/**
  ******************************************************************************
  * @file    homing_ctrl.c
  * @brief   CoreXY 左上角限位（PB1=X、PB0=Y）消抖监控与双段精准自动回零实现
  ******************************************************************************
  */

#include "homing_ctrl.h"
#include "app_config.h"
#include "bsp_reserved_io.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include <math.h>
#include <string.h>

#define HOME_STAGE_TX_GUARD_MS    8U  /* 进入阶段/0x0A 清零后到单次长目标 0xFD 的最小纯空闲间隙 */
#define HOME_POS_ACK_TIMEOUT_MS  50U  /* 等待 M1/M2 返回 01 FD 02 6B 的闭环确认窗 */
#define HOME_POS_ACK_MAX_RETRIES  3U  /* 偶发粘包/使能未就绪自动重使能+重试上限 */

typedef enum
{
    HOME_AXIS_NONE = 0U,
    HOME_AXIS_X    = 1U,
    HOME_AXIS_Y    = 2U
} HomeAxisId_t;

typedef enum
{
    HOME_ST_IDLE = 0U,
    HOME_ST_FAST_SEEK,
    HOME_ST_SETTLE_AFTER_FAST,
    HOME_ST_BACKOFF,
    HOME_ST_SETTLE_BEFORE_SLOW,
    HOME_ST_SLOW_SEEK,
    HOME_ST_SETTLE_AFTER_SLOW,
    HOME_ST_PULLOFF,
    HOME_ST_SETTLE_FINAL
} HomePhase_t;

typedef struct
{
    HomingHooks_t hooks;

    /* 1 ms 限位开关消抖器（常开接 GND，低电平有效） */
    uint8_t  x_state;
    uint8_t  y_state;
    uint8_t  x_cnt;
    uint8_t  y_cnt;

    /* 双段回零状态机（每阶段单次连续 0xFD + 曲线加减速 HOME_CURVE_ACC） */
    uint8_t      active;
    HomeAxes_t   req_axes;
    HomeAxisId_t cur_axis;
    HomePhase_t  phase;
    uint32_t     phase_start_ms;
    uint32_t     axis_start_ms;
    uint8_t      stage_cmd_sent;
    uint8_t      stage_ack_ok;
    uint8_t      stage_retry_cnt;
    uint32_t     stage_m1_ack_base;
    uint32_t     stage_m2_ack_base;
    uint32_t     stage_cmd_ms;
    uint32_t     stage_expected_ms;
    float        stage_start_x;
    float        stage_start_y;
    float        stage_target_mm;
    float        traveled_mm;
    float        clear_mm;
} HomingCtx_t;

static HomingCtx_t s_home;

static void HookEnsureEnabled(void)
{
    if (s_home.hooks.ensure_enabled_anchored != NULL) s_home.hooks.ensure_enabled_anchored();
}

static void HookStopXY(void)
{
    if (s_home.hooks.stop_xy_motors != NULL) s_home.hooks.stop_xy_motors();
}

static void HookEvent(const char *code, const char *detail)
{
    if (s_home.hooks.notify_event != NULL) s_home.hooks.notify_event(code, detail);
}

static void HookUrgent(void)
{
    if (s_home.hooks.notify_urgent != NULL) s_home.hooks.notify_urgent();
}

static void HookSetRpm(uint16_t rpm)
{
    if (s_home.hooks.update_rt_rpm != NULL) s_home.hooks.update_rt_rpm(rpm);
}

static void DebounceOne(uint8_t raw, uint8_t *state, uint8_t *cnt)
{
    if (raw == *state)
    {
        *cnt = 0U;
    }
    else
    {
        (*cnt)++;
        if (*cnt >= HOME_LIMIT_DEBOUNCE_MS)
        {
            *state = raw;
            *cnt   = 0U;
        }
    }
}

static uint8_t CurrentAxisLimitHit(void)
{
    if (s_home.cur_axis == HOME_AXIS_X) return s_home.x_state;
    if (s_home.cur_axis == HOME_AXIS_Y) return s_home.y_state;
    return 0U;
}

static float CalcAccelCruiseDistMM(float elapsed_ms, uint16_t rpm, uint8_t acc)
{
    if ((elapsed_ms <= 0.0f) || (rpm == 0U))
    {
        return 0.0f;
    }
    float v_mm_ms = ((float)rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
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

static uint32_t CalcCurveMoveTimeMs(float dist_mm, uint16_t rpm, uint8_t acc)
{
    if ((dist_mm <= 0.0f) || (rpm == 0U))
    {
        return 0U;
    }
    float v_mm_ms = ((float)rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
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

static void FailHoming(const char *reason)
{
    HookStopXY();
    HookSetRpm(0U);
    s_home.active         = 0U;
    s_home.phase          = HOME_ST_IDLE;
    s_home.cur_axis       = HOME_AXIS_NONE;
    s_home.stage_cmd_sent = 0U;
    CoreXYKin_SetSkewBypass(0U);
    HookEvent("HOME_FAIL", reason);
    HookUrgent();
}

static void BeginAxis(HomeAxisId_t axis, uint32_t now)
{
    (void)now;
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    CoreXYKin_SetSkewBypass(1U);
    s_home.cur_axis        = axis;
    s_home.stage_cmd_sent  = 0U;
    s_home.stage_ack_ok    = 0U;
    s_home.stage_retry_cnt = 0U;
    s_home.traveled_mm     = 0.0f;
    s_home.clear_mm        = 0.0f;

    /* 回零开始前先清除该轴已标定标志，避免旧坐标软限位阻挡寻零 */
    if (axis == HOME_AXIS_X)
    {
        kin->x_homed_ok = 0U;
    }
    else if (axis == HOME_AXIS_Y)
    {
        kin->y_homed_ok = 0U;
    }
    kin->origin_valid = ((kin->x_homed_ok != 0U) && (kin->y_homed_ok != 0U)) ? 1U : 0U;

    CoreXYKin_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);

    /* 必须在 0x0A 清零与冲刷彻底完成后再采集真实起始时间戳，严禁使用前序使能延时前的陈旧 now */
    uint32_t ready_ms     = HAL_GetTick();
    s_home.axis_start_ms  = ready_ms;
    s_home.phase_start_ms = ready_ms;

    /* 若启动时该轴限位已压下，直接先退离释放再进行慢速精准二次寻零 */
    if (CurrentAxisLimitHit() != 0U)
    {
        s_home.phase = HOME_ST_BACKOFF;
    }
    else
    {
        s_home.phase = HOME_ST_FAST_SEEK;
    }
    HookUrgent();
}

static uint8_t CanDispatchStageTx(uint32_t now)
{
    if ((uint32_t)(now - s_home.phase_start_ms) < HOME_STAGE_TX_GUARD_MS)
    {
        return 0U;
    }
    if ((CoreXYKin_HasTxTimestamp() != 0U) &&
        ((uint32_t)(now - CoreXYKin_GetLastTxMs()) < 5U))
    {
        return 0U;
    }
    if ((BspUart_IsTxReady(BSP_UART_M1) == 0U) ||
        (BspUart_IsTxReady(BSP_UART_M2) == 0U))
    {
        return 0U;
    }
    return 1U;
}

/* 阶段入口下发单次连续长目标 0xFD（搭配 Emm42 原生曲线加减速 HOME_CURVE_ACC=220） */
static uint8_t DispatchStageMove(float dir_sign, float dist_mm, uint16_t rpm, uint32_t now)
{
    (void)now;
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float tx = kin->cur_x_mm + ((s_home.cur_axis == HOME_AXIS_X) ? (dir_sign * dist_mm) : 0.0f);
    float ty = kin->cur_y_mm + ((s_home.cur_axis == HOME_AXIS_Y) ? (dir_sign * dist_mm) : 0.0f);

    s_home.stage_m1_ack_base = 0UL;
    s_home.stage_m2_ack_base = 0UL;
    if (s_home.hooks.snapshot_xy_pos_ack != NULL)
    {
        s_home.hooks.snapshot_xy_pos_ack(&s_home.stage_m1_ack_base, &s_home.stage_m2_ack_base);
    }

    if (CoreXYKin_MoveToAbsTargetMM(tx, ty, rpm, HOME_CURVE_ACC, 1U) == HAL_OK)
    {
        s_home.stage_cmd_sent    = 1U;
        s_home.stage_ack_ok      = (s_home.hooks.check_xy_pos_ack == NULL) ? 1U : 0U;
        s_home.stage_cmd_ms      = HAL_GetTick();
        s_home.stage_start_x     = kin->cur_x_mm;
        s_home.stage_start_y     = kin->cur_y_mm;
        s_home.stage_target_mm   = dist_mm;
        s_home.stage_expected_ms = CalcCurveMoveTimeMs(dist_mm, rpm, HOME_CURVE_ACC);
        s_home.traveled_mm       = 0.0f;
        s_home.clear_mm          = 0.0f;
        HookSetRpm(rpm);
        return 1U;
    }
    return 0U;
}

/* 闭环确认 M1/M2 已收到并接受 0xFD（01 FD 02 6B）；若丢帧或 0xE2 拒绝则自动重使能并重试，绝不假走坐标 */
static uint8_t VerifyStageAckOrRetry(uint32_t now)
{
    if (s_home.stage_ack_ok != 0U)
    {
        return 1U;
    }
    if (s_home.hooks.check_xy_pos_ack == NULL)
    {
        s_home.stage_ack_ok = 1U;
        return 1U;
    }

    uint8_t rejected = 0U;
    uint8_t mask = s_home.hooks.check_xy_pos_ack(s_home.stage_m1_ack_base,
                                                 s_home.stage_m2_ack_base,
                                                 &rejected);
    if ((mask == 0x03U) && (rejected == 0U))
    {
        s_home.stage_ack_ok = 1U;
        return 1U;
    }

    if ((rejected != 0U) || ((uint32_t)(now - s_home.stage_cmd_ms) >= HOME_POS_ACK_TIMEOUT_MS))
    {
        if (s_home.stage_retry_cnt < HOME_POS_ACK_MAX_RETRIES)
        {
            s_home.stage_retry_cnt++;
            HookStopXY();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            HAL_Delay(3U);
            if (s_home.hooks.force_reenable_xy != NULL)
            {
                s_home.hooks.force_reenable_xy();
            }
            else
            {
                HookEnsureEnabled();
            }
            CoreXYKin_SyncZeroAnchorHere();
            s_home.stage_cmd_sent = 0U;
            s_home.stage_ack_ok   = 0U;
            s_home.traveled_mm    = 0.0f;
            s_home.clear_mm       = 0.0f;
            s_home.phase_start_ms = HAL_GetTick();
            return 0U;
        }

        const char *detail = (mask == 0x02U) ? "M1_NO_ACK" :
                             (mask == 0x01U) ? "M2_NO_ACK" : "XY_NO_ACK";
        FailHoming(detail);
        return 0U;
    }

    return 0U;
}

/* 依据时间积分维护回零已走行程、开关释放后退离距离与实时遥测坐标 */
static void UpdateStageProgress(float dir_sign, uint16_t rpm, uint32_t now)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float elapsed_ms   = (float)(uint32_t)(now - s_home.stage_cmd_ms);
    float new_traveled = CalcAccelCruiseDistMM(elapsed_ms, rpm, HOME_CURVE_ACC);
    if (new_traveled > s_home.stage_target_mm)
    {
        new_traveled = s_home.stage_target_mm;
    }

    float delta_mm = new_traveled - s_home.traveled_mm;
    if (delta_mm < 0.0f)
    {
        delta_mm = 0.0f;
    }
    s_home.traveled_mm = new_traveled;

    if (s_home.cur_axis == HOME_AXIS_X)
    {
        kin->cur_x_mm = s_home.stage_start_x + (dir_sign * new_traveled);
    }
    else if (s_home.cur_axis == HOME_AXIS_Y)
    {
        kin->cur_y_mm = s_home.stage_start_y + (dir_sign * new_traveled);
    }

    if ((s_home.phase == HOME_ST_BACKOFF) && (CurrentAxisLimitHit() == 0U))
    {
        s_home.clear_mm += delta_mm;
    }
}

static void CompleteCurrentAxis(uint32_t now)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    if (s_home.cur_axis == HOME_AXIS_X)
    {
        kin->cur_x_mm   = 0.0f;
        kin->x_homed_ok = 1U;
    }
    else if (s_home.cur_axis == HOME_AXIS_Y)
    {
        kin->cur_y_mm   = 0.0f;
        kin->y_homed_ok = 1U;
    }
    kin->origin_valid = ((kin->x_homed_ok != 0U) && (kin->y_homed_ok != 0U)) ? 1U : 0U;

    CoreXYKin_SyncZeroAnchorHere();
    (void)BspUart_FlushTx(BSP_UART_M1, 5U);
    (void)BspUart_FlushTx(BSP_UART_M2, 5U);
    (void)CoreXYKin_CheckCoordDispChanged();

    /* 若请求 XY 双轴回零且刚完成 X 轴，则继续回零 Y 轴 */
    if ((s_home.req_axes == HOME_AXES_XY) && (s_home.cur_axis == HOME_AXIS_X))
    {
        BeginAxis(HOME_AXIS_Y, now);
        return;
    }

    s_home.active         = 0U;
    s_home.phase          = HOME_ST_IDLE;
    s_home.cur_axis       = HOME_AXIS_NONE;
    s_home.stage_cmd_sent = 0U;
    CoreXYKin_SetSkewBypass(0U);
    HookSetRpm(0U);

    const char *detail = (s_home.req_axes == HOME_AXES_X) ? "X" :
                         (s_home.req_axes == HOME_AXES_Y) ? "Y" : "XY";
    HookEvent("HOME_DONE", detail);
    HookUrgent();
}

/* ======================== 公共生命周期与周期接口 ======================== */

void Homing_Init(const HomingHooks_t *hooks)
{
    memset(&s_home, 0, sizeof(s_home));
    if (hooks != NULL)
    {
        s_home.hooks = *hooks;
    }
    /* 启动即采样一次初始电平，避免上电前 5 ms 状态滞后 */
    s_home.x_state = BspReservedIO_IsXLimitTriggered();
    s_home.y_state = BspReservedIO_IsYLimitTriggered();
}

void Homing_SafetyTick(uint32_t now)
{
    uint8_t prev_x = s_home.x_state;
    uint8_t prev_y = s_home.y_state;
    DebounceOne(BspReservedIO_IsXLimitTriggered(), &s_home.x_state, &s_home.x_cnt);
    DebounceOne(BspReservedIO_IsYLimitTriggered(), &s_home.y_state, &s_home.y_cnt);

    if ((s_home.x_state != prev_x) || (s_home.y_state != prev_y))
    {
        HookUrgent();
    }

    if (s_home.active == 0U)
    {
        return;
    }

    /* 1 ms 高频急停捕获：在一段粗寻零或二段慢寻零触碰当前轴限位瞬间立即刹停双电机 */
    if (((s_home.phase == HOME_ST_FAST_SEEK) || (s_home.phase == HOME_ST_SLOW_SEEK)) &&
        (CurrentAxisLimitHit() != 0U))
    {
        if (s_home.stage_cmd_sent != 0U)
        {
            uint16_t rpm = (s_home.phase == HOME_ST_FAST_SEEK) ? HOME_FAST_RPM : HOME_SLOW_RPM;
            UpdateStageProgress(-1.0f, rpm, now);
        }
        HookStopXY();
        HookSetRpm(0U);
        s_home.stage_cmd_sent = 0U;
        s_home.phase          = (s_home.phase == HOME_ST_FAST_SEEK)
                                    ? HOME_ST_SETTLE_AFTER_FAST
                                    : HOME_ST_SETTLE_AFTER_SLOW;
        s_home.phase_start_ms = now;
        HookUrgent();
    }
}

void Homing_Update(uint32_t now)
{
    if (s_home.active == 0U)
    {
        return;
    }

    if ((uint32_t)(now - s_home.axis_start_ms) >= HOME_AXIS_TIMEOUT_MS)
    {
        FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_TIMEOUT" : "Y_TIMEOUT");
        return;
    }

    switch (s_home.phase)
    {
    case HOME_ST_FAST_SEEK:
    {
        if (CurrentAxisLimitHit() != 0U)
        {
            HookStopXY();
            HookSetRpm(0U);
            s_home.stage_cmd_sent = 0U;
            s_home.phase          = HOME_ST_SETTLE_AFTER_FAST;
            s_home.phase_start_ms = now;
            return;
        }
        float max_seek = (s_home.cur_axis == HOME_AXIS_X) ? HOME_X_SEEK_MAX_MM : HOME_Y_SEEK_MAX_MM;
        if (s_home.stage_cmd_sent == 0U)
        {
            /* 保留 >=8 ms 串口空闲间隔（紧跟 0x0A 清零与使能之后），对齐 10 ms 节拍下发单次长目标 0xFD */
            if (CanDispatchStageTx(now) != 0U)
            {
                (void)DispatchStageMove(-1.0f, max_seek, HOME_FAST_RPM, now);
            }
            return;
        }
        if (VerifyStageAckOrRetry(now) == 0U)
        {
            return;
        }
        UpdateStageProgress(-1.0f, HOME_FAST_RPM, now);
        if (s_home.traveled_mm >= max_seek)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_NOT_FOUND" : "Y_NOT_FOUND");
            return;
        }
        return;
    }

    case HOME_ST_SETTLE_AFTER_FAST:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            s_home.phase           = HOME_ST_BACKOFF;
            s_home.phase_start_ms  = HAL_GetTick();
            s_home.stage_cmd_sent  = 0U;
            s_home.stage_ack_ok    = 0U;
            s_home.stage_retry_cnt = 0U;
            s_home.traveled_mm     = 0.0f;
            s_home.clear_mm        = 0.0f;
        }
        return;

    case HOME_ST_BACKOFF:
    {
        if (s_home.stage_cmd_sent == 0U)
        {
            if (CanDispatchStageTx(now) != 0U)
            {
                (void)DispatchStageMove(+1.0f, HOME_BACKOFF_MAX_MM, HOME_BACKOFF_RPM, now);
            }
            return;
        }
        if (VerifyStageAckOrRetry(now) == 0U)
        {
            return;
        }
        UpdateStageProgress(+1.0f, HOME_BACKOFF_RPM, now);
        if ((CurrentAxisLimitHit() == 0U) && (s_home.clear_mm >= HOME_BACKOFF_EXTRA_MM))
        {
            HookStopXY();
            HookSetRpm(0U);
            s_home.stage_cmd_sent = 0U;
            s_home.phase          = HOME_ST_SETTLE_BEFORE_SLOW;
            s_home.phase_start_ms = now;
            return;
        }
        if (s_home.traveled_mm >= HOME_BACKOFF_MAX_MM)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_STUCK" : "Y_STUCK");
            return;
        }
        return;
    }

    case HOME_ST_SETTLE_BEFORE_SLOW:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            s_home.phase           = HOME_ST_SLOW_SEEK;
            s_home.phase_start_ms  = HAL_GetTick();
            s_home.stage_cmd_sent  = 0U;
            s_home.stage_ack_ok    = 0U;
            s_home.stage_retry_cnt = 0U;
            s_home.traveled_mm     = 0.0f;
        }
        return;

    case HOME_ST_SLOW_SEEK:
    {
        if (CurrentAxisLimitHit() != 0U)
        {
            HookStopXY();
            HookSetRpm(0U);
            s_home.stage_cmd_sent = 0U;
            s_home.phase          = HOME_ST_SETTLE_AFTER_SLOW;
            s_home.phase_start_ms = now;
            return;
        }
        if (s_home.stage_cmd_sent == 0U)
        {
            if (CanDispatchStageTx(now) != 0U)
            {
                (void)DispatchStageMove(-1.0f, HOME_SLOW_MAX_MM, HOME_SLOW_RPM, now);
            }
            return;
        }
        if (VerifyStageAckOrRetry(now) == 0U)
        {
            return;
        }
        UpdateStageProgress(-1.0f, HOME_SLOW_RPM, now);
        if (s_home.traveled_mm >= HOME_SLOW_MAX_MM)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_SLOW_TIMEOUT" : "Y_SLOW_TIMEOUT");
            return;
        }
        return;
    }

    case HOME_ST_SETTLE_AFTER_SLOW:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            s_home.phase           = HOME_ST_PULLOFF;
            s_home.phase_start_ms  = HAL_GetTick();
            s_home.stage_cmd_sent  = 0U;
            s_home.stage_ack_ok    = 0U;
            s_home.stage_retry_cnt = 0U;
            s_home.traveled_mm     = 0.0f;
        }
        return;

    case HOME_ST_PULLOFF:
    {
        if (s_home.stage_cmd_sent == 0U)
        {
            if (CanDispatchStageTx(now) != 0U)
            {
                (void)DispatchStageMove(+1.0f, HOME_PULLOFF_MM, HOME_BACKOFF_RPM, now);
            }
            return;
        }
        if (VerifyStageAckOrRetry(now) == 0U)
        {
            return;
        }
        UpdateStageProgress(+1.0f, HOME_BACKOFF_RPM, now);
        uint32_t elapsed = (uint32_t)(now - s_home.stage_cmd_ms);
        if ((elapsed >= s_home.stage_expected_ms) && (CurrentAxisLimitHit() == 0U))
        {
            HookSetRpm(0U);
            s_home.stage_cmd_sent = 0U;
            s_home.phase          = HOME_ST_SETTLE_FINAL;
            s_home.phase_start_ms = now;
            return;
        }
        if (elapsed >= (s_home.stage_expected_ms + 300U))
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_STUCK" : "Y_STUCK");
            return;
        }
        return;
    }

    case HOME_ST_SETTLE_FINAL:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CompleteCurrentAxis(now);
        }
        return;

    default:
        s_home.active = 0U;
        s_home.phase  = HOME_ST_IDLE;
        CoreXYKin_SetSkewBypass(0U);
        return;
    }
}

HAL_StatusTypeDef Homing_Start(HomeAxes_t axes, uint32_t now)
{
    if (s_home.active != 0U)
    {
        return HAL_BUSY;
    }
    if ((axes != HOME_AXES_XY) && (axes != HOME_AXES_X) && (axes != HOME_AXES_Y))
    {
        return HAL_ERROR;
    }

    HookEnsureEnabled();
    now = HAL_GetTick();

    s_home.active   = 1U;
    s_home.req_axes = axes;
    HomeAxisId_t first = (axes == HOME_AXES_Y) ? HOME_AXIS_Y : HOME_AXIS_X;
    BeginAxis(first, now);

    const char *detail = (axes == HOME_AXES_X) ? "X" :
                         (axes == HOME_AXES_Y) ? "Y" : "XY";
    HookEvent("HOME_START", detail);
    return HAL_OK;
}

void Homing_Abort(uint8_t emit_event, const char *reason)
{
    if (s_home.active == 0U)
    {
        return;
    }
    s_home.active         = 0U;
    s_home.phase          = HOME_ST_IDLE;
    s_home.cur_axis       = HOME_AXIS_NONE;
    s_home.stage_cmd_sent = 0U;
    CoreXYKin_SetSkewBypass(0U);
    HookSetRpm(0U);
    if (emit_event != 0U)
    {
        HookEvent("HOME_ABORT", (reason != NULL) ? reason : "STOP");
    }
    HookUrgent();
}

uint8_t Homing_IsActive(void)
{
    return s_home.active;
}

uint8_t Homing_IsXLimitTriggered(void)
{
    return s_home.x_state;
}

uint8_t Homing_IsYLimitTriggered(void)
{
    return s_home.y_state;
}
