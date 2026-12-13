/**
  ******************************************************************************
  * @file    motion_traj.c
  * @brief   CoreXY S 曲线定点 GOTO 插补；不包含切片打印执行器
  ******************************************************************************
  */

#include "motion_traj.h"
#include "app_config.h"
#include "corexy_kinematics.h"
#include <math.h>
#include <string.h>

typedef struct
{
    uint8_t  active;
    uint32_t last_step_tick;
    uint32_t last_step_dt_ms;
    uint32_t elapsed_ms;
    uint32_t move_ms;
    uint16_t max_rpm;
    uint16_t last_seg_rpm;
    float    start_x_mm;
    float    start_y_mm;
    float    step_prev_x_mm;
    float    step_prev_y_mm;
    float    target_x_mm;
    float    target_y_mm;
} GotoCtrl_t;

static GotoCtrl_t s_goto;
static TrajHooks_t s_hooks;

static void HookEnsureEnabled(void)
{
    if (s_hooks.ensure_enabled_anchored != NULL) s_hooks.ensure_enabled_anchored();
}

static void HookNotifyEvent(const char *code, const char *detail)
{
    if (s_hooks.notify_event != NULL) s_hooks.notify_event(code, detail);
}

static void HookNotifyUrgent(void)
{
    if (s_hooks.notify_urgent != NULL) s_hooks.notify_urgent();
}

static void HookSetRpm(uint16_t rpm)
{
    if (s_hooks.update_rt_rpm != NULL) s_hooks.update_rt_rpm(rpm);
}

/* ======================== 初始化 ======================== */

void MotionTraj_Init(const TrajHooks_t *hooks)
{
    memset(&s_goto, 0, sizeof(s_goto));
    memset(&s_hooks, 0, sizeof(s_hooks));
    if (hooks != NULL)
    {
        s_hooks = *hooks;
    }
}

/* ======================== GOTO 定点 S 曲线实现 ======================== */

HAL_StatusTypeDef MotionTraj_GotoStart(float target_x_mm, float target_y_mm, uint16_t max_rpm)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    {
        /* 严格原点与行程保护：已校准轴禁止越过 0.0 mm 原点或最大行程，拒绝执行并上报 SOFT_LIMIT */
        uint8_t x_min = ((kin->x_homed_ok != 0U) && (target_x_mm < -0.005f)) ? 1U : 0U;
        uint8_t y_min = ((kin->y_homed_ok != 0U) && (target_y_mm < -0.005f)) ? 1U : 0U;
        uint8_t x_max = ((kin->x_homed_ok != 0U) && (target_x_mm > (COREXY_MAX_X_MM + 0.005f))) ? 1U : 0U;
        uint8_t y_max = ((kin->y_homed_ok != 0U) && (target_y_mm > (COREXY_MAX_Y_MM + 0.005f))) ? 1U : 0U;
        if ((x_min != 0U) || (y_min != 0U) || (x_max != 0U) || (y_max != 0U))
        {
            const char *detail = (x_min && y_min) ? "XY_MIN" :
                                 (x_max && y_max) ? "XY_MAX" :
                                 (x_min)          ? "X_MIN"  :
                                 (y_min)          ? "Y_MIN"  :
                                 (x_max)          ? "X_MAX"  : "Y_MAX";
            HookNotifyEvent("SOFT_LIMIT", detail);
            HookNotifyUrgent();
            return HAL_ERROR;
        }
        if ((kin->x_homed_ok != 0U) && (target_x_mm < 0.0f)) target_x_mm = 0.0f;
        if ((kin->x_homed_ok != 0U) && (target_x_mm > COREXY_MAX_X_MM)) target_x_mm = COREXY_MAX_X_MM;
        if ((kin->y_homed_ok != 0U) && (target_y_mm < 0.0f)) target_y_mm = 0.0f;
        if ((kin->y_homed_ok != 0U) && (target_y_mm > COREXY_MAX_Y_MM)) target_y_mm = COREXY_MAX_Y_MM;
    }
#endif

    float dx = target_x_mm - kin->cur_x_mm;
    float dy = target_y_mm - kin->cur_y_mm;

    float dist_mm = sqrtf(dx * dx + dy * dy);
    if (dist_mm < 0.08f)
    {
        return HAL_OK;
    }

    if (max_rpm < 8U) max_rpm = 8U;
    if (max_rpm > MOTION_MAX_RPM) max_rpm = MOTION_MAX_RPM;

    HookEnsureEnabled();

    float avg_mms = (((float)max_rpm * COREXY_BELT_MM_PER_REV) / 60.0f) * 0.64f;
    if (avg_mms < 4.0f) avg_mms = 4.0f;
    uint32_t move_ms = (uint32_t)((dist_mm / avg_mms) * 1000.0f) + 180U;
    if (move_ms < 260U) move_ms = 260U;
    if (move_ms > 8000U) move_ms = 8000U;

    s_goto.start_x_mm      = kin->cur_x_mm;
    s_goto.start_y_mm      = kin->cur_y_mm;
    s_goto.step_prev_x_mm  = kin->cur_x_mm;
    s_goto.step_prev_y_mm  = kin->cur_y_mm;
    s_goto.target_x_mm     = target_x_mm;
    s_goto.target_y_mm     = target_y_mm;
    s_goto.move_ms         = move_ms;
    s_goto.max_rpm         = max_rpm;
    s_goto.last_seg_rpm    = 12U;
    s_goto.elapsed_ms      = 0U;
    s_goto.last_step_dt_ms = 0U;
    s_goto.last_step_tick  = HAL_GetTick();
    s_goto.active          = 1U;

    HookNotifyUrgent();
    return HAL_OK;
}

void MotionTraj_GotoStop(void)
{
    if (s_goto.active != 0U)
    {
        s_goto.active = 0U;
        HookSetRpm(0U);
        HookNotifyUrgent();
    }
}

void MotionTraj_GotoForceIdle(void)
{
    s_goto.active          = 0U;
    s_goto.last_step_dt_ms = 0U;
}

void MotionTraj_GotoLatchAbort(uint32_t now)
{
    if (s_goto.active == 0U)
    {
        return;
    }

    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    if (s_goto.last_step_dt_ms > 0U)
    {
        uint32_t elapsed = now - s_goto.last_step_tick;
        if (elapsed < s_goto.last_step_dt_ms)
        {
            float frac = (float)elapsed / (float)s_goto.last_step_dt_ms;
            kin->cur_x_mm = s_goto.step_prev_x_mm + (kin->cur_x_mm - s_goto.step_prev_x_mm) * frac;
            kin->cur_y_mm = s_goto.step_prev_y_mm + (kin->cur_y_mm - s_goto.step_prev_y_mm) * frac;
        }
        s_goto.last_step_dt_ms = 0U;
    }
    CoreXYKin_SyncCmdAbsPulsesToCurrent();
}

void MotionTraj_GotoUpdate(uint32_t now)
{
    if (s_goto.active == 0U)
    {
        return;
    }

    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float total_dx = s_goto.target_x_mm - s_goto.start_x_mm;
    float total_dy = s_goto.target_y_mm - s_goto.start_y_mm;

    uint32_t dt_ms = now - s_goto.last_step_tick;
    if (dt_ms < (GOTO_STEP_DT_MS - 2U))
    {
        return;
    }
    if (dt_ms > 80U)
    {
        dt_ms = GOTO_STEP_DT_MS;
    }
    s_goto.last_step_tick = now;
    s_goto.elapsed_ms    += dt_ms;

    float prev_x = kin->cur_x_mm;
    float prev_y = kin->cur_y_mm;

    if (s_goto.elapsed_ms >= s_goto.move_ms)
    {
        kin->cur_x_mm          = s_goto.target_x_mm;
        kin->cur_y_mm          = s_goto.target_y_mm;
        s_goto.last_step_dt_ms = 0U;
        uint16_t end_rpm       = (s_goto.last_seg_rpm >= 8U) ? s_goto.last_seg_rpm : 12U;
        (void)CoreXYKin_MoveToAbsCurrentMM(end_rpm, 0U, 1U);
        s_goto.active = 0U;
        HookSetRpm(0U);
        HookNotifyUrgent();
        return;
    }

    float u  = (float)s_goto.elapsed_ms / (float)s_goto.move_ms;
    float mu = 0.5f * (1.0f - cosf(MATH_PI_F * u));
    s_goto.step_prev_x_mm  = prev_x;
    s_goto.step_prev_y_mm  = prev_y;
    s_goto.last_step_dt_ms = dt_ms;
    kin->cur_x_mm          = s_goto.start_x_mm + total_dx * mu;
    kin->cur_y_mm          = s_goto.start_y_mm + total_dy * mu;

    float step_dx  = kin->cur_x_mm - prev_x;
    float step_dy  = kin->cur_y_mm - prev_y;
    float max_m_mm = fabsf(step_dx - step_dy);
    float m2_mm    = fabsf(step_dx + step_dy);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    /* 精确转速匹配（移除 1.12x+2 暴力超速），并沿 S 曲线单调前瞻 GOTO_LOOKAHEAD_MS */
    float seg_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f) / (float)dt_ms;
    uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 0.5f);
    if (seg_rpm < 6U) seg_rpm = 6U;
    if (seg_rpm > MOTION_MAX_RPM) seg_rpm = MOTION_MAX_RPM;
    s_goto.last_seg_rpm = seg_rpm;
    HookSetRpm(seg_rpm);

    uint32_t lead_ms = s_goto.elapsed_ms + GOTO_LOOKAHEAD_MS;
    if (lead_ms > s_goto.move_ms)
    {
        lead_ms = s_goto.move_ms;
    }
    float u_lead  = (float)lead_ms / (float)s_goto.move_ms;
    float mu_lead = 0.5f * (1.0f - cosf(MATH_PI_F * u_lead));
    float look_x  = s_goto.start_x_mm + total_dx * mu_lead;
    float look_y  = s_goto.start_y_mm + total_dy * mu_lead;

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

    (void)CoreXYKin_MoveToAbsTargetMM(look_x, look_y, seg_rpm, 0U, 0U);
}

uint8_t MotionTraj_IsGotoActive(void)
{
    return s_goto.active;
}

uint8_t MotionTraj_IsMovingNegX(void)
{
    return ((s_goto.active != 0U) && (s_goto.target_x_mm < (s_goto.start_x_mm - 0.01f))) ? 1U : 0U;
}

uint8_t MotionTraj_IsMovingNegY(void)
{
    return ((s_goto.active != 0U) && (s_goto.target_y_mm < (s_goto.start_y_mm - 0.01f))) ? 1U : 0U;
}
