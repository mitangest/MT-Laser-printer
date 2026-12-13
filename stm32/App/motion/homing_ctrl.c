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

    /* 双段回零状态机 */
    uint8_t      active;
    HomeAxes_t   req_axes;
    HomeAxisId_t cur_axis;
    HomePhase_t  phase;
    uint32_t     phase_start_ms;
    uint32_t     axis_start_ms;
    uint32_t     last_step_ms;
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

static void FailHoming(const char *reason)
{
    HookStopXY();
    HookSetRpm(0U);
    s_home.active   = 0U;
    s_home.phase    = HOME_ST_IDLE;
    s_home.cur_axis = HOME_AXIS_NONE;
    HookEvent("HOME_FAIL", reason);
    HookUrgent();
}

static void BeginAxis(HomeAxisId_t axis, uint32_t now)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    s_home.cur_axis       = axis;
    s_home.axis_start_ms  = now;
    s_home.phase_start_ms = now;
    s_home.last_step_ms   = now;
    s_home.traveled_mm    = 0.0f;
    s_home.clear_mm       = 0.0f;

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

static void StepAxisMM(float dir_sign, uint16_t rpm, uint32_t dt_ms)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float step_mm = ((float)rpm * COREXY_BELT_MM_PER_REV * (float)dt_ms) / 60000.0f;
    float dx_mm   = (s_home.cur_axis == HOME_AXIS_X) ? (dir_sign * step_mm) : 0.0f;
    float dy_mm   = (s_home.cur_axis == HOME_AXIS_Y) ? (dir_sign * step_mm) : 0.0f;

    float prev_x = kin->cur_x_mm;
    float prev_y = kin->cur_y_mm;
    kin->cur_x_mm += dx_mm;
    kin->cur_y_mm += dy_mm;

    float max_m_mm  = fabsf(dx_mm - dy_mm);
    float m2_mm     = fabsf(dx_mm + dy_mm);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    float req_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
    uint16_t cmd_rpm = (uint16_t)(req_rpm_f + 2.0f);
    if (cmd_rpm < 8U)   cmd_rpm = 8U;
    if (cmd_rpm > 120U) cmd_rpm = 120U;

    HookSetRpm(rpm);
    if (CoreXYKin_MoveToAbsCurrentMM(cmd_rpm, 0U, 0U) == HAL_OK)
    {
        s_home.traveled_mm += step_mm;
        if ((s_home.phase == HOME_ST_BACKOFF) && (CurrentAxisLimitHit() == 0U))
        {
            s_home.clear_mm += step_mm;
        }
    }
    else
    {
        kin->cur_x_mm = prev_x;
        kin->cur_y_mm = prev_y;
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

    s_home.active   = 0U;
    s_home.phase    = HOME_ST_IDLE;
    s_home.cur_axis = HOME_AXIS_NONE;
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
        HookStopXY();
        HookSetRpm(0U);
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
            s_home.phase          = HOME_ST_SETTLE_AFTER_FAST;
            s_home.phase_start_ms = now;
            return;
        }
        float max_seek = (s_home.cur_axis == HOME_AXIS_X) ? HOME_X_SEEK_MAX_MM : HOME_Y_SEEK_MAX_MM;
        if (s_home.traveled_mm >= max_seek)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_NOT_FOUND" : "Y_NOT_FOUND");
            return;
        }
        uint32_t dt = now - s_home.last_step_ms;
        if (dt < HOME_STEP_DT_MS) return;
        if (dt > 30U) dt = HOME_STEP_DT_MS;
        s_home.last_step_ms = now;
        StepAxisMM(-1.0f, HOME_FAST_RPM, dt);
        return;
    }

    case HOME_ST_SETTLE_AFTER_FAST:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            s_home.phase          = HOME_ST_BACKOFF;
            s_home.phase_start_ms = now;
            s_home.last_step_ms   = now;
            s_home.traveled_mm    = 0.0f;
            s_home.clear_mm       = 0.0f;
        }
        return;

    case HOME_ST_BACKOFF:
    {
        if ((CurrentAxisLimitHit() == 0U) && (s_home.clear_mm >= HOME_BACKOFF_EXTRA_MM))
        {
            HookSetRpm(0U);
            s_home.phase          = HOME_ST_SETTLE_BEFORE_SLOW;
            s_home.phase_start_ms = now;
            return;
        }
        if (s_home.traveled_mm >= HOME_BACKOFF_MAX_MM)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_STUCK" : "Y_STUCK");
            return;
        }
        uint32_t dt = now - s_home.last_step_ms;
        if (dt < HOME_STEP_DT_MS) return;
        if (dt > 30U) dt = HOME_STEP_DT_MS;
        s_home.last_step_ms = now;
        StepAxisMM(+1.0f, HOME_BACKOFF_RPM, dt);
        return;
    }

    case HOME_ST_SETTLE_BEFORE_SLOW:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            s_home.phase          = HOME_ST_SLOW_SEEK;
            s_home.phase_start_ms = now;
            s_home.last_step_ms   = now;
            s_home.traveled_mm    = 0.0f;
        }
        return;

    case HOME_ST_SLOW_SEEK:
    {
        if (CurrentAxisLimitHit() != 0U)
        {
            HookStopXY();
            HookSetRpm(0U);
            s_home.phase          = HOME_ST_SETTLE_AFTER_SLOW;
            s_home.phase_start_ms = now;
            return;
        }
        if (s_home.traveled_mm >= HOME_SLOW_MAX_MM)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_SLOW_TIMEOUT" : "Y_SLOW_TIMEOUT");
            return;
        }
        uint32_t dt = now - s_home.last_step_ms;
        if (dt < HOME_STEP_DT_MS) return;
        if (dt > 30U) dt = HOME_STEP_DT_MS;
        s_home.last_step_ms = now;
        StepAxisMM(-1.0f, HOME_SLOW_RPM, dt);
        return;
    }

    case HOME_ST_SETTLE_AFTER_SLOW:
        if ((uint32_t)(now - s_home.phase_start_ms) >= HOME_SETTLE_MS)
        {
            CoreXYKin_SyncZeroAnchorHere();
            (void)BspUart_FlushTx(BSP_UART_M1, 5U);
            (void)BspUart_FlushTx(BSP_UART_M2, 5U);
            s_home.phase          = HOME_ST_PULLOFF;
            s_home.phase_start_ms = now;
            s_home.last_step_ms   = now;
            s_home.traveled_mm    = 0.0f;
        }
        return;

    case HOME_ST_PULLOFF:
    {
        if ((s_home.traveled_mm >= HOME_PULLOFF_MM) && (CurrentAxisLimitHit() == 0U))
        {
            HookSetRpm(0U);
            s_home.phase          = HOME_ST_SETTLE_FINAL;
            s_home.phase_start_ms = now;
            return;
        }
        if (s_home.traveled_mm >= HOME_PULLOFF_MAX_MM)
        {
            FailHoming((s_home.cur_axis == HOME_AXIS_X) ? "X_STUCK" : "Y_STUCK");
            return;
        }
        uint32_t dt = now - s_home.last_step_ms;
        if (dt < HOME_STEP_DT_MS) return;
        if (dt > 30U) dt = HOME_STEP_DT_MS;
        s_home.last_step_ms = now;
        StepAxisMM(+1.0f, HOME_BACKOFF_RPM, dt);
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
    s_home.active   = 0U;
    s_home.phase    = HOME_ST_IDLE;
    s_home.cur_axis = HOME_AXIS_NONE;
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
