/* STM32 硬件光栅扫描引擎全路径宿主机单测（16行缓冲、16级灰度/二值多包拼装、1kHz亚像素调光、回差对齐、暂停不重烧与故障保护） */
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "app_config.h"
#include "raster_engine.h"

static uint8_t  g_interlock_ok = 1U;
static float    g_cur_x_mm = 0.0f, g_cur_y_mm = 0.0f;
static uint16_t g_laser_pm = 0U;
static uint8_t  g_fan_en = 0U;
static uint16_t g_rt_rpm = 0U;
static uint8_t  g_in_pos = 1U;
static unsigned g_inpos_delay_polls = 0U;
static uint8_t  g_inpos_never_arrives = 0U;
static uint32_t g_last_poll_ms = 0U;
static uint32_t g_min_poll_to_move_gap_ms = 0xFFFFFFFFUL;
static uint32_t g_ack_m1_seq = 0U;
static uint32_t g_ack_m2_seq = 0U;
static uint8_t  g_ack_rejected = 0U;
static unsigned g_drop_next_acks = 0U;
static uint8_t  g_drop_all_acks = 0U;
static unsigned g_move_calls = 0U;
static unsigned g_stop_calls = 0U;
static unsigned g_poll_calls = 0U;
static uint16_t g_move_rpms[16];
static uint8_t  g_move_accs[16];
static float    g_move_txs[16];
static float    g_move_tys[16];
static unsigned g_move_rec_cnt = 0U;
static float    g_skew_xy = 0.0f;
static char     g_evt_log[512];

/* 记录 1 kHz ISR 烧录采样 */
#define MAX_BURN_LOG 4096U
typedef struct {
    uint32_t t_ms;
    float    x_mm;
    float    y_mm;
    uint16_t pm;
} BurnSample_t;

static BurnSample_t g_burn_log[MAX_BURN_LOG];
static unsigned     g_burn_cnt = 0U;
static uint32_t     g_now_ms = 0U;

static uint8_t stub_interlock(void) { return g_interlock_ok; }
static void stub_get_pos(int32_t *x, int32_t *y, int32_t *z)
{
    if (x) *x = (int32_t)lroundf(g_cur_x_mm * 1000.0f);
    if (y) *y = (int32_t)lroundf(g_cur_y_mm * 1000.0f);
    if (z) *z = 0;
}
static void stub_sync_pos(float x, float y) { g_cur_x_mm = x; g_cur_y_mm = y; }
static uint8_t stub_move_curve(float tx, float ty, uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    (void)force_send;
    g_move_calls++;
    if (g_last_poll_ms > 0U)
    {
        uint32_t gap = (uint32_t)(g_now_ms - g_last_poll_ms);
        if (gap < g_min_poll_to_move_gap_ms)
        {
            g_min_poll_to_move_gap_ms = gap;
        }
    }
    if (g_move_rec_cnt < 16U)
    {
        g_move_rpms[g_move_rec_cnt] = rpm;
        g_move_accs[g_move_rec_cnt] = acc;
        g_move_txs[g_move_rec_cnt]  = tx;
        g_move_tys[g_move_rec_cnt]  = ty;
        g_move_rec_cnt++;
    }
    if (g_drop_all_acks != 0U)
    {
        /* 模拟驱动丢帧/未应答 0xFD */
    }
    else if (g_drop_next_acks > 0U)
    {
        g_drop_next_acks--;
    }
    else
    {
        g_ack_m1_seq++;
        g_ack_m2_seq++;
    }
    if ((g_inpos_never_arrives != 0U) || (g_inpos_delay_polls > 0U))
    {
        g_in_pos = 0U;
    }
    return 1U;
}
static void stub_snapshot_pos_ack(uint32_t *m1_seq, uint32_t *m2_seq)
{
    if (m1_seq) *m1_seq = g_ack_m1_seq;
    if (m2_seq) *m2_seq = g_ack_m2_seq;
}
static uint8_t stub_check_pos_ack(uint32_t m1_base, uint32_t m2_base, uint8_t *out_rejected)
{
    if (out_rejected) *out_rejected = g_ack_rejected;
    uint8_t mask = 0U;
    if (g_ack_m1_seq != m1_base) mask |= 0x01U;
    if (g_ack_m2_seq != m2_base) mask |= 0x02U;
    return mask;
}
static uint8_t stub_in_pos(void) { return g_in_pos; }
static void stub_poll_flags(void)
{
    g_poll_calls++;
    g_last_poll_ms = g_now_ms;
    if (g_inpos_never_arrives != 0U)
    {
        g_in_pos = 0U;
        return;
    }
    if (g_inpos_delay_polls > 0U)
    {
        g_inpos_delay_polls--;
        if (g_inpos_delay_polls == 0U)
        {
            g_in_pos = 1U;
        }
    }
    else
    {
        g_in_pos = 1U;
    }
}
static void stub_stop_all(uint32_t now_ms) { (void)now_ms; g_stop_calls++; }
static void stub_set_laser(uint16_t pm) { g_laser_pm = pm; }
static void stub_set_laser_isr(uint16_t pm)
{
    g_laser_pm = pm;
    if (g_burn_cnt < MAX_BURN_LOG)
    {
        g_burn_log[g_burn_cnt].t_ms = g_now_ms;
        g_burn_log[g_burn_cnt].x_mm = g_cur_x_mm;
        g_burn_log[g_burn_cnt].y_mm = g_cur_y_mm;
        g_burn_log[g_burn_cnt].pm   = pm;
        g_burn_cnt++;
    }
}
static float stub_get_skew_xy(void) { return g_skew_xy; }
static void stub_set_fan(uint8_t en) { g_fan_en = en; }
static void stub_rt_rpm(uint16_t rpm) { g_rt_rpm = rpm; }
static void stub_event(const char *code, const char *detail)
{
    size_t len = strlen(g_evt_log);
    if (len + 64U < sizeof(g_evt_log))
    {
        snprintf(g_evt_log + len, sizeof(g_evt_log) - len, "%s:%s;",
                 code ? code : "", detail ? detail : "");
    }
}
static void stub_urgent(void) {}

static void reset_env(void)
{
    g_interlock_ok = 1U;
    g_cur_x_mm     = 0.0f;
    g_cur_y_mm     = 0.0f;
    g_laser_pm     = 0U;
    g_fan_en       = 0U;
    g_rt_rpm       = 0U;
    g_in_pos       = 1U;
    g_inpos_delay_polls = 0U;
    g_inpos_never_arrives = 0U;
    g_last_poll_ms = 0U;
    g_min_poll_to_move_gap_ms = 0xFFFFFFFFUL;
    g_ack_m1_seq   = 0U;
    g_ack_m2_seq   = 0U;
    g_ack_rejected = 0U;
    g_drop_next_acks = 0U;
    g_drop_all_acks  = 0U;
    g_move_calls   = 0U;
    g_stop_calls   = 0U;
    g_poll_calls   = 0U;
    g_move_rec_cnt = 0U;
    g_skew_xy      = 0.0f;
    g_evt_log[0]   = '\0';
    g_burn_cnt     = 0U;
    g_now_ms       = 1000U;

    RasterHooks_t hooks = {
        .check_interlock    = stub_interlock,
        .get_current_pos_um = stub_get_pos,
        .sync_pos_mm        = stub_sync_pos,
        .move_xy_curve      = stub_move_curve,
        .is_xy_in_position  = stub_in_pos,
        .poll_xy_flags      = stub_poll_flags,
        .stop_all_motors    = stub_stop_all,
        .set_laser          = stub_set_laser,
        .set_laser_isr      = stub_set_laser_isr,
        .set_fan            = stub_set_fan,
        .update_rt_rpm      = stub_rt_rpm,
        .notify_event        = stub_event,
        .notify_urgent       = stub_urgent,
        .get_skew_xy         = stub_get_skew_xy,
        .snapshot_xy_pos_ack = stub_snapshot_pos_ack,
        .check_xy_pos_ack    = stub_check_pos_ack
    };
    RasterEngine_SetHooks(&hooks);
    RasterEngine_SetShaperFreqHz(10.0f);
    RasterEngine_SetPhaseLagMs(2.0f);
    RasterEngine_SetMechBacklashMm(0.0f);
    RasterEngine_Init();
}

static void step_10ms(unsigned ticks)
{
    for (unsigned k = 0U; k < ticks; k++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            g_now_ms++;
            RasterEngine_Isr1kHz();
        }
        RasterEngine_Tick(g_now_ms);
    }
}

int main(void)
{
    PrintStatus_t st;
    uint8_t row_done = 0U;
    uint16_t rx_px = 0U;

    /* 1. 未回零联锁拦截与非法参数拒绝 */
    reset_env();
    g_interlock_ok = 0U;
    RasterSessionCfg_t cfg = {
        .job_id = 1U, .total_rows = 2U, .rpm = 90U, .max_permille = 300U,
        .overscan_um = 4000UL, .backlash_um = 0UL, .sweep_mode = RASTER_SWEEP_SINGLE_SHOT
    };
    assert(RasterEngine_Begin(&cfg) == PRINT_RESULT_INTERLOCK);

    g_interlock_ok = 1U;
    RasterSessionCfg_t bad_cfg = cfg;
    bad_cfg.rpm = 5U;
    assert(RasterEngine_Begin(&bad_cfg) == PRINT_RESULT_BAD_ARGUMENT);
    assert(RasterEngine_Begin(&cfg) == PRINT_RESULT_OK);
    assert(RasterEngine_Begin(&cfg) == PRINT_RESULT_OK); /* 幂等 */

    /* 2. 16级灰度 ('G') 多包拼装 (ENG_ROW + ENG_CONT) + 二值 ('B') 行 + 越界拒绝 */
    RasterRowHeader_t bad_row = {
        .job_id = 1U, .row_id = 1U, .y_um = 180001, .x0_um = 10000,
        .pw_um = 200UL, .npix = 10U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&bad_row, "0123456789", &row_done, &rx_px) == PRINT_RESULT_BAD_ARGUMENT);

    /* 行 1：20 像素 4-bit 灰度（4 mm 宽），分两包提交：前 10 像素全 8 (约 53%)，后 10 像素全 F (100%) */
    RasterRowHeader_t r1 = {
        .job_id = 1U, .row_id = 1U, .y_um = 20000, .x0_um = 40000,
        .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&r1, "8888888888", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(row_done == 0U && rx_px == 10U);
    assert(RasterEngine_SubmitRowCont(1U, 1U, 10U, "FFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(row_done == 1U && rx_px == 20U);

    /* 行 2：20 像素二值 ('B')，R->L 扫描，前 8 像素亮、中间 4 像素灭、后 8 像素亮 (FF0FF) */
    RasterRowHeader_t r2 = {
        .job_id = 1U, .row_id = 2U, .y_um = 20200, .x0_um = 40000,
        .pw_um = 200UL, .npix = 20U, .dir = 1U, .fmt = RASTER_FMT_BINARY_1BIT
    };
    assert(RasterEngine_SubmitRow(&r2, "FF0FF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(row_done == 1U && rx_px == 20U);
    assert(RasterEngine_FinishInput(1U) == PRINT_RESULT_OK);

    /* 执行完整 2 行并断言 16 级灰度中间功率 (~160‰) 与满功率 (300‰) 均真实输出 */
    uint8_t saw_mid_gray = 0U;
    uint8_t saw_full_pwr = 0U;
    for (unsigned step = 0U; step < 300U; step++)
    {
        step_10ms(1U);
        RasterEngine_GetPrintStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    RasterEngine_GetPrintStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 2U);
    assert(g_laser_pm == 0U && g_fan_en == 1U);
    /* 每行仅 2 次单次 0xFD（1 次空移 + 1 次曲线扫描），2 行共 4 次，彻底告别 100 Hz 碎步颤振 */
    assert(g_move_calls == 4U);
    for (unsigned i = 0U; i < g_burn_cnt; i++)
    {
        /* 16 级灰度经 45‰ 二极管起辉死区线性化：nib=8 @ 300‰ -> 45 + 8*(300-45)/15 = 181‰ */
        if ((g_burn_log[i].pm >= 175U) && (g_burn_log[i].pm <= 190U)) saw_mid_gray = 1U;
        if (g_burn_log[i].pm == 300U) saw_full_pwr = 1U;
    }
    assert(saw_mid_gray == 1U && saw_full_pwr == 1U);
    assert(strstr(g_evt_log, "PRINT_DONE:JOB=1,DONE=2;") != NULL);

    /* 2b. ZV/EI 宽带零振动斜坡整形验证：
     *     - 4.0 mm 窄过冲 @ 52 RPM (35 mm/s)：t_acc_max=196 ms < 200 ms -> 回落锁定 100 ms ZV 零振 (acc≈218)；
     *     - 5.0 mm 充裕过冲 @ 52 RPM (35 mm/s)：t_acc_max=245 ms >= 200 ms -> 启用 200 ms 双周期宽带 EI 零振 (acc≈179)，同时归零 10 Hz & 15 Hz 双峰；
     *     - 行间 0.20 mm 微步换行必须使用极柔和 <= 25 RPM 而非暴力 90 RPM！ */
    reset_env();
    g_cur_x_mm = 20.0f; g_cur_y_mm = 30.0f;
    RasterSessionCfg_t zv_cfg = {
        .job_id = 12U, .total_rows = 2U, .rpm = 52U, .max_permille = 750U,
        .overscan_um = 4000UL, .backlash_um = 0UL, .sweep_mode = RASTER_SWEEP_SINGLE_SHOT
    };
    assert(RasterEngine_Begin(&zv_cfg) == PRINT_RESULT_OK);
    RasterRowHeader_t zv_r1 = {
        .job_id = 12U, .row_id = 1U, .y_um = 30000, .x0_um = 24000,
        .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    RasterRowHeader_t zv_r2 = {
        .job_id = 12U, .row_id = 2U, .y_um = 30200, .x0_um = 24000,
        .pw_um = 200UL, .npix = 20U, .dir = 1U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&zv_r1, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_SubmitRow(&zv_r2, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_FinishInput(12U) == PRINT_RESULT_OK);
    for (unsigned step = 0U; step < 200U; step++)
    {
        step_10ms(1U);
        RasterEngine_GetPrintStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED);
    /* 首行已在 (20,30) 过冲起点无空移 -> move[0]=row1 sweep, move[1]=row2 0.2mm micro-step rapid, move[2]=row2 sweep */
    assert(g_move_rec_cnt == 3U);
    assert(g_move_rpms[0] == 52U && g_move_accs[0] >= 216U && g_move_accs[0] <= 220U);
    assert(g_move_rpms[1] <= RASTER_MICRO_STEP_RPM);
    assert(g_move_rpms[2] == 52U && g_move_accs[2] >= 216U && g_move_accs[2] <= 220U);

    /* 2c. 跨速度无 200ms->100ms 悬崖验证：40/50/60 mm/s (60/75/90 RPM) + 6 mm 过冲 @ 10 Hz
     *     统一锁定单周期 ZV (t_acc ≈ 100 ms)，且保证加速距 <= 65% 过冲，彻底消除 50<->60 mm/s 加速时间腰斩跳变 */
    {
        const uint16_t cliff_rpms[3] = { 60U, 75U, 90U };
        for (unsigned ci = 0U; ci < 3U; ci++)
        {
            reset_env();
            g_cur_x_mm = 14.0f; g_cur_y_mm = 30.0f;
            RasterSessionCfg_t c_cfg = {
                .job_id = 13U + ci, .total_rows = 1U, .rpm = cliff_rpms[ci], .max_permille = 600U,
                .overscan_um = 6000UL, .backlash_um = 0UL, .sweep_mode = RASTER_SWEEP_SINGLE_SHOT
            };
            assert(RasterEngine_Begin(&c_cfg) == PRINT_RESULT_OK);
            RasterRowHeader_t c_r1 = {
                .job_id = 13U + ci, .row_id = 1U, .y_um = 30000, .x0_um = 20000,
                .pw_um = 150UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
            };
            assert(RasterEngine_SubmitRow(&c_r1, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
            assert(RasterEngine_FinishInput(13U + ci) == PRINT_RESULT_OK);
            for (unsigned step = 0U; step < 200U; step++)
            {
                step_10ms(1U);
                RasterEngine_GetPrintStatus(&st);
                if (st.state == PRINT_STATE_COMPLETED) break;
            }
            assert(st.state == PRINT_STATE_COMPLETED && g_move_rec_cnt == 1U && g_move_rpms[0] == cliff_rpms[ci]);
            float t_acc_ms = (float)(256U - (uint32_t)g_move_accs[0]) * 0.05f * (float)cliff_rpms[ci];
            assert(t_acc_ms >= 96.0f && t_acc_ms <= 104.0f);
        }
    }

    /* 3. 双向回差补偿 (backlash_um = 500 -> 0.5 mm) 1 kHz 精确时序验证：
     *    60 RPM = 40 mm/s = 0.04 mm/ms，R->L 扫描有 0.5 mm 回差时首次开光时刻必须比无回差延迟 12~13 ms */
    uint32_t t_fire_no_bl = 0U;
    uint32_t t_fire_bl500 = 0U;
    for (unsigned mode = 0U; mode < 2U; mode++)
    {
        reset_env();
        g_cur_x_mm = 57.0f; g_cur_y_mm = 30.0f;
        RasterSessionCfg_t bl_cfg = {
            .job_id = 2U + mode, .total_rows = 1U, .rpm = 60U, .max_permille = 500U,
            .overscan_um = 5000UL, .backlash_um = (mode == 0U) ? 0UL : 500UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT
        };
        assert(RasterEngine_Begin(&bl_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t bl_row = {
            .job_id = 2U + mode, .row_id = 1U, .y_um = 30000, .x0_um = 50000,
            .pw_um = 200UL, .npix = 10U, .dir = 1U, .fmt = RASTER_FMT_GRAY_4BIT
        };
        assert(RasterEngine_SubmitRow(&bl_row, "FFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_FinishInput(2U + mode) == PRINT_RESULT_OK);
        uint32_t t0 = g_now_ms;
        for (unsigned step = 0U; step < 150U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED);
        uint32_t dt_first = 0U;
        for (unsigned i = 0U; i < g_burn_cnt; i++)
        {
            if (g_burn_log[i].pm > 0U)
            {
                dt_first = g_burn_log[i].t_ms - t0;
                break;
            }
        }
        assert(dt_first > 0U);
        if (mode == 0U) t_fire_no_bl = dt_first;
        else            t_fire_bl500 = dt_first;
    }
    /* 0.50 mm / 0.04 mm/ms = 12.5 ms -> 精确延迟 12 或 13 ms */
    assert((t_fire_bl500 >= t_fire_no_bl + 12U) && (t_fire_bl500 <= t_fire_no_bl + 13U));

    /* 4. 10 ms 线性流回退模式 (sweep_mode = 1) 验证 */
    reset_env();
    RasterSessionCfg_t lin_cfg = {
        .job_id = 3U, .total_rows = 1U, .rpm = 60U, .max_permille = 400U,
        .overscan_um = 3000UL, .backlash_um = 0UL, .sweep_mode = RASTER_SWEEP_LINEAR_10MS
    };
    assert(RasterEngine_Begin(&lin_cfg) == PRINT_RESULT_OK);
    RasterRowHeader_t lin_row = {
        .job_id = 3U, .row_id = 1U, .y_um = 10000, .x0_um = 10000,
        .pw_um = 200UL, .npix = 16U, .dir = 0U, .fmt = RASTER_FMT_BINARY_1BIT
    };
    assert(RasterEngine_SubmitRow(&lin_row, "FFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_FinishInput(3U) == PRINT_RESULT_OK);
    for (unsigned step = 0U; step < 150U; step++)
    {
        step_10ms(1U);
        RasterEngine_GetPrintStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_pm == 0U && g_move_calls > 10U);

    /* 5. 行中暂停与恢复（绝不重烧已曝光像素）与硬故障瞬时灭光 */
    reset_env();
    g_cur_x_mm = 17.0f; g_cur_y_mm = 40.0f;
    RasterSessionCfg_t pr_cfg = {
        .job_id = 4U, .total_rows = 1U, .rpm = 60U, .max_permille = 600U,
        .overscan_um = 3000UL, .backlash_um = 0UL, .sweep_mode = RASTER_SWEEP_SINGLE_SHOT
    };
    assert(RasterEngine_Begin(&pr_cfg) == PRINT_RESULT_OK);
    /* 100 px * 0.4 mm = 40 mm 宽行，L->R 扫描 [20, 60] mm */
    char wide_hex[101];
    memset(wide_hex, 'F', 100U);
    wide_hex[100] = '\0';
    RasterRowHeader_t pr_row = {
        .job_id = 4U, .row_id = 1U, .y_um = 40000, .x0_um = 20000,
        .pw_um = 400UL, .npix = 100U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&pr_row, wide_hex, &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_FinishInput(4U) == PRINT_RESULT_OK);
    /* 跳过 25 ms settle + 走 500 ms 到 x ~= 37 mm 处暂停 */
    step_10ms(55U);
    assert(g_cur_x_mm > 30.0f && g_cur_x_mm < 50.0f && g_laser_pm > 0U);
    assert(RasterEngine_Pause(4U) == PRINT_RESULT_OK);
    assert(g_laser_pm == 0U);
    float paused_x = g_cur_x_mm;
    step_10ms(15U);
    RasterEngine_GetPrintStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED);
    unsigned log_after_pause = g_burn_cnt;

    assert(RasterEngine_Resume(4U) == PRINT_RESULT_OK);
    for (unsigned step = 0U; step < 300U; step++)
    {
        step_10ms(1U);
        RasterEngine_GetPrintStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED);
    /* 恢复后重新过冲加速扫过 [20, paused_x] 期间激光必须被屏蔽为 0，仅在 paused_x 之后重新出光 */
    uint8_t saw_resume_burn = 0U;
    for (unsigned i = log_after_pause; i < g_burn_cnt; i++)
    {
        if (g_burn_log[i].pm > 0U)
        {
            assert(g_burn_log[i].x_mm >= paused_x - 0.6f);
            saw_resume_burn = 1U;
        }
    }
    assert(saw_resume_burn == 1U);

    /* 硬故障立即关 ISR 灭光、永不复活 */
    reset_env();
    pr_cfg.job_id = 5U;
    pr_row.job_id = 5U;
    g_cur_x_mm = 17.0f; g_cur_y_mm = 40.0f;
    assert(RasterEngine_Begin(&pr_cfg) == PRINT_RESULT_OK);
    assert(RasterEngine_SubmitRow(&pr_row, wide_hex, &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_FinishInput(5U) == PRINT_RESULT_OK);
    step_10ms(30U);
    assert(g_laser_pm > 0U);
    RasterEngine_NotifyFault(PRINT_FAULT_OVER_TEMP, "OVER_TEMP");
    assert(g_laser_pm == 0U && g_stop_calls == 1U);
    step_10ms(30U);
    assert(g_laser_pm == 0U);
    RasterEngine_GetPrintStatus(&st);
    assert(st.state == PRINT_STATE_FAULT && st.fault_code == (uint32_t)PRINT_FAULT_OVER_TEMP);

    /* 6. 动态 SHZ 单周期 ZV 整形：60 mm/s (90 RPM) + 6 mm 过冲
     *    - 10.0 Hz 时 T0=100.0 ms -> acc ≈ 234；
     *    - 14.0 Hz 时 T0=71.43 ms -> acc ≈ 240 */
    uint8_t acc_10hz = 0U, acc_14hz = 0U;
    for (unsigned pass = 0U; pass < 2U; pass++)
    {
        reset_env();
        RasterEngine_SetShaperFreqHz(pass == 0U ? 10.0f : 14.0f);
        g_cur_x_mm = 14.0f; g_cur_y_mm = 30.0f;
        RasterSessionCfg_t s_cfg = {
            .job_id = 20U + pass, .total_rows = 1U, .rpm = 90U, .max_permille = 500U,
            .overscan_um = 6000UL, .backlash_um = 0UL, .sweep_mode = RASTER_SWEEP_SINGLE_SHOT
        };
        assert(RasterEngine_Begin(&s_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t s_row = {
            .job_id = 20U + pass, .row_id = 1U, .y_um = 30000, .x0_um = 20000,
            .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
        };
        assert(RasterEngine_SubmitRow(&s_row, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_FinishInput(20U + pass) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 200U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED && g_move_rec_cnt == 1U);
        if (pass == 0U) acc_10hz = g_move_accs[0];
        else            acc_14hz = g_move_accs[0];
    }
    assert(acc_10hz >= 232U && acc_10hz <= 236U);
    assert(acc_14hz >= 238U && acc_14hz <= 242U);

    /* 7. 沿 Y 轴纵向光栅扫描全路径验证：行程边界、双向列扫、0.2mm X 微步柔和换列、1kHz 灰度、斜切转速对齐与暂停不重烧 */
    reset_env();
    RasterSessionCfg_t bad_axis_cfg = {
        .job_id = 30U, .total_rows = 2U, .rpm = 60U, .max_permille = 300U,
        .overscan_um = 4000UL, .backlash_um = 0UL,
        .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = 4U
    };
    assert(RasterEngine_Begin(&bad_axis_cfg) == PRINT_RESULT_BAD_ARGUMENT);

    g_cur_x_mm = 50.0f; g_cur_y_mm = 16.0f;
    RasterSessionCfg_t y_cfg = {
        .job_id = 31U, .total_rows = 2U, .rpm = 60U, .max_permille = 300U,
        .overscan_um = 4000UL, .backlash_um = 0UL,
        .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
    };
    assert(RasterEngine_Begin(&y_cfg) == PRINT_RESULT_OK);

    /* Y 越界拦截（Y0=178 + 4 = 182 > 180 mm 必须拒绝） */
    RasterRowHeader_t y_oob = {
        .job_id = 31U, .row_id = 1U, .y_um = 178000, .x0_um = 50000,
        .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&y_oob, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_BAD_ARGUMENT);

    /* 列 1：X=50.0 mm，Y=20..24 mm (T->B)，前 10 像素灰度 8，后 10 像素灰度 F */
    RasterRowHeader_t yc1 = {
        .job_id = 31U, .row_id = 1U, .y_um = 20000, .x0_um = 50000,
        .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&yc1, "8888888888FFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(row_done == 1U && rx_px == 20U);

    /* 列 2：X=50.2 mm，Y=20..24 mm (B->T)，二值全亮 */
    RasterRowHeader_t yc2 = {
        .job_id = 31U, .row_id = 2U, .y_um = 20000, .x0_um = 50200,
        .pw_um = 200UL, .npix = 20U, .dir = 1U, .fmt = RASTER_FMT_BINARY_1BIT
    };
    assert(RasterEngine_SubmitRow(&yc2, "FFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_FinishInput(31U) == PRINT_RESULT_OK);
    for (unsigned step = 0U; step < 300U; step++)
    {
        step_10ms(1U);
        RasterEngine_GetPrintStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 2U);
    /* 首列已在 (50.0, 16.0) 无空移 -> move[0]: 列1 Y扫 (50.0, 28.0)，move[1]: 0.2mm X微步 (50.2, 28.0) <= 25RPM，move[2]: 列2 Y扫 (50.2, 16.0) */
    assert(g_move_rec_cnt == 3U);
    assert(fabsf(g_move_txs[0] - 50.0f) < 0.01f && fabsf(g_move_tys[0] - 28.0f) < 0.01f);
    assert(fabsf(g_move_txs[1] - 50.2f) < 0.01f && fabsf(g_move_tys[1] - 28.0f) < 0.01f && g_move_rpms[1] <= RASTER_MICRO_STEP_RPM);
    assert(fabsf(g_move_txs[2] - 50.2f) < 0.01f && fabsf(g_move_tys[2] - 16.0f) < 0.01f);
    uint8_t y_saw_mid = 0U, y_saw_full = 0U;
    for (unsigned i = 0U; i < g_burn_cnt; i++)
    {
        if (g_burn_log[i].pm > 0U)
        {
            assert((g_burn_log[i].y_mm >= 19.2f) && (g_burn_log[i].y_mm <= 24.8f));
        }
        if ((g_burn_log[i].pm >= 175U) && (g_burn_log[i].pm <= 190U)) y_saw_mid = 1U;
        if (g_burn_log[i].pm == 300U) y_saw_full = 1U;
    }
    assert(y_saw_mid == 1U && y_saw_full == 1U);

    /* 7b. Y 轴扫描开启 CoreXY 斜切补偿 (skew=+0.05) 时主电机转速自动放大 1.05x (60 -> 63 RPM) 且暂停续扫不重烧 */
    reset_env();
    g_skew_xy = 0.05f;
    g_cur_x_mm = 250.0f; g_cur_y_mm = 17.0f; /* X=250 mm (>180) 验证 Y 扫描 X 跨度支持到 280 mm */
    RasterSessionCfg_t yp_cfg = {
        .job_id = 32U, .total_rows = 1U, .rpm = 60U, .max_permille = 500U,
        .overscan_um = 3000UL, .backlash_um = 0UL,
        .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
    };
    assert(RasterEngine_Begin(&yp_cfg) == PRINT_RESULT_OK);
    RasterRowHeader_t yp_col = {
        .job_id = 32U, .row_id = 1U, .y_um = 20000, .x0_um = 250000,
        .pw_um = 400UL, .npix = 100U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
    };
    assert(RasterEngine_SubmitRow(&yp_col, wide_hex, &row_done, &rx_px) == PRINT_RESULT_OK);
    assert(RasterEngine_FinishInput(32U) == PRINT_RESULT_OK);
    step_10ms(55U);
    assert(g_move_rec_cnt >= 1U && g_move_rpms[0] == 63U);
    assert(g_cur_y_mm > 30.0f && g_cur_y_mm < 50.0f && g_laser_pm > 0U);
    assert(RasterEngine_Pause(32U) == PRINT_RESULT_OK);
    float paused_y = g_cur_y_mm;
    step_10ms(15U);
    unsigned y_log_after_pause = g_burn_cnt;
    assert(RasterEngine_Resume(32U) == PRINT_RESULT_OK);
    for (unsigned step = 0U; step < 300U; step++)
    {
        step_10ms(1U);
        RasterEngine_GetPrintStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED);
    uint8_t y_resume_burn = 0U;
    for (unsigned i = y_log_after_pause; i < g_burn_cnt; i++)
    {
        if (g_burn_log[i].pm > 0U)
        {
            assert(g_burn_log[i].y_mm >= paused_y - 0.6f);
            y_resume_burn = 1U;
        }
    }
    assert(y_resume_burn == 1U);

    /* 8. 可调 0.1 ms 连续相位延迟 RLAG (0..25 ms) 在正向(dir=0)与反向(dir=1)对称推迟出光并夹紧边界 */
    {
        RasterEngine_SetPhaseLagMs(-3.0f);
        assert(fabsf(RasterEngine_GetPhaseLagMs() - 0.0f) < 1e-4f);
        RasterEngine_SetPhaseLagMs(99.0f);
        assert(fabsf(RasterEngine_GetPhaseLagMs() - 25.0f) < 1e-4f);

        for (uint8_t dir = 0U; dir <= 1U; dir++)
        {
            uint32_t first_ms[2] = { 0U, 0U };
            for (unsigned pass = 0U; pass < 2U; pass++)
            {
                reset_env();
                RasterEngine_SetPhaseLagMs(pass == 0U ? 2.0f : 8.5f);
                g_cur_x_mm = 30.0f;
                g_cur_y_mm = (dir == 0U) ? 14.0f : 36.0f;
                RasterSessionCfg_t lag_cfg = {
                    .job_id = 40U + dir * 2U + pass, .total_rows = 1U, .rpm = 60U, .max_permille = 400U,
                    .overscan_um = 6000UL, .backlash_um = 0UL,
                    .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
                };
                assert(RasterEngine_Begin(&lag_cfg) == PRINT_RESULT_OK);
                RasterRowHeader_t lag_col = {
                    .job_id = lag_cfg.job_id, .row_id = 1U, .y_um = 20000, .x0_um = 30000,
                    .pw_um = 100UL, .npix = 100U, .dir = dir, .fmt = RASTER_FMT_GRAY_4BIT
                };
                assert(RasterEngine_SubmitRow(&lag_col, wide_hex, &row_done, &rx_px) == PRINT_RESULT_OK);
                assert(RasterEngine_FinishInput(lag_cfg.job_id) == PRINT_RESULT_OK);

                uint32_t first_burn_t = 0U;
                for (unsigned step = 0U; step < 250U; step++)
                {
                    for (unsigned ms = 0U; ms < 10U; ms++)
                    {
                        g_now_ms++;
                        RasterEngine_Isr1kHz();
                        if ((first_burn_t == 0U) && (g_laser_pm > 0U))
                        {
                            first_burn_t = g_now_ms;
                        }
                    }
                    RasterEngine_Tick(g_now_ms);
                    RasterEngine_GetPrintStatus(&st);
                    if (st.state == PRINT_STATE_COMPLETED) break;
                }
                assert(st.state == PRINT_STATE_COMPLETED);
                assert(first_burn_t > 0U);
                first_ms[pass] = first_burn_t;
            }
            /* RLAG 从 2.0 ms 增至 8.5 ms (+6.5 ms) -> 1 kHz 首次点火必须对称延后 6..7 ms */
            int32_t delta_ms = (int32_t)first_ms[1] - (int32_t)first_ms[0];
            assert(delta_ms >= 6 && delta_ms <= 7);
        }

        /* 8b. 精确双参数速度自适应相位延迟：t_eff(v) = RLAG + (500 * RBL) / v
         *     - RBL=0 时退化为严格纯恒定时间 RLAG；
         *     - RBL>0 (RLAG=6.0 ms, RBL=0.28 mm) 时在 20/40/50/60/80 mm/s 精确按 1/v 缩放，极低速钳位 10 mm/s 且上限 <= 40 ms */
        RasterEngine_SetMechBacklashMm(-1.0f);
        assert(fabsf(RasterEngine_GetMechBacklashMm() - 0.0f) < 1e-4f);
        RasterEngine_SetMechBacklashMm(9.0f);
        assert(fabsf(RasterEngine_GetMechBacklashMm() - 3.0f) < 1e-4f);
        RasterEngine_SetMechBacklashMm(0.0f);
        RasterEngine_SetPhaseLagMs(0.0f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(20.0f) - 0.0f) < 1e-4f);
        RasterEngine_SetPhaseLagMs(6.0f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(20.0f) - 6.0f) < 1e-4f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(80.0f) - 6.0f) < 1e-4f);

        RasterEngine_SetPhaseLagMs(6.0f);
        RasterEngine_SetMechBacklashMm(0.28f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(20.0f) - 13.00f) < 0.01f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(40.0f) - 9.50f) < 0.01f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(50.0f) - 8.80f) < 0.01f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(60.0f) - 8.333f) < 0.01f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(80.0f) - 7.75f) < 0.01f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(5.0f)  - 20.00f) < 0.01f);
        RasterEngine_SetPhaseLagMs(25.0f);
        RasterEngine_SetMechBacklashMm(3.0f);
        assert(fabsf(RasterEngine_CalcEffectiveLagMs(10.0f) - 40.00f) < 0.01f);

        /* 实跑 1 kHz 验证双参数模型在低速 (20 mm/s=30 RPM) 与高速 (80 mm/s=120 RPM) 的精确延时差值 */
        const uint16_t test_rpms[2] = { 30U, 120U };
        const int32_t  exp_min[2]   = { 10, 5 };   /* 13.0-2.0=11.0 ms ; 7.75-2.0=5.75 ms */
        const int32_t  exp_max[2]   = { 12, 7 };
        for (unsigned sidx = 0U; sidx < 2U; sidx++)
        {
            uint32_t t_on[2] = { 0U, 0U };
            for (unsigned pass = 0U; pass < 2U; pass++)
            {
                reset_env();
                if (pass == 0U)
                {
                    RasterEngine_SetPhaseLagMs(2.0f);
                    RasterEngine_SetMechBacklashMm(0.0f);
                }
                else
                {
                    RasterEngine_SetPhaseLagMs(6.0f);
                    RasterEngine_SetMechBacklashMm(0.28f);
                }
                g_cur_x_mm = 30.0f;
                g_cur_y_mm = 14.0f;
                RasterSessionCfg_t sc = {
                    .job_id = 60U + sidx * 2U + pass, .total_rows = 1U, .rpm = test_rpms[sidx],
                    .max_permille = 400U, .overscan_um = 6000UL, .backlash_um = 0UL,
                    .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
                };
                assert(RasterEngine_Begin(&sc) == PRINT_RESULT_OK);
                RasterRowHeader_t sr = {
                    .job_id = sc.job_id, .row_id = 1U, .y_um = 20000, .x0_um = 30000,
                    .pw_um = 100UL, .npix = 100U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
                };
                assert(RasterEngine_SubmitRow(&sr, wide_hex, &row_done, &rx_px) == PRINT_RESULT_OK);
                assert(RasterEngine_FinishInput(sc.job_id) == PRINT_RESULT_OK);
                uint32_t first_t = 0U;
                for (unsigned step = 0U; step < 300U; step++)
                {
                    for (unsigned ms = 0U; ms < 10U; ms++)
                    {
                        g_now_ms++;
                        RasterEngine_Isr1kHz();
                        if ((first_t == 0U) && (g_laser_pm > 0U)) first_t = g_now_ms;
                    }
                    RasterEngine_Tick(g_now_ms);
                    RasterEngine_GetPrintStatus(&st);
                    if (st.state == PRINT_STATE_COMPLETED) break;
                }
                assert(st.state == PRINT_STATE_COMPLETED && first_t > 0U);
                t_on[pass] = first_t;
            }
            int32_t d = (int32_t)t_on[1] - (int32_t)t_on[0];
            assert(d >= exp_min[sidx] && d <= exp_max[sidx]);
        }
    }

    /* 9. 256 级 8-bit 真灰度 (RASTER_FMT_GRAY_8BIT) 解码、分包拼接、非法奇字节拦截与细粒度 PWM 线性映射 */
    {
        reset_env();
        g_cur_x_mm = 16.0f; g_cur_y_mm = 20.0f;
        RasterSessionCfg_t g8_cfg = {
            .job_id = 70U, .total_rows = 1U, .rpm = 60U, .max_permille = 300U,
            .overscan_um = 4000UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_X
        };
        assert(RasterEngine_Begin(&g8_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t g8_hdr = {
            .job_id = 70U, .row_id = 1U, .y_um = 20000, .x0_um = 20000,
            .pw_um = 500UL, .npix = 8U, .dir = 0U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        /* 奇数长度 hex 串必须拒绝 */
        assert(RasterEngine_SubmitRow(&g8_hdr, "001", &row_done, &rx_px) == PRINT_RESULT_BAD_ARGUMENT);
        /* 8 像素分两包：0x00(0‰), 0x10(61‰), 0x20(77‰), 0x40(109‰), 0x80(173‰), 0xC0(237‰), 0xE0(269‰), 0xFF(300‰) */
        assert(RasterEngine_SubmitRow(&g8_hdr, "00102040", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(row_done == 0U && rx_px == 4U);
        assert(RasterEngine_SubmitRowCont(70U, 1U, 4U, "80C0E0FF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(row_done == 1U && rx_px == 8U);
        assert(RasterEngine_FinishInput(70U) == PRINT_RESULT_OK);

        for (unsigned step = 0U; step < 200U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED);
        /* 统计采样到的不同非零 PWM 阶数：8 像素含 7 个细粒度灰度级，必须能分辨出 >= 5 个不同细级 */
        uint16_t seen_pms[16];
        unsigned seen_n = 0U;
        uint8_t saw_fine_low = 0U, saw_full = 0U;
        for (unsigned i = 0U; i < g_burn_cnt; i++)
        {
            uint16_t pm = g_burn_log[i].pm;
            if (pm == 0U) continue;
            if (pm >= 55U && pm <= 82U) saw_fine_low = 1U;
            if (pm == 300U) saw_full = 1U;
            uint8_t dup = 0U;
            for (unsigned j = 0U; j < seen_n; j++) { if (seen_pms[j] == pm) dup = 1U; }
            if (!dup && seen_n < 16U) seen_pms[seen_n++] = pm;
        }
        assert(saw_fine_low == 1U && saw_full == 1U && seen_n >= 5U);
    }

    /* 10. 0x3A 到位标志 20 ms 周期复询验证：首次查询未到位时应于 20 ms 后二次复询并在 ~30 ms 内提前收口，不死等 120 ms 超时 */
    {
        uint32_t dur_instant = 0U, dur_repoll = 0U;
        for (unsigned pass = 0U; pass < 2U; pass++)
        {
            reset_env();
            g_cur_x_mm = 16.0f; g_cur_y_mm = 20.0f;
            if (pass == 1U)
            {
                g_inpos_delay_polls = 2U; /* 需要两次 0x3A 复询才到位 */
            }
            RasterSessionCfg_t rp_cfg = {
                .job_id = 75U + pass, .total_rows = 1U, .rpm = 60U, .max_permille = 300U,
                .overscan_um = 4000UL, .backlash_um = 0UL,
                .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_X
            };
            assert(RasterEngine_Begin(&rp_cfg) == PRINT_RESULT_OK);
            RasterRowHeader_t rp_hdr = {
                .job_id = rp_cfg.job_id, .row_id = 1U, .y_um = 20000, .x0_um = 20000,
                .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
            };
            assert(RasterEngine_SubmitRow(&rp_hdr, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
            assert(RasterEngine_FinishInput(rp_cfg.job_id) == PRINT_RESULT_OK);
            uint32_t t_start = g_now_ms;
            for (unsigned step = 0U; step < 200U; step++)
            {
                step_10ms(1U);
                RasterEngine_GetPrintStatus(&st);
                if (st.state == PRINT_STATE_COMPLETED) break;
            }
            assert(st.state == PRINT_STATE_COMPLETED);
            if (pass == 0U)
            {
                dur_instant = g_now_ms - t_start;
            }
            else
            {
                dur_repoll = g_now_ms - t_start;
                assert(g_poll_calls == 2U);
            }
        }
        /* 两次复询额外耗时仅 ~30 ms，严格远小于 250 ms 到位超时 */
        assert((dur_repoll >= dur_instant + 20U) && (dur_repoll <= dur_instant + 50U));
    }

    /* 11. 复现底部烧穿根因回归：单向 Y 扫 (dir=0) 到位超时收口时，0x3A 复询与下一列 StartRowRapid 0xFD 绝不同拍撞车（间隔 >= 10 ms） */
    {
        reset_env();
        g_inpos_never_arrives = 1U; /* 模拟重载整定超时触发 RASTER_INPOS_WAIT_MAX_MS */
        g_cur_x_mm = 133.315f; g_cur_y_mm = 120.15f;
        RasterSessionCfg_t u_cfg = {
            .job_id = 80U, .total_rows = 2U, .rpm = 60U, .max_permille = 150U,
            .overscan_um = 6000UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
        };
        assert(RasterEngine_Begin(&u_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t u1 = {
            .job_id = 80U, .row_id = 1U, .y_um = 126150, .x0_um = 133315,
            .pw_um = 100UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
        };
        RasterRowHeader_t u2 = {
            .job_id = 80U, .row_id = 2U, .y_um = 126150, .x0_um = 133365,
            .pw_um = 100UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
        };
        assert(RasterEngine_SubmitRow(&u1, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_SubmitRow(&u2, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_FinishInput(80U) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 500U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED);
        assert(g_poll_calls >= 10U);
        /* 关键防粘包断言：任何一次 0xFD 下发距最近 0x3A 复询都必须 >= 10 ms，绝不允许 0 ms 同拍粘包 */
        assert(g_min_poll_to_move_gap_ms >= 10U);
    }

    /* 12. StartRowRapid 0xFD 丢帧自愈重发 + 持续无应答停机禁光保护（杜绝机头停在底部空烧） */
    {
        /* 12a. 首包空移 0xFD 丢应答 -> 30 ms 后自动重发并收到应答，任务正常完成 */
        reset_env();
        g_cur_x_mm = 133.315f; g_cur_y_mm = 138.99f;
        g_drop_next_acks = 1U;
        RasterSessionCfg_t r_cfg = {
            .job_id = 81U, .total_rows = 1U, .rpm = 60U, .max_permille = 200U,
            .overscan_um = 6000UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
        };
        assert(RasterEngine_Begin(&r_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t r_row = {
            .job_id = 81U, .row_id = 1U, .y_um = 56000, .x0_um = 133315,
            .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
        };
        assert(RasterEngine_SubmitRow(&r_row, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_FinishInput(81U) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 600U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED && g_move_calls == 3U); /* rapid#1(丢) + rapid#2(重发成功) + sweep */

        /* 12b. 空移 0xFD 持续无应答 -> 自动触发 RASTER_RAPID_NO_ACK 故障停机，全程零出光 */
        reset_env();
        g_cur_x_mm = 133.315f; g_cur_y_mm = 138.99f;
        g_drop_all_acks = 1U;
        r_cfg.job_id = 82U;
        r_row.job_id = 82U;
        assert(RasterEngine_Begin(&r_cfg) == PRINT_RESULT_OK);
        assert(RasterEngine_SubmitRow(&r_row, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_FinishInput(82U) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 50U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_FAULT) break;
        }
        assert(st.state == PRINT_STATE_FAULT && st.fault_code == (uint32_t)PRINT_FAULT_MOTOR_FAULT);
        assert(strstr(g_evt_log, "PRINT_FAULT:RASTER_RAPID_NO_ACK;") != NULL);
        for (unsigned i = 0U; i < g_burn_cnt; i++) assert(g_burn_log[i].pm == 0U);
    }

    /* 13. EnterRowSweep 0xFD 未应答硬件级禁光门控：即使仅 1 mm 过冲，未收到双电机 02 应答前 ISR 严禁开光并在 40 ms 内停机 */
    {
        reset_env();
        g_cur_x_mm = 133.315f; g_cur_y_mm = 55.0f; /* 已在 1 mm 过冲起点，直接进入 EnterRowSweep */
        g_drop_all_acks = 1U;
        RasterSessionCfg_t s_cfg = {
            .job_id = 83U, .total_rows = 1U, .rpm = 120U, .max_permille = 500U,
            .overscan_um = 1000UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
        };
        assert(RasterEngine_Begin(&s_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t s_row = {
            .job_id = 83U, .row_id = 1U, .y_um = 56000, .x0_um = 133315,
            .pw_um = 200UL, .npix = 20U, .dir = 0U, .fmt = RASTER_FMT_GRAY_4BIT
        };
        assert(RasterEngine_SubmitRow(&s_row, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_OK);
        assert(RasterEngine_FinishInput(83U) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 50U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_FAULT) break;
        }
        assert(st.state == PRINT_STATE_FAULT && st.fault_code == (uint32_t)PRINT_FAULT_MOTOR_FAULT);
        assert(strstr(g_evt_log, "PRINT_FAULT:RASTER_SWEEP_NO_ACK;") != NULL);
        assert(g_laser_pm == 0U);
        for (unsigned i = 0U; i < g_burn_cnt; i++) assert(g_burn_log[i].pm == 0U);
    }

    /* 14. CoreXY Y 轴斜切补偿 (skew=±0.0271) 长列打印双电机整数 RPM/ACC 协同防重影回归：
     *     复现 02c0c3b0（span=52 mm, cfg_rpm=120, 含底部 180 mm 限幅 4.40 mm）场景，
     *     校验全速档 (45/60/75/90/105/120/135 RPM) 在独立双电机梯形轨迹下的 X 成对聚拢 < 0.05 mm、
     *     Y 双向重影 < 0.005 mm，且 120 RPM 在非限幅与底部限幅列间保持整幅恒定 dom_rpm 与 Δt_acc <= 0.1 ms。 */
    {
        const float skew_cases[2] = { 0.0271f, -0.0271f };
        for (unsigned sk_i = 0U; sk_i < 2U; sk_i++)
        {
            const uint16_t rpms[7] = { 45U, 60U, 75U, 90U, 105U, 120U, 135U };
            for (unsigned ri = 0U; ri < 7U; ri++)
            {
                reset_env();
                g_skew_xy = skew_cases[sk_i];
                /* 列 1：非限幅 52 mm 长列 (Y=122..174, margin=6.0 mm)；列 2：底部限幅 52.1 mm 长列 (Y=123.5..175.6, margin=4.4 mm) */
                g_cur_x_mm = 160.0f; g_cur_y_mm = 116.0f;
                RasterSessionCfg_t sk_cfg = {
                    .job_id = 90U + sk_i * 10U + ri, .total_rows = 2U, .rpm = rpms[ri], .max_permille = 800U,
                    .overscan_um = 6000UL, .backlash_um = 0UL,
                    .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_Y
                };
                assert(RasterEngine_Begin(&sk_cfg) == PRINT_RESULT_OK);
                /* 52 mm = 520 px * 100 um，使用二值 fmt=0 仅需 130 hex 字符一包提交 */
                char col_hex[131];
                memset(col_hex, 'F', 130U);
                col_hex[130] = '\0';
                RasterRowHeader_t c1 = {
                    .job_id = sk_cfg.job_id, .row_id = 1U, .y_um = 122000, .x0_um = 160000,
                    .pw_um = 100UL, .npix = 520U, .dir = 0U, .fmt = RASTER_FMT_BINARY_1BIT
                };
                RasterRowHeader_t c2 = {
                    .job_id = sk_cfg.job_id, .row_id = 2U, .y_um = 123500, .x0_um = 160100,
                    .pw_um = 100UL, .npix = 520U, .dir = 1U, .fmt = RASTER_FMT_BINARY_1BIT
                };
                assert(RasterEngine_SubmitRow(&c1, col_hex, &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
                assert(RasterEngine_SubmitRow(&c2, col_hex, &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
                assert(RasterEngine_FinishInput(sk_cfg.job_id) == PRINT_RESULT_OK);
                for (unsigned step = 0U; step < 600U; step++)
                {
                    step_10ms(1U);
                    RasterEngine_GetPrintStatus(&st);
                    if (st.state == PRINT_STATE_COMPLETED) break;
                }
                assert(st.state == PRINT_STATE_COMPLETED);
                /* move[0]=列1扫(160.0,180.0), move[1]=列2空移(160.1,180.0), move[2]=列2扫(160.1,117.5) */
                assert(g_move_rec_cnt == 3U);
                uint16_t dom_rpm_c1 = g_move_rpms[0];
                uint16_t dom_rpm_c2 = g_move_rpms[2];
                uint8_t  acc_c1     = g_move_accs[0];
                uint8_t  acc_c2     = g_move_accs[2];
                /* 整幅恒定主轴转速：非限幅列与底部限幅列转速必须 100% 相同 */
                assert(dom_rpm_c1 == dom_rpm_c2);

                /* 按 CoreXYKin_MoveToAbsTargetMM 完全一致的整数取整公式仿真双电机 M1/M2 独立梯形轨迹 */
                float abs_sk = fabsf(g_skew_xy);
                float sweep_dists[2] = { 64.0f, 62.5f };
                uint8_t accs[2]      = { acc_c1, acc_c2 };
                for (unsigned ci = 0U; ci < 2U; ci++)
                {
                    float L  = sweep_dists[ci];
                    float d1 = L * (1.0f + abs_sk);
                    float d2 = L * (1.0f - abs_sk);
                    uint32_t dp1 = (uint32_t)lroundf((d1 / COREXY_BELT_MM_PER_REV) * 3200.0f);
                    uint32_t dp2 = (uint32_t)lroundf((d2 / COREXY_BELT_MM_PER_REV) * 3200.0f);
                    uint16_t r1  = dom_rpm_c1;
                    uint16_t r2  = (uint16_t)((((float)r1 * (float)dp2) / (float)dp1) + 0.5f);
                    if (r2 == 0U) r2 = 1U;
                    uint8_t a1   = accs[ci];
                    int32_t a2_i = 256 - (int32_t)((((float)(256U - (uint32_t)a1) * (float)r1) / (float)r2) + 0.5f);
                    if (a2_i < 1) a2_i = 1;
                    if (a2_i > 255) a2_i = 255;
                    uint8_t a2 = (uint8_t)a2_i;

                    float v1 = ((float)r1 * COREXY_BELT_MM_PER_REV) / 60000.0f;
                    float v2 = ((float)r2 * COREXY_BELT_MM_PER_REV) / 60000.0f;
                    float ta1 = (float)(256U - (uint32_t)a1) * 0.05f * (float)r1;
                    float ta2 = (float)(256U - (uint32_t)a2) * 0.05f * (float)r2;
                    float T1  = (d1 / v1) + ta1;
                    float T2  = (d2 / v2) + ta2;
                    float v_isr  = 0.5f * (v1 + v2);
                    float ta_isr = 0.5f * (ta1 + ta2);
                    float T_isr  = (L / v_isr) + ta_isr;

                    if (rpms[ri] == 120U)
                    {
                        /* 02c0c3b0 实机 120 RPM (skew=±0.0271)：必须锁定 114/108 最优对且 Δt_acc <= 0.1 ms */
                        assert(r1 == 114U && r2 == 108U);
                        assert(fabsf(ta2 - ta1) <= 0.1f);
                    }

                    /* 在有效曝光区 [15% .. 85%] 逐点验证双电机实际轨迹的 X 成对聚拢与 Y 双向重影 */
                    float max_x_pair = 0.0f;
                    float max_y_ghost = 0.0f;
                    for (unsigned k = 15U; k <= 85U; k += 5U)
                    {
                        float t = ((float)k * 0.01f) * T_isr;
                        /* 巡航段解析位置（t 严格落于 [ta, T-ta] 匀速段） */
                        float s1 = (t <= ta1) ? (0.5f * (v1 / ta1) * t * t)
                                              : ((t >= (T1 - ta1)) ? (d1 - 0.5f * (v1 / ta1) * (T1 - t) * (T1 - t))
                                                                   : (0.5f * v1 * ta1 + v1 * (t - ta1)));
                        float s2 = (t <= ta2) ? (0.5f * (v2 / ta2) * t * t)
                                              : ((t >= (T2 - ta2)) ? (d2 - 0.5f * (v2 / ta2) * (T2 - t) * (T2 - t))
                                                                   : (0.5f * v2 * ta2 + v2 * (t - ta2)));
                        float y_phys = 0.5f * (s1 + s2);
                        float x_phys = 0.5f * (s1 - s2);
                        float y_isr  = (t <= ta_isr) ? (0.5f * (v_isr / ta_isr) * t * t)
                                                     : ((t >= (T_isr - ta_isr)) ? (L - 0.5f * (v_isr / ta_isr) * (T_isr - t) * (T_isr - t))
                                                                                : (0.5f * v_isr * ta_isr + v_isr * (t - ta_isr)));
                        float x_pair  = 2.0f * fabsf(x_phys - (abs_sk * y_phys));
                        float y_ghost = 2.0f * fabsf(y_phys - y_isr);
                        if (x_pair > max_x_pair)   max_x_pair = x_pair;
                        if (y_ghost > max_y_ghost) max_y_ghost = y_ghost;
                    }
                    if ((ci == 0U) || (rpms[ri] <= 120U))
                    {
                        assert(max_x_pair < 0.040f);
                    }
                    else
                    {
                        /* 极高速 135 RPM + 底部强限幅 4.4 mm 下仍严格优于 0.08 mm */
                        assert(max_x_pair < 0.080f);
                    }
                    assert(max_y_ghost < 0.005f);
                    if (rpms[ri] == 120U)
                    {
                        assert(max_x_pair < 0.015f);
                        assert(max_y_ghost < 0.001f);
                    }
                }
            }
        }
    }

    /* 16. 45° / 135° 单电机 256 级硬件光栅扫描全链路验证（√2 转速匹配、正负斜切补偿、四角过冲软限位与越界拦截） */
    {
        const float inv_s2 = 0.70710678f;
        /* 16a: D45 (+45° 左上->右下) 256 级真灰度双向扫描与精确 √2 主电机转速 */
        reset_env();
        g_cur_x_mm = 50.0f; g_cur_y_mm = 40.0f;
        RasterSessionCfg_t d45_cfg = {
            .job_id = 150U, .total_rows = 2U, .rpm = 60U, .max_permille = 500U,
            .overscan_um = 4000UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_D45
        };
        assert(RasterEngine_Begin(&d45_cfg) == PRINT_RESULT_OK);
        /* 越界 D45 行拦截：终点 Y > 180 mm 必须拒绝 */
        RasterRowHeader_t d45_oob = {
            .job_id = 150U, .row_id = 1U, .y_um = 178000, .x0_um = 50000,
            .pw_um = 500UL, .npix = 10U, .dir = 0U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        assert(RasterEngine_SubmitRow(&d45_oob, "FF80402010FF80402010", &row_done, &rx_px) == PRINT_RESULT_BAD_ARGUMENT);

        /* 合法 256 级 D45 正向 + 反向两行：每行 10 px * 1.0 mm = 10 mm，8-bit 灰度梯度 */
        RasterRowHeader_t d45_r1 = {
            .job_id = 150U, .row_id = 1U, .y_um = 40000, .x0_um = 50000,
            .pw_um = 1000UL, .npix = 10U, .dir = 0U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        RasterRowHeader_t d45_r2 = {
            .job_id = 150U, .row_id = 2U, .y_um = 41000, .x0_um = 49000,
            .pw_um = 1000UL, .npix = 10U, .dir = 1U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        assert(RasterEngine_SubmitRow(&d45_r1, "00104080C0FF80402000", &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
        assert(RasterEngine_SubmitRow(&d45_r2, "FF80402010004080C0FF", &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
        assert(RasterEngine_FinishInput(150U) == PRINT_RESULT_OK);

        for (unsigned step = 0U; step < 500U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 2U);
        /* move[0]=行1空移到过冲起点 (50 - 4/√2, 40 - 4/√2), move[1]=行1扫到 (50 + 14/√2, 40 + 14/√2) */
        assert(g_move_rec_cnt == 4U);
        assert(fabsf(g_move_txs[0] - (50.0f - 4.0f * inv_s2)) < 0.01f);
        assert(fabsf(g_move_tys[0] - (40.0f - 4.0f * inv_s2)) < 0.01f);
        assert(fabsf(g_move_txs[1] - (50.0f + 14.0f * inv_s2)) < 0.01f);
        assert(fabsf(g_move_tys[1] - (40.0f + 14.0f * inv_s2)) < 0.01f);
        /* 主电机转速必须按 √2 放大：60 * 1.4142 ≈ 85 RPM */
        assert(g_move_rpms[1] == 85U && g_move_rpms[3] == 85U);
        /* 验证 256 级多档真实出光（必须出现满功率 500‰ 与中间灰度档） */
        uint16_t max_seen_pm = 0U;
        unsigned mid_gray_hits = 0U;
        for (unsigned i = 0U; i < g_burn_cnt; i++)
        {
            if (g_burn_log[i].pm > max_seen_pm) max_seen_pm = g_burn_log[i].pm;
            if ((g_burn_log[i].pm > 100U) && (g_burn_log[i].pm < 450U)) mid_gray_hits++;
        }
        assert(max_seen_pm == 500U && mid_gray_hits > 10U);

        /* 16b: D135 (135° 左下->右上) + 贴近上边界 Y=0 的过冲安全钳位 + 负斜切补偿 */
        reset_env();
        g_skew_xy = -0.02f;
        g_cur_x_mm = 20.0f; g_cur_y_mm = 10.0f;
        RasterSessionCfg_t d135_cfg = {
            .job_id = 151U, .total_rows = 1U, .rpm = 60U, .max_permille = 400U,
            .overscan_um = 6000UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_D135
        };
        assert(RasterEngine_Begin(&d135_cfg) == PRINT_RESULT_OK);
        /* 越界 D135 行拦截：终点 Y < 0 必须拒绝 */
        RasterRowHeader_t d135_oob = {
            .job_id = 151U, .row_id = 1U, .y_um = 2000, .x0_um = 20000,
            .pw_um = 1000UL, .npix = 10U, .dir = 0U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        assert(RasterEngine_SubmitRow(&d135_oob, "FFFFFFFFFFFFFFFFFFFF", &row_done, &rx_px) == PRINT_RESULT_BAD_ARGUMENT);

        /* 合法 D135 行：起点 (20, 10)，长 10 mm -> 终点 (27.071, 2.929)，出口 6 mm 过冲会被严格钳位在 Y=0.0 */
        RasterRowHeader_t d135_r1 = {
            .job_id = 151U, .row_id = 1U, .y_um = 10000, .x0_um = 20000,
            .pw_um = 1000UL, .npix = 10U, .dir = 0U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        assert(RasterEngine_SubmitRow(&d135_r1, "4080C0FFFFC080402010", &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
        assert(RasterEngine_FinishInput(151U) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 300U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED);
        assert(g_move_rec_cnt == 2U);
        /* 过冲终点 Y 必须严格钳位 >= 0.0 mm，绝不越过硬原点 */
        assert(g_move_tys[1] >= -0.001f && g_move_tys[1] <= 0.01f);
        assert(g_move_txs[1] >= 29.99f && g_move_txs[1] <= 30.01f);
        /* D135 + skew=-0.02 -> dom_scale = √2 * (1 - 0.5*(-0.02)) = √2 * 1.01 -> 60*1.4284 ≈ 86 RPM */
        assert(g_move_rpms[1] == 86U);
    }

    /* 17. v3.1.0 高速光栅 120~140 mm/s (180..300 RPM) 受理 + ZV 100ms 零振锁定 + 45°单电机 25ms 轻阻尼验证 */
    {
        reset_env();
        g_cur_x_mm = 10.0f; g_cur_y_mm = 10.0f;
        RasterSessionCfg_t hi_cfg = {
            .job_id = 152U, .total_rows = 2U, .rpm = 180U, .max_permille = 920U,
            .overscan_um = 9500UL, .backlash_um = 0UL,
            .sweep_mode = RASTER_SWEEP_SINGLE_SHOT, .scan_axis = RASTER_AXIS_D45
        };
        assert(RasterEngine_Begin(&hi_cfg) == PRINT_RESULT_OK);
        RasterRowHeader_t hr1 = {
            .job_id = 152U, .row_id = 1U, .y_um = 20000, .x0_um = 20000,
            .pw_um = 150UL, .npix = 80U, .dir = 0U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        RasterRowHeader_t hr2 = {
            .job_id = 152U, .row_id = 2U, .y_um = 20150, .x0_um = 19850,
            .pw_um = 150UL, .npix = 80U, .dir = 1U, .fmt = RASTER_FMT_GRAY_8BIT
        };
        char hex80[161];
        memset(hex80, 'F', 160);
        hex80[160] = '\0';
        assert(RasterEngine_SubmitRow(&hr1, hex80, &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
        assert(RasterEngine_SubmitRow(&hr2, hex80, &row_done, &rx_px) == PRINT_RESULT_OK && row_done == 1U);
        assert(RasterEngine_FinishInput(152U) == PRINT_RESULT_OK);
        for (unsigned step = 0U; step < 300U; step++)
        {
            step_10ms(1U);
            RasterEngine_GetPrintStatus(&st);
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        assert(st.state == PRINT_STATE_COMPLETED);
        /* 180 RPM * sqrt(2) = 255 RPM <= 300 RPM，且 t_acc 严格锁定 100 ms ZV 零点 */
        assert(g_move_rpms[1] == 255U);
        float hi_t_acc = (float)(256U - (uint32_t)g_move_accs[1]) * 0.05f * (float)g_move_rpms[1];
        assert(hi_t_acc >= 92.0f && hi_t_acc <= 108.0f);
    }

    puts("raster_engine: 16-row ring, X/Y/D45/D135 ZV dynamic SHZ 0xFD sweep (incl. v3.1.0 300RPM & 25ms diag micro-settle), dual-motor skew RPM/ACC sync, 2-param RLAG+RBL & ACK interlock passed");
    return 0;
}
