/**
  ******************************************************************************
  * @file    motion_traj.c
  * @brief   CoreXY S 曲线定点 GOTO 与 7 种多图形轨迹插补引擎实现
  ******************************************************************************
  */

#include "motion_traj.h"
#include "app_config.h"
#include "bsp_input.h"
#include "corexy_kinematics.h"
#include <math.h>
#include <string.h>

typedef struct
{
    float x;
    float y;
} Vec2f_t;

typedef struct
{
    uint8_t  active;
    uint32_t last_step_tick;
    uint32_t last_step_dt_ms;
    uint32_t elapsed_ms;
    uint32_t move_ms;
    uint16_t max_rpm;
    float    start_x_mm;
    float    start_y_mm;
    float    step_prev_x_mm;
    float    step_prev_y_mm;
    float    target_x_mm;
    float    target_y_mm;
} GotoCtrl_t;

typedef struct
{
    DemoPhase_t state;
    DemoShape_t shape;
    uint32_t    last_step_tick;
    uint32_t    last_step_dt_ms;
    uint32_t    ramp_elapsed_ms;
    uint32_t    center_move_ms;
    float       center_start_x_mm;
    float       center_start_y_mm;
    float       center_target_x_mm;
    float       center_target_y_mm;
    float       step_prev_x_mm;
    float       step_prev_y_mm;
    float       origin_x_mm;
    float       origin_y_mm;
    float       theta_rad;
    float       env;
    float       stop_start_env;
    float       prev_dx_turns;
    float       prev_dy_turns;
    float       cur_dx_turns;
    float       cur_dy_turns;
    float       stop_dx_turns;
    float       stop_dy_turns;
} DemoCtrl_t;

/* ======================== 多图形顶点表（均严格限制在 2.0 圈内） ======================== */

static const Vec2f_t s_verts_triangle[3] = {
    {  0.000f,  0.950f },
    { -0.823f, -0.475f },
    {  0.823f, -0.475f }
};

static const Vec2f_t s_verts_trapezoid[4] = {
    { -0.480f,  0.720f },
    {  0.480f,  0.720f },
    {  0.950f, -0.720f },
    { -0.950f, -0.720f }
};

static const Vec2f_t s_verts_square[4] = {
    { -0.900f,  0.900f },
    {  0.900f,  0.900f },
    {  0.900f, -0.900f },
    { -0.900f, -0.900f }
};

static const Vec2f_t s_verts_diamond[4] = {
    {  0.000f,  0.950f },
    {  0.950f,  0.000f },
    {  0.000f, -0.950f },
    { -0.950f,  0.000f }
};

static const Vec2f_t s_verts_star[5] = {
    {  0.000f,  0.950f },
    { -0.558f, -0.769f },
    {  0.904f,  0.294f },
    { -0.904f,  0.294f },
    {  0.558f, -0.769f }
};

static const char *const s_demo_item_names[DEMO_SHAPE_COUNT] = {
    "1.圆形  (2圈内)",
    "2.三角形(2圈内)",
    "3.梯形  (2圈内)",
    "4.正方形(2圈内)",
    "5.菱形  (2圈内)",
    "6.八字形(2圈内)",
    "7.五角星(2圈内)"
};

static GotoCtrl_t  s_goto;
static DemoCtrl_t  s_demo;
static TrajHooks_t s_hooks;

static void HookEnsureEnabled(void)
{
    if (s_hooks.ensure_enabled_anchored != NULL) s_hooks.ensure_enabled_anchored();
}

static void HookEstopAll(void)
{
    if (s_hooks.estop_all != NULL) s_hooks.estop_all();
}

static void HookSetToast(const char *msg)
{
    if (s_hooks.set_toast != NULL) s_hooks.set_toast(msg);
}

static void HookMarkUiDirty(uint8_t immediate)
{
    if (s_hooks.mark_ui_dirty != NULL) s_hooks.mark_ui_dirty(immediate);
}

static void HookNotifyCoord(void)
{
    if (s_hooks.notify_coord_changed != NULL) s_hooks.notify_coord_changed();
}

static void HookNotifyUrgent(void)
{
    if (s_hooks.notify_urgent != NULL) s_hooks.notify_urgent();
}

static void HookSetRpm(uint16_t rpm)
{
    if (s_hooks.update_rt_rpm != NULL) s_hooks.update_rt_rpm(rpm);
}

/* ======================== 图形求值与包络计算 ======================== */

static uint32_t GetShapePeriodMs(DemoShape_t shape)
{
    switch (shape)
    {
    case DEMO_SHAPE_CIRCLE:    return CIRCLE_PERIOD_MS;
    case DEMO_SHAPE_TRIANGLE:  return 5400U;
    case DEMO_SHAPE_TRAPEZOID:
    case DEMO_SHAPE_SQUARE:
    case DEMO_SHAPE_FIGURE8:   return 6000U;
    case DEMO_SHAPE_DIAMOND:   return 5200U;
    case DEMO_SHAPE_STAR:      return 7500U;
    default:                   return CIRCLE_PERIOD_MS;
    }
}

static void EvalClosedPolygon(const Vec2f_t *verts, uint8_t count, float theta_rad,
                              float *out_x, float *out_y)
{
    float norm = theta_rad / MATH_TWO_PI_F;
    if (norm < 0.0f) norm = 0.0f;
    if (norm >= 1.0f) norm -= (float)((int32_t)norm);

    float pos    = norm * (float)count;
    uint8_t idx0 = (uint8_t)pos;
    if (idx0 >= count) idx0 = 0U;
    uint8_t idx1 = (uint8_t)((idx0 + 1U) % count);
    float frac   = pos - (float)idx0;

    float mu = 0.5f * (1.0f - cosf(MATH_PI_F * frac));
    *out_x = verts[idx0].x + (verts[idx1].x - verts[idx0].x) * mu;
    *out_y = verts[idx0].y + (verts[idx1].y - verts[idx0].y) * mu;
}

static void EvalShapeXY(DemoShape_t shape, float theta_rad, float env,
                        float *out_dx, float *out_dy)
{
    switch (shape)
    {
    case DEMO_SHAPE_CIRCLE:
    {
        float r = env * (0.5f * CIRCLE_DIAMETER_TURNS);
        *out_dx = r * cosf(theta_rad);
        *out_dy = r * sinf(theta_rad);
        break;
    }
    case DEMO_SHAPE_FIGURE8:
        *out_dx = env * 0.95f * sinf(theta_rad);
        *out_dy = env * 0.65f * sinf(2.0f * theta_rad);
        break;
    case DEMO_SHAPE_TRIANGLE:
    {
        float px, py;
        EvalClosedPolygon(s_verts_triangle, 3U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_TRAPEZOID:
    {
        float px, py;
        EvalClosedPolygon(s_verts_trapezoid, 4U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_SQUARE:
    {
        float px, py;
        EvalClosedPolygon(s_verts_square, 4U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_DIAMOND:
    {
        float px, py;
        EvalClosedPolygon(s_verts_diamond, 4U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_STAR:
    default:
    {
        float px, py;
        EvalClosedPolygon(s_verts_star, 5U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    }
}

static void GetShapeBoundsMM(DemoShape_t shape,
                             float *need_left_mm, float *need_right_mm,
                             float *need_up_mm, float *need_down_mm)
{
    float min_dx = -0.975f, max_dx = 0.975f;
    float min_dy = -0.975f, max_dy = 0.975f;

    switch (shape)
    {
    case DEMO_SHAPE_CIRCLE:
    {
        float r = 0.5f * CIRCLE_DIAMETER_TURNS;
        min_dx = -r; max_dx = r;
        min_dy = -r; max_dy = r;
        break;
    }
    case DEMO_SHAPE_TRIANGLE:
        min_dx = -0.823f; max_dx = 0.823f;
        min_dy = -0.475f; max_dy = 0.950f;
        break;
    case DEMO_SHAPE_TRAPEZOID:
        min_dx = -0.950f; max_dx = 0.950f;
        min_dy = -0.720f; max_dy = 0.720f;
        break;
    case DEMO_SHAPE_SQUARE:
        min_dx = -0.900f; max_dx = 0.900f;
        min_dy = -0.900f; max_dy = 0.900f;
        break;
    case DEMO_SHAPE_DIAMOND:
        min_dx = -0.950f; max_dx = 0.950f;
        min_dy = -0.950f; max_dy = 0.950f;
        break;
    case DEMO_SHAPE_FIGURE8:
        min_dx = -0.950f; max_dx = 0.950f;
        min_dy = -0.650f; max_dy = 0.650f;
        break;
    case DEMO_SHAPE_STAR:
    default:
        min_dx = -0.904f; max_dx = 0.904f;
        min_dy = -0.769f; max_dy = 0.950f;
        break;
    }

    *need_left_mm  = (-min_dx) * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
    *need_right_mm =   max_dx  * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
    *need_up_mm    =   max_dy  * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
    *need_down_mm  = (-min_dy) * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
}

static uint8_t IsPolygonShape(DemoShape_t shape)
{
    return ((shape != DEMO_SHAPE_CIRCLE) && (shape != DEMO_SHAPE_FIGURE8)) ? 1U : 0U;
}

/* ======================== 初始化 ======================== */

void MotionTraj_Init(const TrajHooks_t *hooks)
{
    memset(&s_goto, 0, sizeof(s_goto));
    memset(&s_demo, 0, sizeof(s_demo));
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

    if ((kin->x_homed_ok != 0U) && (target_x_mm < 0.0f)) target_x_mm = 0.0f;
    if ((kin->y_homed_ok != 0U) && (target_y_mm < 0.0f)) target_y_mm = 0.0f;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (target_x_mm > COREXY_MAX_X_MM) target_x_mm = COREXY_MAX_X_MM;
    if (target_y_mm > COREXY_MAX_Y_MM) target_y_mm = COREXY_MAX_Y_MM;
#endif

    float dx = target_x_mm - kin->cur_x_mm;
    float dy = target_y_mm - kin->cur_y_mm;

    if ((dx < -0.05f) && (BspInput_IsLimitXTriggered() != 0U))
    {
        HookSetToast("左限位!禁继续左");
        return HAL_ERROR;
    }
    if ((dy < -0.05f) && (BspInput_IsLimitYTriggered() != 0U))
    {
        HookSetToast("前限位!禁继续上");
        return HAL_ERROR;
    }

    float dist_mm = sqrtf(dx * dx + dy * dy);
    if (dist_mm < 0.08f)
    {
        return HAL_OK;
    }

    if (max_rpm < 8U) max_rpm = 8U;
    if (max_rpm > CIRCLE_MAX_RPM) max_rpm = CIRCLE_MAX_RPM;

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
    s_goto.elapsed_ms      = 0U;
    s_goto.last_step_dt_ms = 0U;
    s_goto.last_step_tick  = HAL_GetTick();
    s_goto.active          = 1U;

    HookMarkUiDirty(0U);
    HookNotifyUrgent();
    return HAL_OK;
}

void MotionTraj_GotoStop(void)
{
    if (s_goto.active != 0U)
    {
        s_goto.active = 0U;
        HookSetRpm(0U);
        HookMarkUiDirty(0U);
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
    HookNotifyCoord();
}

void MotionTraj_GotoSafetyCheck(uint32_t now)
{
    if (s_goto.active == 0U)
    {
        return;
    }

    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float total_dx = s_goto.target_x_mm - s_goto.start_x_mm;
    float total_dy = s_goto.target_y_mm - s_goto.start_y_mm;
    uint8_t hit_x  = ((total_dx < -0.05f) && (BspInput_IsLimitXTriggered() != 0U)) ? 1U : 0U;
    uint8_t hit_y  = ((total_dy < -0.05f) && (BspInput_IsLimitYTriggered() != 0U)) ? 1U : 0U;

    if ((hit_x != 0U) || (hit_y != 0U))
    {
        HookEstopAll();
        CoreXYKin_ScheduleReanchorAfterEstop(now);
        s_goto.active = 0U;
        HookSetRpm(0U);
        HookNotifyUrgent();
        if ((s_goto.target_x_mm <= 0.2f) && (s_goto.target_y_mm <= 0.2f) &&
            (kin->cur_x_mm < 1.8f) && (kin->cur_y_mm < 1.8f))
        {
            HookMarkUiDirty(0U);
        }
        else
        {
            HookSetToast("碰限位!已急停");
        }
    }
}

void MotionTraj_GotoUpdate(uint32_t now)
{
    if (s_goto.active == 0U)
    {
        return;
    }

    MotionTraj_GotoSafetyCheck(now);
    if (s_goto.active == 0U)
    {
        return;
    }

    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    float total_dx = s_goto.target_x_mm - s_goto.start_x_mm;
    float total_dy = s_goto.target_y_mm - s_goto.start_y_mm;

    uint32_t dt_ms = now - s_goto.last_step_tick;
    if (dt_ms < CIRCLE_STEP_DT_MS)
    {
        return;
    }
    if (dt_ms > 80U)
    {
        dt_ms = CIRCLE_STEP_DT_MS;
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
        (void)CoreXYKin_MoveToAbsCurrentMM(30U, 0U, 1U);
        HookNotifyCoord();
        s_goto.active = 0U;
        HookSetRpm(0U);
        HookMarkUiDirty(0U);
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

    float seg_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
    uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 2.0f);
    if (seg_rpm < 6U) seg_rpm = 6U;
    if (seg_rpm > CIRCLE_MAX_RPM) seg_rpm = CIRCLE_MAX_RPM;
    HookSetRpm(seg_rpm);

    (void)CoreXYKin_MoveToAbsCurrentMM(seg_rpm, 0U, 0U);
    HookNotifyCoord();
}

uint8_t MotionTraj_IsGotoActive(void)
{
    return s_goto.active;
}

/* ======================== 7 种图形轨迹演示实现 ======================== */

uint8_t MotionTraj_DemoStart(DemoShape_t shape)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
    uint8_t lim_x = BspInput_IsLimitXTriggered();
    uint8_t lim_y = BspInput_IsLimitYTriggered();

    if (shape >= DEMO_SHAPE_COUNT)
    {
        shape = DEMO_SHAPE_CIRCLE;
    }

    if ((lim_x != 0U) && (kin->x_homed_ok == 0U))
    {
        HookSetToast("X限位触发!先右退");
        return 0U;
    }
    if ((lim_y != 0U) && (kin->y_homed_ok == 0U))
    {
        HookSetToast("Y限位触发!先下退");
        return 0U;
    }

    HookEnsureEnabled();

    float need_left = 0.0f, need_right = 0.0f, need_up = 0.0f, need_down = 0.0f;
    GetShapeBoundsMM(shape, &need_left, &need_right, &need_up, &need_down);

    uint8_t out_of_range = 0U;
    if (kin->x_homed_ok != 0U)
    {
        if ((lim_x != 0U) || ((kin->cur_x_mm - need_left) < 0.0f)) out_of_range = 1U;
    }
    if (kin->y_homed_ok != 0U)
    {
        if ((lim_y != 0U) || ((kin->cur_y_mm - need_up) < 0.0f)) out_of_range = 1U;
    }
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (((kin->cur_x_mm + need_right) > COREXY_MAX_X_MM) ||
        ((kin->cur_y_mm + need_down) > COREXY_MAX_Y_MM))
    {
        out_of_range = 1U;
    }
#endif

    if (out_of_range != 0U)
    {
        float tx = ((kin->x_homed_ok != 0U) || ((kin->cur_x_mm + need_right) > COREXY_MAX_X_MM))
                       ? (0.5f * COREXY_MAX_X_MM)
                       : kin->cur_x_mm;
        float ty = ((kin->y_homed_ok != 0U) || ((kin->cur_y_mm + need_down) > COREXY_MAX_Y_MM))
                       ? (0.5f * COREXY_MAX_Y_MM)
                       : kin->cur_y_mm;
        float dx_c    = tx - kin->cur_x_mm;
        float dy_c    = ty - kin->cur_y_mm;
        float dist_mm = sqrtf(dx_c * dx_c + dy_c * dy_c);

        if (dist_mm > 0.5f)
        {
            uint32_t move_ms = (uint32_t)((dist_mm / 50.0f) * 1000.0f) + 320U;
            if (move_ms < 450U)  move_ms = 450U;
            if (move_ms > 4000U) move_ms = 4000U;

            s_demo.shape              = shape;
            s_demo.center_start_x_mm  = kin->cur_x_mm;
            s_demo.center_start_y_mm  = kin->cur_y_mm;
            s_demo.step_prev_x_mm     = kin->cur_x_mm;
            s_demo.step_prev_y_mm     = kin->cur_y_mm;
            s_demo.center_target_x_mm = tx;
            s_demo.center_target_y_mm = ty;
            s_demo.center_move_ms     = move_ms;
            s_demo.last_step_dt_ms    = 0U;
            s_demo.ramp_elapsed_ms    = 0U;
            s_demo.state              = DEMO_TO_CENTER;
            HookMarkUiDirty(0U);
            s_demo.last_step_tick = HAL_GetTick();
            return 1U;
        }
    }

    s_demo.origin_x_mm     = kin->cur_x_mm;
    s_demo.origin_y_mm     = kin->cur_y_mm;
    s_demo.shape           = shape;
    s_demo.theta_rad       = 0.0f;
    s_demo.env             = 0.0f;
    s_demo.stop_start_env  = 0.0f;
    s_demo.prev_dx_turns   = 0.0f;
    s_demo.prev_dy_turns   = 0.0f;
    s_demo.cur_dx_turns    = 0.0f;
    s_demo.cur_dy_turns    = 0.0f;
    s_demo.stop_dx_turns   = 0.0f;
    s_demo.stop_dy_turns   = 0.0f;
    s_demo.last_step_dt_ms = 0U;
    s_demo.ramp_elapsed_ms = 0U;
    s_demo.state           = DEMO_RAMP_IN;

    HookMarkUiDirty(0U);
    s_demo.last_step_tick = HAL_GetTick();
    return 1U;
}

void MotionTraj_DemoStop(void)
{
    if ((s_demo.state == DEMO_TO_CENTER) || (s_demo.state == DEMO_CENTER_SETTLE))
    {
        s_demo.state = DEMO_IDLE;
        HookMarkUiDirty(0U);
    }
    else if ((s_demo.state == DEMO_RAMP_IN) || (s_demo.state == DEMO_CRUISE))
    {
        s_demo.stop_start_env  = s_demo.env;
        s_demo.stop_dx_turns   = s_demo.cur_dx_turns;
        s_demo.stop_dy_turns   = s_demo.cur_dy_turns;
        s_demo.ramp_elapsed_ms = 0U;
        s_demo.state           = DEMO_RAMP_OUT;
        HookMarkUiDirty(0U);
        s_demo.last_step_tick = HAL_GetTick();
    }
}

void MotionTraj_DemoForceIdle(void)
{
    s_demo.state           = DEMO_IDLE;
    s_demo.last_step_dt_ms = 0U;
}

void MotionTraj_DemoLatchAbort(uint32_t now)
{
    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();

    if ((s_demo.state == DEMO_RAMP_IN) || (s_demo.state == DEMO_CRUISE) || (s_demo.state == DEMO_RAMP_OUT))
    {
        float frac = 1.0f;
        if (s_demo.last_step_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_demo.last_step_tick;
            if (elapsed < s_demo.last_step_dt_ms)
            {
                frac = (float)elapsed / (float)s_demo.last_step_dt_ms;
            }
        }
        float stop_dx          = s_demo.prev_dx_turns + (s_demo.cur_dx_turns - s_demo.prev_dx_turns) * frac;
        float stop_dy          = s_demo.prev_dy_turns + (s_demo.cur_dy_turns - s_demo.prev_dy_turns) * frac;
        kin->cur_x_mm          = s_demo.origin_x_mm + stop_dx * COREXY_BELT_MM_PER_REV;
        kin->cur_y_mm          = s_demo.origin_y_mm - stop_dy * COREXY_BELT_MM_PER_REV;
        s_demo.cur_dx_turns    = stop_dx;
        s_demo.cur_dy_turns    = stop_dy;
        s_demo.prev_dx_turns   = stop_dx;
        s_demo.prev_dy_turns   = stop_dy;
        s_demo.last_step_dt_ms = 0U;
        CoreXYKin_SyncCmdAbsPulsesToCurrent();
        HookNotifyCoord();
    }
    else if (s_demo.state == DEMO_TO_CENTER)
    {
        if (s_demo.last_step_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_demo.last_step_tick;
            if (elapsed < s_demo.last_step_dt_ms)
            {
                float frac = (float)elapsed / (float)s_demo.last_step_dt_ms;
                kin->cur_x_mm = s_demo.step_prev_x_mm + (kin->cur_x_mm - s_demo.step_prev_x_mm) * frac;
                kin->cur_y_mm = s_demo.step_prev_y_mm + (kin->cur_y_mm - s_demo.step_prev_y_mm) * frac;
            }
            s_demo.last_step_dt_ms = 0U;
        }
        CoreXYKin_SyncCmdAbsPulsesToCurrent();
        HookNotifyCoord();
    }
}

void MotionTraj_DemoSafetyCheck(uint32_t now)
{
    if (s_demo.state == DEMO_IDLE)
    {
        return;
    }

    uint8_t lim_x = BspInput_IsLimitXTriggered();
    uint8_t lim_y = BspInput_IsLimitYTriggered();

    if ((s_demo.state == DEMO_TO_CENTER) || (s_demo.state == DEMO_CENTER_SETTLE))
    {
        uint8_t hit_x = ((lim_x != 0U) &&
                         ((s_demo.center_target_x_mm - s_demo.center_start_x_mm) < -0.5f)) ? 1U : 0U;
        uint8_t hit_y = ((lim_y != 0U) &&
                         ((s_demo.center_target_y_mm - s_demo.center_start_y_mm) < -0.5f)) ? 1U : 0U;
        if ((hit_x != 0U) || (hit_y != 0U))
        {
            HookEstopAll();
            CoreXYKin_ScheduleReanchorAfterEstop(now);
            s_demo.state = DEMO_IDLE;
            HookSetToast("碰限位!已急停");
        }
    }
    else if ((lim_x != 0U) || (lim_y != 0U))
    {
        CoreXYKinState_t *kin = CoreXYKin_GetStateMut();
        kin->cur_x_mm = s_demo.origin_x_mm + s_demo.cur_dx_turns * COREXY_BELT_MM_PER_REV;
        kin->cur_y_mm = s_demo.origin_y_mm - s_demo.cur_dy_turns * COREXY_BELT_MM_PER_REV;
        HookNotifyCoord();
        HookEstopAll();
        CoreXYKin_ScheduleReanchorAfterEstop(now);
        s_demo.state = DEMO_IDLE;
        HookSetToast("碰限位!已急停");
    }
}

void MotionTraj_DemoUpdate(uint32_t now)
{
    if (s_demo.state == DEMO_IDLE)
    {
        return;
    }

    uint32_t dt_ms = now - s_demo.last_step_tick;
    if (dt_ms < CIRCLE_STEP_DT_MS)
    {
        return;
    }
    if (dt_ms > 100U)
    {
        dt_ms = CIRCLE_STEP_DT_MS;
    }
    s_demo.last_step_tick = now;

    CoreXYKinState_t *kin = CoreXYKin_GetStateMut();

    if (s_demo.state == DEMO_TO_CENTER)
    {
        s_demo.ramp_elapsed_ms += dt_ms;
        float prev_x = kin->cur_x_mm;
        float prev_y = kin->cur_y_mm;

        if (s_demo.ramp_elapsed_ms >= s_demo.center_move_ms)
        {
            kin->cur_x_mm          = s_demo.center_target_x_mm;
            kin->cur_y_mm          = s_demo.center_target_y_mm;
            s_demo.last_step_dt_ms = 0U;
            (void)CoreXYKin_MoveToAbsCurrentMM(40U, 0U, 1U);
            HookNotifyCoord();
            s_demo.ramp_elapsed_ms = 0U;
            s_demo.state           = DEMO_CENTER_SETTLE;
            return;
        }

        float u  = (float)s_demo.ramp_elapsed_ms / (float)s_demo.center_move_ms;
        float mu = 0.5f * (1.0f - cosf(MATH_PI_F * u));
        s_demo.step_prev_x_mm  = prev_x;
        s_demo.step_prev_y_mm  = prev_y;
        s_demo.last_step_dt_ms = dt_ms;
        kin->cur_x_mm = s_demo.center_start_x_mm + (s_demo.center_target_x_mm - s_demo.center_start_x_mm) * mu;
        kin->cur_y_mm = s_demo.center_start_y_mm + (s_demo.center_target_y_mm - s_demo.center_start_y_mm) * mu;

        float step_dx  = kin->cur_x_mm - prev_x;
        float step_dy  = kin->cur_y_mm - prev_y;
        float max_m_mm = fabsf(step_dx - step_dy);
        float m2_mm    = fabsf(step_dx + step_dy);
        if (m2_mm > max_m_mm) max_m_mm = m2_mm;

        float seg_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
        uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 2.0f);
        if (seg_rpm < 6U) seg_rpm = 6U;
        if (seg_rpm > CIRCLE_MAX_RPM) seg_rpm = CIRCLE_MAX_RPM;

        (void)CoreXYKin_MoveToAbsCurrentMM(seg_rpm, 0U, 0U);
        HookNotifyCoord();
        return;
    }
    else if (s_demo.state == DEMO_CENTER_SETTLE)
    {
        s_demo.ramp_elapsed_ms += dt_ms;
        if (s_demo.ramp_elapsed_ms >= 120U)
        {
            uint8_t lim_x = BspInput_IsLimitXTriggered();
            uint8_t lim_y = BspInput_IsLimitYTriggered();
            if ((lim_x != 0U) || (lim_y != 0U))
            {
                s_demo.state = DEMO_IDLE;
                HookSetToast((lim_x != 0U) ? "X未释放!查开关" : "Y未释放!查开关");
                return;
            }
            s_demo.origin_x_mm     = kin->cur_x_mm;
            s_demo.origin_y_mm     = kin->cur_y_mm;
            s_demo.theta_rad       = 0.0f;
            s_demo.env             = 0.0f;
            s_demo.stop_start_env  = 0.0f;
            s_demo.prev_dx_turns   = 0.0f;
            s_demo.prev_dy_turns   = 0.0f;
            s_demo.cur_dx_turns    = 0.0f;
            s_demo.cur_dy_turns    = 0.0f;
            s_demo.stop_dx_turns   = 0.0f;
            s_demo.stop_dy_turns   = 0.0f;
            s_demo.last_step_dt_ms = 0U;
            s_demo.ramp_elapsed_ms = 0U;
            s_demo.state           = DEMO_RAMP_IN;
            HookMarkUiDirty(0U);
            s_demo.last_step_tick = HAL_GetTick();
        }
        return;
    }

    uint8_t is_poly           = IsPolygonShape(s_demo.shape);
    uint8_t finish_after_step = 0U;
    float dx = 0.0f;
    float dy = 0.0f;

    if (s_demo.state == DEMO_RAMP_IN)
    {
        if (is_poly == 0U)
        {
            uint32_t period_ms = GetShapePeriodMs(s_demo.shape);
            s_demo.theta_rad += (MATH_TWO_PI_F * (float)dt_ms) / (float)period_ms;
            if (s_demo.theta_rad >= MATH_TWO_PI_F) s_demo.theta_rad -= MATH_TWO_PI_F;
        }

        s_demo.ramp_elapsed_ms += dt_ms;
        if (s_demo.ramp_elapsed_ms >= CIRCLE_RAMP_IN_MS)
        {
            s_demo.env   = 1.0f;
            s_demo.state = DEMO_CRUISE;
            HookMarkUiDirty(0U);
        }
        else
        {
            float u = (float)s_demo.ramp_elapsed_ms / (float)CIRCLE_RAMP_IN_MS;
            s_demo.env = 0.5f * (1.0f - cosf(MATH_PI_F * u));
        }

        EvalShapeXY(s_demo.shape, s_demo.theta_rad, s_demo.env, &dx, &dy);
    }
    else if (s_demo.state == DEMO_CRUISE)
    {
        uint32_t period_ms = GetShapePeriodMs(s_demo.shape);
        s_demo.theta_rad += (MATH_TWO_PI_F * (float)dt_ms) / (float)period_ms;
        if (s_demo.theta_rad >= MATH_TWO_PI_F) s_demo.theta_rad -= MATH_TWO_PI_F;

        EvalShapeXY(s_demo.shape, s_demo.theta_rad, 1.0f, &dx, &dy);
    }
    else
    {
        s_demo.ramp_elapsed_ms += dt_ms;
        if (s_demo.ramp_elapsed_ms >= CIRCLE_RAMP_OUT_MS)
        {
            s_demo.env        = 0.0f;
            dx                = 0.0f;
            dy                = 0.0f;
            finish_after_step = 1U;
        }
        else
        {
            float v     = (float)s_demo.ramp_elapsed_ms / (float)CIRCLE_RAMP_OUT_MS;
            float decay = 0.5f * (1.0f + cosf(MATH_PI_F * v));

            if (s_demo.shape == DEMO_SHAPE_CIRCLE)
            {
                s_demo.theta_rad += (MATH_TWO_PI_F * (float)dt_ms) / (float)CIRCLE_PERIOD_MS;
                if (s_demo.theta_rad >= MATH_TWO_PI_F) s_demo.theta_rad -= MATH_TWO_PI_F;
                s_demo.env = s_demo.stop_start_env * decay;
                EvalShapeXY(DEMO_SHAPE_CIRCLE, s_demo.theta_rad, s_demo.env, &dx, &dy);
            }
            else
            {
                s_demo.env = s_demo.stop_start_env * decay;
                dx = s_demo.stop_dx_turns * decay;
                dy = s_demo.stop_dy_turns * decay;
            }
        }
    }

    s_demo.prev_dx_turns   = s_demo.cur_dx_turns;
    s_demo.prev_dy_turns   = s_demo.cur_dy_turns;
    s_demo.cur_dx_turns    = dx;
    s_demo.cur_dy_turns    = dy;
    s_demo.last_step_dt_ms = dt_ms;

    float prev_x_mm = kin->cur_x_mm;
    float prev_y_mm = kin->cur_y_mm;
    kin->cur_x_mm   = s_demo.origin_x_mm + dx * COREXY_BELT_MM_PER_REV;
    kin->cur_y_mm   = s_demo.origin_y_mm - dy * COREXY_BELT_MM_PER_REV;

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (kin->cur_x_mm > COREXY_MAX_X_MM)
    {
        kin->cur_x_mm          = COREXY_MAX_X_MM;
        s_demo.last_step_dt_ms = 0U;
        HookNotifyCoord();
        HookEstopAll();
        HookSetToast("到右上限!已急停");
        return;
    }
    if (kin->cur_y_mm > COREXY_MAX_Y_MM)
    {
        kin->cur_y_mm          = COREXY_MAX_Y_MM;
        s_demo.last_step_dt_ms = 0U;
        HookNotifyCoord();
        HookEstopAll();
        HookSetToast("到下上限!已急停");
        return;
    }
#endif

    float step_dx  = kin->cur_x_mm - prev_x_mm;
    float step_dy  = kin->cur_y_mm - prev_y_mm;
    float max_m_mm = fabsf(step_dx - step_dy);
    float m2_mm    = fabsf(step_dx + step_dy);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    float seg_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.06f) / (float)dt_ms;
    uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 0.99f);
    if (seg_rpm < 2U) seg_rpm = 2U;
    else if (seg_rpm > CIRCLE_MAX_RPM) seg_rpm = CIRCLE_MAX_RPM;
    HookSetRpm((finish_after_step != 0U) ? 0U : seg_rpm);

    (void)CoreXYKin_MoveToAbsCurrentMM(seg_rpm, 0U, finish_after_step);
    HookNotifyCoord();

    if (finish_after_step != 0U)
    {
        s_demo.last_step_dt_ms = 0U;
        s_demo.state           = DEMO_IDLE;
        HookMarkUiDirty(0U);
        HookNotifyUrgent();
    }
}

DemoPhase_t MotionTraj_GetDemoPhase(void)
{
    return s_demo.state;
}

DemoShape_t MotionTraj_GetDemoShape(void)
{
    return s_demo.shape;
}

uint8_t MotionTraj_IsDemoActive(void)
{
    return (s_demo.state != DEMO_IDLE) ? 1U : 0U;
}

const char *MotionTraj_GetShapeName(DemoShape_t shape)
{
    if (shape >= DEMO_SHAPE_COUNT)
    {
        return s_demo_item_names[DEMO_SHAPE_CIRCLE];
    }
    return s_demo_item_names[shape];
}
