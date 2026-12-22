/**
  ******************************************************************************
  * @file    print_control.c
  * @brief   STM32 精准闭环矢量打印引擎实现
  *          - 空移段与独立直线/折线段：单次长目标 0xFD 原生曲线直达 + 闭环 in_position_flag 确认
  *            + 机械阻尼 SETTLE（空移->开光 25 ms，>35° 拐角 15 ms）+ TIM6 1 kHz 速度联动动态 PWM
  *          - 连续平滑微曲线（<25° 折角连续出光）：零前瞻 1:1 绝对位置跟随（1.04x 紧贴，无 25 ms 前瞻畸变）
  ******************************************************************************
  */

#include "print_control.h"
#include "app_config.h"
#include "crc_util.h"
#include <math.h>
#include <stdio.h>
#include <string.h>

#if defined(__arm__) || defined(__thumb__)
#include "main.h"
#define PRINT_IRQ_SAVE(pm)    do { (pm) = __get_PRIMASK(); __disable_irq(); } while (0)
#define PRINT_IRQ_RESTORE(pm) do { if ((pm) == 0UL) { __enable_irq(); } } while (0)
#else
#define PRINT_IRQ_SAVE(pm)    do { (pm) = 0UL; (void)(pm); } while (0)
#define PRINT_IRQ_RESTORE(pm) do { (void)(pm); } while (0)
#endif

#define PRINT_XY_ACCEL_MM_S2        400.0f  /* 连续微曲线段梯形加减速 (mm/s^2，严守柔顺防抖，避免 100 Hz 步进激振) */
#define PRINT_JUNCTION_DEV_MM       0.05f   /* 拐角衔接偏差 (mm) */
#define PRINT_LASER_CUTOFF_MM_S     1.5f    /* 低于阈值速度时瞬时关光防起止点过烧 */
#define PRINT_RAPID_Y_MAX_MMS       45.0f   /* 含 Y 分量空移最大线速度 (mm/s)，防重型 X 横梁激起 Y 向悬臂共振 */
#define PRINT_RAPID_Y_SETTLE_TH_MM  0.8f    /* Y 向位移 >= 0.8 mm 触发 Y 向阻尼稳定窗的行程门槛 */
#define PRINT_MICRO_RAPID_DIST_MM   2.0f    /* 微空移判定总距阈值 (mm，极低动能无需 100 ms 悬臂大阻尼) */
#define PRINT_MICRO_RAPID_DY_MM     1.2f    /* 微空移判定 Y 向分量上限 (mm) */
#define PRINT_CORNER_Y_DAMP_V_MMS   15.0f   /* 竖边雕刻 Y 速 >= 15 mm/s 拐角转向横线时启用完整 100 ms Y 阻尼窗 */
#define PRINT_MIN_MOVE_V_MM_S       1.5f    /* 连续微曲线段逼近终点最低速度 */
#define PRINT_SMOOTH_COS_TH         0.9063f /* cos(25°) — 小于 25° 视为平滑微曲线可连续衔接 */
#define PRINT_SHARP_COS_TH          0.8192f /* cos(35°) — 大于 35° 视为锐角拐角需机械稳定窗 */
#define PRINT_Z_MIN_RPM             8U
#define PRINT_Z_MAX_RPM             150U
#define PRINT_MAX_X_UM              ((int32_t)(COREXY_MAX_X_MM * 1000.0f + 0.5f))
#define PRINT_MAX_Y_UM              ((int32_t)(COREXY_MAX_Y_MM * 1000.0f + 0.5f))
#define PRINT_MIN_Z_UM              (-((int32_t)(Z_MAX_DOWN_MM * 1000.0f + 0.5f)))

typedef struct {
    PrintSegment_t seg;
    float          start_x_mm;
    float          start_y_mm;
    float          start_z_mm;
    float          end_x_mm;
    float          end_y_mm;
    float          end_z_mm;
    float          ux;
    float          uy;
    float          length_mm;
    float          done_mm;
    float          nominal_v_mms;
    float          max_entry_v_mms;
    float          exit_v_mms;
    uint32_t       crc32;
    uint16_t       min_power_permille; /* 入队时锁存的该段动态功率底限，支持多图层独立底限 */
    uint8_t        is_z_only;
    uint8_t        z_started;
} PrintBlock_t;

typedef struct {
    uint32_t segment_id;
    uint32_t crc32;
} PrintIdempEntry_t;

typedef struct {
    PrintControlHooks_t hooks;

    PrintState_t        state;
    uint32_t            job_id;
    uint32_t            total_segments;
    uint32_t            accepted_segment_id;
    uint32_t            completed_segment_id;
    uint32_t            fault_code;
    uint8_t             input_closed;
    uint16_t            job_min_power;

    /* 队列尾规划终点 */
    int32_t             planned_x_um;
    int32_t             planned_y_um;
    int32_t             planned_z_um;

    /* 64 段静态环形队列 */
    PrintBlock_t        queue[PRINT_QUEUE_CAPACITY];
    uint16_t            q_head;
    uint16_t            q_tail;
    uint16_t            q_count;

    /* 最近 16 段 (segment_id, content_crc32) 幂等去重历史 */
    PrintIdempEntry_t   idemp[PRINT_IDEMP_HISTORY_SIZE];
    uint8_t             idemp_pos;
    uint8_t             idemp_cnt;

    /* 当前执行段与运动插补状态 */
    PrintBlock_t        active;
    uint8_t             has_active;
    float               cur_x_mm;
    float               cur_y_mm;
    float               cur_z_mm;
    float               cur_v_mms;
    uint32_t            last_tick_ms;
    uint8_t             tick_primed;

    /* 上一段结束特征（用于自动判断是否需要空移/锐角/Y向动能阻尼稳定窗） */
    uint8_t             has_prev_xy;
    uint8_t             prev_was_laser_on;
    float               prev_ux;
    float               prev_uy;
    float               prev_dist_mm;
    float               prev_abs_dy_mm;
    float               prev_abs_vy_mms;

    /* 单次长目标 0xFD 闭环执行状态 */
    uint8_t             ss_active;
    uint8_t             ss_inpos_polled;
    uint8_t             ss_arrived_latched;
    uint8_t             ss_arrived_timeout;
    uint32_t            ss_start_ms;
    uint32_t            ss_total_ms;
    uint32_t            ss_inpos_timeout_ms;
    uint32_t            ss_last_poll_ms;
    uint32_t            ss_arrived_ms;
    float               ss_total_dist_mm;
    float               ss_actual_v_mms;
    float               ss_pwm_ref_v_mms;   /* Rosenthal 移动热源短段功率归一化参考速度 (mm/s) */
    float               ss_t_acc_ms;
    float               ss_lag_ms;
    uint16_t            ss_cmd_rpm;

    /* 段间机械阻尼稳定窗（空移->开光 50/100 ms，>35° 锐角 35/100 ms，期间严禁出光） */
    uint8_t             settling_inter;
    uint32_t            inter_settle_start_ms;
    uint32_t            inter_settle_dur_ms;

    /* 暂停/完成机械到位稳定窗 */
    uint8_t             settling_pause;
    uint8_t             settling_done;
    uint32_t            settle_start_ms;

    /* TIM6 1 kHz ISR 共享曲线动态调光上下文（含 RLAG 相位滞后对齐、闭环到位门控与拐角收口保持） */
    volatile uint8_t    isr_armed;
    volatile uint8_t    isr_seen;
    volatile uint8_t    isr_inpos_arrived;
    volatile float      isr_lag_ms;
    volatile uint32_t   isr_elapsed_ms;
    volatile uint32_t   isr_inpos_elapsed_ms;
    volatile float      isr_total_ms;
    volatile float      isr_hard_off_ms;
    volatile float      isr_total_dist_mm;
    volatile float      isr_cruise_v_mms;
    volatile float      isr_pwm_ref_v_mms;  /* 短段热扩散补偿参考速度 (长段恒等于 isr_cruise_v_mms) */
    volatile float      isr_t_acc_ms;
    volatile uint16_t   isr_cmd_permille;
    volatile uint16_t   isr_min_power;
} PrintCtx_t;

static PrintCtx_t s_p;
static float      s_shaper_hz  = (1000.0f / PRINT_ZV_SHAPER_PERIOD_MS); /* 默认 10.0 Hz，独立于会话重置 */
static float      s_vec_lag_ms = (float)PRINT_UART_ALIGN_MS;            /* 纯时间相位延迟 (ms)，与 RLAG 联动，独立于会话重置 */
static float      s_vec_bl_mm  = 0.0f;                                  /* 机械双向回差 (mm)，与 RBL 联动，独立于会话重置 */

void PrintControl_SetShaperFreqHz(float hz)
{
    if (!isfinite(hz))
    {
        s_shaper_hz = 10.0f;
        return;
    }
    if (hz < 5.0f)  hz = 5.0f;
    if (hz > 30.0f) hz = 30.0f;
    s_shaper_hz = hz;
}

float PrintControl_GetShaperFreqHz(void)
{
    return s_shaper_hz;
}

void PrintControl_SetPhaseLagMs(float lag_ms)
{
    if (!isfinite(lag_ms))
    {
        s_vec_lag_ms = (float)PRINT_UART_ALIGN_MS;
        return;
    }
    if (lag_ms < 0.0f)  lag_ms = 0.0f;
    if (lag_ms > 25.0f) lag_ms = 25.0f;
    s_vec_lag_ms = lag_ms;
}

void PrintControl_SetMechBacklashMm(float bl_mm)
{
    if (!isfinite(bl_mm))
    {
        s_vec_bl_mm = 0.0f;
        return;
    }
    if (bl_mm < 0.0f) bl_mm = 0.0f;
    if (bl_mm > 3.0f) bl_mm = 3.0f;
    s_vec_bl_mm = bl_mm;
}

float PrintControl_GetMechBacklashMm(void)
{
    return s_vec_bl_mm;
}

#define PRINT_LAG_MIN_SPEED_MMS     10.0f  /* 自适应缩放速度下限，防止极低速 1/v 发散 */
#define PRINT_LAG_MAX_SPEED_MMS     140.0f /* 自适应缩放速度上限 (覆盖 10..140 mm/s 高精高速域) */
#define PRINT_LAG_EFF_MAX_MS        40.0f  /* 合成有效相位延迟上限 (ms) */

float PrintControl_GetPhaseLagMs(void)
{
    return s_vec_lag_ms;
}

float PrintControl_CalcEffectiveLagMs(float speed_mms)
{
    float base = s_vec_lag_ms;
    float bl   = s_vec_bl_mm;
    if (!isfinite(base) || (base < 0.0f)) base = 0.0f;
    if (!isfinite(bl)   || (bl   < 0.0f)) bl   = 0.0f;
    if (bl <= 1e-5f)
    {
        return (base > PRINT_LAG_EFF_MAX_MS) ? PRINT_LAG_EFF_MAX_MS : base;
    }

    float v = speed_mms;
    if (!isfinite(v) || (v < PRINT_LAG_MIN_SPEED_MMS))
    {
        v = PRINT_LAG_MIN_SPEED_MMS;
    }
    else if (v > PRINT_LAG_MAX_SPEED_MMS)
    {
        v = PRINT_LAG_MAX_SPEED_MMS;
    }

    float eff = base + ((500.0f * bl) / v);
    if (eff < 0.0f) eff = 0.0f;
    if (eff > PRINT_LAG_EFF_MAX_MS) eff = PRINT_LAG_EFF_MAX_MS;
    return eff;
}

static float CalcShaperT0Ms(void)
{
    float hz = s_shaper_hz;
    if (!isfinite(hz) || (hz < 5.0f)) hz = 5.0f;
    if (hz > 30.0f) hz = 30.0f;
    return 1000.0f / hz;
}

static uint32_t CalcAdaptiveYSettleMs(void)
{
    float t0 = CalcShaperT0Ms();
    if (t0 < 40.0f)  t0 = 40.0f;
    if (t0 > 140.0f) t0 = 140.0f;
    return (uint32_t)(t0 + 0.5f);
}

/* ======================== 内部钩子转发与曲线数学 ======================== */

static uint8_t HookCheckInterlock(void)
{
    return (s_p.hooks.check_interlock != NULL) ? s_p.hooks.check_interlock() : 1U;
}

static void HookGetCurrentPosUm(int32_t *x_um, int32_t *y_um, int32_t *z_um)
{
    if (s_p.hooks.get_current_pos_um != NULL)
    {
        s_p.hooks.get_current_pos_um(x_um, y_um, z_um);
    }
    else
    {
        if (x_um != NULL) *x_um = 0;
        if (y_um != NULL) *y_um = 0;
        if (z_um != NULL) *z_um = 0;
    }
}

static void HookSyncPos(float cur_x, float cur_y)
{
    if (s_p.hooks.sync_pos_mm != NULL)
    {
        s_p.hooks.sync_pos_mm(cur_x, cur_y);
    }
}

static uint8_t HookMoveXY(float cur_x, float cur_y, float look_x, float look_y,
                          uint16_t rpm, uint8_t force_send)
{
    if (s_p.hooks.move_xy_abs != NULL)
    {
        return s_p.hooks.move_xy_abs(cur_x, cur_y, look_x, look_y, rpm, force_send);
    }
    return 1U;
}

static uint8_t HookMoveXYCurve(float target_x, float target_y,
                               uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    if (s_p.hooks.move_xy_curve != NULL)
    {
        return s_p.hooks.move_xy_curve(target_x, target_y, rpm, acc, force_send);
    }
    return HookMoveXY(s_p.cur_x_mm, s_p.cur_y_mm, target_x, target_y, rpm, force_send);
}

static uint8_t HookIsXYInPosition(void)
{
    return (s_p.hooks.is_xy_in_position != NULL) ? s_p.hooks.is_xy_in_position() : 1U;
}

static void HookPollXYFlags(void)
{
    if (s_p.hooks.poll_xy_flags != NULL)
    {
        s_p.hooks.poll_xy_flags();
    }
}

static uint32_t HookGetLastCurveMs(void)
{
    return (s_p.hooks.get_last_curve_ms != NULL) ? s_p.hooks.get_last_curve_ms() : 0U;
}

static uint8_t HookStartZGoto(float z_mm, uint16_t rpm, uint32_t now_ms)
{
    if (s_p.hooks.start_z_goto != NULL)
    {
        return s_p.hooks.start_z_goto(z_mm, rpm, now_ms);
    }
    return 1U;
}

static uint8_t HookIsZBusy(void)
{
    return (s_p.hooks.is_z_busy != NULL) ? s_p.hooks.is_z_busy() : 0U;
}

static void HookStopAllMotors(uint32_t now_ms)
{
    if (s_p.hooks.stop_all_motors != NULL)
    {
        s_p.hooks.stop_all_motors(now_ms);
    }
}

static void HookSetLaser(uint16_t permille)
{
    if (s_p.hooks.set_laser != NULL)
    {
        s_p.hooks.set_laser(permille);
    }
    else if (s_p.hooks.set_laser_isr != NULL)
    {
        s_p.hooks.set_laser_isr(permille);
    }
}

static void HookSetLaserIsr(uint16_t permille)
{
    if (s_p.hooks.set_laser_isr != NULL)
    {
        s_p.hooks.set_laser_isr(permille);
    }
    else if (s_p.hooks.set_laser != NULL)
    {
        s_p.hooks.set_laser(permille);
    }
}

static void HookSetFan(uint8_t enabled)
{
    if (s_p.hooks.set_fan != NULL)
    {
        s_p.hooks.set_fan(enabled);
    }
}

static void HookUpdateRtRpm(uint16_t rpm)
{
    if (s_p.hooks.update_rt_rpm != NULL)
    {
        s_p.hooks.update_rt_rpm(rpm);
    }
}

static void HookNotifyEvent(const char *code, const char *detail)
{
    if (s_p.hooks.notify_event != NULL)
    {
        s_p.hooks.notify_event(code, detail);
    }
}

static void HookNotifyUrgent(void)
{
    if (s_p.hooks.notify_urgent != NULL)
    {
        s_p.hooks.notify_urgent();
    }
}

static void DisarmIsrAndLaserOff(void)
{
    uint32_t pm;
    PRINT_IRQ_SAVE(pm);
    s_p.isr_armed         = 0U;
    s_p.isr_inpos_arrived = 0U;
    PRINT_IRQ_RESTORE(pm);
    HookSetLaser(0U);
}

static uint32_t CalcInposWaitMaxMs(uint32_t total_ms)
{
    uint32_t cap = total_ms / 4U;
    if (cap < PRINT_INPOS_WAIT_MAX_MS)
    {
        cap = PRINT_INPOS_WAIT_MAX_MS;
    }
    if (cap > PRINT_INPOS_WAIT_HARD_CAP_MS)
    {
        cap = PRINT_INPOS_WAIT_HARD_CAP_MS;
    }
    return cap;
}

static float CalcMotorScale(float ux, float uy)
{
    float s1 = fabsf(ux - uy);
    float s2 = fabsf(ux + uy);
    float s  = (s1 > s2) ? s1 : s2;
    return (s > 0.01f) ? s : 1.0f;
}

static uint32_t CalcCurveMoveMs(float motor_dist_mm, uint16_t dom_rpm, uint8_t acc)
{
    if ((motor_dist_mm <= 0.0f) || (dom_rpm == 0U))
    {
        return 0U;
    }
    float v_mm_ms = ((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
    float total_ms;
    if (acc == 0U)
    {
        total_ms = motor_dist_mm / v_mm_ms;
    }
    else
    {
        float t_acc_ms = (float)(256U - (uint32_t)acc) * 0.05f * (float)dom_rpm;
        if (motor_dist_mm >= (v_mm_ms * t_acc_ms))
        {
            total_ms = (motor_dist_mm / v_mm_ms) + t_acc_ms;
        }
        else
        {
            total_ms = 2.0f * sqrtf((motor_dist_mm * t_acc_ms) / v_mm_ms);
        }
    }
    return (uint32_t)(total_ms + 0.999f);
}

static void EvalCurveDistVel(float elapsed_ms, float total_dist_mm, float total_ms,
                             float cruise_v_mms, float t_acc_ms,
                             float *out_dist_mm, float *out_vel_mms)
{
    if ((total_dist_mm <= 0.0f) || (total_ms <= 0.0f) || (cruise_v_mms <= 0.0f))
    {
        if (out_dist_mm != NULL) *out_dist_mm = total_dist_mm;
        if (out_vel_mms != NULL) *out_vel_mms = 0.0f;
        return;
    }
    if (elapsed_ms <= 0.0f)
    {
        if (out_dist_mm != NULL) *out_dist_mm = 0.0f;
        if (out_vel_mms != NULL) *out_vel_mms = (t_acc_ms <= 0.01f) ? cruise_v_mms : 0.0f;
        return;
    }
    if (elapsed_ms >= total_ms)
    {
        if (out_dist_mm != NULL) *out_dist_mm = total_dist_mm;
        if (out_vel_mms != NULL) *out_vel_mms = 0.0f;
        return;
    }

    float v_mm_ms = cruise_v_mms * 0.001f;
    float dist    = 0.0f;
    float vel_mms = 0.0f;

    if (t_acc_ms <= 0.01f)
    {
        dist    = v_mm_ms * elapsed_ms;
        vel_mms = cruise_v_mms;
    }
    else
    {
        float half_t   = 0.5f * total_ms;
        float a_mm_ms2 = v_mm_ms / t_acc_ms;
        if (t_acc_ms >= half_t)
        {
            if (elapsed_ms <= half_t)
            {
                dist    = 0.5f * a_mm_ms2 * elapsed_ms * elapsed_ms;
                vel_mms = (a_mm_ms2 * elapsed_ms) * 1000.0f;
            }
            else
            {
                float tr = total_ms - elapsed_ms;
                dist    = total_dist_mm - (0.5f * a_mm_ms2 * tr * tr);
                vel_mms = (a_mm_ms2 * tr) * 1000.0f;
            }
        }
        else
        {
            if (elapsed_ms <= t_acc_ms)
            {
                dist    = 0.5f * a_mm_ms2 * elapsed_ms * elapsed_ms;
                vel_mms = (a_mm_ms2 * elapsed_ms) * 1000.0f;
            }
            else if (elapsed_ms >= (total_ms - t_acc_ms))
            {
                float tr = total_ms - elapsed_ms;
                dist    = total_dist_mm - (0.5f * a_mm_ms2 * tr * tr);
                vel_mms = (a_mm_ms2 * tr) * 1000.0f;
            }
            else
            {
                dist    = (0.5f * v_mm_ms * t_acc_ms) + (v_mm_ms * (elapsed_ms - t_acc_ms));
                vel_mms = cruise_v_mms;
            }
        }
    }

    if (dist < 0.0f) dist = 0.0f;
    if (dist > total_dist_mm) dist = total_dist_mm;
    if (vel_mms < 0.0f) vel_mms = 0.0f;
    if (vel_mms > cruise_v_mms) vel_mms = cruise_v_mms;
    if (out_dist_mm != NULL) *out_dist_mm = dist;
    if (out_vel_mms != NULL) *out_vel_mms = vel_mms;
}

static void PutLe32(uint8_t *dst, uint32_t v)
{
    dst[0] = (uint8_t)(v & 0xFFUL);
    dst[1] = (uint8_t)((v >> 8) & 0xFFUL);
    dst[2] = (uint8_t)((v >> 16) & 0xFFUL);
    dst[3] = (uint8_t)((v >> 24) & 0xFFUL);
}

static void PutLe16(uint8_t *dst, uint16_t v)
{
    dst[0] = (uint8_t)(v & 0xFFU);
    dst[1] = (uint8_t)((v >> 8) & 0xFFU);
}

/* 规范小端打包计算段内容 CRC32，避免结构体内存对齐填充导致幂等校验失真 */
static uint32_t ComputeSegmentCrc(const PrintSegment_t *s)
{
    uint8_t raw[28];
    PutLe32(raw + 0U,  s->job_id);
    PutLe32(raw + 4U,  s->segment_id);
    PutLe32(raw + 8U,  (uint32_t)s->x_um);
    PutLe32(raw + 12U, (uint32_t)s->y_um);
    PutLe32(raw + 16U, (uint32_t)s->z_um);
    PutLe32(raw + 20U, s->feed_um_s);
    PutLe16(raw + 24U, s->laser_permille);
    PutLe16(raw + 26U, s->fan_permille);
    return Crc32_Calc(raw, sizeof(raw));
}

static void RecordIdemp(uint32_t seg_id, uint32_t crc)
{
    s_p.idemp[s_p.idemp_pos].segment_id = seg_id;
    s_p.idemp[s_p.idemp_pos].crc32      = crc;
    s_p.idemp_pos = (uint8_t)((s_p.idemp_pos + 1U) % PRINT_IDEMP_HISTORY_SIZE);
    if (s_p.idemp_cnt < PRINT_IDEMP_HISTORY_SIZE)
    {
        s_p.idemp_cnt++;
    }
}

/* 返回：1=命中同 ID 同内容(幂等)，2=命中同 ID 异内容(冲突)，0=未在缓存中 */
static uint8_t CheckIdempCache(uint32_t seg_id, uint32_t crc)
{
    if ((s_p.has_active != 0U) && (s_p.active.seg.segment_id == seg_id))
    {
        return (s_p.active.crc32 == crc) ? 1U : 2U;
    }

    for (uint16_t i = 0U; i < s_p.q_count; i++)
    {
        uint16_t idx = (uint16_t)((s_p.q_head + i) % PRINT_QUEUE_CAPACITY);
        if (s_p.queue[idx].seg.segment_id == seg_id)
        {
            return (s_p.queue[idx].crc32 == crc) ? 1U : 2U;
        }
    }

    for (uint8_t i = 0U; i < s_p.idemp_cnt; i++)
    {
        if (s_p.idemp[i].segment_id == seg_id)
        {
            return (s_p.idemp[i].crc32 == crc) ? 1U : 2U;
        }
    }

    return 0U;
}

static PrintBlock_t *QueueAt(uint16_t offset)
{
    return &s_p.queue[(s_p.q_head + offset) % PRINT_QUEUE_CAPACITY];
}

/* 计算相邻两段 XY 路径的最大允许衔接速度（激光开关跳变、Z 换层或 >35° 锐角折返降速至 0） */
static float CalcJunctionSpeed(const PrintBlock_t *prev, const PrintBlock_t *next)
{
    if ((prev == NULL) || (next == NULL))
    {
        return 0.0f;
    }
    if ((prev->is_z_only != 0U) || (next->is_z_only != 0U))
    {
        return 0.0f;
    }
    uint8_t prev_on = (prev->seg.laser_permille > 0U) ? 1U : 0U;
    uint8_t next_on = (next->seg.laser_permille > 0U) ? 1U : 0U;
    if ((prev_on != next_on) || (prev_on == 0U))
    {
        return 0.0f;
    }

    float max_v = (prev->nominal_v_mms < next->nominal_v_mms) ? prev->nominal_v_mms : next->nominal_v_mms;
    float dot   = (prev->ux * next->ux) + (prev->uy * next->uy);
    if (dot >= 0.9995f)
    {
        return max_v;
    }
    if (dot < PRINT_SMOOTH_COS_TH)
    {
        /* 折角 >= 25°（含 90° 矩形/网格拐角）：在拐点完整停稳，消除过冲圆角与抖动 */
        return 0.0f;
    }

    float sin_half = sqrtf(0.5f * (1.0f + dot));
    if (sin_half >= 0.9995f)
    {
        return max_v;
    }
    float v_j = sqrtf((PRINT_XY_ACCEL_MM_S2 * PRINT_JUNCTION_DEV_MM * sin_half) / (1.0f - sin_half));
    return (v_j < max_v) ? v_j : max_v;
}

static void RecalcLookahead(void)
{
    if (s_p.q_count == 0U)
    {
        if (s_p.has_active != 0U)
        {
            s_p.active.exit_v_mms = 0.0f;
        }
        return;
    }

    PrintBlock_t *tail = QueueAt((uint16_t)(s_p.q_count - 1U));
    tail->exit_v_mms = 0.0f;

    for (int32_t i = (int32_t)s_p.q_count - 1; i >= 0; i--)
    {
        PrintBlock_t *cur = QueueAt((uint16_t)i);
        float max_v_from_exit = sqrtf((cur->exit_v_mms * cur->exit_v_mms) +
                                      (2.0f * PRINT_XY_ACCEL_MM_S2 * cur->length_mm));
        float entry_cap = (cur->nominal_v_mms < max_v_from_exit) ? cur->nominal_v_mms : max_v_from_exit;

        if (i > 0)
        {
            PrintBlock_t *prev = QueueAt((uint16_t)(i - 1));
            float jv = CalcJunctionSpeed(prev, cur);
            cur->max_entry_v_mms = (entry_cap < jv) ? entry_cap : jv;
            prev->exit_v_mms     = cur->max_entry_v_mms;
        }
        else
        {
            cur->max_entry_v_mms = entry_cap;
        }
    }

    if (s_p.has_active != 0U)
    {
        PrintBlock_t *first = QueueAt(0U);
        float jv = CalcJunctionSpeed(&s_p.active, first);
        s_p.active.exit_v_mms = (first->max_entry_v_mms < jv) ? first->max_entry_v_mms : jv;
    }
}

/* 40W 恒定线能量密度（GRBL M4 + FluidNC speed_map 二极管起辉死区线性化）动态 PWM：
 *   - 速度低于 cutoff（max(1.5 mm/s, 6% 巡航速)）时瞬时灭光，杜绝起止与拐角积热黑点；
 *   - 默认 M4 模式（min_floor == 0）下，针对蓝光二极管 ~4.5% (45‰) 起辉死区做真实光功率线性映射：
 *       PWM = P_th + (cmd - P_th) * (v_cur / v_nom)  (cmd > P_th)
 *     使真实光学功率 P_opt ∝ (PWM - P_th) 严格与速度成正比：起止点有效烧灼力趋近 0（零黑点），
 *     同时避免低功率高速加减速段跌破起辉阈值导致断线发虚；
 *   - 若显式配置了非零 min_floor，仅作极低速托底 max(min_floor, cmd * ratio)，绝不抬高整段坡道。
 */
static float CalcLaserCutoffSpeed(float v_nom)
{
    if (v_nom <= 0.01f)
    {
        return PRINT_LASER_CUTOFF_MM_S;
    }
    if (v_nom < (2.0f * PRINT_LASER_CUTOFF_MM_S))
    {
        return 0.4f * v_nom;
    }
    /* 统一以 1.5 mm/s 作为静止/起停灭光门槛，严禁随 80 mm/s 巡航速等比放大到 4.8 mm/s 导致连续微曲线全程灭光 */
    return PRINT_LASER_CUTOFF_MM_S;
}

static uint16_t CalcDynamicLaserPwmWithFloor(uint16_t cmd_permille, uint16_t min_floor,
                                             float v_cur, float v_nom)
{
    float cutoff = CalcLaserCutoffSpeed(v_nom);
    if ((cmd_permille == 0U) || (v_cur < cutoff) || (v_nom <= 0.01f))
    {
        return 0U;
    }
    float ratio = v_cur / v_nom;
    if (ratio < 0.0f) ratio = 0.0f;
    if (ratio > 1.0f) ratio = 1.0f;

    float p_f;
    if (min_floor == 0U)
    {
        if (cmd_permille > PRINT_DIODE_THRESH_PERMILLE)
        {
            p_f = (float)PRINT_DIODE_THRESH_PERMILLE +
                  ((float)(cmd_permille - PRINT_DIODE_THRESH_PERMILLE) * ratio);
        }
        else
        {
            p_f = (float)cmd_permille * ratio;
        }
    }
    else
    {
        p_f = (float)cmd_permille * ratio;
        uint16_t p_min = (min_floor < cmd_permille) ? min_floor : cmd_permille;
        if (p_f < (float)p_min)
        {
            p_f = (float)p_min;
        }
    }
    if (p_f > (float)cmd_permille)
    {
        p_f = (float)cmd_permille;
    }
    return (uint16_t)(p_f + 0.5f);
}

static uint16_t CalcDynamicLaserPwm(uint16_t cmd_permille, float v_cur, float v_nom)
{
    uint16_t min_floor = (s_p.has_active != 0U) ? s_p.active.min_power_permille : s_p.job_min_power;
    return CalcDynamicLaserPwmWithFloor(cmd_permille, min_floor, v_cur, v_nom);
}

/* 短段热扩散补偿参考速度（解耦“机械 ZV 柔顺零波浪”与“短线足额碳化”）：
 *   - 机械侧严守 acc<=244 (100 ms ZV 零振斜坡)，绝不猛踹悬臂；
 *   - 长段能达巡航速时 v_ref == cruise_v_mms（与标准 M4 100% 恒等）；
 *   - 短段处于三角形加减速（v_peak < cruise_v_mms）时，按 Rosenthal 移动点热源表面温升定律
 *     (ΔT ∝ P / sqrt(v)) 取几何均值 v_ref = sqrt(v_peak * cruise_v_mms)，使段中峰值功率按
 *     sqrt(v_peak / cruise_v_mms) 平滑补偿热传导损耗，同时起止边缘 v->0 仍严格收敛至 <=90‰ 零烧穿。 */
static float CalcShortSegThermalRefV(float total_ms, float t_acc_ms, float cruise_v_mms)
{
    if ((cruise_v_mms <= 0.01f) || (t_acc_ms <= 0.01f) || (total_ms <= 0.01f))
    {
        return cruise_v_mms;
    }
    if (total_ms >= (2.0f * t_acc_ms))
    {
        return cruise_v_mms;
    }
    float v_peak = cruise_v_mms * ((0.5f * total_ms) / t_acc_ms);
    if (v_peak >= cruise_v_mms)
    {
        return cruise_v_mms;
    }
    if (v_peak < 1.0f)
    {
        v_peak = 1.0f;
    }
    float v_ref = sqrtf(v_peak * cruise_v_mms);
    if ((cruise_v_mms > PRINT_SLOW_CUT_V_MMS) && (v_ref < PRINT_SLOW_CUT_V_MMS))
    {
        v_ref = PRINT_SLOW_CUT_V_MMS;
    }
    if (v_ref > cruise_v_mms)
    {
        v_ref = cruise_v_mms;
    }
    return v_ref;
}

/* 拐角与起止点起辉/收口温和功率：
 * - 慢速切割 (<=15 mm/s)：加减速距离 < 0.15 mm，采用 75% 巡航功率，确保瓦楞纸板/椴木板拐角完全切透不断连；
 * - 高速雕刻 (>15 mm/s)：默认 M4 模式 (min_floor==0) 下取 min(45% 巡航功率, 90‰)，
 *   既保留 200‰ 小字模 90‰ 清晰拐角，又防止 450‰~800‰ 高密 45° 排线在 100 ms ZV 起停斜坡边缘积热烧穿。 */
static uint16_t CalcCornerHoldPwm(uint16_t cmd_permille, uint16_t min_floor, float cruise_v_mms)
{
    if (cmd_permille == 0U)
    {
        return 0U;
    }
    float hold_f;
    if (cruise_v_mms <= PRINT_SLOW_CUT_V_MMS)
    {
        hold_f = (float)cmd_permille * 0.75f;
    }
    else
    {
        hold_f = (float)cmd_permille * 0.45f;
        if ((min_floor == 0U) && (hold_f > (float)PRINT_ENGRAVE_HOLD_MAX_PERMILLE))
        {
            hold_f = (float)PRINT_ENGRAVE_HOLD_MAX_PERMILLE;
        }
    }
    if (hold_f < (float)PRINT_DIODE_THRESH_PERMILLE)
    {
        hold_f = (float)PRINT_DIODE_THRESH_PERMILLE;
    }
    if ((min_floor > 0U) && (hold_f < (float)min_floor))
    {
        hold_f = (float)min_floor;
    }
    if (hold_f > (float)cmd_permille)
    {
        hold_f = (float)cmd_permille;
    }
    return (uint16_t)(hold_f + 0.5f);
}

static uint16_t SpeedToCoreXYRpm(float speed_mms)
{
    float rpm_f = (speed_mms * 60.0f) / COREXY_BELT_MM_PER_REV;
    if (rpm_f < (float)PRINT_XY_MIN_RPM) rpm_f = (float)PRINT_XY_MIN_RPM;
    if (rpm_f > (float)MOTION_MAX_RPM) rpm_f = (float)MOTION_MAX_RPM;
    return (uint16_t)(rpm_f + 0.5f);
}

static uint16_t SpeedToZRpm(float speed_mms)
{
    float rpm_f = (speed_mms * 60.0f) / Z_LEAD_MM_PER_REV;
    if (rpm_f < (float)PRINT_Z_MIN_RPM) rpm_f = (float)PRINT_Z_MIN_RPM;
    if (rpm_f > (float)PRINT_Z_MAX_RPM) rpm_f = (float)PRINT_Z_MAX_RPM;
    return (uint16_t)(rpm_f + 0.5f);
}

static uint8_t PopNextActiveBlock(void)
{
    if (s_p.q_count == 0U)
    {
        return 0U;
    }
    s_p.active     = s_p.queue[s_p.q_head];
    s_p.q_head     = (uint16_t)((s_p.q_head + 1U) % PRINT_QUEUE_CAPACITY);
    s_p.q_count--;
    s_p.has_active = 1U;
    s_p.ss_active  = 0U;
    RecalcLookahead();
    return 1U;
}

static void EnterPausedState(uint32_t seg_ref)
{
    DisarmIsrAndLaserOff();
    HookUpdateRtRpm(0U);
    s_p.cur_v_mms      = 0.0f;
    s_p.ss_active      = 0U;
    s_p.settling_inter = 0U;
    s_p.settling_pause = 0U;
    s_p.state          = PRINT_STATE_PAUSED;

    char detail[48];
    (void)snprintf(detail, sizeof(detail), "JOB=%lu,SEG=%lu",
                   (unsigned long)s_p.job_id, (unsigned long)seg_ref);
    HookNotifyEvent("PRINT_PAUSED", detail);
    HookNotifyUrgent();
}

/* 判断当前 XY 段是否采用单次长目标 0xFD 原生曲线直达 */
static uint8_t ShouldUseSingleShotCurve(const PrintBlock_t *blk)
{
    if ((blk == NULL) || (blk->is_z_only != 0U) || (s_p.hooks.move_xy_curve == NULL))
    {
        return 0U;
    }
    /* 空移段一律单次长目标 0xFD 闭环到位，杜绝提前开光斜线与丝杆/皮带抖动 */
    if (blk->seg.laser_permille == 0U)
    {
        return 1U;
    }
    /* 已在零前瞻连续流中推进过距离的段绝不中途切回单次 0xFD（避免段末减速至 1.5 mm/s 时突发模式翻转或零余量卡死） */
    if (blk->done_mm > 0.0f)
    {
        return 0U;
    }
    /* 连续衔接门槛：常规/高速保持 1.5 mm/s（与连续流最低巡航速一致），<3 mm/s 极慢切割自适应下探至 0.4*v_nom */
    float cut_th = CalcLaserCutoffSpeed(blk->nominal_v_mms);
    if (cut_th > PRINT_LASER_CUTOFF_MM_S)
    {
        cut_th = PRINT_LASER_CUTOFF_MM_S;
    }
    if ((s_p.cur_v_mms >= cut_th) || (blk->exit_v_mms >= cut_th))
    {
        return 0U;
    }
    return 1U;
}

/* 判断当前新弹出 XY 段前是否需要插入机械阻尼稳定窗：
 *   - 含显著 Y 向位移（>=0.8 mm）的空移后开光：100 ms（覆盖 ~1 个 10 Hz 悬臂点头周期，彻底消振）；
 *   - 常规短/纯 X 空移后开光：50 ms；
 *   - 锐角（>35°，含 90° 拐角）连续开光：若上一段含高速 Y 轴位移（>=0.8 mm 且 |vy|>=15 mm/s，如方框右边转底边）
 *     则同样等待 100 ms 充分消散重型 X 龙门刹车余振，慢速切割拐角保持 35 ms。
 */
static uint32_t CalcInterSegmentSettleMs(const PrintBlock_t *next_blk)
{
    if ((next_blk == NULL) || (next_blk->is_z_only != 0U) || (s_p.has_prev_xy == 0U))
    {
        return 0U;
    }
    if (next_blk->seg.laser_permille == 0U)
    {
        return 0U;
    }
    uint32_t y_settle_ms = CalcAdaptiveYSettleMs();
    if (s_p.prev_was_laser_on == 0U)
    {
        /* 极短微空移 (<=2.0 mm 且 |dy|<=1.2 mm，如平行版画斜纹行间跳步)：电机峰值速极低、动能不足长空移 5%，
         * 采用 15 ms 轻量稳态窗；中长距含 Y 空移仍严格守住 100 ms 完整 10 Hz 阻尼周期防波浪。 */
        if ((s_p.prev_dist_mm <= PRINT_MICRO_RAPID_DIST_MM) &&
            (s_p.prev_abs_dy_mm <= PRINT_MICRO_RAPID_DY_MM))
        {
            return PRINT_MICRO_RAPID_SETTLE_MS;
        }
        return (s_p.prev_abs_dy_mm >= PRINT_RAPID_Y_SETTLE_TH_MM)
                   ? y_settle_ms
                   : PRINT_RAPID_SETTLE_MS;
    }
    float dot = (s_p.prev_ux * next_blk->ux) + (s_p.prev_uy * next_blk->uy);
    if (dot < PRINT_SHARP_COS_TH)
    {
        if ((s_p.prev_abs_dy_mm >= PRINT_RAPID_Y_SETTLE_TH_MM) &&
            (s_p.prev_abs_vy_mms >= PRINT_CORNER_Y_DAMP_V_MMS))
        {
            return y_settle_ms;
        }
        return PRINT_CORNER_SETTLE_MS;
    }
    return 0U;
}

/* 连续时间 ZV 零振动斜坡整形（借鉴 Klipper Input Shaper 底层 Sinc 传递零点定理）：
 *   - 按可调共振频率 s_shaper_hz (默认 10.0 Hz, 范围 5.0..30.0 Hz) 动态计算 T0 = 1000 / f0 (ms)，
 *     令加减速斜坡时长 t_acc = (256 - acc) * 0.05 * dom_rpm 精确贴合 T0，使前后半段振铃 180° 反相抵消；
 *   - 低速段（<22 RPM）动能极微保持敏捷响应，>=22 RPM 雕刻与含 Y 空移启用动态 ZV 整形并避开半周期禁区。
 */
static uint8_t SelectZvShapedCurveAcc(float motor_dist_mm, uint16_t dom_rpm,
                                      uint8_t is_rapid, uint8_t has_y)
{
    if (dom_rpm == 0U)
    {
        return (is_rapid != 0U) ? PRINT_RAPID_CURVE_ACC : PRINT_VEC_CURVE_ACC;
    }

    float t0_ms = CalcShaperT0Ms();

    if (is_rapid != 0U)
    {
        if (has_y == 0U)
        {
            return PRINT_RAPID_CURVE_ACC;
        }
        /* 含 Y 空移：按实时 T0 动态求解 ZV 零振 acc，钳位在 [180, 238] */
        float delta_f = t0_ms / (0.05f * (float)dom_rpm);
        int32_t acc   = 256 - (int32_t)(delta_f + 0.5f);
        if (acc < 180) acc = 180;
        if (acc > 238) acc = 238;
        return (uint8_t)acc;
    }

    /* 雕刻段：低速段 (<22 RPM ≈ 14.7 mm/s) 动能极低、实测零波浪，保持 232 敏捷起步；
     * >=22 RPM（覆盖 20/30/40 mm/s 全部中高档）统一启用动态连续时间 ZV 零振动斜坡整形。
     */
    if (dom_rpm < 22U)
    {
        return PRINT_VEC_CURVE_ACC;
    }

    {
        float v_mm_ms   = ((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
        float t_target  = t0_ms; /* 1.0 * T0 零点 */
        /* 极短雕刻段防止加减速占满全段，适当收紧但不落入 [0.30, 0.62]*T0 半周期共振峰；
         * 严格守住 acc <= 244（170 RPM 对应 102 ms ≈ 1.0*T0 零振点），杜绝暴力加速引发 X 轴 10 Hz 大波浪，
         * 短段激光功率衰减改由纯光学 Rosenthal 热扩散参考速度 v_ref 独立补偿。 */
        if (motor_dist_mm > 0.1f)
        {
            float t_cap = (0.76f * motor_dist_mm) / v_mm_ms; /* d_acc <= 0.38 * L */
            if (t_cap < t_target)
            {
                t_target = t_cap;
                float lo_forbid = 0.30f * t0_ms;
                float hi_forbid = 0.62f * t0_ms;
                if ((t_target > lo_forbid) && (t_target < hi_forbid))
                {
                    t_target = lo_forbid;
                }
            }
        }
        if (t_target < 20.0f) t_target = 20.0f;
        float delta_f = t_target / (0.05f * (float)dom_rpm);
        int32_t acc   = 256 - (int32_t)(delta_f + 0.5f);
        /* 中低速与短段严格守住 acc <= 244 防暴力加速激振；高转速段 (dom_rpm > 180) 且仍为完整 1.0*T0 零振斜坡时，
         * 允许按真实 T0 上浮至 acc <= 249 (使 255~297 RPM 精准锁定 100 ms 零振点，不落入 150 ms 1.5*T0 共振峰)。 */
        int32_t max_acc = ((dom_rpm > 180U) && (t_target >= (0.90f * t0_ms))) ? 249 : 244;
        if (acc < 150) acc = 150;
        if (acc > max_acc) acc = max_acc;
        return (uint8_t)acc;
    }
}

/* 启动当前活动段的单次长目标 0xFD 原生曲线运动 */
static uint8_t LaunchSingleShotBlock(uint32_t now_ms)
{
    float rem_mm = s_p.active.length_mm - s_p.active.done_mm;
    if (rem_mm <= 0.0005f)
    {
        return 1U;
    }

    uint8_t is_rapid = (s_p.active.seg.laser_permille == 0U) ? 1U : 0U;
    uint8_t has_y    = (fabsf(s_p.active.uy) > 0.25f) ? 1U : 0U;
    float target_v_mms = s_p.active.nominal_v_mms;
    if ((is_rapid != 0U) && (has_y != 0U) && (target_v_mms > PRINT_RAPID_Y_MAX_MMS))
    {
        /* 含 Y 分量的空移段主动柔和限速，防止重型 X 龙门急停猛踹 40W 悬臂激光头 */
        target_v_mms = PRINT_RAPID_Y_MAX_MMS;
    }

    float mscale = CalcMotorScale(s_p.active.ux, s_p.active.uy);
    uint16_t dom_rpm = SpeedToCoreXYRpm(target_v_mms * mscale);
    float actual_v_mms = (((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60.0f) / mscale;
    uint8_t acc = SelectZvShapedCurveAcc(rem_mm * mscale, dom_rpm, is_rapid, has_y);
    uint32_t total_ms = CalcCurveMoveMs(rem_mm * mscale, dom_rpm, acc);
    if (total_ms < 1U) total_ms = 1U;
    float t_acc_ms = (float)(256U - (uint32_t)acc) * 0.05f * (float)dom_rpm;

    if (HookMoveXYCurve(s_p.active.end_x_mm, s_p.active.end_y_mm, dom_rpm, acc, 1U) == 0U)
    {
        PrintControl_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "XY_CURVE_TX_ERR");
        return 0U;
    }

    /* 采纳双电机实际最大曲线耗时（覆盖 skew_xy 斜切补偿与从电机整数 RPM 取整导致的竖边/斜边加长耗时） */
    uint32_t hw_ms = HookGetLastCurveMs();
    if (hw_ms > total_ms)
    {
        total_ms = hw_ms;
        if ((float)total_ms > (2.0f * t_acc_ms))
        {
            float eff_v = rem_mm / (((float)total_ms - t_acc_ms) * 0.001f);
            if ((eff_v >= 0.2f) && (eff_v < actual_v_mms))
            {
                actual_v_mms = eff_v;
            }
        }
    }

    uint32_t launch_ms = now_ms;
#if defined(__arm__) || defined(__thumb__)
    /* CoreXYKin_MoveToAbsTargetMM(force_send=1) 可能插入 3 ms 串口 IDLE 间隙，发帧后立即重读 HAL_GetTick() 对齐真实起点 */
    launch_ms = HAL_GetTick();
#endif

    uint32_t inpos_timeout_ms = CalcInposWaitMaxMs(total_ms);
    uint32_t hold_ms = (is_rapid != 0U)
                           ? 0U
                           : ((actual_v_mms <= PRINT_SLOW_CUT_V_MMS)
                                  ? (uint32_t)PRINT_SLOW_CUT_OFF_HOLD_MS
                                  : (uint32_t)PRINT_LASER_OFF_HOLD_MS);

    s_p.ss_active           = 1U;
    s_p.ss_inpos_polled     = 0U;
    s_p.ss_arrived_latched  = 0U;
    s_p.ss_arrived_timeout  = 0U;
    s_p.ss_start_ms         = launch_ms;
    s_p.ss_total_ms         = total_ms;
    s_p.ss_inpos_timeout_ms = inpos_timeout_ms;
    s_p.ss_last_poll_ms     = launch_ms;
    s_p.ss_arrived_ms       = 0U;
    s_p.ss_total_dist_mm    = rem_mm;
    s_p.ss_actual_v_mms     = actual_v_mms;
    s_p.ss_pwm_ref_v_mms    = CalcShortSegThermalRefV((float)total_ms, t_acc_ms, actual_v_mms);
    s_p.ss_t_acc_ms         = t_acc_ms;
    s_p.ss_lag_ms           = PrintControl_CalcEffectiveLagMs(actual_v_mms);
    s_p.ss_cmd_rpm          = dom_rpm;

    HookUpdateRtRpm(dom_rpm);
    HookSetFan((s_p.active.seg.fan_permille > 0U) ? 1U : 0U);

    if (is_rapid == 0U)
    {
        uint32_t pm;
        PRINT_IRQ_SAVE(pm);
        s_p.isr_seen             = 0U;
        s_p.isr_inpos_arrived    = 0U;
        s_p.isr_lag_ms           = s_p.ss_lag_ms;
        s_p.isr_elapsed_ms       = 0UL;
        s_p.isr_inpos_elapsed_ms = 0UL;
        s_p.isr_total_ms         = (float)total_ms;
        s_p.isr_hard_off_ms      = (actual_v_mms <= PRINT_SLOW_CUT_V_MMS)
                                       ? (float)(total_ms + inpos_timeout_ms + hold_ms + 20U)
                                       : (float)(total_ms + hold_ms);
        s_p.isr_total_dist_mm    = rem_mm;
        s_p.isr_cruise_v_mms     = actual_v_mms;
        s_p.isr_pwm_ref_v_mms    = s_p.ss_pwm_ref_v_mms;
        s_p.isr_t_acc_ms         = t_acc_ms;
        s_p.isr_cmd_permille     = s_p.active.seg.laser_permille;
        s_p.isr_min_power        = s_p.active.min_power_permille;
        s_p.isr_armed            = 1U;
        PRINT_IRQ_RESTORE(pm);
    }
    else
    {
        uint32_t pm;
        PRINT_IRQ_SAVE(pm);
        s_p.isr_armed         = 0U;
        s_p.isr_seen          = 0U;
        s_p.isr_inpos_arrived = 0U;
        s_p.isr_elapsed_ms    = 0UL;
        PRINT_IRQ_RESTORE(pm);
        HookSetLaser(0U);
    }
    return 1U;
}

static void CompleteActiveXYSegment(uint32_t now_ms, uint8_t keep_beam_running)
{
    s_p.has_prev_xy       = 1U;
    s_p.prev_was_laser_on = (s_p.active.seg.laser_permille > 0U) ? 1U : 0U;
    s_p.prev_ux           = s_p.active.ux;
    s_p.prev_uy           = s_p.active.uy;
    s_p.prev_dist_mm      = s_p.active.length_mm;
    s_p.prev_abs_dy_mm    = fabsf(s_p.active.end_y_mm - s_p.active.start_y_mm);
    s_p.prev_abs_vy_mms   = ((s_p.ss_actual_v_mms > 0.0f) ? s_p.ss_actual_v_mms : s_p.active.nominal_v_mms) *
                            fabsf(s_p.active.uy);

    s_p.completed_segment_id = s_p.active.seg.segment_id;
    s_p.has_active           = 0U;
    s_p.ss_active            = 0U;
    s_p.ss_inpos_polled      = 0U;
    s_p.ss_arrived_latched   = 0U;
    s_p.ss_arrived_timeout   = 0U;

    if (keep_beam_running == 0U)
    {
        DisarmIsrAndLaserOff();
    }

    if (s_p.state == PRINT_STATE_PAUSING)
    {
        DisarmIsrAndLaserOff();
        s_p.cur_v_mms       = 0.0f;
        s_p.settling_pause  = 1U;
        s_p.settle_start_ms = now_ms;
        HookUpdateRtRpm(0U);
        return;
    }

    if (s_p.q_count == 0U)
    {
        DisarmIsrAndLaserOff();
        s_p.cur_v_mms = 0.0f;
        HookUpdateRtRpm(0U);
        if ((s_p.input_closed != 0U) && (s_p.completed_segment_id >= s_p.total_segments))
        {
            s_p.settling_done   = 1U;
            s_p.settle_start_ms = now_ms;
        }
        else
        {
            char detail[48];
            (void)snprintf(detail, sizeof(detail), "JOB=%lu,SEG=%lu",
                           (unsigned long)s_p.job_id, (unsigned long)s_p.completed_segment_id);
            HookNotifyEvent("PRINT_UNDERRUN", detail);
            EnterPausedState(s_p.completed_segment_id);
        }
    }
    else if (keep_beam_running == 0U)
    {
        s_p.cur_v_mms = 0.0f;
    }
}

/* ======================== 公共生命周期与流控接口 ======================== */

void PrintControl_Init(void)
{
    PrintControlHooks_t saved_hooks = s_p.hooks;
    uint32_t pm;
    PRINT_IRQ_SAVE(pm);
    s_p.isr_armed = 0U;
    PRINT_IRQ_RESTORE(pm);

    memset(&s_p, 0, sizeof(s_p));
    s_p.hooks = saved_hooks;
    s_p.state = PRINT_STATE_IDLE;
    HookSetLaser(0U);
}

void PrintControl_SetHooks(const PrintControlHooks_t *hooks)
{
    if (hooks != NULL)
    {
        s_p.hooks = *hooks;
    }
    else
    {
        memset(&s_p.hooks, 0, sizeof(s_p.hooks));
    }
}

uint8_t PrintControl_IsActive(void)
{
    return ((s_p.state == PRINT_STATE_BUFFERING) ||
            (s_p.state == PRINT_STATE_RUNNING)   ||
            (s_p.state == PRINT_STATE_PAUSING)   ||
            (s_p.state == PRINT_STATE_PAUSED)) ? 1U : 0U;
}

uint8_t PrintControl_IsExecuting(void)
{
    return ((s_p.state == PRINT_STATE_RUNNING) ||
            (s_p.state == PRINT_STATE_PAUSING)) ? 1U : 0U;
}

uint8_t PrintControl_IsSingleShotMoving(void)
{
    return ((s_p.state == PRINT_STATE_RUNNING) &&
            (s_p.ss_active != 0U)) ? 1U : 0U;
}

uint8_t PrintControl_IsPollingFlags(void)
{
    return ((s_p.state == PRINT_STATE_RUNNING) &&
            (s_p.ss_active != 0U) &&
            (s_p.ss_inpos_polled != 0U)) ? 1U : 0U;
}

PrintResult_t PrintControl_SetMinPower(uint16_t min_power_permille)
{
    if (min_power_permille > 1000U)
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }
    if (PrintControl_IsActive() == 0U)
    {
        return PRINT_RESULT_BAD_STATE;
    }
    s_p.job_min_power = min_power_permille;
    return PRINT_RESULT_OK;
}

PrintResult_t PrintControl_Begin(const PrintJob_t *job)
{
    if ((job == NULL) || (job->job_id == 0UL) || (job->total_segments == 0UL))
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }

    if ((s_p.state == PRINT_STATE_BUFFERING) &&
        (s_p.job_id == job->job_id) &&
        (s_p.total_segments == job->total_segments) &&
        (s_p.accepted_segment_id == 0UL))
    {
        return PRINT_RESULT_OK;
    }

    if (PrintControl_IsActive() != 0U)
    {
        return PRINT_RESULT_BUSY;
    }

    if (HookCheckInterlock() == 0U)
    {
        return PRINT_RESULT_INTERLOCK;
    }

    DisarmIsrAndLaserOff();

    int32_t sx = 0, sy = 0, sz = 0;
    HookGetCurrentPosUm(&sx, &sy, &sz);

    s_p.state                = PRINT_STATE_BUFFERING;
    s_p.job_id               = job->job_id;
    s_p.total_segments       = job->total_segments;
    s_p.accepted_segment_id  = 0UL;
    s_p.completed_segment_id = 0UL;
    s_p.fault_code           = (uint32_t)PRINT_FAULT_NONE;
    s_p.input_closed         = 0U;
    s_p.job_min_power        = 0U;

    s_p.planned_x_um         = sx;
    s_p.planned_y_um         = sy;
    s_p.planned_z_um         = sz;
    s_p.cur_x_mm             = (float)sx * 0.001f;
    s_p.cur_y_mm             = (float)sy * 0.001f;
    s_p.cur_z_mm             = (float)sz * 0.001f;

    s_p.q_head               = 0U;
    s_p.q_tail               = 0U;
    s_p.q_count              = 0U;
    s_p.idemp_pos            = 0U;
    s_p.idemp_cnt            = 0U;
    s_p.has_active           = 0U;
    s_p.cur_v_mms            = 0.0f;
    s_p.tick_primed          = 0U;
    s_p.has_prev_xy          = 0U;
    s_p.prev_was_laser_on    = 0U;
    s_p.prev_abs_dy_mm       = 0.0f;
    s_p.prev_abs_vy_mms      = 0.0f;
    s_p.ss_active            = 0U;
    s_p.ss_inpos_polled      = 0U;
    s_p.ss_arrived_latched   = 0U;
    s_p.ss_arrived_timeout   = 0U;
    s_p.settling_inter       = 0U;
    s_p.settling_pause       = 0U;
    s_p.settling_done        = 0U;

    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

PrintResult_t PrintControl_Submit(const PrintSegment_t *segment)
{
    if (segment == NULL)
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }

    if ((PrintControl_IsActive() == 0U) || (s_p.input_closed != 0U))
    {
        return PRINT_RESULT_BAD_STATE;
    }

    if ((segment->job_id != s_p.job_id) ||
        (segment->segment_id == 0UL) ||
        (segment->segment_id > s_p.total_segments))
    {
        return PRINT_RESULT_SEQUENCE;
    }

    uint32_t seg_crc = ComputeSegmentCrc(segment);

    if (segment->segment_id <= s_p.accepted_segment_id)
    {
        uint8_t hit = CheckIdempCache(segment->segment_id, seg_crc);
        return (hit == 1U) ? PRINT_RESULT_OK : PRINT_RESULT_SEQUENCE;
    }

    if (segment->segment_id != (s_p.accepted_segment_id + 1UL))
    {
        return PRINT_RESULT_SEQUENCE;
    }

    if ((segment->x_um < 0) || (segment->x_um > PRINT_MAX_X_UM) ||
        (segment->y_um < 0) || (segment->y_um > PRINT_MAX_Y_UM) ||
        (segment->z_um > 0) || (segment->z_um < PRINT_MIN_Z_UM) ||
        (segment->feed_um_s < PRINT_MIN_FEED_UM_S) ||
        (segment->feed_um_s > PRINT_MAX_FEED_UM_S) ||
        (segment->laser_permille > 1000U) ||
        (segment->fan_permille > 1000U))
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }

    int32_t dx_um = segment->x_um - s_p.planned_x_um;
    int32_t dy_um = segment->y_um - s_p.planned_y_um;
    int32_t dz_um = segment->z_um - s_p.planned_z_um;

    if ((dx_um == 0) && (dy_um == 0) && (dz_um == 0))
    {
        return PRINT_RESULT_UNSUPPORTED;
    }
    if (dz_um != 0)
    {
        if ((segment->laser_permille > 0U) || (dx_um != 0) || (dy_um != 0))
        {
            return PRINT_RESULT_UNSUPPORTED;
        }
    }

    if (s_p.q_count >= PRINT_QUEUE_CAPACITY)
    {
        return PRINT_RESULT_QUEUE_FULL;
    }

    PrintBlock_t *blk = &s_p.queue[s_p.q_tail];
    memset(blk, 0, sizeof(*blk));
    blk->seg           = *segment;
    blk->start_x_mm    = (float)s_p.planned_x_um * 0.001f;
    blk->start_y_mm    = (float)s_p.planned_y_um * 0.001f;
    blk->start_z_mm    = (float)s_p.planned_z_um * 0.001f;
    blk->end_x_mm      = (float)segment->x_um * 0.001f;
    blk->end_y_mm      = (float)segment->y_um * 0.001f;
    blk->end_z_mm      = (float)segment->z_um * 0.001f;
    blk->nominal_v_mms      = (float)segment->feed_um_s * 0.001f;
    blk->crc32              = seg_crc;
    blk->min_power_permille = s_p.job_min_power;

    if (dz_um != 0)
    {
        blk->is_z_only = 1U;
        blk->length_mm = fabsf(blk->end_z_mm - blk->start_z_mm);
    }
    else
    {
        float dx_mm    = blk->end_x_mm - blk->start_x_mm;
        float dy_mm    = blk->end_y_mm - blk->start_y_mm;
        blk->length_mm = sqrtf((dx_mm * dx_mm) + (dy_mm * dy_mm));
        blk->ux        = dx_mm / blk->length_mm;
        blk->uy        = dy_mm / blk->length_mm;
    }

    s_p.q_tail = (uint16_t)((s_p.q_tail + 1U) % PRINT_QUEUE_CAPACITY);
    s_p.q_count++;
    s_p.accepted_segment_id = segment->segment_id;
    s_p.planned_x_um        = segment->x_um;
    s_p.planned_y_um        = segment->y_um;
    s_p.planned_z_um        = segment->z_um;

    RecordIdemp(segment->segment_id, seg_crc);
    RecalcLookahead();
    return PRINT_RESULT_OK;
}

PrintResult_t PrintControl_Start(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_p.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (s_p.state == PRINT_STATE_RUNNING)
    {
        return PRINT_RESULT_OK;
    }
    if (s_p.state != PRINT_STATE_BUFFERING)
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if (HookCheckInterlock() == 0U)
    {
        return PRINT_RESULT_INTERLOCK;
    }

    uint32_t min_prefill = (s_p.total_segments < PRINT_PREFILL_MIN_SEGMENTS)
                               ? s_p.total_segments
                               : PRINT_PREFILL_MIN_SEGMENTS;
    if ((s_p.accepted_segment_id < min_prefill) &&
        ((s_p.input_closed == 0U) || (s_p.accepted_segment_id == 0UL)))
    {
        return PRINT_RESULT_BAD_STATE;
    }

    s_p.state          = PRINT_STATE_RUNNING;
    s_p.cur_v_mms      = 0.0f;
    s_p.tick_primed    = 0U;
    s_p.ss_active      = 0U;
    s_p.settling_inter = 0U;
    s_p.settling_pause = 0U;
    s_p.settling_done  = 0U;
    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

PrintResult_t PrintControl_Pause(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_p.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if ((s_p.state == PRINT_STATE_PAUSING) || (s_p.state == PRINT_STATE_PAUSED))
    {
        return PRINT_RESULT_OK;
    }
    if (s_p.state != PRINT_STATE_RUNNING)
    {
        return PRINT_RESULT_BAD_STATE;
    }

    /* 暂停最高优先级：原子关 ISR 并立即关光 */
    DisarmIsrAndLaserOff();
    s_p.state          = PRINT_STATE_PAUSING;
    s_p.settling_inter = 0U;

    if ((s_p.has_active != 0U) && (s_p.ss_active != 0U))
    {
        /* 单次长目标 0xFD 中途暂停：扣除相位滞后后锁存已走距离并截断为剩余子段，急停电机，续打绝不重烧 */
        float raw_elapsed_ms = (s_p.isr_seen != 0U)
                                   ? (float)s_p.isr_elapsed_ms
                                   : (float)(uint32_t)(s_p.last_tick_ms - s_p.ss_start_ms);
        float elapsed_ms = raw_elapsed_ms - s_p.ss_lag_ms;
        if (elapsed_ms < 0.0f) elapsed_ms = 0.0f;
        float dist_now = 0.0f, vel_now = 0.0f;
        EvalCurveDistVel(elapsed_ms, s_p.ss_total_dist_mm, (float)s_p.ss_total_ms,
                         s_p.ss_actual_v_mms, s_p.ss_t_acc_ms, &dist_now, &vel_now);
        (void)vel_now;

        s_p.active.done_mm += dist_now;
        if (s_p.active.done_mm >= (s_p.active.length_mm - 0.005f))
        {
            s_p.cur_x_mm             = s_p.active.end_x_mm;
            s_p.cur_y_mm             = s_p.active.end_y_mm;
            s_p.completed_segment_id = s_p.active.seg.segment_id;
            s_p.has_active           = 0U;
        }
        else
        {
            s_p.cur_x_mm            = s_p.active.start_x_mm + (s_p.active.ux * s_p.active.done_mm);
            s_p.cur_y_mm            = s_p.active.start_y_mm + (s_p.active.uy * s_p.active.done_mm);
            s_p.active.start_x_mm   = s_p.cur_x_mm;
            s_p.active.start_y_mm   = s_p.cur_y_mm;
            s_p.active.length_mm   -= s_p.active.done_mm;
            s_p.active.done_mm      = 0.0f;
        }
        HookSyncPos(s_p.cur_x_mm, s_p.cur_y_mm);
        HookStopAllMotors(s_p.last_tick_ms);
        HookUpdateRtRpm(0U);
        s_p.ss_active       = 0U;
        s_p.cur_v_mms       = 0.0f;
        s_p.settling_pause  = 1U;
        s_p.settle_start_ms = s_p.last_tick_ms;
    }
    else
    {
        s_p.settling_pause = 0U;
    }

    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

PrintResult_t PrintControl_Resume(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_p.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (s_p.state == PRINT_STATE_RUNNING)
    {
        return PRINT_RESULT_OK;
    }
    if (s_p.state != PRINT_STATE_PAUSED)
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if (HookCheckInterlock() == 0U)
    {
        return PRINT_RESULT_INTERLOCK;
    }
    if ((s_p.has_active == 0U) && (s_p.q_count == 0U) && (s_p.input_closed == 0U))
    {
        return PRINT_RESULT_BAD_STATE;
    }

    s_p.state          = PRINT_STATE_RUNNING;
    s_p.cur_v_mms      = 0.0f;
    s_p.tick_primed    = 0U;
    s_p.ss_active      = 0U;
    s_p.settling_inter = 0U;
    s_p.settling_pause = 0U;
    RecalcLookahead();
    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

PrintResult_t PrintControl_FinishInput(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_p.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (PrintControl_IsActive() == 0U)
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if (s_p.input_closed != 0U)
    {
        return PRINT_RESULT_OK;
    }
    if (s_p.accepted_segment_id != s_p.total_segments)
    {
        return PRINT_RESULT_SEQUENCE;
    }

    s_p.input_closed = 1U;
    return PRINT_RESULT_OK;
}

void PrintControl_Abort(void)
{
    DisarmIsrAndLaserOff();
    HookUpdateRtRpm(0U);
    uint8_t was_active = PrintControl_IsActive();
    s_p.q_head         = 0U;
    s_p.q_tail         = 0U;
    s_p.q_count        = 0U;
    s_p.has_active     = 0U;
    s_p.ss_active      = 0U;
    s_p.cur_v_mms      = 0.0f;
    s_p.settling_inter = 0U;
    s_p.settling_pause = 0U;
    s_p.settling_done  = 0U;

    if (was_active != 0U)
    {
        HookStopAllMotors(s_p.last_tick_ms);
        s_p.state = PRINT_STATE_ABORTED;
        HookNotifyUrgent();
    }
    else if (s_p.state != PRINT_STATE_FAULT)
    {
        s_p.state = PRINT_STATE_ABORTED;
    }
}

void PrintControl_NotifyFault(PrintFaultCode_t fault, const char *detail)
{
    DisarmIsrAndLaserOff();
    HookUpdateRtRpm(0U);
    if (PrintControl_IsActive() == 0U)
    {
        return;
    }

    HookStopAllMotors(s_p.last_tick_ms);
    s_p.q_head         = 0U;
    s_p.q_tail         = 0U;
    s_p.q_count        = 0U;
    s_p.has_active     = 0U;
    s_p.ss_active      = 0U;
    s_p.cur_v_mms      = 0.0f;
    s_p.settling_inter = 0U;
    s_p.settling_pause = 0U;
    s_p.settling_done  = 0U;
    s_p.fault_code     = (uint32_t)fault;
    s_p.state          = PRINT_STATE_FAULT;

    const char *reason = ((detail != NULL) && (detail[0] != '\0')) ? detail : PrintControl_FaultName(fault);
    HookNotifyEvent("PRINT_FAULT", reason);
    HookNotifyUrgent();
}

void PrintControl_GetStatus(PrintStatus_t *status)
{
    if (status == NULL)
    {
        return;
    }
    status->state                = s_p.state;
    status->job_id               = s_p.job_id;
    status->accepted_segment_id  = s_p.accepted_segment_id;
    status->completed_segment_id = s_p.completed_segment_id;
    status->active_segment_id    = (s_p.has_active != 0U) ? s_p.active.seg.segment_id : 0UL;
    status->queue_free           = (uint32_t)(PRINT_QUEUE_CAPACITY - s_p.q_count);
    status->fault_code           = s_p.fault_code;
    status->input_closed         = s_p.input_closed;
}

/* ======================== TIM6 1 kHz 中断动态功率调制 ======================== */

void PrintControl_Isr1kHz(void)
{
    if (s_p.isr_armed == 0U)
    {
        return;
    }
    s_p.isr_seen = 1U;
    s_p.isr_elapsed_ms++;

    float t = (float)s_p.isr_elapsed_ms - s_p.isr_lag_ms;
    if (t <= 0.0f)
    {
        /* 等待 0xFD 串口帧传输及 Emm42/皮带物理起转滞后 (RLAG)，消除起笔错位与终点提前关光 */
        HookSetLaserIsr(0U);
        return;
    }

    /* 硬限时安全兜底：即使双电机彻底失联/掉帧，也绝不允许无限开光 */
    if (t >= s_p.isr_hard_off_ms)
    {
        s_p.isr_armed         = 0U;
        s_p.isr_inpos_arrived = 0U;
        HookSetLaserIsr(0U);
        return;
    }

    uint8_t  is_slow_cut = (s_p.isr_cruise_v_mms <= PRINT_SLOW_CUT_V_MMS) ? 1U : 0U;
    uint16_t hold_pm     = CalcCornerHoldPwm(s_p.isr_cmd_permille, s_p.isr_min_power, s_p.isr_cruise_v_mms);

    /* 已达理论终点后：
     *   - 高速雕刻 (>15 mm/s)：仅做极短温和收口 (PRINT_LASER_OFF_HOLD_MS = 3 ms) 后立即硬关光，
     *     绝不因等待 0x3A / PosWindow 闭环到位标志而在 45° 排线边缘静止空烧打孔；
     *   - 慢速切割 (<=15 mm/s)：严格以双电机真实闭环到位标志 (in_position_flag) 作为关光门控，
     *     未到位期间维持全额切割功率追尾至角点，彻底根治切割拐角缺口。 */
    if (t >= s_p.isr_total_ms)
    {
        if (is_slow_cut == 0U)
        {
            if ((t - s_p.isr_total_ms) >= (float)PRINT_LASER_OFF_HOLD_MS)
            {
                s_p.isr_armed = 0U;
                HookSetLaserIsr(0U);
                return;
            }
            HookSetLaserIsr(hold_pm);
            return;
        }

        if ((s_p.isr_inpos_arrived == 0U) && (HookIsXYInPosition() != 0U))
        {
            s_p.isr_inpos_arrived    = 1U;
            s_p.isr_inpos_elapsed_ms = s_p.isr_elapsed_ms;
        }

        if (s_p.isr_inpos_arrived != 0U)
        {
            /* 慢速切割 (<=15 mm/s)：物理确认到位后再以 75% 功率温和收口 10 ms 闭合拐角，随后精确灭光 */
            uint32_t since_arr = (uint32_t)(s_p.isr_elapsed_ms - s_p.isr_inpos_elapsed_ms);
            if (since_arr >= (uint32_t)PRINT_SLOW_CUT_OFF_HOLD_MS)
            {
                s_p.isr_armed = 0U;
                HookSetLaserIsr(0U);
                return;
            }
            HookSetLaserIsr(hold_pm);
            return;
        }

        /* 慢速切割双电机尚未真正到位：绝不提前关光，保持 100% 全额切割功率追尾至角点 */
        HookSetLaserIsr(s_p.isr_cmd_permille);
        return;
    }

    float dist = 0.0f, vel = 0.0f;
    EvalCurveDistVel(t, s_p.isr_total_dist_mm, s_p.isr_total_ms,
                     s_p.isr_cruise_v_mms, s_p.isr_t_acc_ms, &dist, &vel);
    (void)dist;
    uint16_t pm = CalcDynamicLaserPwmWithFloor(s_p.isr_cmd_permille, s_p.isr_min_power,
                                               vel, s_p.isr_pwm_ref_v_mms);
    /* 起笔起辉等待 (前 PRINT_LASER_ON_DWELL_MS) 与进角减速/短笔画段均以温和起燃功率 hold_pm 托底，
     * 防止 40W 二极管与纸木起燃门槛造成拐角缺口或小字模发白断笔 */
    if (pm < hold_pm)
    {
        pm = hold_pm;
    }
    HookSetLaserIsr(pm);
}

/* ======================== 10 ms 主运动环执行器 ======================== */

void PrintControl_Tick(uint32_t now_ms)
{
    if ((s_p.state != PRINT_STATE_RUNNING) && (s_p.state != PRINT_STATE_PAUSING))
    {
        s_p.last_tick_ms = now_ms;
        return;
    }

    /* 1. 末段完成后的机械到位稳态窗 */
    if (s_p.settling_done != 0U)
    {
        DisarmIsrAndLaserOff();
        if ((uint32_t)(now_ms - s_p.settle_start_ms) >= PRINT_FINAL_SETTLE_MS)
        {
            s_p.settling_done = 0U;
            s_p.state         = PRINT_STATE_COMPLETED;
            HookUpdateRtRpm(0U);
            char detail[48];
            (void)snprintf(detail, sizeof(detail), "JOB=%lu,DONE=%lu",
                           (unsigned long)s_p.job_id, (unsigned long)s_p.completed_segment_id);
            HookNotifyEvent("PRINT_DONE", detail);
            HookNotifyUrgent();
        }
        s_p.last_tick_ms = now_ms;
        return;
    }

    /* 2. 暂停减速停稳后的机械稳态窗 */
    if (s_p.settling_pause != 0U)
    {
        DisarmIsrAndLaserOff();
        if ((uint32_t)(now_ms - s_p.settle_start_ms) >= PRINT_FINAL_SETTLE_MS)
        {
            uint32_t seg_ref = (s_p.has_active != 0U) ? s_p.active.seg.segment_id : s_p.completed_segment_id;
            EnterPausedState(seg_ref);
        }
        s_p.last_tick_ms = now_ms;
        return;
    }

    /* 3. 计算 10 ms 周期步长 */
    uint32_t dt_ms = COORD_HOLD_DT_MS;
    if (s_p.tick_primed != 0U)
    {
        dt_ms = (uint32_t)(now_ms - s_p.last_tick_ms);
        if (dt_ms == 0U)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
    }
    s_p.last_tick_ms = now_ms;
    s_p.tick_primed  = 1U;

    /* 4. 段间机械阻尼稳定窗（空移到位后开光前 25 ms / >35° 锐角拐角 15 ms，严禁提前出光） */
    if (s_p.settling_inter != 0U)
    {
        DisarmIsrAndLaserOff();
        if (s_p.state == PRINT_STATE_PAUSING)
        {
            s_p.settling_inter = 0U;
            uint32_t seg_ref = (s_p.has_active != 0U) ? s_p.active.seg.segment_id : s_p.completed_segment_id;
            EnterPausedState(seg_ref);
            return;
        }
        if ((uint32_t)(now_ms - s_p.inter_settle_start_ms) < s_p.inter_settle_dur_ms)
        {
            return;
        }
        s_p.settling_inter = 0U;
    }

    /* 5. 若当前无活动段，尝试从 64 段规划队列取下一段 */
    if (s_p.has_active == 0U)
    {
        if (s_p.state == PRINT_STATE_PAUSING)
        {
            EnterPausedState(s_p.completed_segment_id);
            return;
        }

        if (PopNextActiveBlock() == 0U)
        {
            DisarmIsrAndLaserOff();
            if ((s_p.input_closed != 0U) && (s_p.completed_segment_id >= s_p.total_segments))
            {
                s_p.cur_v_mms       = 0.0f;
                s_p.settling_done   = 1U;
                s_p.settle_start_ms = now_ms;
                HookUpdateRtRpm(0U);
            }
            else
            {
                s_p.cur_v_mms = 0.0f;
                HookUpdateRtRpm(0U);
                char detail[48];
                (void)snprintf(detail, sizeof(detail), "JOB=%lu,SEG=%lu",
                               (unsigned long)s_p.job_id, (unsigned long)s_p.completed_segment_id);
                HookNotifyEvent("PRINT_UNDERRUN", detail);
                EnterPausedState(s_p.completed_segment_id);
            }
            return;
        }

        /* 新弹出 XY 段前检查是否需要机械阻尼稳态窗 */
        if (s_p.active.is_z_only == 0U)
        {
            uint32_t settle_ms = CalcInterSegmentSettleMs(&s_p.active);
            if (settle_ms > 0U)
            {
                DisarmIsrAndLaserOff();
                HookUpdateRtRpm(0U);
                s_p.settling_inter        = 1U;
                s_p.inter_settle_start_ms = now_ms;
                s_p.inter_settle_dur_ms   = settle_ms;
                return;
            }
        }
    }

    /* 6. Z 轴独立换层段（强制关光 -> Z_GOTO 精准定位 -> 到位完成） */
    if (s_p.active.is_z_only != 0U)
    {
        DisarmIsrAndLaserOff();
        HookSetFan((s_p.active.seg.fan_permille > 0U) ? 1U : 0U);
        if (s_p.active.z_started == 0U)
        {
            uint16_t z_rpm = SpeedToZRpm(s_p.active.nominal_v_mms);
            if (HookStartZGoto(s_p.active.end_z_mm, z_rpm, now_ms) == 0U)
            {
                PrintControl_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "Z_GOTO_ERR");
                return;
            }
            s_p.active.z_started = 1U;
            return;
        }
        if (HookIsZBusy() != 0U)
        {
            return;
        }

        s_p.cur_z_mm             = s_p.active.end_z_mm;
        s_p.completed_segment_id = s_p.active.seg.segment_id;
        s_p.has_active           = 0U;
        s_p.cur_v_mms            = 0.0f;
        s_p.has_prev_xy          = 0U;
        if (s_p.state == PRINT_STATE_PAUSING)
        {
            EnterPausedState(s_p.completed_segment_id);
        }
        else if ((s_p.q_count == 0U) && (s_p.input_closed != 0U) &&
                 (s_p.completed_segment_id >= s_p.total_segments))
        {
            s_p.settling_done   = 1U;
            s_p.settle_start_ms = now_ms;
            HookUpdateRtRpm(0U);
        }
        return;
    }

    /* 7. XY 单次长目标 0xFD 闭环执行模式（空移 / 直线 / 90° 拐角框线，彻底消除 10 Hz 波浪抖动） */
    if ((s_p.ss_active != 0U) ||
        ((s_p.state == PRINT_STATE_RUNNING) && (ShouldUseSingleShotCurve(&s_p.active) != 0U)))
    {
        if (s_p.ss_active == 0U)
        {
            if ((s_p.active.length_mm - s_p.active.done_mm) <= 0.0005f)
            {
                /* 防御极短残余段：直接收口完成，绝不返回留滞造成 ss_active==0 死循环 */
                s_p.active.done_mm = s_p.active.length_mm;
                s_p.cur_x_mm       = s_p.active.end_x_mm;
                s_p.cur_y_mm       = s_p.active.end_y_mm;
                s_p.cur_v_mms      = 0.0f;
                HookSyncPos(s_p.cur_x_mm, s_p.cur_y_mm);
                CompleteActiveXYSegment(now_ms, 0U);
                return;
            }
            if (LaunchSingleShotBlock(now_ms) == 0U)
            {
                return;
            }
            /* 首拍推进 1 个节拍供仿真/遥测即时响应 */
            return;
        }

        uint32_t elapsed = ((int32_t)(now_ms - s_p.ss_start_ms) > 0)
                               ? (uint32_t)(now_ms - s_p.ss_start_ms)
                               : 0U;
        float raw_t = (s_p.isr_seen != 0U) ? (float)s_p.isr_elapsed_ms : (float)elapsed;
        float t_eval = raw_t - s_p.ss_lag_ms;
        if (t_eval < 0.0f) t_eval = 0.0f;
        float dist_now = 0.0f, vel_now = 0.0f;
        EvalCurveDistVel(t_eval, s_p.ss_total_dist_mm, (float)s_p.ss_total_ms,
                         s_p.ss_actual_v_mms, s_p.ss_t_acc_ms, &dist_now, &vel_now);

        float done_total = s_p.active.done_mm + dist_now;
        if (done_total > s_p.active.length_mm) done_total = s_p.active.length_mm;
        s_p.cur_x_mm  = s_p.active.start_x_mm + (s_p.active.ux * done_total);
        s_p.cur_y_mm  = s_p.active.start_y_mm + (s_p.active.uy * done_total);
        s_p.cur_v_mms = vel_now;
        HookSyncPos(s_p.cur_x_mm, s_p.cur_y_mm);

        uint8_t  is_laser_on = (s_p.active.seg.laser_permille > 0U) ? 1U : 0U;
        uint8_t  is_slow_cut = (s_p.ss_actual_v_mms <= PRINT_SLOW_CUT_V_MMS) ? 1U : 0U;
        uint16_t hold_pm     = CalcCornerHoldPwm(s_p.active.seg.laser_permille,
                                                 s_p.active.min_power_permille,
                                                 s_p.ss_actual_v_mms);
        uint32_t lag_ceil_ms = (uint32_t)ceilf(s_p.ss_lag_ms);
        uint32_t hold_ms     = (is_laser_on == 0U)
                                   ? 0U
                                   : ((is_slow_cut != 0U)
                                          ? (uint32_t)PRINT_SLOW_CUT_OFF_HOLD_MS
                                          : (uint32_t)PRINT_LASER_OFF_HOLD_MS);
        uint32_t est_end_ms  = s_p.ss_total_ms + lag_ceil_ms;

        /* 高速雕刻 (>15 mm/s) 或空移段：到达理论终点 (+3 ms 温和收口) 后必须先硬关光，
         * 再在完全关光状态下周期性轮询 0x3A 等待双电机到位，绝不在 45° 排线边缘带光停留烧穿 */
        if ((is_slow_cut == 0U) || (is_laser_on == 0U))
        {
            uint32_t end_wait_ms = est_end_ms + hold_ms;
            if (s_p.isr_seen == 0U)
            {
                if ((is_laser_on != 0U) && (t_eval > 0.0f) && (elapsed < end_wait_ms))
                {
                    uint16_t pm = CalcDynamicLaserPwm(s_p.active.seg.laser_permille, vel_now, s_p.ss_pwm_ref_v_mms);
                    HookSetLaser((pm < hold_pm) ? hold_pm : pm);
                }
                else
                {
                    HookSetLaser(0U);
                }
            }
            uint32_t eff_elapsed = ((is_laser_on != 0U) && (s_p.isr_seen != 0U)) ? s_p.isr_elapsed_ms : elapsed;
            if (eff_elapsed >= end_wait_ms)
            {
                DisarmIsrAndLaserOff();
                uint8_t arrived   = HookIsXYInPosition();
                uint8_t timed_out = (eff_elapsed >= (end_wait_ms + s_p.ss_inpos_timeout_ms)) ? 1U : 0U;
                if ((arrived != 0U) || (timed_out != 0U))
                {
                    s_p.active.done_mm = s_p.active.length_mm;
                    s_p.cur_x_mm       = s_p.active.end_x_mm;
                    s_p.cur_y_mm       = s_p.active.end_y_mm;
                    s_p.cur_v_mms      = 0.0f;
                    HookSyncPos(s_p.cur_x_mm, s_p.cur_y_mm);
                    CompleteActiveXYSegment(now_ms, 0U);
                }
                else if ((s_p.ss_inpos_polled == 0U) ||
                         ((uint32_t)(now_ms - s_p.ss_last_poll_ms) >= PRINT_INPOS_POLL_INTERVAL_MS))
                {
                    s_p.ss_inpos_polled = 1U;
                    s_p.ss_last_poll_ms = now_ms;
                    HookPollXYFlags();
                }
            }
            return;
        }

        /* 慢速切割 (<=15 mm/s) 尚未到达理论终点：无 ISR 时同步执行动态 PWM */
        if (elapsed < est_end_ms)
        {
            if (s_p.isr_seen == 0U)
            {
                if (t_eval > 0.0f)
                {
                    uint16_t pm = CalcDynamicLaserPwm(s_p.active.seg.laser_permille, vel_now, s_p.ss_pwm_ref_v_mms);
                    HookSetLaser((pm < hold_pm) ? hold_pm : pm);
                }
                else
                {
                    HookSetLaser(0U);
                }
            }
            return;
        }

        /* 慢速切割已达理论终点：严格以双电机闭环到位标志 (in_position_flag) 作为关光与段完成门控 */
        if (s_p.ss_arrived_latched == 0U)
        {
            uint8_t arrived   = HookIsXYInPosition();
            uint8_t timed_out = (elapsed >= (est_end_ms + s_p.ss_inpos_timeout_ms)) ? 1U : 0U;
            if ((arrived == 0U) && (timed_out == 0U))
            {
                /* 双电机仍在向角点运动：绝不提前灭光！每 20 ms 周期性轮询 0x3A，无 ISR 时同步保持全额切割功率 */
                if (s_p.isr_seen == 0U)
                {
                    HookSetLaser(s_p.active.seg.laser_permille);
                }
                if ((s_p.ss_inpos_polled == 0U) ||
                    ((uint32_t)(now_ms - s_p.ss_last_poll_ms) >= PRINT_INPOS_POLL_INTERVAL_MS))
                {
                    s_p.ss_inpos_polled = 1U;
                    s_p.ss_last_poll_ms = now_ms;
                    HookPollXYFlags();
                }
                return;
            }

            s_p.ss_arrived_latched = 1U;
            s_p.ss_arrived_ms      = now_ms;
            s_p.ss_arrived_timeout = timed_out;

            if (timed_out != 0U)
            {
                DisarmIsrAndLaserOff();
            }
            else
            {
                uint32_t pm;
                PRINT_IRQ_SAVE(pm);
                if ((s_p.isr_armed != 0U) && (s_p.isr_inpos_arrived == 0U))
                {
                    s_p.isr_inpos_arrived    = 1U;
                    s_p.isr_inpos_elapsed_ms = s_p.isr_elapsed_ms;
                }
                PRINT_IRQ_RESTORE(pm);
            }
        }

        /* 等待慢速切割拐角温和收口完成（超时或 1 kHz ISR 已精准灭光时立即结束本段） */
        uint8_t hold_finished = 0U;
        if ((s_p.ss_arrived_timeout != 0U) || (hold_ms == 0U))
        {
            hold_finished = 1U;
        }
        else if (s_p.isr_seen != 0U)
        {
            if ((s_p.isr_armed == 0U) || ((uint32_t)(now_ms - s_p.ss_arrived_ms) >= (hold_ms + COORD_HOLD_DT_MS)))
            {
                hold_finished = 1U;
            }
        }
        else
        {
            uint32_t since_arr = (uint32_t)(now_ms - s_p.ss_arrived_ms);
            if (since_arr >= hold_ms)
            {
                hold_finished = 1U;
            }
            else
            {
                HookSetLaser(hold_pm);
            }
        }

        if (hold_finished != 0U)
        {
            DisarmIsrAndLaserOff();
            s_p.active.done_mm = s_p.active.length_mm;
            s_p.cur_x_mm       = s_p.active.end_x_mm;
            s_p.cur_y_mm       = s_p.active.end_y_mm;
            s_p.cur_v_mms      = 0.0f;
            HookSyncPos(s_p.cur_x_mm, s_p.cur_y_mm);
            CompleteActiveXYSegment(now_ms, 0U);
        }
        return;
    }

    /* 8. XY 平滑微曲线连续流模式（零前瞻 1:1 绝对位置跟随 + 1.04x 主导电机紧贴 + 40W 动态 PWM） */
    float dt_s   = (float)dt_ms * 0.001f;
    float rem_mm = s_p.active.length_mm - s_p.active.done_mm;
    if (rem_mm < 0.0f) rem_mm = 0.0f;

    float v_exit = (s_p.state == PRINT_STATE_PAUSING) ? 0.0f : s_p.active.exit_v_mms;
    float v_nom  = s_p.active.nominal_v_mms;

    if (s_p.state == PRINT_STATE_PAUSING)
    {
        DisarmIsrAndLaserOff();
        s_p.cur_v_mms -= PRINT_XY_ACCEL_MM_S2 * dt_s;
        if (s_p.cur_v_mms <= PRINT_MIN_MOVE_V_MM_S)
        {
            s_p.cur_v_mms = 0.0f;
            (void)HookMoveXY(s_p.cur_x_mm, s_p.cur_y_mm, s_p.cur_x_mm, s_p.cur_y_mm, 12U, 1U);
            HookUpdateRtRpm(0U);
            s_p.settling_pause  = 1U;
            s_p.settle_start_ms = now_ms;
            return;
        }
    }
    else
    {
        float d_decel = 0.0f;
        if (s_p.cur_v_mms > v_exit)
        {
            d_decel = ((s_p.cur_v_mms * s_p.cur_v_mms) - (v_exit * v_exit)) /
                      (2.0f * PRINT_XY_ACCEL_MM_S2);
        }

        if (rem_mm <= (d_decel + (s_p.cur_v_mms * dt_s * 0.5f)))
        {
            float v_next = s_p.cur_v_mms - (PRINT_XY_ACCEL_MM_S2 * dt_s);
            if (v_next < v_exit) v_next = v_exit;
            s_p.cur_v_mms = v_next;
        }
        else if (s_p.cur_v_mms < v_nom)
        {
            s_p.cur_v_mms += PRINT_XY_ACCEL_MM_S2 * dt_s;
            if (s_p.cur_v_mms > v_nom) s_p.cur_v_mms = v_nom;
        }
        else if (s_p.cur_v_mms > v_nom)
        {
            s_p.cur_v_mms -= PRINT_XY_ACCEL_MM_S2 * dt_s;
            if (s_p.cur_v_mms < v_nom) s_p.cur_v_mms = v_nom;
        }

        if (s_p.cur_v_mms < PRINT_MIN_MOVE_V_MM_S)
        {
            s_p.cur_v_mms = (v_nom < PRINT_MIN_MOVE_V_MM_S) ? v_nom : PRINT_MIN_MOVE_V_MM_S;
        }
    }

    float step_mm = s_p.cur_v_mms * dt_s;
    uint8_t seg_done = 0U;
    if (step_mm >= rem_mm)
    {
        step_mm  = rem_mm;
        seg_done = 1U;
    }

    s_p.active.done_mm += step_mm;
    if (seg_done != 0U)
    {
        s_p.active.done_mm = s_p.active.length_mm;
        s_p.cur_x_mm       = s_p.active.end_x_mm;
        s_p.cur_y_mm       = s_p.active.end_y_mm;
    }
    else
    {
        s_p.cur_x_mm = s_p.active.start_x_mm + (s_p.active.ux * s_p.active.done_mm);
        s_p.cur_y_mm = s_p.active.start_y_mm + (s_p.active.uy * s_p.active.done_mm);
    }

    /* 彻底取消 25 ms 位置前瞻：目标坐标 1:1 严格等于当前规划坐标，配合 1.04x 主导电机紧贴转速 */
    float mscale = CalcMotorScale(s_p.active.ux, s_p.active.uy);
    uint16_t rpm = SpeedToCoreXYRpm(s_p.cur_v_mms * mscale * 1.04f);
    float seg_cutoff = CalcLaserCutoffSpeed(v_nom);
    uint8_t force_tx = ((seg_done != 0U) && (v_exit < seg_cutoff)) ? 1U : 0U;
    if (HookMoveXY(s_p.cur_x_mm, s_p.cur_y_mm, s_p.cur_x_mm, s_p.cur_y_mm, rpm, force_tx) == 0U)
    {
        PrintControl_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "XY_TX_ERR");
        return;
    }
    HookUpdateRtRpm(rpm);
    HookSetFan((s_p.active.seg.fan_permille > 0U) ? 1U : 0U);

    uint8_t keep_beam = 0U;
    uint16_t stream_hold_pm = CalcCornerHoldPwm(s_p.active.seg.laser_permille,
                                                s_p.active.min_power_permille, v_nom);
    /* 连续微曲线在柔和 400 mm/s^2 下的短弧热扩散功率参考速：兼顾零机械抖动与小弧线清晰度 */
    float stream_v_ref = v_nom;
    if (s_p.active.seg.laser_permille > 0U)
    {
        float v_base = (s_p.cur_v_mms > v_exit) ? s_p.cur_v_mms : v_exit;
        float v_pk   = sqrtf((v_base * v_base) + (2.0f * PRINT_XY_ACCEL_MM_S2 * s_p.active.length_mm));
        if (v_pk < v_nom)
        {
            if (v_pk < 1.0f) v_pk = 1.0f;
            stream_v_ref = sqrtf(v_pk * v_nom);
            if ((v_nom > PRINT_SLOW_CUT_V_MMS) && (stream_v_ref < PRINT_SLOW_CUT_V_MMS))
            {
                stream_v_ref = PRINT_SLOW_CUT_V_MMS;
            }
            if (stream_v_ref > v_nom) stream_v_ref = v_nom;
        }
    }
    if (s_p.state == PRINT_STATE_PAUSING)
    {
        HookSetLaser(0U);
    }
    else if (seg_done != 0U)
    {
        keep_beam = ((v_exit >= seg_cutoff) &&
                     (s_p.active.seg.laser_permille > 0U) &&
                     (s_p.q_count > 0U) &&
                     (QueueAt(0U)->seg.laser_permille > 0U)) ? 1U : 0U;
        if (keep_beam != 0U)
        {
            uint16_t pm = CalcDynamicLaserPwm(s_p.active.seg.laser_permille, s_p.cur_v_mms, stream_v_ref);
            HookSetLaser((pm < stream_hold_pm) ? stream_hold_pm : pm);
        }
        else
        {
            HookSetLaser(0U);
        }
    }
    else if (s_p.active.seg.laser_permille > 0U)
    {
        uint16_t pm = CalcDynamicLaserPwm(s_p.active.seg.laser_permille, s_p.cur_v_mms, stream_v_ref);
        HookSetLaser((pm < stream_hold_pm) ? stream_hold_pm : pm);
    }
    else
    {
        HookSetLaser(0U);
    }

    if (seg_done != 0U)
    {
        CompleteActiveXYSegment(now_ms, keep_beam);
    }
}

const char *PrintControl_StateName(PrintState_t state)
{
    switch (state)
    {
        case PRINT_STATE_IDLE:      return "IDLE";
        case PRINT_STATE_BUFFERING: return "BUF";
        case PRINT_STATE_RUNNING:   return "RUN";
        case PRINT_STATE_PAUSING:   return "PAUSING";
        case PRINT_STATE_PAUSED:    return "PAUSED";
        case PRINT_STATE_COMPLETED: return "DONE";
        case PRINT_STATE_ABORTED:   return "ABORT";
        case PRINT_STATE_FAULT:     return "FAULT";
        default:                    return "IDLE";
    }
}

const char *PrintControl_FaultName(PrintFaultCode_t fault)
{
    switch (fault)
    {
        case PRINT_FAULT_NONE:           return "NONE";
        case PRINT_FAULT_HARD_LIMIT:     return "HARD_LIMIT";
        case PRINT_FAULT_XY_OVERCURRENT: return "XY_OVERCURRENT";
        case PRINT_FAULT_OVER_TEMP:      return "OVER_TEMP";
        case PRINT_FAULT_MOTOR_FAULT:    return "MOTOR_FAULT";
        case PRINT_FAULT_UNDERRUN:       return "UNDERRUN";
        case PRINT_FAULT_LINK_LOST:      return "LINK_LOST";
        default:                         return "FAULT";
    }
}
