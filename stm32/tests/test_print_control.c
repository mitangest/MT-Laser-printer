/* STM32 精准闭环矢量打印引擎全路径宿主机单测（含单次 0xFD 曲线、到位闭环、阻尼稳态窗、1 kHz ISR 与零前瞻微曲线） */
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "app_config.h"
#include "print_control.h"

static uint8_t  g_interlock_ok = 1U;
static int32_t  g_pos_x_um = 0, g_pos_y_um = 0, g_pos_z_um = 0;
static float    g_cur_x_mm = 0.0f, g_cur_y_mm = 0.0f, g_cur_z_mm = 0.0f;
static uint16_t g_laser_permille = 0U;
static uint8_t  g_fan_en = 0U;
static uint16_t g_rt_rpm = 0U;
static uint8_t  g_z_busy = 0U;
static uint32_t g_z_done_at_ms = 0U;
static float    g_z_target_mm = 0.0f;
static uint8_t  g_xy_in_pos = 1U;
static uint8_t  g_xy_delay_inpos_ticks = 0U;
static uint8_t  g_xy_never_inpos = 0U;
static uint32_t g_stub_last_curve_ms = 0U;
static unsigned g_stop_calls = 0U;
static unsigned g_move_xy_calls = 0U;
static unsigned g_move_curve_calls = 0U;
static unsigned g_poll_flags_calls = 0U;
static unsigned g_z_goto_calls = 0U;
static unsigned g_isr_laser_writes = 0U;
static uint8_t  g_last_curve_acc = 0U;
static uint16_t g_last_curve_rpm = 0U;
static uint8_t  g_curve_accs[16];
static uint16_t g_curve_rpms[16];
static unsigned g_curve_rec_cnt = 0U;
static uint16_t g_isr_trace[32];
static unsigned g_isr_trace_cnt = 0U;
static char     g_evt_log[1024];

/* 记录轨迹采样用于断言动态 PWM、零前瞻与暂停续打不重放 */
#define MAX_SAMPLES 4096U
typedef struct {
    uint32_t t_ms;
    float    x_mm;
    float    y_mm;
    float    look_x_mm;
    float    look_y_mm;
    uint16_t rpm;
    uint16_t laser;
} Sample_t;

static Sample_t g_samples[MAX_SAMPLES];
static unsigned g_sample_cnt = 0U;

static uint8_t stub_check_interlock(void) { return g_interlock_ok; }
static void stub_get_pos_um(int32_t *x, int32_t *y, int32_t *z)
{
    if (x) *x = g_pos_x_um;
    if (y) *y = g_pos_y_um;
    if (z) *z = g_pos_z_um;
}
static void stub_sync_pos_mm(float cx, float cy)
{
    g_cur_x_mm = cx;
    g_cur_y_mm = cy;
    g_pos_x_um = (int32_t)lroundf(cx * 1000.0f);
    g_pos_y_um = (int32_t)lroundf(cy * 1000.0f);
    if (g_sample_cnt < MAX_SAMPLES)
    {
        g_samples[g_sample_cnt].x_mm      = cx;
        g_samples[g_sample_cnt].y_mm      = cy;
        g_samples[g_sample_cnt].look_x_mm = cx;
        g_samples[g_sample_cnt].look_y_mm = cy;
        g_samples[g_sample_cnt].rpm       = g_rt_rpm;
        g_samples[g_sample_cnt].laser     = g_laser_permille;
        g_sample_cnt++;
    }
}
static uint8_t stub_move_xy(float cx, float cy, float lx, float ly, uint16_t rpm, uint8_t force_send)
{
    (void)force_send;
    g_cur_x_mm = cx;
    g_cur_y_mm = cy;
    g_pos_x_um = (int32_t)lroundf(cx * 1000.0f);
    g_pos_y_um = (int32_t)lroundf(cy * 1000.0f);
    g_move_xy_calls++;
    if (g_sample_cnt < MAX_SAMPLES)
    {
        g_samples[g_sample_cnt].x_mm      = cx;
        g_samples[g_sample_cnt].y_mm      = cy;
        g_samples[g_sample_cnt].look_x_mm = lx;
        g_samples[g_sample_cnt].look_y_mm = ly;
        g_samples[g_sample_cnt].rpm       = rpm;
        g_samples[g_sample_cnt].laser     = g_laser_permille;
        g_sample_cnt++;
    }
    return 1U;
}
static uint8_t stub_move_xy_curve(float tx, float ty, uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    (void)tx; (void)ty; (void)force_send;
    g_move_curve_calls++;
    g_last_curve_acc = acc;
    g_last_curve_rpm = rpm;
    if (g_curve_rec_cnt < 16U)
    {
        g_curve_accs[g_curve_rec_cnt] = acc;
        g_curve_rpms[g_curve_rec_cnt] = rpm;
        g_curve_rec_cnt++;
    }
    g_xy_in_pos = (g_xy_delay_inpos_ticks == 0U) ? 1U : 0U;
    return 1U;
}
static uint8_t stub_is_xy_in_pos(void) { return g_xy_in_pos; }
static uint32_t stub_get_last_curve_ms(void) { return g_stub_last_curve_ms; }
static void stub_poll_xy_flags(void)
{
    g_poll_flags_calls++;
    if (g_xy_never_inpos != 0U)
    {
        g_xy_in_pos = 0U;
        return;
    }
    if (g_xy_delay_inpos_ticks > 0U)
    {
        g_xy_delay_inpos_ticks--;
        if (g_xy_delay_inpos_ticks == 0U) g_xy_in_pos = 1U;
    }
    else
    {
        g_xy_in_pos = 1U;
    }
}
static uint8_t stub_start_z_goto(float z_mm, uint16_t rpm, uint32_t now_ms)
{
    (void)rpm;
    g_z_goto_calls++;
    g_z_target_mm  = z_mm;
    g_z_busy       = 1U;
    g_z_done_at_ms = now_ms + 80U;
    return 1U;
}
static uint8_t stub_is_z_busy(void) { return g_z_busy; }
static void stub_stop_all(uint32_t now_ms)
{
    (void)now_ms;
    g_stop_calls++;
    g_z_busy    = 0U;
    g_xy_in_pos = 1U;
}
static void stub_set_laser(uint16_t permille)
{
    g_laser_permille = permille;
    if (g_sample_cnt > 0U)
    {
        g_samples[g_sample_cnt - 1U].laser = permille;
    }
}
static void stub_set_laser_isr(uint16_t permille)
{
    g_isr_laser_writes++;
    g_laser_permille = permille;
    if (g_isr_trace_cnt < 32U)
    {
        g_isr_trace[g_isr_trace_cnt++] = permille;
    }
}
static void stub_set_fan(uint8_t enabled) { g_fan_en = enabled; }
static void stub_update_rpm(uint16_t rpm) { g_rt_rpm = rpm; }
static void stub_notify_event(const char *code, const char *detail)
{
    size_t len = strlen(g_evt_log);
    if (len + 64U < sizeof(g_evt_log))
    {
        snprintf(g_evt_log + len, sizeof(g_evt_log) - len, "%s:%s;",
                 code ? code : "", detail ? detail : "");
    }
}
static void stub_notify_urgent(void) {}

static void reset_env(void)
{
    g_interlock_ok         = 1U;
    g_pos_x_um             = 0;
    g_pos_y_um             = 0;
    g_pos_z_um             = 0;
    g_cur_x_mm             = 0.0f;
    g_cur_y_mm             = 0.0f;
    g_cur_z_mm             = 0.0f;
    g_laser_permille       = 0U;
    g_fan_en               = 0U;
    g_rt_rpm               = 0U;
    g_z_busy               = 0U;
    g_z_done_at_ms         = 0U;
    g_z_target_mm          = 0.0f;
    g_xy_in_pos            = 1U;
    g_xy_delay_inpos_ticks = 0U;
    g_xy_never_inpos       = 0U;
    g_stub_last_curve_ms   = 0U;
    g_stop_calls           = 0U;
    g_move_xy_calls        = 0U;
    g_move_curve_calls     = 0U;
    g_poll_flags_calls     = 0U;
    g_z_goto_calls         = 0U;
    g_isr_laser_writes     = 0U;
    g_last_curve_acc       = 0U;
    g_last_curve_rpm       = 0U;
    g_curve_rec_cnt        = 0U;
    g_isr_trace_cnt        = 0U;
    g_evt_log[0]           = '\0';
    g_sample_cnt           = 0U;

    PrintControlHooks_t hooks = {
        .check_interlock    = stub_check_interlock,
        .get_current_pos_um = stub_get_pos_um,
        .move_xy_abs        = stub_move_xy,
        .start_z_goto       = stub_start_z_goto,
        .is_z_busy          = stub_is_z_busy,
        .stop_all_motors    = stub_stop_all,
        .set_laser          = stub_set_laser,
        .set_fan            = stub_set_fan,
        .update_rt_rpm      = stub_update_rpm,
        .notify_event       = stub_notify_event,
        .notify_urgent      = stub_notify_urgent,
        .sync_pos_mm        = stub_sync_pos_mm,
        .move_xy_curve      = stub_move_xy_curve,
        .is_xy_in_position  = stub_is_xy_in_pos,
        .poll_xy_flags      = stub_poll_xy_flags,
        .set_laser_isr      = stub_set_laser_isr,
        .get_last_curve_ms  = stub_get_last_curve_ms
    };
    PrintControl_SetHooks(&hooks);
    PrintControl_SetShaperFreqHz(10.0f);
    PrintControl_SetPhaseLagMs((float)PRINT_UART_ALIGN_MS);
    PrintControl_SetMechBacklashMm(0.0f);
    PrintControl_Init();
}

static void tick_10ms(uint32_t *t_ms, unsigned count)
{
    for (unsigned i = 0U; i < count; i++)
    {
        *t_ms += 10U;
        if (g_z_busy && (*t_ms >= g_z_done_at_ms))
        {
            g_z_busy   = 0U;
            g_cur_z_mm = g_z_target_mm;
            g_pos_z_um = (int32_t)lroundf(g_cur_z_mm * 1000.0f);
        }
        PrintControl_Tick(*t_ms);
    }
}

static void tick_10ms_with_isr(uint32_t *t_ms, unsigned count)
{
    for (unsigned i = 0U; i < count; i++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            *t_ms += 1U;
            PrintControl_Isr1kHz();
        }
        if (g_z_busy && (*t_ms >= g_z_done_at_ms))
        {
            g_z_busy   = 0U;
            g_cur_z_mm = g_z_target_mm;
            g_pos_z_um = (int32_t)lroundf(g_cur_z_mm * 1000.0f);
        }
        PrintControl_Tick(*t_ms);
    }
}

static PrintSegment_t make_seg(uint32_t job, uint32_t id, int32_t x, int32_t y, int32_t z,
                               uint32_t feed, uint16_t laser, uint16_t fan)
{
    PrintSegment_t s = {
        .job_id = job, .segment_id = id,
        .x_um = x, .y_um = y, .z_um = z,
        .feed_um_s = feed, .laser_permille = laser, .fan_permille = fan
    };
    return s;
}

int main(void)
{
    PrintStatus_t st;
    uint32_t now = 1000U;

    /* 1. 未回零/安全联锁未就绪拒打，且绝不移动或出光 */
    reset_env();
    g_interlock_ok = 0U;
    PrintJob_t job = { .job_id = 1U, .total_segments = 4U };
    assert(PrintControl_Begin(&job) == PRINT_RESULT_INTERLOCK);
    assert(g_move_xy_calls == 0U && g_move_curve_calls == 0U && g_laser_permille == 0U);

    /* 2. 参数、行程边界（含 Z < -56.0 mm）与零长/带光 Z/3D 严格拒绝 */
    g_interlock_ok = 1U;
    assert(PrintControl_Begin(&job) == PRINT_RESULT_OK);
    assert(PrintControl_Begin(&job) == PRINT_RESULT_OK);
    PrintJob_t job2 = { .job_id = 2U, .total_segments = 4U };
    assert(PrintControl_Begin(&job2) == PRINT_RESULT_BUSY);

    PrintSegment_t bad_x = make_seg(1U, 1U, 280001, 0, 0, 20000U, 500U, 1U);
    assert(PrintControl_Submit(&bad_x) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_y = make_seg(1U, 1U, 10000, -1, 0, 20000U, 500U, 1U);
    assert(PrintControl_Submit(&bad_y) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_z_hi = make_seg(1U, 1U, 0, 0, 1, 5000U, 0U, 1U);
    assert(PrintControl_Submit(&bad_z_hi) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_z_lo = make_seg(1U, 1U, 0, 0, -56001, 5000U, 0U, 1U);
    assert(PrintControl_Submit(&bad_z_lo) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_feed = make_seg(1U, 1U, 10000, 0, 0, 499U, 500U, 1U);
    assert(PrintControl_Submit(&bad_feed) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_zero = make_seg(1U, 1U, 0, 0, 0, 20000U, 0U, 1U);
    assert(PrintControl_Submit(&bad_zero) == PRINT_RESULT_UNSUPPORTED);
    PrintSegment_t bad_z_laser = make_seg(1U, 1U, 0, 0, -10000, 5000U, 200U, 1U);
    assert(PrintControl_Submit(&bad_z_laser) == PRINT_RESULT_UNSUPPORTED);
    PrintSegment_t bad_3d = make_seg(1U, 1U, 10000, 0, -10000, 5000U, 0U, 1U);
    assert(PrintControl_Submit(&bad_3d) == PRINT_RESULT_UNSUPPORTED);
    PrintControl_GetStatus(&st);
    assert(st.accepted_segment_id == 0U && st.queue_free == PRINT_QUEUE_CAPACITY);

    /* 3. 64 段队满不推进 accepted_segment_id、同 ID 同内容幂等与异内容冲突 */
    reset_env();
    PrintJob_t job64 = { .job_id = 10U, .total_segments = 80U };
    assert(PrintControl_Begin(&job64) == PRINT_RESULT_OK);
    for (uint32_t i = 1U; i <= 15U; i++)
    {
        PrintSegment_t s = make_seg(10U, i, (int32_t)(i * 1000U), 0, 0, 30000U, 400U, 1U);
        assert(PrintControl_Submit(&s) == PRINT_RESULT_OK);
    }
    assert(PrintControl_Start(10U) == PRINT_RESULT_BAD_STATE);

    for (uint32_t i = 16U; i <= 64U; i++)
    {
        PrintSegment_t s = make_seg(10U, i, (int32_t)(i * 1000U), 0, 0, 30000U, 400U, 1U);
        assert(PrintControl_Submit(&s) == PRINT_RESULT_OK);
    }
    PrintControl_GetStatus(&st);
    assert(st.accepted_segment_id == 64U && st.queue_free == 0U);

    PrintSegment_t seg65 = make_seg(10U, 65U, 65000, 0, 0, 30000U, 400U, 1U);
    assert(PrintControl_Submit(&seg65) == PRINT_RESULT_QUEUE_FULL);
    PrintControl_GetStatus(&st);
    assert(st.accepted_segment_id == 64U && st.queue_free == 0U);

    PrintSegment_t seg64_dup = make_seg(10U, 64U, 64000, 0, 0, 30000U, 400U, 1U);
    assert(PrintControl_Submit(&seg64_dup) == PRINT_RESULT_OK);
    PrintSegment_t seg64_bad = make_seg(10U, 64U, 64000, 0, 0, 30000U, 401U, 1U);
    assert(PrintControl_Submit(&seg64_bad) == PRINT_RESULT_SEQUENCE);
    PrintSegment_t seg66_skip = make_seg(10U, 66U, 66000, 0, 0, 30000U, 400U, 1U);
    assert(PrintControl_Submit(&seg66_skip) == PRINT_RESULT_SEQUENCE);

    /* 4. 90° 拐角单次 0xFD 曲线直达 + 40W 动态 PWM + 激光边界零拖烧 + Z 换层 + 末段稳态窗 */
    reset_env();
    PrintJob_t job_corner = { .job_id = 20U, .total_segments = 4U };
    assert(PrintControl_Begin(&job_corner) == PRINT_RESULT_OK);
    assert(PrintControl_SetMinPower(160U) == PRINT_RESULT_OK);
    PrintSegment_t c1 = make_seg(20U, 1U, 20000, 0, 0, 40000U, 800U, 1U);
    PrintSegment_t c2 = make_seg(20U, 2U, 20000, 20000, 0, 40000U, 800U, 1U);
    PrintSegment_t c3 = make_seg(20U, 3U, 0, 20000, 0, 50000U, 0U, 1U);
    PrintSegment_t c4 = make_seg(20U, 4U, 0, 20000, -12500, 6000U, 0U, 1U);
    assert(PrintControl_Submit(&c1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&c2) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&c3) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&c4) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(20U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(20U) == PRINT_RESULT_OK);

    now = 2000U;
    uint16_t min_corner_pwm = 1000U;
    uint16_t max_cruise_pwm = 0U;
    uint8_t  saw_c2_boundary_off = 0U;
    uint8_t  saw_settling_before_done = 0U;
    for (unsigned step = 0U; step < 300U; step++)
    {
        tick_10ms(&now, 1U);
        PrintControl_GetStatus(&st);
        if ((fabsf(g_cur_x_mm - 20.0f) < 0.8f) && (g_cur_y_mm < 0.8f) && (g_laser_permille > 0U))
        {
            if (g_laser_permille < min_corner_pwm) min_corner_pwm = g_laser_permille;
        }
        if ((g_cur_x_mm > 6.0f) && (g_cur_x_mm < 14.0f) && (g_cur_y_mm < 0.1f))
        {
            if (g_laser_permille > max_cruise_pwm) max_cruise_pwm = g_laser_permille;
        }
        if ((st.completed_segment_id == 2U) && (st.active_segment_id == 0U))
        {
            assert(g_laser_permille == 0U);
            saw_c2_boundary_off = 1U;
        }
        if ((st.completed_segment_id == 4U) && (st.state == PRINT_STATE_RUNNING))
        {
            assert(g_laser_permille == 0U);
            saw_settling_before_done = 1U;
        }
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 4U);
    assert(g_laser_permille == 0U && g_fan_en == 1U && g_z_goto_calls == 1U);
    /* 核心防抖断言：3 段 XY 直线/空移仅发射 3 次单次长目标 0xFD，40 mm/s 切割段自动选用 ZV 零振 acc (~223)，纯 X 空移用柔和 RAPID_ACC */
    assert(g_move_curve_calls == 3U && g_move_xy_calls == 0U && g_curve_rec_cnt == 3U);
    assert(g_curve_accs[0] >= 218U && g_curve_accs[0] <= 228U);
    assert(g_curve_accs[1] >= 218U && g_curve_accs[1] <= 228U);
    assert(g_curve_accs[2] == PRINT_RAPID_CURVE_ACC);
    assert(fabsf(g_cur_z_mm - (-12.5f)) < 0.01f);
    assert(max_cruise_pwm >= 750U && min_corner_pwm >= 160U && min_corner_pwm < 500U);
    assert(saw_c2_boundary_off == 1U);
    assert(saw_settling_before_done == 1U);
    assert(strstr(g_evt_log, "PRINT_DONE:JOB=20,DONE=4;") != NULL);

    /* 5. 单次长目标中途反复暂停/恢复：瞬时关光、锁存已走进度、续打绝不重烧已曝光段 */
    reset_env();
    PrintJob_t job_pr = { .job_id = 30U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_pr) == PRINT_RESULT_OK);
    PrintSegment_t long_seg = make_seg(30U, 1U, 60000, 0, 0, 30000U, 600U, 1U);
    assert(PrintControl_Submit(&long_seg) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(30U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(30U) == PRINT_RESULT_OK);

    now = 3000U;
    tick_10ms(&now, 60U);
    assert(g_cur_x_mm > 10.0f && g_cur_x_mm < 30.0f && g_laser_permille > 0U);
    assert(PrintControl_Pause(30U) == PRINT_RESULT_OK);
    assert(g_laser_permille == 0U);
    tick_10ms(&now, 30U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED && g_laser_permille == 0U);
    float paused_x1 = g_cur_x_mm;
    unsigned sample_idx_after_p1 = g_sample_cnt;

    assert(PrintControl_Resume(30U) == PRINT_RESULT_OK);
    tick_10ms(&now, 50U);
    for (unsigned k = sample_idx_after_p1; k < g_sample_cnt; k++)
    {
        if (g_samples[k].laser > 0U)
        {
            assert(g_samples[k].x_mm >= paused_x1 - 0.01f);
        }
    }

    assert(PrintControl_Pause(30U) == PRINT_RESULT_OK);
    assert(g_laser_permille == 0U);
    tick_10ms(&now, 30U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED);
    float paused_x2 = g_cur_x_mm;
    assert(paused_x2 > paused_x1 + 5.0f);
    unsigned sample_idx_after_p2 = g_sample_cnt;

    assert(PrintControl_Resume(30U) == PRINT_RESULT_OK);
    tick_10ms(&now, 250U);
    for (unsigned k = sample_idx_after_p2; k < g_sample_cnt; k++)
    {
        if (g_samples[k].laser > 0U)
        {
            assert(g_samples[k].x_mm >= paused_x2 - 0.01f);
        }
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && fabsf(g_cur_x_mm - 60.0f) < 0.01f && g_laser_permille == 0U);

    /* 6. 连续平滑微线段（零前瞻 1:1 跟随）与队列欠载暂停 */
    reset_env();
    PrintJob_t job_ur18 = { .job_id = 41U, .total_segments = 18U };
    assert(PrintControl_Begin(&job_ur18) == PRINT_RESULT_OK);
    for (uint32_t i = 1U; i <= 16U; i++)
    {
        PrintSegment_t s = make_seg(41U, i, (int32_t)(i * 1000U), 0, 0, 40000U, 500U, 1U);
        assert(PrintControl_Submit(&s) == PRINT_RESULT_OK);
    }
    assert(PrintControl_Start(41U) == PRINT_RESULT_OK);
    now = 4000U;
    tick_10ms(&now, 120U);
    /* 验证所有连续微曲线流采样严格满足零前瞻 (look_x == cur_x, look_y == cur_y) */
    assert(g_move_xy_calls > 10U);
    for (unsigned k = 0U; k < g_sample_cnt; k++)
    {
        assert(fabsf(g_samples[k].look_x_mm - g_samples[k].x_mm) < 0.001f);
        assert(fabsf(g_samples[k].look_y_mm - g_samples[k].y_mm) < 0.001f);
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED && st.completed_segment_id == 16U && g_laser_permille == 0U);
    assert(strstr(g_evt_log, "PRINT_UNDERRUN:JOB=41,SEG=16;") != NULL);
    tick_10ms(&now, 50U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED && g_laser_permille == 0U);

    PrintSegment_t u1 = make_seg(41U, 17U, 17000, 0, 0, 40000U, 500U, 1U);
    PrintSegment_t u2 = make_seg(41U, 18U, 18000, 0, 0, 40000U, 500U, 1U);
    assert(PrintControl_Submit(&u1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&u2) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(41U) == PRINT_RESULT_OK);
    assert(PrintControl_Resume(41U) == PRINT_RESULT_OK);
    tick_10ms(&now, 100U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 18U && g_laser_permille == 0U);

    /* 7. 硬故障与 Abort：瞬时关光、急停电机、清空队列、绝不自动恢复 */
    reset_env();
    PrintJob_t job_flt = { .job_id = 50U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_flt) == PRINT_RESULT_OK);
    PrintSegment_t f1 = make_seg(50U, 1U, 40000, 0, 0, 30000U, 700U, 1U);
    PrintSegment_t f2 = make_seg(50U, 2U, 40000, 40000, 0, 30000U, 700U, 1U);
    assert(PrintControl_Submit(&f1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&f2) == PRINT_RESULT_OK);
    assert(PrintControl_Start(50U) == PRINT_RESULT_OK);
    now = 5000U;
    tick_10ms(&now, 20U);
    assert(g_laser_permille > 0U);
    PrintControl_NotifyFault(PRINT_FAULT_OVER_TEMP, "OVER_TEMP");
    assert(g_laser_permille == 0U && g_stop_calls == 1U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_FAULT && st.fault_code == (uint32_t)PRINT_FAULT_OVER_TEMP);
    assert(st.queue_free == PRINT_QUEUE_CAPACITY && st.active_segment_id == 0U);
    assert(strstr(g_evt_log, "PRINT_FAULT:OVER_TEMP;") != NULL);
    assert(PrintControl_Resume(50U) == PRINT_RESULT_BAD_STATE);
    tick_10ms(&now, 50U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_FAULT && g_laser_permille == 0U);

    reset_env();
    PrintJob_t job_ab = { .job_id = 51U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_ab) == PRINT_RESULT_OK);
    f1.job_id = 51U; f2.job_id = 51U;
    assert(PrintControl_Submit(&f1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&f2) == PRINT_RESULT_OK);
    assert(PrintControl_Start(51U) == PRINT_RESULT_OK);
    tick_10ms(&now, 20U);
    assert(g_laser_permille > 0U);
    PrintControl_Abort();
    assert(g_laser_permille == 0U && g_stop_calls == 1U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_ABORTED && st.queue_free == PRINT_QUEUE_CAPACITY);
    assert(PrintControl_Resume(51U) == PRINT_RESULT_BAD_STATE);

    /* 8. 空移到位 0x3A 闭环确认 + 25 ms 阻尼稳态窗（绝不提前开光） + TIM6 1 kHz ISR 动态调光 */
    reset_env();
    g_xy_delay_inpos_ticks = 1U; /* 模拟电机到位需 1 次 0x3A 轮询确认 */
    PrintJob_t job_isr = { .job_id = 60U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_isr) == PRINT_RESULT_OK);
    PrintSegment_t r1 = make_seg(60U, 1U, 30000, 10000, 0, 60000U, 0U, 1U);   /* 空移至 (30,10) */
    PrintSegment_t r2 = make_seg(60U, 2U, 50000, 10000, 0, 40000U, 600U, 1U); /* 雕刻至 (50,10) */
    assert(PrintControl_Submit(&r1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&r2) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(60U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(60U) == PRINT_RESULT_OK);

    now = 6000U;
    uint32_t rapid_done_ms = 0U;
    uint32_t first_laser_on_ms = 0U;
    for (unsigned step = 0U; step < 250U; step++)
    {
        tick_10ms_with_isr(&now, 1U);
        PrintControl_GetStatus(&st);
        if ((st.completed_segment_id == 0U) && (g_laser_permille != 0U))
        {
            assert(!"Laser MUST stay strictly OFF during rapid travel");
        }
        if ((st.completed_segment_id == 1U) && (rapid_done_ms == 0U))
        {
            rapid_done_ms = now;
        }
        if ((g_laser_permille > 0U) && (first_laser_on_ms == 0U))
        {
            first_laser_on_ms = now;
        }
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 2U);
    assert(g_move_curve_calls == 2U && g_poll_flags_calls >= 1U);
    /* 含 Y 空移与 40 mm/s 切割均启用连续时间 ZV 零振动 acc 整形（t_acc ≈ 100 ms，避开 50 ms 半周期峰） */
    assert(g_curve_accs[0] >= 200U && g_curve_accs[0] <= 232U);
    assert(g_curve_accs[1] >= 218U && g_curve_accs[1] <= 228U);
    /* 含显著 Y 空移 (dy=10 mm >= 0.8 mm) 必须触发 100 ms Y 向阻尼稳定窗，且前 2 ms UART 对齐期间严禁出光 */
    assert(rapid_done_ms > 0U && first_laser_on_ms >= rapid_done_ms + PRINT_RAPID_Y_SETTLE_MS);
    assert(g_isr_trace_cnt >= PRINT_UART_ALIGN_MS);
    for (unsigned k = 0U; k < PRINT_UART_ALIGN_MS; k++)
    {
        assert(g_isr_trace[k] == 0U);
    }
    assert(g_isr_laser_writes > 400U); /* 1 kHz ISR 精确驱动单次曲线调光 */
    assert(g_laser_permille == 0U);

    /* 9. 纯 Y 高速空移限速 + ZV 零振 acc + 高速竖边拐角 100 ms Y 阻尼窗 + FluidNC 二极管起辉死区线性化验证 */
    reset_env();
    PrintJob_t job_m4 = { .job_id = 70U, .total_segments = 3U };
    assert(PrintControl_Begin(&job_m4) == PRINT_RESULT_OK);
    assert(PrintControl_SetMinPower(0U) == PRINT_RESULT_OK);
    PrintSegment_t y_rap = make_seg(70U, 1U, 0, 10000, 0, 80000U, 0U, 1U);       /* 纯 Y 80 mm/s 空移 -> 柔和限速 <=45 mm/s + ZV acc */
    PrintSegment_t y_cut = make_seg(70U, 2U, 0, 20000, 0, 40000U, 800U, 1U);     /* 高速竖边 ON(0,+10mm) @ 40 mm/s -> ZV acc=223 (t_acc=99 ms) */
    PrintSegment_t x_cut = make_seg(70U, 3U, 10000, 20000, 0, 40000U, 200U, 1U); /* 90° 拐角底边 @ 40 mm/s, 200‰ -> 应等 100 ms 阻尼 + 二极管死区线性化 */
    assert(PrintControl_Submit(&y_rap) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&y_cut) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&x_cut) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(70U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(70U) == PRINT_RESULT_OK);

    now = 7000U;
    uint8_t saw_ss_moving = 0U;
    uint8_t saw_settle_not_moving = 0U;
    uint32_t y_cut_done_ms = 0U;
    uint32_t x_cut_first_on_ms = 0U;
    uint16_t low_speed_pwm = 1000U;
    uint16_t cruise_pwm = 0U;
    for (unsigned step = 0U; step < 300U; step++)
    {
        tick_10ms_with_isr(&now, 1U);
        PrintControl_GetStatus(&st);
        if (PrintControl_IsSingleShotMoving() != 0U)
        {
            saw_ss_moving = 1U;
        }
        else if ((st.completed_segment_id == 1U) && (st.state == PRINT_STATE_RUNNING))
        {
            saw_settle_not_moving = 1U;
        }
        if ((st.completed_segment_id == 2U) && (y_cut_done_ms == 0U))
        {
            y_cut_done_ms = now;
        }
        if ((st.completed_segment_id == 2U) && (g_laser_permille > 0U) && (x_cut_first_on_ms == 0U))
        {
            x_cut_first_on_ms = now;
        }
        if ((st.completed_segment_id == 2U) && (g_cur_x_mm > 0.1f) && (g_cur_x_mm < 1.2f) && (g_laser_permille > 0U))
        {
            if (g_laser_permille < low_speed_pwm) low_speed_pwm = g_laser_permille;
        }
        if ((st.completed_segment_id == 2U) && (g_cur_x_mm > 4.0f) && (g_cur_x_mm < 6.0f))
        {
            if (g_laser_permille > cruise_pwm) cruise_pwm = g_laser_permille;
        }
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED);
    /* 1. 纯 Y 80 mm/s 空移被柔和限速至 <=45 mm/s (<=68 RPM) 且 40 mm/s 竖边/横边均选用 ZV 零振 acc (t_acc≈99 ms) */
    assert(g_curve_rec_cnt == 3U && g_curve_rpms[0] <= 70U);
    assert(g_curve_accs[1] >= 220U && g_curve_accs[1] <= 226U);
    assert(g_curve_accs[2] >= 220U && g_curve_accs[2] <= 226U);
    /* 2. 高速竖边 (40 mm/s) 90° 拐角转底边同样触发 100 ms Y 阻尼窗 */
    assert(y_cut_done_ms > 0U && x_cut_first_on_ms >= y_cut_done_ms + PRINT_RAPID_Y_SETTLE_MS);
    assert(saw_ss_moving == 1U && saw_settle_not_moving == 1U);
    /* 3. FluidNC 起辉死区线性化：200‰ 低功率起步不跌破 45‰ 死区，且严格低于巡航满功率 200‰ */
    assert(cruise_pwm >= 195U && low_speed_pwm >= PRINT_DIODE_THRESH_PERMILLE && low_speed_pwm < 150U);

    /* 10. 20 mm/s (30 RPM) 水平雕刻也必须受 ZV 100 ms 整形保护 (acc ≈ 189)，彻底杜绝固定 acc=232 踩中 14.2 Hz 半周期峰 */
    reset_env();
    PrintJob_t job_20 = { .job_id = 71U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_20) == PRINT_RESULT_OK);
    PrintSegment_t x20 = make_seg(71U, 1U, 10000, 0, 0, 20000U, 600U, 1U);
    assert(PrintControl_Submit(&x20) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(71U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(71U) == PRINT_RESULT_OK);
    now = 8000U;
    tick_10ms_with_isr(&now, 100U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_curve_rec_cnt == 1U);
    assert(g_curve_rpms[0] == 30U && g_curve_accs[0] >= 187U && g_curve_accs[0] <= 192U);

    /* 11. 可调共振频率 SHZ（15.0 Hz -> T0=66.7 ms）动态重算 ZV acc 与自适应 Y 阻尼稳态窗 */
    reset_env();
    PrintControl_SetShaperFreqHz(3.0f);
    assert(fabsf(PrintControl_GetShaperFreqHz() - 5.0f) < 0.01f);
    PrintControl_SetShaperFreqHz(50.0f);
    assert(fabsf(PrintControl_GetShaperFreqHz() - 30.0f) < 0.01f);
    PrintControl_SetShaperFreqHz(15.0f);
    assert(fabsf(PrintControl_GetShaperFreqHz() - 15.0f) < 0.01f);
    PrintJob_t job_shz = { .job_id = 72U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_shz) == PRINT_RESULT_OK);
    PrintSegment_t s_y = make_seg(72U, 1U, 0, 10000, 0, 40000U, 0U, 1U);
    PrintSegment_t s_x = make_seg(72U, 2U, 20000, 10000, 0, 40000U, 600U, 1U);
    assert(PrintControl_Submit(&s_y) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&s_x) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(72U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(72U) == PRINT_RESULT_OK);
    now = 9000U;
    uint32_t sy_done_ms = 0U, sx_on_ms = 0U;
    for (unsigned step = 0U; step < 250U; step++)
    {
        tick_10ms_with_isr(&now, 1U);
        PrintControl_GetStatus(&st);
        if ((st.completed_segment_id == 1U) && (sy_done_ms == 0U)) sy_done_ms = now;
        if ((st.completed_segment_id == 1U) && (g_laser_permille > 0U) && (sx_on_ms == 0U)) sx_on_ms = now;
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED && g_curve_rec_cnt == 2U);
    /* 15.0 Hz -> T0=66.7 ms；40 mm/s (60 RPM) 的 ZV acc ≈ 256 - 66.7/3.0 ≈ 234（高于 10 Hz 的 223） */
    assert(g_curve_accs[1] >= 232U && g_curve_accs[1] <= 236U);
    /* Y 阻尼稳态窗随 T0 自适应缩短至 ~67 ms（10 ms 步长下落在 60..90 ms） */
    assert(sy_done_ms > 0U && sx_on_ms >= sy_done_ms + 60U && sx_on_ms <= sy_done_ms + 90U);

    /* 12. 矢量精确双参数相位延迟 (RLAG + RBL) 同步 + 90° 短字模拐角起辉/终点收口保持 (PRINT_LASER_OFF_HOLD_MS) 验证 */
    reset_env();
    PrintControl_SetPhaseLagMs(-2.0f);
    assert(fabsf(PrintControl_GetPhaseLagMs() - 0.0f) < 0.01f);
    PrintControl_SetPhaseLagMs(50.0f);
    assert(fabsf(PrintControl_GetPhaseLagMs() - 25.0f) < 0.01f);
    PrintControl_SetMechBacklashMm(-1.0f);
    assert(fabsf(PrintControl_GetMechBacklashMm() - 0.0f) < 0.01f);
    PrintControl_SetMechBacklashMm(5.0f);
    assert(fabsf(PrintControl_GetMechBacklashMm() - 3.0f) < 0.01f);
    PrintControl_SetPhaseLagMs(6.0f);
    PrintControl_SetMechBacklashMm(0.28f);
    assert(fabsf(PrintControl_GetPhaseLagMs() - 6.0f) < 0.01f);
    assert(fabsf(PrintControl_GetMechBacklashMm() - 0.28f) < 0.01f);

    PrintJob_t job_corner_hold = { .job_id = 73U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_corner_hold) == PRINT_RESULT_OK);
    assert(PrintControl_SetMinPower(0U) == PRINT_RESULT_OK);
    /* 复现 1.1 mm × 2.0 mm 标尺数字折角：35 mm/s, 200‰ */
    PrintSegment_t ch1 = make_seg(73U, 1U, 1100, 0, 0, 35000U, 200U, 1U);
    PrintSegment_t ch2 = make_seg(73U, 2U, 1100, 2000, 0, 35000U, 200U, 1U);
    assert(PrintControl_Submit(&ch1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&ch2) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(73U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(73U) == PRINT_RESULT_OK);

    now = 10000U;
    uint32_t seg1_launch_ms = 0U, seg1_first_on_ms = 0U, seg1_last_on_ms = 0U;
    uint16_t seg1_min_on_pm = 1000U;
    unsigned seg1_on_ms_cnt = 0U;
    for (unsigned step = 0U; step < 120U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if ((seg1_launch_ms > 0U) && (g_move_curve_calls == 1U) && (g_laser_permille > 0U))
            {
                if (seg1_first_on_ms == 0U) seg1_first_on_ms = now;
                seg1_last_on_ms = now;
                seg1_on_ms_cnt++;
                if (g_laser_permille < seg1_min_on_pm) seg1_min_on_pm = g_laser_permille;
            }
        }
        unsigned prev_calls = g_move_curve_calls;
        PrintControl_Tick(now);
        if ((prev_calls == 0U) && (g_move_curve_calls == 1U))
        {
            seg1_launch_ms = now;
        }
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_move_curve_calls == 2U && g_laser_permille == 0U);
    /* 1) RLAG=6.0 ms + RBL=0.28 mm -> t_eff(40)=9.50, t_eff(35)=10.00, t_eff(20)=13.00, t_eff(80)=7.75 ms */
    assert(fabsf(PrintControl_CalcEffectiveLagMs(40.0f) - 9.50f) < 0.01f);
    assert(fabsf(PrintControl_CalcEffectiveLagMs(35.0f) - 10.00f) < 0.01f);
    assert(fabsf(PrintControl_CalcEffectiveLagMs(20.0f) - 13.00f) < 0.01f);
    assert(fabsf(PrintControl_CalcEffectiveLagMs(80.0f) - 7.75f) < 0.01f);
    assert(seg1_launch_ms > 0U && seg1_first_on_ms >= seg1_launch_ms + 10U && seg1_first_on_ms <= seg1_launch_ms + 11U);
    /* 2) 起笔与拐角减速/终点收口保持期间全程不跌破 45% 起燃基线 (200‰ -> 90‰)，且含至少 PRINT_LASER_OFF_HOLD_MS 收口时长 */
    assert(seg1_min_on_pm >= 85U && seg1_min_on_pm <= 100U);
    assert(seg1_on_ms_cnt >= 60U && seg1_last_on_ms > seg1_first_on_ms + 55U);

    /* 12b. 慢速 20 mm/s 下矢量自动加大有效相位延迟至 13.00 ms（比 35 mm/s 晚 3 ms 点火） */
    reset_env();
    PrintControl_SetPhaseLagMs(6.0f);
    PrintControl_SetMechBacklashMm(0.28f);
    PrintJob_t job_slow_lag = { .job_id = 74U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_slow_lag) == PRINT_RESULT_OK);
    PrintSegment_t sl1 = make_seg(74U, 1U, 10000, 0, 0, 20000U, 400U, 1U);
    assert(PrintControl_Submit(&sl1) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(74U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(74U) == PRINT_RESULT_OK);
    now = 12000U;
    uint32_t slow_launch = 0U, slow_first_on = 0U;
    for (unsigned step = 0U; step < 120U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if ((slow_launch > 0U) && (slow_first_on == 0U) && (g_laser_permille > 0U)) slow_first_on = now;
        }
        unsigned prev_calls = g_move_curve_calls;
        PrintControl_Tick(now);
        if ((prev_calls == 0U) && (g_move_curve_calls == 1U)) slow_launch = now;
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    assert(st.state == PRINT_STATE_COMPLETED && slow_launch > 0U);
    /* 35 mm/s -> 53 RPM (35.33 mm/s) -> t_eff=9.96 ms (tick +10 点火)；
     * 20 mm/s -> 30 RPM (20.00 mm/s) -> t_eff=13.00 ms (t<=0 灭光, tick +14 点火，严格慢 4 ms) */
    assert(seg1_first_on_ms == seg1_launch_ms + 10U);
    assert(slow_first_on == slow_launch + 14U);

    /* 13. 极慢速切割验收：0.67 mm/s (1 RPM) 与 2.0 mm/s (3 RPM) 不再被 8 RPM (5.33 mm/s) 硬钳位，且巡航期间满功率出光 */
    reset_env();
    PrintControl_SetPhaseLagMs(2.0f);
    PrintControl_SetMechBacklashMm(0.0f);
    PrintJob_t job_ultraslow = { .job_id = 75U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_ultraslow) == PRINT_RESULT_OK);
    PrintSegment_t us1 = make_seg(75U, 1U, 2000, 0, 0, 500U, 950U, 1U);   /* 0.5 mm/s -> 1 RPM (0.67 mm/s), 2 mm ≈ 3000 ms */
    PrintSegment_t us2 = make_seg(75U, 2U, 2000, 4000, 0, 2000U, 900U, 1U); /* 2.0 mm/s -> 3 RPM (2.00 mm/s), 4 mm ≈ 2000 ms */
    assert(PrintControl_Submit(&us1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&us2) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(75U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(75U) == PRINT_RESULT_OK);
    now = 20000U;
    uint16_t max_laser_us1 = 0U;
    for (unsigned step = 0U; step < 800U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if ((g_move_curve_calls == 1U) && (g_laser_permille > max_laser_us1))
            {
                max_laser_us1 = g_laser_permille;
            }
        }
        PrintControl_Tick(now);
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_move_curve_calls == 2U && g_laser_permille == 0U);
    assert(g_curve_rpms[0] == 1U);
    assert(g_curve_rpms[1] == 3U);
    assert(max_laser_us1 >= 945U);

    /* 14. 实机卡死回归测试：35 mm/s 连续微折线 (seg#171..175，0.055 mm 接 37.9° 拐角) 绝不段中切模式或零余量卡死 */
    reset_env();
    g_pos_x_um = 86998; g_pos_y_um = 131397; g_pos_z_um = -48600;
    PrintJob_t job_micro = { .job_id = 76U, .total_segments = 5U };
    assert(PrintControl_Begin(&job_micro) == PRINT_RESULT_OK);
    PrintSegment_t m1 = make_seg(76U, 1U, 86898, 131340, -48600, 35000U, 550U, 1U);
    PrintSegment_t m2 = make_seg(76U, 2U, 86822, 131340, -48600, 35000U, 550U, 1U);
    PrintSegment_t m3 = make_seg(76U, 3U, 86769, 131356, -48600, 35000U, 550U, 1U); /* 0.055 mm，随后 37.9° 锐角 */
    PrintSegment_t m4 = make_seg(76U, 4U, 86708, 131442, -48600, 35000U, 550U, 1U);
    PrintSegment_t m5 = make_seg(76U, 5U, 86671, 131554, -48600, 35000U, 550U, 1U);
    assert(PrintControl_Submit(&m1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&m2) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&m3) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&m4) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&m5) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(76U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(76U) == PRINT_RESULT_OK);
    now = 30000U;
    for (unsigned step = 0U; step < 200U; step++)
    {
        now += 10U;
        PrintControl_Tick(now);
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 5U && g_laser_permille == 0U);

    /* 15a. 慢速切割闭环关光防缺口验收：74 mm @ 10 mm/s·1000‰，外部双电机真实耗时(含 skew_xy+取整)加长至 7750 ms，
     *      且到位标志再延后 15 次 0x3A 轮询 (~300 ms) 才就绪；全程必须维持 1000‰ 绝不提前灭光，到位后再 750‰ 收口 10 ms 精确关光 */
    reset_env();
    g_stub_last_curve_ms   = 7750U;
    g_xy_delay_inpos_ticks = 15U;
    PrintJob_t job_cut_inpos = { .job_id = 77U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_cut_inpos) == PRINT_RESULT_OK);
    PrintSegment_t cut_y = make_seg(77U, 1U, 0, 74000, 0, 10000U, 1000U, 1U);
    assert(PrintControl_Submit(&cut_y) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(77U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(77U) == PRINT_RESULT_OK);

    now = 40000U;
    uint32_t cut_launch_ms = 0U;
    uint16_t min_any_tail_laser = 1000U;
    uint16_t min_closed_tail_laser = 1000U;
    uint8_t  saw_skew_ext_sample = 0U;
    uint8_t  saw_closed_tail_sample = 0U;
    uint8_t  saw_750_hold = 0U;
    unsigned hold_750_ms = 0U;
    for (unsigned step = 0U; step < 900U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if (cut_launch_ms > 0U)
            {
                uint32_t el = now - cut_launch_ms;
                if ((el >= 7420U) && (g_xy_in_pos == 0U))
                {
                    if (el <= 7725U)
                    {
                        saw_skew_ext_sample = 1U;
                        assert(g_laser_permille == 1000U); /* skew_xy/取整加长段全程满功率 */
                    }
                    if (el >= 7755U)
                    {
                        saw_closed_tail_sample = 1U;
                        if (g_laser_permille < min_closed_tail_laser)
                        {
                            min_closed_tail_laser = g_laser_permille;
                        }
                    }
                    if (g_laser_permille < min_any_tail_laser)
                    {
                        min_any_tail_laser = g_laser_permille;
                    }
                }
                if ((g_xy_in_pos != 0U) && (g_laser_permille == 750U))
                {
                    saw_750_hold = 1U;
                    hold_750_ms++;
                }
            }
        }
        unsigned prev_calls = g_move_curve_calls;
        PrintControl_Tick(now);
        if ((prev_calls == 0U) && (g_move_curve_calls == 1U))
        {
            cut_launch_ms = now;
        }
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_permille == 0U);
    assert(saw_skew_ext_sample == 1U && saw_closed_tail_sample == 1U);
    assert(min_any_tail_laser >= 750U && min_closed_tail_laser == 1000U); /* 追尾全程零提前关光且超时后恢复 1000‰ */
    assert(g_poll_flags_calls >= 15U);                                    /* 每 20 ms 周期性轮询 0x3A 直到真正到位 */
    assert(saw_750_hold == 1U && hold_750_ms >= 9U && hold_750_ms <= 11U); /* 到位后 750‰ 收口 10 ms 精确灭光 */

    /* 15b. 闭环到位永不返回时的硬超时安全兜底：绝不死等无限开光，按自适应超时 (250 ms) 强制灭光收口 */
    reset_env();
    g_xy_never_inpos       = 1U;
    g_xy_delay_inpos_ticks = 99U;
    PrintJob_t job_cut_tmo = { .job_id = 78U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_cut_tmo) == PRINT_RESULT_OK);
    PrintSegment_t cut_short = make_seg(78U, 1U, 5000, 0, 0, 10000U, 1000U, 1U); /* 5 mm @ 10 mm/s ≈ 518 ms */
    assert(PrintControl_Submit(&cut_short) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(78U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(78U) == PRINT_RESULT_OK);
    now = 60000U;
    uint32_t tmo_launch_ms = 0U, tmo_done_seg_ms = 0U;
    for (unsigned step = 0U; step < 150U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
        }
        unsigned prev_calls = g_move_curve_calls;
        PrintControl_Tick(now);
        if ((prev_calls == 0U) && (g_move_curve_calls == 1U)) tmo_launch_ms = now;
        PrintControl_GetStatus(&st);
        if ((st.completed_segment_id == 1U) && (tmo_done_seg_ms == 0U)) tmo_done_seg_ms = now;
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_permille == 0U);
    assert(g_poll_flags_calls >= 10U);
    assert(tmo_launch_ms > 0U && tmo_done_seg_ms >= tmo_launch_ms + 760U && tmo_done_seg_ms <= tmo_launch_ms + 820U);

    /* 16. 高速 45° 排线边缘防过烧回归：40 mm/s · 450‰ · 14.14 mm (10,10)，即使双电机到位标志延迟 10 次 0x3A (~200 ms)
     *     才返回，到达理论终点 (+3 ms) 后激光也必须立即硬灭光（绝不带光空等烧穿边缘），且起止点保底功率严格封顶 <= 90‰ */
    reset_env();
    g_xy_delay_inpos_ticks = 10U;
    PrintJob_t job_hatch45 = { .job_id = 79U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_hatch45) == PRINT_RESULT_OK);
    PrintSegment_t h45 = make_seg(79U, 1U, 10000, 10000, 0, 40000U, 450U, 1U);
    assert(PrintControl_Submit(&h45) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(79U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(79U) == PRINT_RESULT_OK);

    now = 70000U;
    uint32_t h45_launch_ms = 0U, h45_last_on_ms = 0U, h45_seg_done_ms = 0U;
    uint16_t h45_start_edge_max_pm = 0U;
    for (unsigned step = 0U; step < 120U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if (h45_launch_ms > 0U)
            {
                uint32_t el = now - h45_launch_ms;
                if ((el >= 3U) && (el <= 8U) && (g_laser_permille > h45_start_edge_max_pm))
                {
                    h45_start_edge_max_pm = g_laser_permille;
                }
                if (g_laser_permille > 0U)
                {
                    h45_last_on_ms = now;
                }
            }
        }
        unsigned prev_calls = g_move_curve_calls;
        PrintControl_Tick(now);
        if ((prev_calls == 0U) && (g_move_curve_calls == 1U)) h45_launch_ms = now;
        PrintControl_GetStatus(&st);
        if ((st.completed_segment_id == 1U) && (h45_seg_done_ms == 0U)) h45_seg_done_ms = now;
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_permille == 0U);
    assert(g_poll_flags_calls >= 10U); /* 仍完成闭环到位等待 */
    /* 起笔静止/低速边缘保底功率严格封顶在 90‰（而非 450‰*45%=203‰） */
    assert(h45_start_edge_max_pm >= 85U && h45_start_edge_max_pm <= PRINT_ENGRAVE_HOLD_MAX_PERMILLE);
    /* 到达理论终点后立即关光：激光最后灭光时刻必须早于 10 次闭环到位轮询结束（关光等到位，零边缘空烧！） */
    assert(h45_launch_ms > 0U && h45_last_on_ms > h45_launch_ms + 300U);
    assert(h45_seg_done_ms >= h45_last_on_ms + (8U * PRINT_INPOS_POLL_INTERVAL_MS));

    /* 17. 运动柔顺防波浪与短段光学热扩散补偿解耦验收：
     *     - 机械侧严守 acc <= 244（170 RPM 对应 102 ms ≈ 1.0*T0 ZV 零振动点，彻底杜绝暴力加速引起 X 轴大波浪）；
     *     - 激光侧按 Rosenthal 移动热源公式 v_ref = sqrt(v_peak * v_nom) 自动补偿短段热扩散损耗：
     *       * 段 1: L=1.0 mm 45° @ 80 mm/s·800‰ -> 起笔边缘仍 <= 90‰ 防烧穿，中段峰值升至 >= 470‰（旧线性仅 ~308‰）；
     *       * 段 2: 0.41 mm 空移（保持 50 ms 完整阻尼防波浪）；
     *       * 段 3: L=2.0 mm 45° @ 80 mm/s·800‰ -> 中段峰值升至 >= 560‰（旧线性仅 ~418‰）。 */
    reset_env();
    PrintJob_t job_fast_short = { .job_id = 80U, .total_segments = 3U };
    assert(PrintControl_Begin(&job_fast_short) == PRINT_RESULT_OK);
    PrintSegment_t fs1   = make_seg(80U, 1U, 707, 707, 0, 80000U, 800U, 1U);     /* L=1.0 mm 45° */
    PrintSegment_t fs_rp = make_seg(80U, 2U, 1000, 1000, 0, 55000U, 0U, 1U);     /* 短空移 0.41 mm */
    PrintSegment_t fs2   = make_seg(80U, 3U, 2414, 2414, 0, 80000U, 800U, 1U);   /* L=2.0 mm 45° */
    assert(PrintControl_Submit(&fs1) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&fs_rp) == PRINT_RESULT_OK);
    assert(PrintControl_Submit(&fs2) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(80U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(80U) == PRINT_RESULT_OK);

    now = 80000U;
    uint32_t fs1_launch_ms = 0U;
    uint16_t fs1_edge_pm = 0U, fs1_peak_pm = 0U, fs2_peak_pm = 0U;
    for (unsigned step = 0U; step < 120U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if (g_move_curve_calls == 1U)
            {
                if ((fs1_launch_ms > 0U) && ((now - fs1_launch_ms) >= 3U) && ((now - fs1_launch_ms) <= 5U) &&
                    (g_laser_permille > fs1_edge_pm))
                {
                    fs1_edge_pm = g_laser_permille;
                }
                if (g_laser_permille > fs1_peak_pm) fs1_peak_pm = g_laser_permille;
            }
            if ((g_move_curve_calls == 3U) && (g_laser_permille > fs2_peak_pm)) fs2_peak_pm = g_laser_permille;
        }
        unsigned prev_c = g_move_curve_calls;
        PrintControl_Tick(now);
        if ((prev_c == 0U) && (g_move_curve_calls == 1U)) fs1_launch_ms = now;
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_permille == 0U);
    assert(g_curve_rec_cnt == 3U);
    /* 严守机械 ZV 零振动防波浪上限 acc <= 244 */
    assert(g_curve_accs[0] <= 244U);
    assert(g_curve_accs[2] <= 244U);
    /* 起笔边缘仍受控防烧穿，中段 Rosenthal 补偿显著提升短线碳化功率 */
    assert(fs1_edge_pm >= 85U && fs1_edge_pm <= PRINT_ENGRAVE_HOLD_MAX_PERMILLE);
    assert(fs1_peak_pm >= 470U && fs1_peak_pm <= 560U);
    assert(fs2_peak_pm >= 560U && fs2_peak_pm <= 650U);

    /* 18. 高速 80 mm/s 连续微曲线小圆弧回归：8 段 12° 微折角（每段 0.5 mm），严禁因旧版 cutoff=4.8 mm/s 归零熄火 */
    reset_env();
    PrintJob_t job_arc = { .job_id = 81U, .total_segments = 8U };
    assert(PrintControl_Begin(&job_arc) == PRINT_RESULT_OK);
    float arc_x = 10.0f, arc_y = 10.0f;
    for (uint32_t k = 1U; k <= 8U; k++)
    {
        float ang = (float)(k - 1U) * (12.0f * 3.14159265f / 180.0f);
        arc_x += 0.5f * cosf(ang);
        arc_y += 0.5f * sinf(ang);
        PrintSegment_t aseg = make_seg(81U, k,
                                       (int32_t)(arc_x * 1000.0f + 0.5f),
                                       (int32_t)(arc_y * 1000.0f + 0.5f),
                                       0, 80000U, 800U, 1U);
        assert(PrintControl_Submit(&aseg) == PRINT_RESULT_OK);
    }
    assert(PrintControl_FinishInput(81U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(81U) == PRINT_RESULT_OK);

    now = 90000U;
    unsigned arc_stream_on_ticks = 0U;
    unsigned arc_stream_zero_ticks = 0U;
    for (unsigned step = 0U; step < 120U; step++)
    {
        unsigned prev_xy = g_move_xy_calls;
        PrintControl_Tick(now);
        now += 10U;
        PrintControl_GetStatus(&st);
        if ((g_move_xy_calls > prev_xy) && (st.completed_segment_id < 8U))
        {
            if (g_laser_permille >= 85U) arc_stream_on_ticks++;
            else if (g_laser_permille == 0U) arc_stream_zero_ticks++;
        }
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_permille == 0U);
    assert(arc_stream_on_ticks >= 4U && arc_stream_zero_ticks == 0U); /* 连续弧线途中零莫名熄火归零！ */

    /* 19. 逐段/逐层锁存 min_power_permille 验证：同一任务第 1 段雕刻底限 260‰，第 2 段切换 0‰ 互不干扰 */
    reset_env();
    PrintJob_t job_layer_min = { .job_id = 82U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_layer_min) == PRINT_RESULT_OK);
    assert(PrintControl_SetMinPower(260U) == PRINT_RESULT_OK);
    PrintSegment_t lm1 = make_seg(82U, 1U, 10000, 0, 0, 80000U, 800U, 1U);
    assert(PrintControl_Submit(&lm1) == PRINT_RESULT_OK);
    assert(PrintControl_SetMinPower(0U) == PRINT_RESULT_OK);
    PrintSegment_t lm2 = make_seg(82U, 2U, 10000, 10000, 0, 40000U, 450U, 1U);
    assert(PrintControl_Submit(&lm2) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(82U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(82U) == PRINT_RESULT_OK);

    now = 100000U;
    uint16_t lm1_min_on = 1000U, lm2_min_on = 1000U;
    for (unsigned step = 0U; step < 120U; step++)
    {
        for (unsigned ms = 0U; ms < 10U; ms++)
        {
            now += 1U;
            PrintControl_Isr1kHz();
            if (g_laser_permille > 0U)
            {
                if ((g_move_curve_calls == 1U) && (g_laser_permille < lm1_min_on)) lm1_min_on = g_laser_permille;
                if ((g_move_curve_calls == 2U) && (g_laser_permille < lm2_min_on)) lm2_min_on = g_laser_permille;
            }
        }
        PrintControl_Tick(now);
        PrintControl_GetStatus(&st);
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && g_laser_permille == 0U);
    assert(lm1_min_on >= 260U);                            /* 雕刻层严格享受 260‰ 底限，不被后续 0‰ 冲掉 */
    assert(lm2_min_on >= 85U && lm2_min_on <= 95U);        /* 第二层按自身 0‰ 走 90‰ 防过烧基线 */

    /* 20. v3.1.0 高速 140 mm/s 受理 + 100ms ZV 零振锁定 + 微空移 15 ms 轻阻尼验证 */
    {
        reset_env();
        PrintJob_t job_fast = { .job_id = 83U, .total_segments = 3U };
        assert(PrintControl_Begin(&job_fast) == PRINT_RESULT_OK);
        /* 先走一段 130 mm/s (45°单电机 276 RPM) 雕刻，再做 0.8 mm 微空移 (dy=0.56mm)，再雕刻下一根平行斜纹 */
        PrintSegment_t hs1 = make_seg(83U, 1U, 20000, 20000, 0, 130000U, 800U, 1U);
        PrintSegment_t hs2 = make_seg(83U, 2U, 20560, 20560, 0, 60000U, 0U, 1U);     /* 微空移 dist=0.79mm, dy=0.56mm -> 15ms 轻阻尼 */
        PrintSegment_t hs3 = make_seg(83U, 3U, 560, 560, 0, 140000U, 800U, 1U);     /* 140 mm/s 上限合法受理 */
        assert(PrintControl_Submit(&hs1) == PRINT_RESULT_OK);
        assert(PrintControl_Submit(&hs2) == PRINT_RESULT_OK);
        assert(PrintControl_Submit(&hs3) == PRINT_RESULT_OK);
        assert(PrintControl_FinishInput(83U) == PRINT_RESULT_OK);
        assert(PrintControl_Start(83U) == PRINT_RESULT_OK);

        now = 110000U;
        uint32_t micro_rapid_done_ms = 0U;
        uint32_t next_burn_on_ms = 0U;
        for (unsigned step = 0U; step < 300U; step++)
        {
            tick_10ms_with_isr(&now, 1U);
            PrintControl_GetStatus(&st);
            if ((st.completed_segment_id == 2U) && (micro_rapid_done_ms == 0U))
            {
                micro_rapid_done_ms = now;
            }
            if ((st.completed_segment_id == 2U) && (g_laser_permille > 0U) && (next_burn_on_ms == 0U))
            {
                next_burn_on_ms = now;
            }
            if (st.state == PRINT_STATE_COMPLETED) break;
        }
        PrintControl_GetStatus(&st);
        assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 3U && g_move_curve_calls == 3U);
        /* 高转速 276 RPM 必须锁定 ~100 ms ZV 零振斜坡 (acc=249 -> t_acc≈96.6ms，而非卡在 acc=244 导致 165ms 1.5*T0 峰) */
        assert(g_curve_rpms[0] >= 270U && g_curve_rpms[0] <= 282U);
        float fast_t_acc = (float)(256U - (uint32_t)g_curve_accs[0]) * 0.05f * (float)g_curve_rpms[0];
        assert(fast_t_acc >= 85.0f && fast_t_acc <= 112.0f);
        /* 微空移 (<=2.0mm) 后仅等 ~15ms 轻阻尼（远小于 50/100ms），大幅提速平行版画斜纹 */
        assert(micro_rapid_done_ms > 0U && next_burn_on_ms > micro_rapid_done_ms);
        assert((next_burn_on_ms - micro_rapid_done_ms) <= 40U);
    }

    puts("print_control: 64-slot queue, ZV-shaped 0xFD curve (incl. v3.1.0 140mm/s/300RPM, micro-rapid 15ms settle, closed-loop slow-cut shutoff, Rosenthal short-seg thermal PWM, per-layer latched min_power), Y-corner damping, diode-threshold M4 PWM & faults passed");
    return 0;
}
