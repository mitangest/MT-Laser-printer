/**
  ******************************************************************************
  * @file    raster_engine.c
  * @brief   STM32 硬件光栅扫描引擎实现（16 行静态环缓冲 + 单次 0xFD FOC 扫描 + 1 kHz 亚像素调光）
  ******************************************************************************
  */

#include "raster_engine.h"
#include "app_config.h"
#include <math.h>
#include <stdio.h>
#include <string.h>

#if defined(__arm__) || defined(__thumb__)
#include "main.h"
#define RASTER_IRQ_SAVE(pm)    do { (pm) = __get_PRIMASK(); __disable_irq(); } while (0)
#define RASTER_IRQ_RESTORE(pm) do { if ((pm) == 0UL) { __enable_irq(); } } while (0)
#else
#define RASTER_IRQ_SAVE(pm)    do { (pm) = 0UL; (void)(pm); } while (0)
#define RASTER_IRQ_RESTORE(pm) do { (void)(pm); } while (0)
#endif

#define RASTER_MAX_X_UM       ((int32_t)(COREXY_MAX_X_MM * 1000.0f + 0.5f))
#define RASTER_MAX_Y_UM       ((int32_t)(COREXY_MAX_Y_MM * 1000.0f + 0.5f))
#define RASTER_DIAG_INV_SQRT2 0.70710678f
#define RASTER_DIAG_SQRT2     1.41421356f
#define RASTER_PREFILL_ROWS   4U
#define RASTER_UART_ALIGN_MS  2U /* 13B 0xFD @ 115200bps (1.13 ms) + Emm42 起转响应对齐，与矢量引擎一致 */

typedef enum
{
    RASTER_PH_IDLE = 0U,
    RASTER_PH_WAIT_ROWS,
    RASTER_PH_ROW_RAPID,
    RASTER_PH_ROW_SETTLE,
    RASTER_PH_ROW_SWEEP,
    RASTER_PH_SETTLE_PAUSE,
    RASTER_PH_SETTLE_DONE
} RasterPhase_t;

typedef struct
{
    uint32_t row_id;
    int32_t  raw_y_um;
    int32_t  raw_x0_um;
    float    anchor_x_mm; /* 本条扫描线像素 0 的物理起始 X (mm) */
    float    anchor_y_mm; /* 本条扫描线像素 0 的物理起始 Y (mm) */
    float    scan0_mm;    /* 沿扫描轴局部弧长烧录起点（恒为 0.0 mm） */
    float    scan1_mm;    /* 沿扫描轴局部弧长烧录终点（npix * pw_mm） */
    float    pw_mm;
    uint16_t npix;
    uint8_t  dir; /* 0=+轴向(L->R / T->B / 45°正向), 1=-轴向(反向) */
    uint8_t  pix[RASTER_ROW_PIXEL_BYTES];
} RasterRowSlot_t;

typedef struct
{
    RasterHooks_t      hooks;

    PrintState_t       state;
    RasterPhase_t      phase;
    RasterSessionCfg_t cfg;
    float              overscan_mm;
    float              backlash_mm;
    uint32_t           accepted_row_id;
    uint32_t           completed_row_id;
    uint32_t           fault_code;
    uint8_t            input_closed;

    /* 多包拼装暂存槽（用于宽行 ENG_ROW + ENG_CONT） */
    RasterRowSlot_t    staging;
    uint8_t            staging_active;
    uint8_t            staging_fmt;
    uint16_t           staging_rx_px;

    /* 上一行已提交摘要（用于首包重发幂等校验） */
    uint32_t           last_acc_row_id;
    int32_t            last_acc_y_um;
    int32_t            last_acc_x0_um;
    uint32_t           last_acc_pw_um;
    uint16_t           last_acc_npix;
    uint8_t            last_acc_dir;

    /* 16 行静态环形队列 */
    RasterRowSlot_t    queue[RASTER_QUEUE_CAP];
    uint16_t           q_head;
    uint16_t           q_tail;
    uint16_t           q_count;

    /* 当前执行行 */
    RasterRowSlot_t    active;
    uint8_t            has_active;
    uint8_t            resume_mask_active;
    uint16_t           resume_skip_px; /* 暂停续打时屏蔽已烧像素，绝不重复曝光 */

    /* 运动与计时状态 */
    float              cur_x_mm;
    float              cur_y_mm;
    float              sweep_start_s;       /* 扫描轴过冲起点 (mm) */
    float              sweep_end_s;         /* 扫描轴过冲终点 (mm) */
    float              sweep_dist_mm;       /* 扫描轴物理长度 (mm) */
    float              sweep_motor_dist_mm; /* 主电机等效行程（Y扫含斜切补偿比例） */
    float              sweep_v_mm_ms;       /* 扫描轴真实物理巡航速度 (mm/ms，Y扫含斜切时为双电机均值) */
    float              sweep_t_acc_ms;      /* 扫描轴真实物理加速斜坡时长 (ms，Y扫含斜切时为双电机均值) */
    float              sweep_total_ms;      /* 扫描轴连续浮点总时长 (ms，消除整数向上取整偏置) */
    uint16_t           sweep_dom_rpm;       /* 下发给驱动器的主电机转速 (RPM) */
    uint16_t           sweep_sub_rpm;       /* 从电机协同转速 (RPM，Y扫含斜切时经 Diophantine 最优配对) */
    uint8_t            sweep_acc;
    uint8_t            sweep_sub_acc;
    float              sweep_lag_ms;        /* 本次扫描锁存的相位滞后对齐时长 (ms) */
    uint32_t           row_settle_ms;
    uint32_t           phase_start_ms;
    uint32_t           phase_est_ms;
    uint32_t           last_tick_ms;
    uint32_t           last_inpos_poll_ms;
    uint8_t            tick_primed;
    uint8_t            inpos_polled;

    /* 0xFD 双电机命令应答闭环校验与重发（杜绝串口丢帧/拒收导致机头静止在底部空烧） */
    float              rapid_target_x;
    float              rapid_target_y;
    uint16_t           rapid_cmd_rpm;
    uint8_t            rapid_cmd_acc;
    uint32_t           ack_base_m1;
    uint32_t           ack_base_m2;
    uint32_t           ack_sent_ms;
    uint8_t            ack_wait_active;
    uint8_t            ack_retries;

    /* TIM6 1 kHz ISR 共享亚像素激光调制状态（由临界区保护） */
    volatile uint8_t   isr_armed;
    volatile uint8_t   isr_ack_ready;     /* 1=双电机已应答 0xFD 才允许出光，防止驱动未动时静止烧穿 */
    volatile uint8_t   isr_mode;          /* 0=曲线正演, 1=线性10ms插值 */
    volatile float     isr_lag_ms;        /* 串口发射+驱动器解析+闭环跟随连续时间滞后对齐 (ms) */
    volatile uint32_t  isr_elapsed_ms;
    volatile float     isr_start_s;       /* 扫描轴过冲起点 */
    volatile float     isr_dir_sign;
    volatile float     isr_sweep_dist;
    volatile float     isr_total_ms;
    volatile float     isr_v_mm_ms;
    volatile float     isr_t_acc_ms;
    volatile float     isr_bcomp_mm;
    volatile float     isr_lin_s_mm;
    volatile float     isr_lin_ds_per_ms;
    volatile uint16_t  isr_max_pm;
    volatile uint8_t   isr_resume_mask;
    volatile uint16_t  isr_resume_skip_px;
} RasterCtx_t;

static RasterCtx_t s_r;
static float       s_raster_shaper_hz = (1000.0f / RASTER_ZV_SHAPER_PERIOD_MS); /* 默认 10.0 Hz，独立于会话重置 */
static float       s_raster_lag_ms    = (float)RASTER_UART_ALIGN_MS;            /* 纯时间相位延迟 (ms)，独立于会话重置 */
static float       s_raster_bl_mm     = 0.0f;                                   /* 机械双向回差 (mm)，独立于会话重置 */

void RasterEngine_SetPhaseLagMs(float lag_ms)
{
    if (!isfinite(lag_ms))
    {
        s_raster_lag_ms = (float)RASTER_UART_ALIGN_MS;
        return;
    }
    if (lag_ms < 0.0f)  lag_ms = 0.0f;
    if (lag_ms > 25.0f) lag_ms = 25.0f;
    s_raster_lag_ms = lag_ms;
}

void RasterEngine_SetMechBacklashMm(float bl_mm)
{
    if (!isfinite(bl_mm))
    {
        s_raster_bl_mm = 0.0f;
        return;
    }
    if (bl_mm < 0.0f) bl_mm = 0.0f;
    if (bl_mm > 3.0f) bl_mm = 3.0f;
    s_raster_bl_mm = bl_mm;
}

float RasterEngine_GetMechBacklashMm(void)
{
    return s_raster_bl_mm;
}

#define RASTER_LAG_MIN_SPEED_MMS    10.0f  /* 自适应缩放速度下限，防止极低速 1/v 发散 */
#define RASTER_LAG_MAX_SPEED_MMS    150.0f /* 自适应缩放速度上限 (覆盖高速光栅与精密二维码标刻) */
#define RASTER_LAG_EFF_MAX_MS       40.0f  /* 合成有效相位延迟上限 (ms) */
#define RASTER_INPOS_REPOLL_MS      10U    /* 0x3A 到位状态复询周期 (ms，缩短行末等待延迟) */
#define RASTER_INPOS_TX_GUARD_MS    5U     /* 末次 0x3A 与下条 0xFD 间的最小纯空闲间隔 (ms)，杜绝粘包 */
#define RASTER_POS_ACK_RETRY_MS     30U    /* 0xFD 空移未收到双电机 02 应答的重发间隔 (ms) */
#define RASTER_POS_ACK_MAX_RETRY    2U     /* 0xFD 空移最大自动重发次数 */
#define RASTER_SWEEP_ACK_TMO_MS     40U    /* 0xFD 扫描段未收到双电机 02 应答的停机保护超时 (ms) */

float RasterEngine_GetPhaseLagMs(void)
{
    return s_raster_lag_ms;
}

/* 精确双参数跨速度相位延迟模型：
 *   - 双向扫描总错位 D(v) = RBL_mm + 2 * RLAG_ms * v_mm_ms；
 *   - 折算为单向等效相位时间延迟：t_eff(v) = RLAG_ms + (500.0 * RBL_mm) / v_mms；
 *   - 当仅单速标定 (RBL=0) 时保持纯恒定时间 RLAG；双速标定分离 (RLAG, RBL) 后在 10..100 mm/s 全速域精确零重影。
 */
float RasterEngine_CalcEffectiveLagMs(float speed_mms)
{
    float base = s_raster_lag_ms;
    float bl   = s_raster_bl_mm;
    if (!isfinite(base) || (base < 0.0f)) base = 0.0f;
    if (!isfinite(bl)   || (bl   < 0.0f)) bl   = 0.0f;
    if (bl <= 1e-5f)
    {
        return (base > RASTER_LAG_EFF_MAX_MS) ? RASTER_LAG_EFF_MAX_MS : base;
    }

    float v = speed_mms;
    if (!isfinite(v) || (v < RASTER_LAG_MIN_SPEED_MMS))
    {
        v = RASTER_LAG_MIN_SPEED_MMS;
    }
    else if (v > RASTER_LAG_MAX_SPEED_MMS)
    {
        v = RASTER_LAG_MAX_SPEED_MMS;
    }

    float eff = base + ((500.0f * bl) / v);
    if (eff < 0.0f) eff = 0.0f;
    if (eff > RASTER_LAG_EFF_MAX_MS) eff = RASTER_LAG_EFF_MAX_MS;
    return eff;
}

void RasterEngine_SetShaperFreqHz(float hz)
{
    if (!isfinite(hz))
    {
        s_raster_shaper_hz = 10.0f;
        return;
    }
    if (hz < 5.0f)  hz = 5.0f;
    if (hz > 30.0f) hz = 30.0f;
    s_raster_shaper_hz = hz;
}

float RasterEngine_GetShaperFreqHz(void)
{
    return s_raster_shaper_hz;
}

static float CalcRasterShaperT0Ms(void)
{
    float hz = s_raster_shaper_hz;
    if (!isfinite(hz) || (hz < 5.0f)) hz = 5.0f;
    if (hz > 30.0f) hz = 30.0f;
    return 1000.0f / hz;
}

static uint32_t CalcAdaptiveBigSettleMs(void)
{
    float t0 = CalcRasterShaperT0Ms();
    if (t0 < 40.0f)  t0 = 40.0f;
    if (t0 > 140.0f) t0 = 140.0f;
    return (uint32_t)(t0 + 0.5f);
}

/* ======================== 内部钩子转发与曲线数学 ======================== */

static uint8_t HookCheckInterlock(void)
{
    return (s_r.hooks.check_interlock != NULL) ? s_r.hooks.check_interlock() : 1U;
}

static void HookGetCurrentPosUm(int32_t *x_um, int32_t *y_um, int32_t *z_um)
{
    if (s_r.hooks.get_current_pos_um != NULL)
    {
        s_r.hooks.get_current_pos_um(x_um, y_um, z_um);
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
    if (s_r.hooks.sync_pos_mm != NULL)
    {
        s_r.hooks.sync_pos_mm(cur_x, cur_y);
    }
}

static uint8_t HookMoveXYCurve(float tx, float ty, uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    if (s_r.hooks.move_xy_curve != NULL)
    {
        return s_r.hooks.move_xy_curve(tx, ty, rpm, acc, force_send);
    }
    return 1U;
}

static uint8_t HookIsXYInPosition(void)
{
    return (s_r.hooks.is_xy_in_position != NULL) ? s_r.hooks.is_xy_in_position() : 1U;
}

static void HookPollXYFlags(void)
{
    if (s_r.hooks.poll_xy_flags != NULL)
    {
        s_r.hooks.poll_xy_flags();
    }
}

static void HookStopAllMotors(uint32_t now_ms)
{
    if (s_r.hooks.stop_all_motors != NULL)
    {
        s_r.hooks.stop_all_motors(now_ms);
    }
}

static void HookSetLaser(uint16_t permille)
{
    if (s_r.hooks.set_laser != NULL)
    {
        s_r.hooks.set_laser(permille);
    }
    else if (s_r.hooks.set_laser_isr != NULL)
    {
        s_r.hooks.set_laser_isr(permille);
    }
}

static void HookSetLaserIsr(uint16_t permille)
{
    if (s_r.hooks.set_laser_isr != NULL)
    {
        s_r.hooks.set_laser_isr(permille);
    }
    else if (s_r.hooks.set_laser != NULL)
    {
        s_r.hooks.set_laser(permille);
    }
}

static void HookSetFan(uint8_t enabled)
{
    if (s_r.hooks.set_fan != NULL)
    {
        s_r.hooks.set_fan(enabled);
    }
}

static void HookUpdateRtRpm(uint16_t rpm)
{
    if (s_r.hooks.update_rt_rpm != NULL)
    {
        s_r.hooks.update_rt_rpm(rpm);
    }
}

static void HookNotifyEvent(const char *code, const char *detail)
{
    if (s_r.hooks.notify_event != NULL)
    {
        s_r.hooks.notify_event(code, detail);
    }
}

static void HookNotifyUrgent(void)
{
    if (s_r.hooks.notify_urgent != NULL)
    {
        s_r.hooks.notify_urgent();
    }
}

static float HookGetSkewXY(void)
{
    if (s_r.hooks.get_skew_xy != NULL)
    {
        float sk = s_r.hooks.get_skew_xy();
        if (isfinite(sk) && (fabsf(sk) <= 0.15f))
        {
            return sk;
        }
    }
    return 0.0f;
}

static void HookSnapshotXYPosAck(uint32_t *m1_seq, uint32_t *m2_seq)
{
    if (s_r.hooks.snapshot_xy_pos_ack != NULL)
    {
        s_r.hooks.snapshot_xy_pos_ack(m1_seq, m2_seq);
    }
    else
    {
        if (m1_seq != NULL) *m1_seq = 0UL;
        if (m2_seq != NULL) *m2_seq = 0UL;
    }
}

static uint8_t HookCheckXYPosAck(uint32_t m1_base, uint32_t m2_base, uint8_t *out_rejected)
{
    if (s_r.hooks.check_xy_pos_ack != NULL)
    {
        return s_r.hooks.check_xy_pos_ack(m1_base, m2_base, out_rejected);
    }
    if (out_rejected != NULL) *out_rejected = 0U;
    return 0x03U;
}

static uint8_t IsYAxisScan(void)
{
    return (s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_Y) ? 1U : 0U;
}

static uint8_t IsDiagAxisScan(void)
{
    return ((s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_D45) ||
            (s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_D135)) ? 1U : 0U;
}

static void GetScanAxisUnitVec(float *out_ux, float *out_uy)
{
    switch ((RasterScanAxis_t)s_r.cfg.scan_axis)
    {
    case RASTER_AXIS_Y:
        *out_ux = 0.0f;
        *out_uy = 1.0f;
        break;
    case RASTER_AXIS_D45:
        *out_ux = RASTER_DIAG_INV_SQRT2;
        *out_uy = RASTER_DIAG_INV_SQRT2;
        break;
    case RASTER_AXIS_D135:
        *out_ux =  RASTER_DIAG_INV_SQRT2;
        *out_uy = -RASTER_DIAG_INV_SQRT2;
        break;
    case RASTER_AXIS_X:
    default:
        *out_ux = 1.0f;
        *out_uy = 0.0f;
        break;
    }
}

/* 将本条扫描线上的局部弧长 s_mm (mm，可为负表示入口过冲) 映射到物理工作台 (X, Y) 坐标 */
static void RowScanToXY(const RasterRowSlot_t *row, float s_mm, float *out_x_mm, float *out_y_mm)
{
    float ux = 1.0f;
    float uy = 0.0f;
    GetScanAxisUnitVec(&ux, &uy);
    *out_x_mm = row->anchor_x_mm + (s_mm * ux);
    *out_y_mm = row->anchor_y_mm + (s_mm * uy);
}

/* 将当前物理坐标 (x_mm, y_mm) 投影到本条扫描线的局部弧长 s_mm */
static float ProjectPosToRowScanS(const RasterRowSlot_t *row, float x_mm, float y_mm)
{
    float ux = 1.0f;
    float uy = 0.0f;
    GetScanAxisUnitVec(&ux, &uy);
    return ((x_mm - row->anchor_x_mm) * ux) + ((y_mm - row->anchor_y_mm) * uy);
}

/* 计算本条扫描线在不越过 [0..MAX_X] x [0..MAX_Y] 硬行程约束下的局部弧长合法区间 [min_s, max_s] */
static void CalcRowScanBounds(const RasterRowSlot_t *row, float *out_min_s, float *out_max_s)
{
    float ax = row->anchor_x_mm;
    float ay = row->anchor_y_mm;
    float min_s = 0.0f;
    float max_s = 0.0f;

    switch ((RasterScanAxis_t)s_r.cfg.scan_axis)
    {
    case RASTER_AXIS_Y:
        min_s = -ay;
        max_s = COREXY_MAX_Y_MM - ay;
        break;
    case RASTER_AXIS_D45:
    {
        /* x = ax + s/sqrt(2) in [0, MAX_X], y = ay + s/sqrt(2) in [0, MAX_Y] */
        float lo_x = -ax * RASTER_DIAG_SQRT2;
        float lo_y = -ay * RASTER_DIAG_SQRT2;
        float hi_x = (COREXY_MAX_X_MM - ax) * RASTER_DIAG_SQRT2;
        float hi_y = (COREXY_MAX_Y_MM - ay) * RASTER_DIAG_SQRT2;
        min_s = (lo_x > lo_y) ? lo_x : lo_y;
        max_s = (hi_x < hi_y) ? hi_x : hi_y;
        break;
    }
    case RASTER_AXIS_D135:
    {
        /* x = ax + s/sqrt(2) in [0, MAX_X], y = ay - s/sqrt(2) in [0, MAX_Y] */
        float lo_x = -ax * RASTER_DIAG_SQRT2;
        float lo_y = -(COREXY_MAX_Y_MM - ay) * RASTER_DIAG_SQRT2;
        float hi_x = (COREXY_MAX_X_MM - ax) * RASTER_DIAG_SQRT2;
        float hi_y = ay * RASTER_DIAG_SQRT2;
        min_s = (lo_x > lo_y) ? lo_x : lo_y;
        max_s = (hi_x < hi_y) ? hi_x : hi_y;
        break;
    }
    case RASTER_AXIS_X:
    default:
        min_s = -ax;
        max_s = COREXY_MAX_X_MM - ax;
        break;
    }

    if (min_s > max_s)
    {
        float mid = 0.5f * (min_s + max_s);
        min_s = mid;
        max_s = mid;
    }
    *out_min_s = min_s;
    *out_max_s = max_s;
}

/* 计算 ±45° 单电机扫描时主电机皮带行程与激光头斜线行程的精确倍率（严格涵盖带符号 skew_xy） */
static float CalcDiagDomMotorScale(void)
{
    float sk = HookGetSkewXY();
    float m1 = 0.0f;
    float m2 = 0.0f;
    if (s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_D45)
    {
        /* D45: rel_x = +s/sqrt(2), rel_y = +s/sqrt(2)
         * comp_x = (1 + sk)*s/sqrt(2) -> |eff_x - eff_y| = sqrt(2)*|1 + 0.5*sk|*s (M1 主轴)
         *                                 |eff_x + eff_y| = (|sk|/sqrt(2))*s      (M2 极微从轴)
         */
        m1 = RASTER_DIAG_SQRT2 * fabsf(1.0f + (0.5f * sk));
        m2 = fabsf(sk) * RASTER_DIAG_INV_SQRT2;
    }
    else
    {
        /* D135: rel_x = +s/sqrt(2), rel_y = -s/sqrt(2)
         * comp_x = (1 - sk)*s/sqrt(2) -> |eff_x - eff_y| = (|sk|/sqrt(2))*s      (M1 极微从轴)
         *                                 |eff_x + eff_y| = sqrt(2)*|1 - 0.5*sk|*s (M2 主轴)
         */
        m1 = fabsf(sk) * RASTER_DIAG_INV_SQRT2;
        m2 = RASTER_DIAG_SQRT2 * fabsf(1.0f - (0.5f * sk));
    }
    float dom = (m1 >= m2) ? m1 : m2;
    return (dom > 0.1f) ? dom : RASTER_DIAG_SQRT2;
}

/* 原子解除 ISR 武装并立即灭光（在急停/暂停/故障/段尾必须先关 ISR 再关 CCR4） */
static void DisarmIsrAndLaserOff(void)
{
    uint32_t pm;
    RASTER_IRQ_SAVE(pm);
    s_r.isr_armed = 0U;
    RASTER_IRQ_RESTORE(pm);
    HookSetLaser(0U);
}

static float CalcMotorScale(float ux, float uy)
{
    float s1 = fabsf(ux - uy);
    float s2 = fabsf(ux + uy);
    float s  = (s1 > s2) ? s1 : s2;
    return (s > 0.01f) ? s : 1.0f;
}

static float CalcCurveMoveMsFloat(float dist_mm, float v_mm_ms, float t_acc_ms)
{
    if ((dist_mm <= 0.0f) || (v_mm_ms <= 0.00001f))
    {
        return 0.0f;
    }
    if (t_acc_ms <= 0.01f)
    {
        return dist_mm / v_mm_ms;
    }
    if (dist_mm >= (v_mm_ms * t_acc_ms))
    {
        return (dist_mm / v_mm_ms) + t_acc_ms;
    }
    return 2.0f * sqrtf((dist_mm * t_acc_ms) / v_mm_ms);
}

static uint32_t CalcCurveMoveMs(float motor_dist_mm, uint16_t dom_rpm, uint8_t acc)
{
    if ((motor_dist_mm <= 0.0f) || (dom_rpm == 0U))
    {
        return 0U;
    }
    float v_mm_ms  = ((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
    float t_acc_ms = (acc == 0U) ? 0.0f : ((float)(256U - (uint32_t)acc) * 0.05f * (float)dom_rpm);
    float total_ms = CalcCurveMoveMsFloat(motor_dist_mm, v_mm_ms, t_acc_ms);
    return (uint32_t)(total_ms + 0.999f);
}

static float EvalTrapDist(float elapsed_ms, float total_dist_mm, float total_ms,
                          float v_mm_ms, float t_acc_ms)
{
    if ((elapsed_ms <= 0.0f) || (total_dist_mm <= 0.0f) || (total_ms <= 0.0f))
    {
        return 0.0f;
    }
    if (elapsed_ms >= total_ms)
    {
        return total_dist_mm;
    }
    if (t_acc_ms <= 0.01f)
    {
        float d = v_mm_ms * elapsed_ms;
        return (d > total_dist_mm) ? total_dist_mm : d;
    }

    float half_t   = 0.5f * total_ms;
    float a_mm_ms2 = v_mm_ms / t_acc_ms;
    float dist     = 0.0f;
    if (t_acc_ms >= half_t)
    {
        if (elapsed_ms <= half_t)
        {
            dist = 0.5f * a_mm_ms2 * elapsed_ms * elapsed_ms;
        }
        else
        {
            float tr = total_ms - elapsed_ms;
            dist = total_dist_mm - (0.5f * a_mm_ms2 * tr * tr);
        }
    }
    else
    {
        if (elapsed_ms <= t_acc_ms)
        {
            dist = 0.5f * a_mm_ms2 * elapsed_ms * elapsed_ms;
        }
        else if (elapsed_ms >= (total_ms - t_acc_ms))
        {
            float tr = total_ms - elapsed_ms;
            dist = total_dist_mm - (0.5f * a_mm_ms2 * tr * tr);
        }
        else
        {
            dist = (0.5f * v_mm_ms * t_acc_ms) + (v_mm_ms * (elapsed_ms - t_acc_ms));
        }
    }
    if (dist < 0.0f) dist = 0.0f;
    if (dist > total_dist_mm) dist = total_dist_mm;
    return dist;
}

static int8_t HexVal(char c)
{
    if ((c >= '0') && (c <= '9')) return (int8_t)(c - '0');
    if ((c >= 'A') && (c <= 'F')) return (int8_t)(c - 'A' + 10);
    if ((c >= 'a') && (c <= 'f')) return (int8_t)(c - 'a' + 10);
    return -1;
}

/* 解析一段 HEX 像素串写入 dst->pix（统一归一化为 0..255 8-bit 灰度），返回实际写入像素数，格式非法返回 -1 */
static int32_t DecodeHexChunk(RasterRowSlot_t *dst, uint8_t fmt, uint16_t start_px, const char *hex_data)
{
    if ((dst == NULL) || (hex_data == NULL) || (hex_data[0] == '\0'))
    {
        return -1;
    }

    uint16_t px = start_px;
    const char *p = hex_data;
    while (*p != '\0')
    {
        int8_t hv = HexVal(*p++);
        if (hv < 0)
        {
            return -1;
        }
        if (fmt == (uint8_t)RASTER_FMT_BINARY_1BIT)
        {
            /* 1 hex 字符编码 4 个二值像素（MSB 优先），末字符允许低位补 0 填充 */
            for (int8_t bit = 3; bit >= 0; bit--)
            {
                if (px >= dst->npix)
                {
                    break;
                }
                dst->pix[px++] = (((uint8_t)hv >> bit) & 0x01U) ? 255U : 0U;
            }
            if ((px >= dst->npix) && (*p != '\0'))
            {
                return -1; /* 超出声明像素长度的冗余字符 */
            }
        }
        else if (fmt == (uint8_t)RASTER_FMT_GRAY_8BIT)
        {
            /* 2 hex 字符编码 1 个 8-bit 256 级真灰度像素 (0x00..0xFF)，绝不允许半字节截断 */
            if (*p == '\0')
            {
                return -1;
            }
            int8_t lv = HexVal(*p++);
            if ((lv < 0) || (px >= dst->npix))
            {
                return -1;
            }
            dst->pix[px++] = (uint8_t)(((uint8_t)hv << 4) | (uint8_t)lv);
        }
        else
        {
            if (px >= dst->npix)
            {
                return -1;
            }
            /* 4-bit 0..15 精确线性映射至 0..255（15 * 17 = 255，保持与原 16 级输出完全一致） */
            dst->pix[px++] = (uint8_t)((uint8_t)hv * 17U);
        }
    }

    return (int32_t)(px - start_px);
}

/* CoreXY Y 轴斜切补偿下的主/从电机 Diophantine 最优整数转速配对：
 *   - Y 轴扫描且 skew_xy != 0 时，M1/M2 目标行程比为 (1 - |skew|) / (1 + |skew|)；
 *   - Emm42 0xFD 仅支持整数 RPM，若直接取 dom_rpm = round(cfg.rpm * (1+|skew|))，
 *     最坏会产生 ±0.5 RPM（~0.4%~1.0%）的长期巡航速度失配，在长列 (50~150 mm) 上累积成
 *     0.20~0.60 mm 的 X 成对聚拢白缝与 Y 双向重影（短标尺 10 mm 不明显，长图打印中段突然显现）；
 *   - 在目标主轴转速 ±12%（至少 ±8 RPM）内寻找最优整数对 (r1, r2) 使 r2/r1 最逼近真实行程比，
 *     且仅依赖会话级 (cfg_rpm, skew_xy) 保持整幅恒定巡航速度（零列间曝光条带）。
 */
static void SelectSweepDualRpm(uint16_t cfg_rpm, float abs_skew,
                               uint16_t *out_dom_rpm, uint16_t *out_sub_rpm)
{
    float skew_scale = 1.0f + abs_skew;
    float target_dom = (float)cfg_rpm * skew_scale;
    int32_t dom0     = (int32_t)(target_dom + 0.5f);
    if (dom0 < (int32_t)RASTER_MIN_RPM) dom0 = (int32_t)RASTER_MIN_RPM;
    if (dom0 > (int32_t)RASTER_MAX_RPM) dom0 = (int32_t)RASTER_MAX_RPM;

    if (abs_skew <= 1e-4f)
    {
        *out_dom_rpm = (uint16_t)dom0;
        *out_sub_rpm = (uint16_t)dom0;
        return;
    }

    float ratio = (1.0f - abs_skew) / (1.0f + abs_skew);
    int32_t half_win = (int32_t)(target_dom * 0.12f + 0.5f);
    if (half_win < 8) half_win = 8;

    int32_t lo = dom0 - half_win;
    int32_t hi = dom0 + half_win;
    if (lo < (int32_t)RASTER_MIN_RPM) lo = (int32_t)RASTER_MIN_RPM;
    if (hi > (int32_t)RASTER_MAX_RPM) hi = (int32_t)RASTER_MAX_RPM;

    uint16_t best_r1 = (uint16_t)dom0;
    int32_t  r2_init = (int32_t)((float)dom0 * ratio + 0.5f);
    if (r2_init < 1) r2_init = 1;
    if (r2_init > dom0) r2_init = dom0;
    uint16_t best_r2 = (uint16_t)r2_init;
    float best_cost  = 1e9f;

    for (int32_t r1 = lo; r1 <= hi; r1++)
    {
        int32_t r2 = (int32_t)((float)r1 * ratio + 0.5f);
        if (r2 < 1)  r2 = 1;
        if (r2 > r1) r2 = r1;

        float rel_err   = fabsf(((float)r2 / (float)r1) - ratio);
        float speed_dev = fabsf((float)r1 - target_dom) / ((target_dom > 1.0f) ? target_dom : 1.0f);
        float cost      = rel_err + (0.0008f * speed_dev);
        if (cost < best_cost)
        {
            best_cost = cost;
            best_r1   = (uint16_t)r1;
            best_r2   = (uint16_t)r2;
        }
    }

    *out_dom_rpm = best_r1;
    *out_sub_rpm = best_r2;
}

/* 跨速度一致单周期 ZV 零振动斜坡整形（Sinc(f * t_acc) 零点原理）+ 双电机斜坡时长协同对齐：
 *   - 全速域 (15..80 mm/s) 统一锁定单周期 1.0 * T0 零振斜坡（10 Hz -> 100 ms，14 Hz -> 71.4 ms），
 *     彻底消除旧版 50↔60 mm/s 处 200 ms -> 100 ms 阶跃跳变导致的加减速相位突变；
 *   - 当 Y 扫含斜切 (sub_rpm < dom_rpm) 时，在满足过冲余量约束的窗口内微调主轴 acc1，
 *     使从轴按 CoreXYKin 同一取整公式得到的 t_acc2 与 t_acc1 误差趋近 0 ms，消除起步偏斜与边界限幅突变。
 */
static uint8_t SelectSweepCurveAccDual(float avail_margin_mm, uint16_t dom_rpm, uint16_t sub_rpm,
                                       float v_scan_mm_ms, uint8_t *out_sub_acc)
{
    if ((v_scan_mm_ms <= 0.0001f) || (dom_rpm == 0U))
    {
        if (out_sub_acc != NULL) *out_sub_acc = RASTER_SWEEP_CURVE_ACC;
        return RASTER_SWEEP_CURVE_ACC;
    }

    /* 极低速段 (<22 RPM) 动能极低，保持温和加速即可 */
    if (dom_rpm < 22U)
    {
        uint8_t acc1 = RASTER_SWEEP_CURVE_ACC;
        uint8_t acc2 = acc1;
        if ((sub_rpm > 0U) && (sub_rpm < dom_rpm))
        {
            float delta2 = ((float)(256U - (uint32_t)acc1) * (float)dom_rpm) / (float)sub_rpm;
            int32_t a2   = 256 - (int32_t)(delta2 + 0.5f);
            if (a2 < 1)   a2 = 1;
            if (a2 > 255) a2 = 255;
            acc2 = (uint8_t)a2;
        }
        if (out_sub_acc != NULL) *out_sub_acc = acc2;
        return acc1;
    }

    float t0_ms = CalcRasterShaperT0Ms();
    uint8_t dual_asym = ((sub_rpm > 0U) && (sub_rpm < dom_rpm)) ? 1U : 0U;

    /* 常规单轴等速保持 d_acc <= 0.65 * margin；双电机斜切异步匹配时允许放宽至 min(0.88*margin, margin-0.50mm)
     * 以便边界轻微限幅（如 4.39 mm）仍能守住 1.0*T0 零振点与 Δt_acc ≈ 0 ms，且严守 >= 0.50 mm 纯匀速稳态窗。
     */
    float d_acc_cap = 0.65f * avail_margin_mm;
    if ((dual_asym != 0U) && (avail_margin_mm > 0.70f))
    {
        float c1 = 0.88f * avail_margin_mm;
        float c2 = avail_margin_mm - 0.50f;
        d_acc_cap = (c1 < c2) ? c1 : c2;
    }

    float t_target = t0_ms;
    if (avail_margin_mm > 0.25f)
    {
        float t_acc_max = (2.0f * d_acc_cap) / v_scan_mm_ms;
        if (t_acc_max < t_target)
        {
            t_target = t_acc_max;
            /* 窄过冲无法达到 T0 时，主动跳过 [0.32, 0.62]*T0 半周期共振峰禁区 */
            float lo_forbid = 0.32f * t0_ms;
            float hi_forbid = 0.62f * t0_ms;
            if ((t_target > lo_forbid) && (t_target < hi_forbid))
            {
                t_target = 0.30f * t0_ms;
            }
        }
    }
    else
    {
        t_target = 25.0f;
    }
    if (t_target < 20.0f) t_target = 20.0f;

    float delta_f  = t_target / (0.05f * (float)dom_rpm);
    int32_t base_d = (int32_t)(delta_f + 0.5f);
    /* 高速 240..300 RPM 需 base_d=6..8 才能精准锁定 100 ms ZV 零振点 */
    if (base_d < 6)   base_d = 6;   /* acc <= 250 */
    if (base_d > 106) base_d = 106; /* acc >= 150 */

    if (dual_asym == 0U)
    {
        uint8_t acc = (uint8_t)(256 - base_d);
        if (out_sub_acc != NULL) *out_sub_acc = acc;
        return acc;
    }

    int32_t d_lo = base_d - 3;
    int32_t d_hi = base_d + 5;
    if (d_lo < 6)   d_lo = 6;
    if (d_hi > 106) d_hi = 106;

    uint8_t best_acc1 = (uint8_t)(256 - base_d);
    uint8_t best_acc2 = best_acc1;
    float   best_cost = 1e9f;

    for (int32_t d1 = d_lo; d1 <= d_hi; d1++)
    {
        float ta1 = (float)d1 * 0.05f * (float)dom_rpm;
        if ((avail_margin_mm > 0.25f) && ((0.5f * v_scan_mm_ms * ta1) > (d_acc_cap + 0.05f)))
        {
            continue;
        }
        float d2_f  = ((float)d1 * (float)dom_rpm) / (float)sub_rpm;
        int32_t d2  = (int32_t)(d2_f + 0.5f);
        if (d2 < 1)   d2 = 1;
        if (d2 > 255) d2 = 255;
        float ta2   = (float)d2 * 0.05f * (float)sub_rpm;
        float cost  = fabsf(ta2 - ta1) + (0.02f * fabsf(ta1 - t_target));
        if (cost < best_cost)
        {
            best_cost = cost;
            best_acc1 = (uint8_t)(256 - d1);
            best_acc2 = (uint8_t)(256 - d2);
        }
    }

    /* 若候选全部超限，回退 base_d 并按统一公式算 acc2 */
    if (best_cost >= 1e8f)
    {
        float d2_f = ((float)base_d * (float)dom_rpm) / (float)sub_rpm;
        int32_t d2 = (int32_t)(d2_f + 0.5f);
        if (d2 < 1)   d2 = 1;
        if (d2 > 255) d2 = 255;
        best_acc1 = (uint8_t)(256 - base_d);
        best_acc2 = (uint8_t)(256 - d2);
    }

    if (out_sub_acc != NULL) *out_sub_acc = best_acc2;
    return best_acc1;
}

static uint8_t SelectRapidCurveAcc(uint16_t dom_rpm, uint8_t has_y)
{
    if (dom_rpm == 0U)
    {
        return RASTER_RAPID_CURVE_ACC;
    }
    if (has_y == 0U)
    {
        return RASTER_RAPID_CURVE_ACC;
    }
    float delta_f = CalcRasterShaperT0Ms() / (0.05f * (float)dom_rpm);
    int32_t acc   = 256 - (int32_t)(delta_f + 0.5f);
    if (acc < 180) acc = 180;
    if (acc > 238) acc = 238;
    return (uint8_t)acc;
}

static void PrepareActiveRowGeometry(void)
{
    float s0    = s_r.active.scan0_mm;
    float s1    = s_r.active.scan1_mm;
    float ov    = s_r.overscan_mm;
    float bl    = s_r.backlash_mm;
    float min_s = 0.0f;
    float max_s = 0.0f;
    CalcRowScanBounds(&s_r.active, &min_s, &max_s);

    /* 反向扫描 (dir=1) 时物理激光头滞后 motor_s + backlash，故低端额外预留 backlash 确保末像素不截断 */
    float low_s  = s0 - ov - ((s_r.active.dir != 0U) ? bl : 0.0f);
    float high_s = s1 + ov;
    if (low_s < min_s)  low_s  = min_s;
    if (high_s > max_s) high_s = max_s;
    if (low_s > high_s)
    {
        float mid = 0.5f * (low_s + high_s);
        low_s  = mid;
        high_s = mid;
    }

    if (s_r.active.dir == 0U)
    {
        s_r.sweep_start_s = low_s;
        s_r.sweep_end_s   = high_s;
    }
    else
    {
        s_r.sweep_start_s = high_s;
        s_r.sweep_end_s   = low_s;
    }
    s_r.sweep_dist_mm = fabsf(s_r.sweep_end_s - s_r.sweep_start_s);

    float margin_in  = (s_r.active.dir == 0U) ? (s0 - low_s) : (high_s - s1);
    float margin_out = (s_r.active.dir == 0U) ? (high_s - s1) : (s0 - low_s);
    if (margin_in < 0.0f)  margin_in  = 0.0f;
    if (margin_out < 0.0f) margin_out = 0.0f;
    float min_margin = (margin_in < margin_out) ? margin_in : margin_out;

    if (IsDiagAxisScan() != 0U)
    {
        /* ±45° 单电机扫描：主电机皮带行程倍率 dom_scale ≈ √2*(1 ± 0.5*skew_xy)，
         * 激光头沿斜线真实速度严格等于 v_dom_belt / dom_scale，加减速时间由主电机单轴曲线决定。
         */
        float dom_scale  = CalcDiagDomMotorScale();
        float dom_rpm_f  = (float)s_r.cfg.rpm * dom_scale;
        int32_t dom_i    = (int32_t)(dom_rpm_f + 0.5f);
        if (dom_i < (int32_t)RASTER_MIN_RPM) dom_i = (int32_t)RASTER_MIN_RPM;
        if (dom_i > (int32_t)RASTER_MAX_RPM) dom_i = (int32_t)RASTER_MAX_RPM;
        uint16_t dom_rpm = (uint16_t)dom_i;

        float v1_mm_ms = ((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
        float v_phys   = v1_mm_ms / dom_scale;

        s_r.sweep_dom_rpm       = dom_rpm;
        s_r.sweep_sub_rpm       = dom_rpm;
        s_r.sweep_motor_dist_mm = s_r.sweep_dist_mm * dom_scale;
        s_r.sweep_v_mm_ms       = v_phys;

        uint8_t sub_acc   = RASTER_SWEEP_CURVE_ACC;
        s_r.sweep_acc     = SelectSweepCurveAccDual(min_margin, dom_rpm, dom_rpm, v_phys, &sub_acc);
        s_r.sweep_sub_acc = sub_acc;

        s_r.sweep_t_acc_ms = (float)(256U - (uint32_t)s_r.sweep_acc) * 0.05f * (float)dom_rpm;
        s_r.sweep_total_ms = CalcCurveMoveMsFloat(s_r.sweep_dist_mm, s_r.sweep_v_mm_ms, s_r.sweep_t_acc_ms);
        if (s_r.sweep_total_ms < 1.0f) s_r.sweep_total_ms = 1.0f;
        return;
    }

    /* X / Y 正交扫描：Y 扫开启斜切补偿时采用会话级 Diophantine 最优整数 RPM 配对与双电机均值正演 */
    float abs_skew   = (IsYAxisScan() != 0U) ? fabsf(HookGetSkewXY()) : 0.0f;
    float skew_scale = 1.0f + abs_skew;
    uint16_t dom_rpm = s_r.cfg.rpm;
    uint16_t sub_rpm = s_r.cfg.rpm;
    SelectSweepDualRpm(s_r.cfg.rpm, abs_skew, &dom_rpm, &sub_rpm);

    float v1_mm_ms = ((float)dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
    float v2_mm_ms = ((float)sub_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
    float v_phys   = (abs_skew > 1e-4f) ? (0.5f * (v1_mm_ms + v2_mm_ms)) : v1_mm_ms;

    s_r.sweep_dom_rpm       = dom_rpm;
    s_r.sweep_sub_rpm       = sub_rpm;
    s_r.sweep_motor_dist_mm = s_r.sweep_dist_mm * skew_scale;
    s_r.sweep_v_mm_ms       = v_phys;

    uint8_t sub_acc   = RASTER_SWEEP_CURVE_ACC;
    s_r.sweep_acc     = SelectSweepCurveAccDual(min_margin, dom_rpm, sub_rpm, v_phys, &sub_acc);
    s_r.sweep_sub_acc = sub_acc;

    float ta1 = (float)(256U - (uint32_t)s_r.sweep_acc) * 0.05f * (float)dom_rpm;
    float ta2 = (float)(256U - (uint32_t)s_r.sweep_sub_acc) * 0.05f * (float)sub_rpm;
    s_r.sweep_t_acc_ms = (abs_skew > 1e-4f) ? (0.5f * (ta1 + ta2)) : ta1;
    s_r.sweep_total_ms = CalcCurveMoveMsFloat(s_r.sweep_dist_mm, s_r.sweep_v_mm_ms, s_r.sweep_t_acc_ms);
    if (s_r.sweep_total_ms < 1.0f) s_r.sweep_total_ms = 1.0f;
}

static uint8_t StartRowRapid(uint32_t now_ms)
{
    DisarmIsrAndLaserOff();
    HookSetFan(1U);
    PrepareActiveRowGeometry();

    float target_x = 0.0f;
    float target_y = 0.0f;
    RowScanToXY(&s_r.active, s_r.sweep_start_s, &target_x, &target_y);

    float dx   = target_x - s_r.cur_x_mm;
    float dy   = target_y - s_r.cur_y_mm;
    float dist = sqrtf((dx * dx) + (dy * dy));

    s_r.phase_start_ms = now_ms;
    s_r.inpos_polled   = 0U;
    if ((dist >= 1.5f) || (fabsf(dy) >= 0.8f))
    {
        s_r.row_settle_ms = CalcAdaptiveBigSettleMs();
    }
    else if ((IsDiagAxisScan() != 0U) && (dist <= 0.40f))
    {
        /* 45°/135° 单电机极微步换行（仅 25 RPM 挪动 0.15~0.25 mm），25 ms 阻尼即稳且每行省 40 ms */
        s_r.row_settle_ms = RASTER_DIAG_MICRO_SETTLE_MS;
    }
    else
    {
        s_r.row_settle_ms = RASTER_SETTLE_MS;
    }

    if (dist < 0.01f)
    {
        /* 已位于过冲起点，直接进入短机械稳定窗 */
        s_r.cur_x_mm = target_x;
        s_r.cur_y_mm = target_y;
        HookSyncPos(s_r.cur_x_mm, s_r.cur_y_mm);
        s_r.phase = RASTER_PH_ROW_SETTLE;
        return 1U;
    }

    float ux = dx / dist;
    float uy = dy / dist;
    float mscale = CalcMotorScale(ux, uy);
    uint8_t has_y = (fabsf(uy) > 0.25f) ? 1U : 0U;
    /* 含 Y 分量空移计入 CoreXY 斜切补偿导致的实际主电机增量行程，避免估算过短触发提前超时 */
    float skew_scale = (fabsf(uy) > 0.05f) ? (1.0f + fabsf(HookGetSkewXY())) : 1.0f;
    float eff_mscale = mscale * skew_scale;

    uint16_t rapid_rpm;
    uint8_t  rapid_acc;
    if (dist <= 0.50f)
    {
        /* 95%+ 常规光栅行/列间微小步进 (0.10~0.25 mm)：极柔和微步换向，绝不猛踹悬臂 */
        rapid_rpm = RASTER_MICRO_STEP_RPM;
        rapid_acc = 210U;
    }
    else
    {
        rapid_rpm = s_r.cfg.rpm;
        if (rapid_rpm < 45U) rapid_rpm = 45U;
        uint16_t cap_rpm = (has_y != 0U) ? RASTER_RAPID_Y_MAX_RPM : RASTER_RAPID_MAX_RPM;
        if (rapid_rpm > cap_rpm) rapid_rpm = cap_rpm;
        rapid_acc = SelectRapidCurveAcc(rapid_rpm, has_y);
    }

    float dom_rpm_f = (float)rapid_rpm * eff_mscale;
    if (dom_rpm_f > (float)RASTER_MAX_RPM) dom_rpm_f = (float)RASTER_MAX_RPM;
    uint16_t dom_rpm = (uint16_t)(dom_rpm_f + 0.5f);
    if (dom_rpm < RASTER_MIN_RPM) dom_rpm = RASTER_MIN_RPM;

    HookSnapshotXYPosAck(&s_r.ack_base_m1, &s_r.ack_base_m2);
    if (HookMoveXYCurve(target_x, target_y, dom_rpm, rapid_acc, 1U) == 0U)
    {
        RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_RAPID_TX");
        return 0U;
    }

    s_r.rapid_target_x  = target_x;
    s_r.rapid_target_y  = target_y;
    s_r.rapid_cmd_rpm   = dom_rpm;
    s_r.rapid_cmd_acc   = rapid_acc;
    s_r.ack_wait_active = (s_r.hooks.check_xy_pos_ack != NULL) ? 1U : 0U;
    s_r.ack_retries     = 0U;
    s_r.ack_sent_ms     = now_ms;
    s_r.phase_est_ms    = CalcCurveMoveMs(dist * eff_mscale, dom_rpm, rapid_acc);
    HookUpdateRtRpm(dom_rpm);
    s_r.phase = RASTER_PH_ROW_RAPID;
    return 1U;
}

static uint8_t EnterRowSweep(uint32_t now_ms)
{
    HookSetFan(1U);
    s_r.phase_start_ms = now_ms;
    s_r.inpos_polled   = 0U;
    RowScanToXY(&s_r.active, s_r.sweep_start_s, &s_r.cur_x_mm, &s_r.cur_y_mm);
    HookSyncPos(s_r.cur_x_mm, s_r.cur_y_mm);

    float dir_sign = (s_r.active.dir == 0U) ? 1.0f : -1.0f;
    float v_mm_ms  = s_r.sweep_v_mm_ms;
    float bcomp    = (s_r.active.dir != 0U) ? s_r.backlash_mm : 0.0f;

    if (s_r.cfg.sweep_mode == (uint8_t)RASTER_SWEEP_SINGLE_SHOT)
    {
        float v1_mm_ms = ((float)s_r.sweep_dom_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
        float ta1_ms   = (float)(256U - (uint32_t)s_r.sweep_acc) * 0.05f * (float)s_r.sweep_dom_rpm;
        float est_ms_f = CalcCurveMoveMsFloat(s_r.sweep_motor_dist_mm, v1_mm_ms, ta1_ms);
        if (IsDiagAxisScan() == 0U)
        {
            float abs_skew = (IsYAxisScan() != 0U) ? fabsf(HookGetSkewXY()) : 0.0f;
            if (abs_skew > 1e-4f)
            {
                float v2_mm_ms = ((float)s_r.sweep_sub_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
                float ta2_ms   = (float)(256U - (uint32_t)s_r.sweep_sub_acc) * 0.05f * (float)s_r.sweep_sub_rpm;
                float t2_ms    = CalcCurveMoveMsFloat(s_r.sweep_dist_mm * (1.0f - abs_skew), v2_mm_ms, ta2_ms);
                if (t2_ms > est_ms_f) est_ms_f = t2_ms;
            }
        }
        uint32_t total_ms = (uint32_t)(est_ms_f + 0.999f);
        if (total_ms < 1U) total_ms = 1U;
        float isr_total_f = (s_r.sweep_total_ms >= 1.0f) ? s_r.sweep_total_ms : (float)total_ms;
        float t_acc_ms    = s_r.sweep_t_acc_ms;

        float end_x = 0.0f;
        float end_y = 0.0f;
        RowScanToXY(&s_r.active, s_r.sweep_end_s, &end_x, &end_y);
        HookSnapshotXYPosAck(&s_r.ack_base_m1, &s_r.ack_base_m2);
        if (HookMoveXYCurve(end_x, end_y, s_r.sweep_dom_rpm, s_r.sweep_acc, 1U) == 0U)
        {
            RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_SWEEP_TX");
            return 0U;
        }
        uint8_t need_ack    = (s_r.hooks.check_xy_pos_ack != NULL) ? 1U : 0U;
        s_r.ack_wait_active = need_ack;
        s_r.ack_retries     = 0U;
        s_r.ack_sent_ms     = now_ms;
        s_r.phase_est_ms    = total_ms;
        s_r.sweep_lag_ms    = RasterEngine_CalcEffectiveLagMs(v_mm_ms * 1000.0f);
        HookUpdateRtRpm(s_r.sweep_dom_rpm);

        /* 临界区原子武装 1 kHz TIM6 亚像素激光调制器（双电机确认 0xFD 应答后才解禁出光，杜绝静止烧穿） */
        uint32_t pm;
        RASTER_IRQ_SAVE(pm);
        s_r.isr_mode           = (uint8_t)RASTER_SWEEP_SINGLE_SHOT;
        s_r.isr_ack_ready      = (need_ack != 0U) ? 0U : 1U;
        s_r.isr_lag_ms         = s_r.sweep_lag_ms;
        s_r.isr_elapsed_ms     = 0UL;
        s_r.isr_start_s        = s_r.sweep_start_s;
        s_r.isr_dir_sign       = dir_sign;
        s_r.isr_sweep_dist     = s_r.sweep_dist_mm;
        s_r.isr_total_ms       = isr_total_f;
        s_r.isr_v_mm_ms        = v_mm_ms;
        s_r.isr_t_acc_ms       = t_acc_ms;
        s_r.isr_bcomp_mm       = bcomp;
        s_r.isr_max_pm         = s_r.cfg.max_permille;
        s_r.isr_resume_mask    = s_r.resume_mask_active;
        s_r.isr_resume_skip_px = s_r.resume_skip_px;
        s_r.isr_armed          = 1U;
        RASTER_IRQ_RESTORE(pm);
    }
    else
    {
        /* 10 ms 线性流回退模式（零前瞻绝对脉冲跟随，与 lc 方案行为一致） */
        s_r.phase_est_ms = (uint32_t)((s_r.sweep_dist_mm / v_mm_ms) + 0.999f);
        s_r.sweep_lag_ms = 0.0f;
        HookUpdateRtRpm(s_r.sweep_dom_rpm);

        uint32_t pm;
        RASTER_IRQ_SAVE(pm);
        s_r.isr_mode           = (uint8_t)RASTER_SWEEP_LINEAR_10MS;
        s_r.isr_ack_ready      = 1U;
        s_r.isr_lag_ms         = 0.0f;
        s_r.isr_elapsed_ms     = 0UL;
        s_r.isr_start_s        = s_r.sweep_start_s;
        s_r.isr_dir_sign       = dir_sign;
        s_r.isr_bcomp_mm       = bcomp;
        s_r.isr_lin_s_mm       = s_r.sweep_start_s;
        s_r.isr_lin_ds_per_ms  = dir_sign * v_mm_ms;
        s_r.isr_max_pm         = s_r.cfg.max_permille;
        s_r.isr_resume_mask    = s_r.resume_mask_active;
        s_r.isr_resume_skip_px = s_r.resume_skip_px;
        s_r.isr_armed          = 1U;
        RASTER_IRQ_RESTORE(pm);
    }

    s_r.phase = RASTER_PH_ROW_SWEEP;
    return 1U;
}

static uint8_t PopNextRow(void)
{
    if (s_r.q_count == 0U)
    {
        return 0U;
    }
    s_r.active             = s_r.queue[s_r.q_head];
    s_r.q_head             = (uint16_t)((s_r.q_head + 1U) % RASTER_QUEUE_CAP);
    s_r.q_count--;
    s_r.has_active         = 1U;
    s_r.resume_mask_active = 0U;
    s_r.resume_skip_px     = 0U;
    return 1U;
}

static uint16_t EvalPixelPowerAtScan(float s_mm)
{
    float eff_s = s_mm + s_r.isr_bcomp_mm;
    if ((eff_s < s_r.active.scan0_mm) || (eff_s >= s_r.active.scan1_mm))
    {
        return 0U;
    }
    int32_t px = (int32_t)((eff_s - s_r.active.scan0_mm) / s_r.active.pw_mm);
    if (px < 0) px = 0;
    if (px >= (int32_t)s_r.active.npix) px = (int32_t)s_r.active.npix - 1;

    if (s_r.isr_resume_mask != 0U)
    {
        if ((s_r.active.dir == 0U) && ((uint16_t)px <= s_r.isr_resume_skip_px))
        {
            return 0U;
        }
        if ((s_r.active.dir != 0U) && ((uint16_t)px >= s_r.isr_resume_skip_px))
        {
            return 0U;
        }
    }

    uint8_t gray = s_r.active.pix[(uint16_t)px];
    if (gray == 0U)
    {
        return 0U;
    }
    uint32_t pm;
    if (s_r.isr_max_pm > RASTER_DIODE_THRESH_PERMILLE)
    {
        /* 蓝光二极管起辉死区线性化：1..255 级真灰度线性映射到真实出光区 [45‰ .. max_pm]，0 级严格灭光 */
        uint32_t span = (uint32_t)s_r.isr_max_pm - (uint32_t)RASTER_DIODE_THRESH_PERMILLE;
        pm = (uint32_t)RASTER_DIODE_THRESH_PERMILLE + (((uint32_t)gray * span + 127UL) / 255UL);
    }
    else
    {
        pm = (((uint32_t)gray * (uint32_t)s_r.isr_max_pm) + 127UL) / 255UL;
    }
    if (pm > 1000UL) pm = 1000UL;
    return (uint16_t)pm;
}

static void EnterPausedState(uint32_t row_ref)
{
    DisarmIsrAndLaserOff();
    HookUpdateRtRpm(0U);
    s_r.state = PRINT_STATE_PAUSED;
    s_r.phase = RASTER_PH_IDLE;

    char detail[48];
    (void)snprintf(detail, sizeof(detail), "JOB=%lu,SEG=%lu",
                   (unsigned long)s_r.cfg.job_id, (unsigned long)row_ref);
    HookNotifyEvent("PRINT_PAUSED", detail);
    HookNotifyUrgent();
}

/* ======================== 公共生命周期与流控接口 ======================== */

void RasterEngine_Init(void)
{
    RasterHooks_t saved = s_r.hooks;
    uint32_t pm;
    RASTER_IRQ_SAVE(pm);
    s_r.isr_armed = 0U;
    RASTER_IRQ_RESTORE(pm);

    memset(&s_r, 0, sizeof(s_r));
    s_r.hooks = saved;
    s_r.state = PRINT_STATE_IDLE;
    s_r.phase = RASTER_PH_IDLE;
    HookSetLaser(0U);
}

void RasterEngine_SetHooks(const RasterHooks_t *hooks)
{
    if (hooks != NULL)
    {
        s_r.hooks = *hooks;
    }
    else
    {
        memset(&s_r.hooks, 0, sizeof(s_r.hooks));
    }
}

uint8_t RasterEngine_IsActive(void)
{
    return ((s_r.state == PRINT_STATE_BUFFERING) ||
            (s_r.state == PRINT_STATE_RUNNING)   ||
            (s_r.state == PRINT_STATE_PAUSING)   ||
            (s_r.state == PRINT_STATE_PAUSED)) ? 1U : 0U;
}

uint8_t RasterEngine_IsExecuting(void)
{
    return ((s_r.state == PRINT_STATE_RUNNING) ||
            (s_r.state == PRINT_STATE_PAUSING)) ? 1U : 0U;
}

uint8_t RasterEngine_IsSweeping(void)
{
    return ((s_r.state == PRINT_STATE_RUNNING) &&
            (s_r.phase == RASTER_PH_ROW_SWEEP)) ? 1U : 0U;
}

uint8_t RasterEngine_IsRapidMoving(void)
{
    return ((s_r.state == PRINT_STATE_RUNNING) &&
            (s_r.phase == RASTER_PH_ROW_RAPID)) ? 1U : 0U;
}

uint8_t RasterEngine_IsPollingFlags(void)
{
    return ((s_r.state == PRINT_STATE_RUNNING) &&
            ((s_r.phase == RASTER_PH_ROW_RAPID) || (s_r.phase == RASTER_PH_ROW_SWEEP)) &&
            (s_r.inpos_polled != 0U)) ? 1U : 0U;
}

PrintResult_t RasterEngine_Begin(const RasterSessionCfg_t *cfg)
{
    if ((cfg == NULL) ||
        (cfg->job_id == 0UL) ||
        (cfg->total_rows == 0UL) ||
        (cfg->rpm < RASTER_MIN_RPM) || (cfg->rpm > RASTER_MAX_RPM) ||
        (cfg->max_permille == 0U) || (cfg->max_permille > 1000U) ||
        (cfg->overscan_um < RASTER_MIN_OVERSCAN_UM) || (cfg->overscan_um > RASTER_MAX_OVERSCAN_UM) ||
        (cfg->backlash_um > RASTER_MAX_BACKLASH_UM) ||
        (cfg->sweep_mode > (uint8_t)RASTER_SWEEP_LINEAR_10MS) ||
        (cfg->scan_axis > (uint8_t)RASTER_AXIS_D135))
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }

    /* 相同 ENG_BEGIN 幂等返回 OK */
    if ((s_r.state == PRINT_STATE_BUFFERING) &&
        (s_r.cfg.job_id == cfg->job_id) &&
        (s_r.cfg.total_rows == cfg->total_rows) &&
        (s_r.cfg.scan_axis == cfg->scan_axis) &&
        (s_r.accepted_row_id == 0UL) &&
        (s_r.staging_active == 0U))
    {
        return PRINT_RESULT_OK;
    }

    if (RasterEngine_IsActive() != 0U)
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
    (void)sz;

    s_r.state               = PRINT_STATE_BUFFERING;
    s_r.phase               = RASTER_PH_WAIT_ROWS;
    s_r.cfg                 = *cfg;
    s_r.overscan_mm         = (float)cfg->overscan_um * 0.001f;
    s_r.backlash_mm         = (float)cfg->backlash_um * 0.001f;
    s_r.accepted_row_id     = 0UL;
    s_r.completed_row_id    = 0UL;
    s_r.fault_code          = (uint32_t)PRINT_FAULT_NONE;
    s_r.input_closed        = 0U;
    s_r.staging_active      = 0U;
    s_r.staging_rx_px       = 0U;
    s_r.last_acc_row_id     = 0UL;
    s_r.q_head              = 0U;
    s_r.q_tail              = 0U;
    s_r.q_count             = 0U;
    s_r.has_active          = 0U;
    s_r.resume_mask_active  = 0U;
    s_r.resume_skip_px      = 0U;
    s_r.cur_x_mm            = (float)sx * 0.001f;
    s_r.cur_y_mm            = (float)sy * 0.001f;
    s_r.tick_primed         = 0U;
    s_r.inpos_polled        = 0U;

    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

static void CommitStagingRow(void)
{
    s_r.queue[s_r.q_tail] = s_r.staging;
    s_r.q_tail = (uint16_t)((s_r.q_tail + 1U) % RASTER_QUEUE_CAP);
    s_r.q_count++;
    s_r.accepted_row_id = s_r.staging.row_id;

    s_r.last_acc_row_id = s_r.staging.row_id;
    s_r.last_acc_y_um   = s_r.staging.raw_y_um;
    s_r.last_acc_x0_um  = s_r.staging.raw_x0_um;
    s_r.last_acc_pw_um  = (uint32_t)(s_r.staging.pw_mm * 1000.0f + 0.5f);
    s_r.last_acc_npix   = s_r.staging.npix;
    s_r.last_acc_dir    = s_r.staging.dir;

    s_r.staging_active  = 0U;
    s_r.staging_rx_px   = 0U;

    /* 达到最小预填充行门槛或整幅极少行时自动切换为 RUNNING 开始扫描 */
    if (s_r.state == PRINT_STATE_BUFFERING)
    {
        uint32_t min_prefill = (s_r.cfg.total_rows < RASTER_PREFILL_ROWS)
                                   ? s_r.cfg.total_rows
                                   : RASTER_PREFILL_ROWS;
        if (s_r.accepted_row_id >= min_prefill)
        {
            s_r.state = PRINT_STATE_RUNNING;
            HookNotifyUrgent();
        }
    }
}

PrintResult_t RasterEngine_SubmitRow(const RasterRowHeader_t *hdr, const char *hex_data,
                                     uint8_t *out_row_done, uint16_t *out_received_px)
{
    if ((hdr == NULL) || (hex_data == NULL) || (hex_data[0] == '\0'))
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }
    if ((RasterEngine_IsActive() == 0U) || (s_r.input_closed != 0U))
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if ((hdr->job_id != s_r.cfg.job_id) ||
        (hdr->row_id == 0UL) ||
        (hdr->row_id > s_r.cfg.total_rows))
    {
        return PRINT_RESULT_SEQUENCE;
    }

    /* 幂等处理：重复发送刚提交的同一行 */
    if (hdr->row_id == s_r.last_acc_row_id)
    {
        if ((hdr->y_um == s_r.last_acc_y_um) &&
            (hdr->x0_um == s_r.last_acc_x0_um) &&
            (hdr->pw_um == s_r.last_acc_pw_um) &&
            (hdr->npix == s_r.last_acc_npix) &&
            (hdr->dir == s_r.last_acc_dir))
        {
            if (out_row_done != NULL)    *out_row_done = 1U;
            if (out_received_px != NULL) *out_received_px = hdr->npix;
            return PRINT_RESULT_OK;
        }
        return PRINT_RESULT_SEQUENCE;
    }

    if (hdr->row_id != (s_r.accepted_row_id + 1UL))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (s_r.staging_active != 0U)
    {
        return PRINT_RESULT_SEQUENCE; /* 上一行多包尚未拼装完 */
    }

    /* 行程边界与几何合法性硬校验 */
    if ((hdr->npix == 0U) || (hdr->npix > RASTER_MAX_ROW_PX) ||
        (hdr->pw_um < RASTER_MIN_PW_UM) || (hdr->pw_um > RASTER_MAX_PW_UM) ||
        (hdr->y_um < 0) || (hdr->y_um > RASTER_MAX_Y_UM) ||
        (hdr->x0_um < 0) || (hdr->x0_um > RASTER_MAX_X_UM) ||
        (hdr->dir > 1U) || (hdr->fmt > (uint8_t)RASTER_FMT_GRAY_8BIT))
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }
    int64_t span_um = (int64_t)hdr->npix * (int64_t)hdr->pw_um;
    if (s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_Y)
    {
        if (((int64_t)hdr->y_um + span_um) > (int64_t)RASTER_MAX_Y_UM)
        {
            return PRINT_RESULT_BAD_ARGUMENT;
        }
    }
    else if (s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_D45)
    {
        float end_x = ((float)hdr->x0_um * 0.001f) + ((float)span_um * 0.001f * RASTER_DIAG_INV_SQRT2);
        float end_y = ((float)hdr->y_um  * 0.001f) + ((float)span_um * 0.001f * RASTER_DIAG_INV_SQRT2);
        if ((end_x > (COREXY_MAX_X_MM + 0.005f)) || (end_y > (COREXY_MAX_Y_MM + 0.005f)))
        {
            return PRINT_RESULT_BAD_ARGUMENT;
        }
    }
    else if (s_r.cfg.scan_axis == (uint8_t)RASTER_AXIS_D135)
    {
        float end_x = ((float)hdr->x0_um * 0.001f) + ((float)span_um * 0.001f * RASTER_DIAG_INV_SQRT2);
        float end_y = ((float)hdr->y_um  * 0.001f) - ((float)span_um * 0.001f * RASTER_DIAG_INV_SQRT2);
        if ((end_x > (COREXY_MAX_X_MM + 0.005f)) || (end_y < -0.005f))
        {
            return PRINT_RESULT_BAD_ARGUMENT;
        }
    }
    else
    {
        if (((int64_t)hdr->x0_um + span_um) > (int64_t)RASTER_MAX_X_UM)
        {
            return PRINT_RESULT_BAD_ARGUMENT;
        }
    }

    if (s_r.q_count >= RASTER_QUEUE_CAP)
    {
        return PRINT_RESULT_QUEUE_FULL;
    }

    memset(&s_r.staging, 0, sizeof(s_r.staging));
    s_r.staging.row_id      = hdr->row_id;
    s_r.staging.raw_y_um    = hdr->y_um;
    s_r.staging.raw_x0_um   = hdr->x0_um;
    s_r.staging.anchor_x_mm = (float)hdr->x0_um * 0.001f;
    s_r.staging.anchor_y_mm = (float)hdr->y_um  * 0.001f;
    s_r.staging.pw_mm       = (float)hdr->pw_um * 0.001f;
    s_r.staging.scan0_mm    = 0.0f;
    s_r.staging.scan1_mm    = (float)hdr->npix * s_r.staging.pw_mm;
    s_r.staging.npix        = hdr->npix;
    s_r.staging.dir         = hdr->dir;

    int32_t added = DecodeHexChunk(&s_r.staging, hdr->fmt, 0U, hex_data);
    if (added <= 0)
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }

    s_r.staging_active = 1U;
    s_r.staging_fmt    = hdr->fmt;
    s_r.staging_rx_px  = (uint16_t)added;

    uint8_t row_done = 0U;
    if (s_r.staging_rx_px >= s_r.staging.npix)
    {
        CommitStagingRow();
        row_done = 1U;
    }

    if (out_row_done != NULL)    *out_row_done = row_done;
    if (out_received_px != NULL) *out_received_px = (row_done != 0U) ? hdr->npix : s_r.staging_rx_px;
    return PRINT_RESULT_OK;
}

PrintResult_t RasterEngine_SubmitRowCont(uint32_t job_id, uint32_t row_id, uint16_t offset_px,
                                         const char *hex_data,
                                         uint8_t *out_row_done, uint16_t *out_received_px)
{
    if ((hex_data == NULL) || (hex_data[0] == '\0'))
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }
    if ((RasterEngine_IsActive() == 0U) || (s_r.input_closed != 0U))
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if (job_id != s_r.cfg.job_id)
    {
        return PRINT_RESULT_SEQUENCE;
    }
    /* 若该行已完整提交，视为幂等重发 */
    if ((s_r.staging_active == 0U) && (row_id == s_r.last_acc_row_id))
    {
        if (out_row_done != NULL)    *out_row_done = 1U;
        if (out_received_px != NULL) *out_received_px = s_r.last_acc_npix;
        return PRINT_RESULT_OK;
    }
    if ((s_r.staging_active == 0U) || (row_id != s_r.staging.row_id) || (offset_px != s_r.staging_rx_px))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (s_r.q_count >= RASTER_QUEUE_CAP)
    {
        return PRINT_RESULT_QUEUE_FULL;
    }

    int32_t added = DecodeHexChunk(&s_r.staging, s_r.staging_fmt, offset_px, hex_data);
    if (added <= 0)
    {
        return PRINT_RESULT_BAD_ARGUMENT;
    }
    s_r.staging_rx_px = (uint16_t)(s_r.staging_rx_px + (uint16_t)added);

    uint8_t row_done = 0U;
    if (s_r.staging_rx_px >= s_r.staging.npix)
    {
        CommitStagingRow();
        row_done = 1U;
    }

    if (out_row_done != NULL)    *out_row_done = row_done;
    if (out_received_px != NULL) *out_received_px = (row_done != 0U) ? s_r.last_acc_npix : s_r.staging_rx_px;
    return PRINT_RESULT_OK;
}

PrintResult_t RasterEngine_FinishInput(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_r.cfg.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (RasterEngine_IsActive() == 0U)
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if (s_r.input_closed != 0U)
    {
        return PRINT_RESULT_OK;
    }
    if ((s_r.staging_active != 0U) || (s_r.accepted_row_id != s_r.cfg.total_rows))
    {
        return PRINT_RESULT_SEQUENCE;
    }

    s_r.input_closed = 1U;
    if (s_r.state == PRINT_STATE_BUFFERING)
    {
        s_r.state = PRINT_STATE_RUNNING;
        HookNotifyUrgent();
    }
    return PRINT_RESULT_OK;
}

PrintResult_t RasterEngine_Pause(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_r.cfg.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if ((s_r.state == PRINT_STATE_PAUSING) || (s_r.state == PRINT_STATE_PAUSED))
    {
        return PRINT_RESULT_OK;
    }
    if ((s_r.state != PRINT_STATE_RUNNING) && (s_r.state != PRINT_STATE_BUFFERING))
    {
        return PRINT_RESULT_BAD_STATE;
    }

    /* 暂停最高优先级：原子解除 ISR 并立即关光、急停电机、锁存已烧像素屏蔽点防续打重烧 */
    DisarmIsrAndLaserOff();
    if (s_r.phase == RASTER_PH_ROW_SWEEP)
    {
        float cur_s = ProjectPosToRowScanS(&s_r.active, s_r.cur_x_mm, s_r.cur_y_mm);
        float eff_s = cur_s + ((s_r.active.dir != 0U) ? s_r.backlash_mm : 0.0f);
        if ((eff_s >= s_r.active.scan0_mm) && (eff_s < s_r.active.scan1_mm))
        {
            int32_t px = (int32_t)((eff_s - s_r.active.scan0_mm) / s_r.active.pw_mm);
            if (px < 0) px = 0;
            if (px >= (int32_t)s_r.active.npix) px = (int32_t)s_r.active.npix - 1;
            s_r.resume_mask_active = 1U;
            s_r.resume_skip_px     = (uint16_t)px;
        }
        else if (((s_r.active.dir == 0U) && (eff_s >= s_r.active.scan1_mm)) ||
                 ((s_r.active.dir != 0U) && (eff_s < s_r.active.scan0_mm)))
        {
            /* 实际已越过曝光区进入出口过冲，直接记该行完成 */
            s_r.completed_row_id = s_r.active.row_id;
            s_r.has_active       = 0U;
        }
    }

    HookStopAllMotors(s_r.last_tick_ms);
    HookUpdateRtRpm(0U);
    s_r.state          = PRINT_STATE_PAUSING;
    s_r.phase          = RASTER_PH_SETTLE_PAUSE;
    s_r.phase_start_ms = s_r.last_tick_ms;
    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

PrintResult_t RasterEngine_Resume(uint32_t job_id)
{
    if ((job_id == 0UL) || (job_id != s_r.cfg.job_id))
    {
        return PRINT_RESULT_SEQUENCE;
    }
    if (s_r.state == PRINT_STATE_RUNNING)
    {
        return PRINT_RESULT_OK;
    }
    if (s_r.state != PRINT_STATE_PAUSED)
    {
        return PRINT_RESULT_BAD_STATE;
    }
    if (HookCheckInterlock() == 0U)
    {
        return PRINT_RESULT_INTERLOCK;
    }

    /* 重新从真实物理位置出发，若当前行未完则重新空移回过冲起点并屏蔽已烧像素续扫 */
    int32_t sx = 0, sy = 0, sz = 0;
    HookGetCurrentPosUm(&sx, &sy, &sz);
    (void)sz;
    s_r.cur_x_mm    = (float)sx * 0.001f;
    s_r.cur_y_mm    = (float)sy * 0.001f;
    s_r.state       = PRINT_STATE_RUNNING;
    s_r.phase       = RASTER_PH_WAIT_ROWS;
    s_r.tick_primed = 0U;
    HookNotifyUrgent();
    return PRINT_RESULT_OK;
}

void RasterEngine_Abort(void)
{
    DisarmIsrAndLaserOff();
    HookUpdateRtRpm(0U);
    uint8_t was_active = RasterEngine_IsActive();

    s_r.q_head             = 0U;
    s_r.q_tail             = 0U;
    s_r.q_count            = 0U;
    s_r.has_active         = 0U;
    s_r.staging_active     = 0U;
    s_r.staging_rx_px      = 0U;
    s_r.resume_mask_active = 0U;
    s_r.phase              = RASTER_PH_IDLE;

    if (was_active != 0U)
    {
        HookStopAllMotors(s_r.last_tick_ms);
        s_r.state = PRINT_STATE_ABORTED;
        HookNotifyUrgent();
    }
    else if (s_r.state != PRINT_STATE_FAULT)
    {
        s_r.state = PRINT_STATE_ABORTED;
    }
}

void RasterEngine_NotifyFault(PrintFaultCode_t fault, const char *detail)
{
    DisarmIsrAndLaserOff();
    HookUpdateRtRpm(0U);
    if (RasterEngine_IsActive() == 0U)
    {
        return;
    }

    HookStopAllMotors(s_r.last_tick_ms);
    s_r.q_head             = 0U;
    s_r.q_tail             = 0U;
    s_r.q_count            = 0U;
    s_r.has_active         = 0U;
    s_r.staging_active     = 0U;
    s_r.staging_rx_px      = 0U;
    s_r.resume_mask_active = 0U;
    s_r.phase              = RASTER_PH_IDLE;
    s_r.fault_code         = (uint32_t)fault;
    s_r.state              = PRINT_STATE_FAULT;

    const char *reason = ((detail != NULL) && (detail[0] != '\0')) ? detail : PrintControl_FaultName(fault);
    HookNotifyEvent("PRINT_FAULT", reason);
    HookNotifyUrgent();
}

void RasterEngine_GetPrintStatus(PrintStatus_t *out)
{
    if (out == NULL)
    {
        return;
    }
    out->state                = s_r.state;
    out->job_id               = s_r.cfg.job_id;
    out->accepted_segment_id  = s_r.accepted_row_id;
    out->completed_segment_id = s_r.completed_row_id;
    out->active_segment_id    = (s_r.has_active != 0U) ? s_r.active.row_id : 0UL;
    out->queue_free           = (uint32_t)(RASTER_QUEUE_CAP - s_r.q_count);
    out->fault_code           = s_r.fault_code;
    out->input_closed         = s_r.input_closed;
}

/* ======================== 1 kHz TIM6 中断实时亚像素调光 ======================== */

void RasterEngine_Isr1kHz(void)
{
    if (s_r.isr_armed == 0U)
    {
        return;
    }

    s_r.isr_elapsed_ms++;

    float s_now = 0.0f;
    if (s_r.isr_mode == (uint8_t)RASTER_SWEEP_SINGLE_SHOT)
    {
        float t = (float)s_r.isr_elapsed_ms - s_r.isr_lag_ms;
        if (t <= 0.0f)
        {
            HookSetLaserIsr(0U);
            return;
        }
        if (t >= s_r.isr_total_ms)
        {
            s_r.isr_armed = 0U;
            HookSetLaserIsr(0U);
            return;
        }
        if (s_r.isr_ack_ready == 0U)
        {
            /* 尚未收到 M1/M2 对本列 0xFD 的 02 应答前严格禁光，防止电机未动时静止烧穿 */
            HookSetLaserIsr(0U);
            return;
        }
        float dist = EvalTrapDist(t, s_r.isr_sweep_dist, s_r.isr_total_ms,
                                  s_r.isr_v_mm_ms, s_r.isr_t_acc_ms);
        s_now = s_r.isr_start_s + (s_r.isr_dir_sign * dist);
    }
    else
    {
        s_r.isr_lin_s_mm += s_r.isr_lin_ds_per_ms;
        s_now = s_r.isr_lin_s_mm;
    }

    uint16_t pm = EvalPixelPowerAtScan(s_now);
    HookSetLaserIsr(pm);
}

/* ======================== 10 ms 主运动环调度器 ======================== */

void RasterEngine_Tick(uint32_t now_ms)
{
    if ((s_r.state != PRINT_STATE_RUNNING) && (s_r.state != PRINT_STATE_PAUSING))
    {
        s_r.last_tick_ms = now_ms;
        return;
    }

    uint32_t dt_ms = COORD_HOLD_DT_MS;
    if (s_r.tick_primed != 0U)
    {
        dt_ms = (uint32_t)(now_ms - s_r.last_tick_ms);
        if (dt_ms == 0U)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
    }
    s_r.last_tick_ms = now_ms;
    s_r.tick_primed  = 1U;

    /* 1. 暂停机械稳态窗 */
    if (s_r.phase == RASTER_PH_SETTLE_PAUSE)
    {
        DisarmIsrAndLaserOff();
        if ((uint32_t)(now_ms - s_r.phase_start_ms) >= RASTER_FINAL_SETTLE_MS)
        {
            uint32_t row_ref = (s_r.has_active != 0U) ? s_r.active.row_id : s_r.completed_row_id;
            EnterPausedState(row_ref);
        }
        return;
    }

    /* 2. 末行完成机械稳态窗 */
    if (s_r.phase == RASTER_PH_SETTLE_DONE)
    {
        DisarmIsrAndLaserOff();
        if ((uint32_t)(now_ms - s_r.phase_start_ms) >= RASTER_FINAL_SETTLE_MS)
        {
            s_r.state = PRINT_STATE_COMPLETED;
            s_r.phase = RASTER_PH_IDLE;
            HookUpdateRtRpm(0U);
            char detail[48];
            (void)snprintf(detail, sizeof(detail), "JOB=%lu,DONE=%lu",
                           (unsigned long)s_r.cfg.job_id, (unsigned long)s_r.completed_row_id);
            HookNotifyEvent("PRINT_DONE", detail);
            HookNotifyUrgent();
        }
        return;
    }

    /* 3. 等待取行 / 启动下一行空移 */
    if (s_r.phase == RASTER_PH_WAIT_ROWS)
    {
        DisarmIsrAndLaserOff();
        if (s_r.has_active != 0U)
        {
            /* 恢复暂停前未完成行 */
            (void)StartRowRapid(now_ms);
            return;
        }
        if (PopNextRow() != 0U)
        {
            (void)StartRowRapid(now_ms);
            return;
        }
        if ((s_r.input_closed != 0U) && (s_r.completed_row_id >= s_r.cfg.total_rows))
        {
            s_r.phase          = RASTER_PH_SETTLE_DONE;
            s_r.phase_start_ms = now_ms;
            HookUpdateRtRpm(0U);
        }
        else
        {
            /* 队列暂时耗尽：安全灭光静等上位机补充新行，不产生误曝光 */
            HookUpdateRtRpm(0U);
        }
        return;
    }

    /* 4. 行首空移至过冲起点（先验双电机 0xFD 02 应答，未应答自动重发/停机保护，再做曲线到位 0x3A 闭环确认） */
    if (s_r.phase == RASTER_PH_ROW_RAPID)
    {
        DisarmIsrAndLaserOff();
        if (s_r.ack_wait_active != 0U)
        {
            uint8_t rejected = 0U;
            uint8_t ack_mask = HookCheckXYPosAck(s_r.ack_base_m1, s_r.ack_base_m2, &rejected);
            if (rejected != 0U)
            {
                s_r.ack_wait_active = 0U;
                RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_RAPID_REJ");
                return;
            }
            if (ack_mask == 0x03U)
            {
                s_r.ack_wait_active = 0U;
            }
            else if ((uint32_t)(now_ms - s_r.ack_sent_ms) >= RASTER_POS_ACK_RETRY_MS)
            {
                if (s_r.ack_retries < RASTER_POS_ACK_MAX_RETRY)
                {
                    s_r.ack_retries++;
                    HookSnapshotXYPosAck(&s_r.ack_base_m1, &s_r.ack_base_m2);
                    if (HookMoveXYCurve(s_r.rapid_target_x, s_r.rapid_target_y,
                                        s_r.rapid_cmd_rpm, s_r.rapid_cmd_acc, 1U) == 0U)
                    {
                        s_r.ack_wait_active = 0U;
                        RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_RAPID_TX");
                        return;
                    }
                    s_r.phase_start_ms = now_ms;
                    s_r.ack_sent_ms    = now_ms;
                    s_r.inpos_polled   = 0U;
                    return;
                }
                s_r.ack_wait_active = 0U;
                RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_RAPID_NO_ACK");
                return;
            }
            else
            {
                return;
            }
        }

        uint32_t elapsed = (uint32_t)(now_ms - s_r.phase_start_ms);
        if (elapsed >= s_r.phase_est_ms)
        {
            uint8_t arrived   = HookIsXYInPosition();
            uint8_t timed_out = (elapsed >= (s_r.phase_est_ms + RASTER_INPOS_WAIT_MAX_MS)) ? 1U : 0U;
            if ((arrived != 0U) || (timed_out != 0U))
            {
                RowScanToXY(&s_r.active, s_r.sweep_start_s, &s_r.cur_x_mm, &s_r.cur_y_mm);
                HookSyncPos(s_r.cur_x_mm, s_r.cur_y_mm);
                HookUpdateRtRpm(0U);
                s_r.phase          = RASTER_PH_ROW_SETTLE;
                s_r.phase_start_ms = now_ms;
                s_r.inpos_polled   = 0U;
            }
            else if ((s_r.inpos_polled == 0U) ||
                     ((uint32_t)(now_ms - s_r.last_inpos_poll_ms) >= RASTER_INPOS_REPOLL_MS))
            {
                s_r.inpos_polled       = 1U;
                s_r.last_inpos_poll_ms = now_ms;
                HookPollXYFlags();
            }
        }
        return;
    }

    /* 5. 行首机械阻尼稳定窗（微步换行 45 ms / 跨区大跳变 100 ms，激光严格关闭，期间允许 0x27 过流轮询） */
    if (s_r.phase == RASTER_PH_ROW_SETTLE)
    {
        DisarmIsrAndLaserOff();
        uint32_t need_ms = (s_r.row_settle_ms > 0U) ? s_r.row_settle_ms : RASTER_SETTLE_MS;
        if ((uint32_t)(now_ms - s_r.phase_start_ms) >= need_ms)
        {
            (void)EnterRowSweep(now_ms);
        }
        return;
    }

    /* 6. 行/列扫描中 */
    if (s_r.phase == RASTER_PH_ROW_SWEEP)
    {
        if (s_r.cfg.sweep_mode == (uint8_t)RASTER_SWEEP_SINGLE_SHOT)
        {
            if (s_r.ack_wait_active != 0U)
            {
                uint8_t rejected = 0U;
                uint8_t ack_mask = HookCheckXYPosAck(s_r.ack_base_m1, s_r.ack_base_m2, &rejected);
                if (rejected != 0U)
                {
                    s_r.ack_wait_active = 0U;
                    DisarmIsrAndLaserOff();
                    RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_SWEEP_REJ");
                    return;
                }
                if (ack_mask == 0x03U)
                {
                    s_r.ack_wait_active = 0U;
                    s_r.isr_ack_ready   = 1U;
                }
                else if ((uint32_t)(now_ms - s_r.ack_sent_ms) >= RASTER_SWEEP_ACK_TMO_MS)
                {
                    s_r.ack_wait_active = 0U;
                    DisarmIsrAndLaserOff();
                    RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_SWEEP_NO_ACK");
                    return;
                }
            }

            uint32_t elapsed = (uint32_t)(now_ms - s_r.phase_start_ms);
            float t_eff = (float)elapsed - s_r.sweep_lag_ms;
            if (t_eff < 0.0f) t_eff = 0.0f;
            float dist  = EvalTrapDist(t_eff, s_r.sweep_dist_mm, s_r.sweep_total_ms,
                                       s_r.sweep_v_mm_ms, s_r.sweep_t_acc_ms);
            float dir_s = (s_r.active.dir == 0U) ? 1.0f : -1.0f;
            float cur_s = s_r.sweep_start_s + (dir_s * dist);
            RowScanToXY(&s_r.active, cur_s, &s_r.cur_x_mm, &s_r.cur_y_mm);
            HookSyncPos(s_r.cur_x_mm, s_r.cur_y_mm);

            uint32_t lag_ceil_ms = (uint32_t)ceilf(s_r.sweep_lag_ms);
            if (elapsed >= (s_r.phase_est_ms + lag_ceil_ms))
            {
                DisarmIsrAndLaserOff();
                uint8_t arrived   = HookIsXYInPosition();
                uint8_t timed_out = (elapsed >= (s_r.phase_est_ms + lag_ceil_ms + RASTER_INPOS_WAIT_MAX_MS)) ? 1U : 0U;
                if ((arrived != 0U) || (timed_out != 0U))
                {
                    /* 若距上次 0x3A 复询不足 5 ms 则延后 1 拍再发下条 0xFD，确保绝对不发生串口粘包 */
                    if ((s_r.inpos_polled != 0U) &&
                        ((uint32_t)(now_ms - s_r.last_inpos_poll_ms) < RASTER_INPOS_TX_GUARD_MS))
                    {
                        return;
                    }
                    RowScanToXY(&s_r.active, s_r.sweep_end_s, &s_r.cur_x_mm, &s_r.cur_y_mm);
                    HookSyncPos(s_r.cur_x_mm, s_r.cur_y_mm);
                    s_r.completed_row_id = s_r.active.row_id;
                    s_r.has_active       = 0U;
                    s_r.resume_mask_active = 0U;
                    s_r.inpos_polled     = 0U;

                    if (PopNextRow() != 0U)
                    {
                        (void)StartRowRapid(now_ms);
                    }
                    else if ((s_r.input_closed != 0U) && (s_r.completed_row_id >= s_r.cfg.total_rows))
                    {
                        s_r.phase          = RASTER_PH_SETTLE_DONE;
                        s_r.phase_start_ms = now_ms;
                        HookUpdateRtRpm(0U);
                    }
                    else
                    {
                        s_r.phase = RASTER_PH_WAIT_ROWS;
                        HookUpdateRtRpm(0U);
                    }
                }
                else if ((s_r.inpos_polled == 0U) ||
                         ((uint32_t)(now_ms - s_r.last_inpos_poll_ms) >= RASTER_INPOS_REPOLL_MS))
                {
                    s_r.inpos_polled       = 1U;
                    s_r.last_inpos_poll_ms = now_ms;
                    HookPollXYFlags();
                }
            }
        }
        else
        {
            /* 10 ms 线性流回退模式：零前瞻绝对脉冲推进 */
            float dir_s  = (s_r.active.dir == 0U) ? 1.0f : -1.0f;
            float step   = s_r.sweep_v_mm_ms * (float)dt_ms;
            float prev_s = ProjectPosToRowScanS(&s_r.active, s_r.cur_x_mm, s_r.cur_y_mm);
            float next_s = prev_s + (dir_s * step);
            uint8_t done = 0U;
            if (((dir_s > 0.0f) && (next_s >= s_r.sweep_end_s)) ||
                ((dir_s < 0.0f) && (next_s <= s_r.sweep_end_s)))
            {
                next_s = s_r.sweep_end_s;
                done   = 1U;
            }
            RowScanToXY(&s_r.active, next_s, &s_r.cur_x_mm, &s_r.cur_y_mm);
            HookSyncPos(s_r.cur_x_mm, s_r.cur_y_mm);

            uint16_t stream_rpm = (uint16_t)((float)s_r.sweep_dom_rpm * 1.04f + 1.5f);
            if (stream_rpm > RASTER_MAX_RPM) stream_rpm = RASTER_MAX_RPM;
            if (HookMoveXYCurve(s_r.cur_x_mm, s_r.cur_y_mm, stream_rpm, 0U, done) == 0U)
            {
                RasterEngine_NotifyFault(PRINT_FAULT_MOTOR_FAULT, "RASTER_LIN_TX");
                return;
            }

            if (done != 0U)
            {
                DisarmIsrAndLaserOff();
                s_r.completed_row_id   = s_r.active.row_id;
                s_r.has_active         = 0U;
                s_r.resume_mask_active = 0U;
                if (PopNextRow() != 0U)
                {
                    (void)StartRowRapid(now_ms);
                }
                else if ((s_r.input_closed != 0U) && (s_r.completed_row_id >= s_r.cfg.total_rows))
                {
                    s_r.phase          = RASTER_PH_SETTLE_DONE;
                    s_r.phase_start_ms = now_ms;
                    HookUpdateRtRpm(0U);
                }
                else
                {
                    s_r.phase = RASTER_PH_WAIT_ROWS;
                    HookUpdateRtRpm(0U);
                }
            }
            else
            {
                uint32_t pm;
                RASTER_IRQ_SAVE(pm);
                s_r.isr_lin_s_mm      = prev_s;
                s_r.isr_lin_ds_per_ms = (next_s - prev_s) / (float)dt_ms;
                RASTER_IRQ_RESTORE(pm);
            }
        }
    }
}
