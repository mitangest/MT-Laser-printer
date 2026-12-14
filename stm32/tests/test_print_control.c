/* STM32 实时打印队列、前瞻规划、40W 速度联动动态 PWM、暂停续打、欠载与硬故障全路径宿主机单测 */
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
static unsigned g_stop_calls = 0U;
static unsigned g_move_xy_calls = 0U;
static unsigned g_z_goto_calls = 0U;
static char     g_evt_log[1024];

/* 记录轨迹采样用于断言动态 PWM 与暂停续打不重放 */
#define MAX_SAMPLES 2048U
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
    g_z_busy = 0U;
}
static void stub_set_laser(uint16_t permille)
{
    g_laser_permille = permille;
    if (g_sample_cnt > 0U)
    {
        g_samples[g_sample_cnt - 1U].laser = permille;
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
    g_interlock_ok   = 1U;
    g_pos_x_um       = 0;
    g_pos_y_um       = 0;
    g_pos_z_um       = 0;
    g_cur_x_mm       = 0.0f;
    g_cur_y_mm       = 0.0f;
    g_cur_z_mm       = 0.0f;
    g_laser_permille = 0U;
    g_fan_en         = 0U;
    g_rt_rpm         = 0U;
    g_z_busy         = 0U;
    g_z_done_at_ms   = 0U;
    g_z_target_mm    = 0.0f;
    g_stop_calls     = 0U;
    g_move_xy_calls  = 0U;
    g_z_goto_calls   = 0U;
    g_evt_log[0]     = '\0';
    g_sample_cnt     = 0U;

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
        .notify_urgent      = stub_notify_urgent
    };
    PrintControl_SetHooks(&hooks);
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
    assert(g_move_xy_calls == 0U && g_laser_permille == 0U);

    /* 2. 参数、行程边界（含 Z < -55.5 mm）与零长/带光 Z/3D 严格拒绝 */
    g_interlock_ok = 1U;
    assert(PrintControl_Begin(&job) == PRINT_RESULT_OK);
    assert(PrintControl_Begin(&job) == PRINT_RESULT_OK); /* 相同 Begin 幂等 */
    PrintJob_t job2 = { .job_id = 2U, .total_segments = 4U };
    assert(PrintControl_Begin(&job2) == PRINT_RESULT_BUSY);

    PrintSegment_t bad_x = make_seg(1U, 1U, 280001, 0, 0, 20000U, 500U, 1U);
    assert(PrintControl_Submit(&bad_x) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_y = make_seg(1U, 1U, 10000, -1, 0, 20000U, 500U, 1U);
    assert(PrintControl_Submit(&bad_y) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_z_hi = make_seg(1U, 1U, 0, 0, 1, 5000U, 0U, 1U);
    assert(PrintControl_Submit(&bad_z_hi) == PRINT_RESULT_BAD_ARGUMENT);
    PrintSegment_t bad_z_lo = make_seg(1U, 1U, 0, 0, -55501, 5000U, 0U, 1U);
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
    /* 未达到 16 段预填充门槛前，Start 必须拒绝 */
    assert(PrintControl_Start(10U) == PRINT_RESULT_BAD_STATE);

    for (uint32_t i = 16U; i <= 64U; i++)
    {
        PrintSegment_t s = make_seg(10U, i, (int32_t)(i * 1000U), 0, 0, 30000U, 400U, 1U);
        assert(PrintControl_Submit(&s) == PRINT_RESULT_OK);
    }
    PrintControl_GetStatus(&st);
    assert(st.accepted_segment_id == 64U && st.queue_free == 0U);

    /* 第 65 段队满拒绝，绝不推进 accepted_segment_id */
    PrintSegment_t seg65 = make_seg(10U, 65U, 65000, 0, 0, 30000U, 400U, 1U);
    assert(PrintControl_Submit(&seg65) == PRINT_RESULT_QUEUE_FULL);
    PrintControl_GetStatus(&st);
    assert(st.accepted_segment_id == 64U && st.queue_free == 0U);

    /* 重复提交 #64 同内容幂等返回 OK；篡改激光功率返回 SEQUENCE 冲突；跳号 #66 返回 SEQUENCE */
    PrintSegment_t seg64_dup = make_seg(10U, 64U, 64000, 0, 0, 30000U, 400U, 1U);
    assert(PrintControl_Submit(&seg64_dup) == PRINT_RESULT_OK);
    PrintSegment_t seg64_bad = make_seg(10U, 64U, 64000, 0, 0, 30000U, 401U, 1U);
    assert(PrintControl_Submit(&seg64_bad) == PRINT_RESULT_SEQUENCE);
    PrintSegment_t seg66_skip = make_seg(10U, 66U, 66000, 0, 0, 30000U, 400U, 1U);
    assert(PrintControl_Submit(&seg66_skip) == PRINT_RESULT_SEQUENCE);

    /* 4. 连续 90° 拐角速度联动动态 PWM、激光开关边界零拖烧、Z 换层段与末段到位稳态窗 */
    reset_env();
    PrintJob_t job_corner = { .job_id = 20U, .total_segments = 4U };
    assert(PrintControl_Begin(&job_corner) == PRINT_RESULT_OK);
    assert(PrintControl_SetMinPower(160U) == PRINT_RESULT_OK);
    PrintSegment_t c1 = make_seg(20U, 1U, 20000, 0, 0, 40000U, 800U, 1U);      /* (0,0)->(20,0) 出光 80% */
    PrintSegment_t c2 = make_seg(20U, 2U, 20000, 20000, 0, 40000U, 800U, 1U);  /* (20,0)->(20,20) 90°拐角出光 */
    PrintSegment_t c3 = make_seg(20U, 3U, 0, 20000, 0, 50000U, 0U, 1U);        /* (20,20)->(0,20) 空移关光 */
    PrintSegment_t c4 = make_seg(20U, 4U, 0, 20000, -12500, 6000U, 0U, 1U);    /* Z 换层至 -12.5 mm */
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
            /* 激光出光段到空移段边界必须立即关光 */
            assert(g_laser_permille == 0U);
            saw_c2_boundary_off = 1U;
        }
        if ((st.completed_segment_id == 4U) && (st.state == PRINT_STATE_RUNNING))
        {
            /* 末段完成后进入 60 ms 稳态窗，激光必为 0，尚未宣告 COMPLETED */
            assert(g_laser_permille == 0U);
            saw_settling_before_done = 1U;
        }
        if (st.state == PRINT_STATE_COMPLETED) break;
    }
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_COMPLETED && st.completed_segment_id == 4U);
    assert(g_laser_permille == 0U && g_fan_en == 1U && g_z_goto_calls == 1U);
    assert(fabsf(g_cur_z_mm - (-12.5f)) < 0.01f);
    assert(max_cruise_pwm >= 750U && min_corner_pwm >= 160U && min_corner_pwm < 500U); /* 拐角动态降功率生效 */
    assert(saw_c2_boundary_off == 1U);
    assert(saw_settling_before_done == 1U);
    assert(strstr(g_evt_log, "PRINT_DONE:JOB=20,DONE=4;") != NULL);

    /* 5. 反复暂停/恢复：暂停立即关光并保留未曝光剩余子段，恢复后绝不重放已曝光路径 */
    reset_env();
    PrintJob_t job_pr = { .job_id = 30U, .total_segments = 1U };
    assert(PrintControl_Begin(&job_pr) == PRINT_RESULT_OK);
    PrintSegment_t long_seg = make_seg(30U, 1U, 60000, 0, 0, 30000U, 600U, 1U);
    assert(PrintControl_Submit(&long_seg) == PRINT_RESULT_OK);
    assert(PrintControl_FinishInput(30U) == PRINT_RESULT_OK);
    assert(PrintControl_Start(30U) == PRINT_RESULT_OK);

    now = 3000U;
    tick_10ms(&now, 60U); /* 走约 15 mm */
    assert(g_cur_x_mm > 10.0f && g_cur_x_mm < 30.0f && g_laser_permille > 0U);
    assert(PrintControl_Pause(30U) == PRINT_RESULT_OK);
    assert(g_laser_permille == 0U); /* 暂停命令瞬间关光 */
    tick_10ms(&now, 30U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED && g_laser_permille == 0U);
    float paused_x1 = g_cur_x_mm;
    unsigned sample_idx_after_p1 = g_sample_cnt;

    /* 第一次恢复后，所有新曝光采样点 X 坐标严格 >= paused_x1，绝不回退重烧 */
    assert(PrintControl_Resume(30U) == PRINT_RESULT_OK);
    tick_10ms(&now, 50U);
    for (unsigned k = sample_idx_after_p1; k < g_sample_cnt; k++)
    {
        if (g_samples[k].laser > 0U)
        {
            assert(g_samples[k].x_mm >= paused_x1 - 0.01f);
        }
    }

    /* 第二次暂停/恢复并打完剩余轨迹 */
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

    /* 6. 队列欠载：瞬时关光转 PAUSED 并报 PRINT_UNDERRUN，绝不自发恢复，补段后手动 Resume 完结 */
    reset_env();
    PrintJob_t job_ur = { .job_id = 40U, .total_segments = 2U };
    assert(PrintControl_Begin(&job_ur) == PRINT_RESULT_OK);
    PrintSegment_t u1 = make_seg(40U, 1U, 10000, 0, 0, 40000U, 500U, 1U);
    /* total=2, min_prefill=2，先提交 2 段中第 1 段不行 -> 测 total=18 预填充 16 段后不调 FinishInput 触发欠载 */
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
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED && st.completed_segment_id == 16U && g_laser_permille == 0U);
    assert(strstr(g_evt_log, "PRINT_UNDERRUN:JOB=41,SEG=16;") != NULL);
    /* 持续空转也不得自发恢复 */
    tick_10ms(&now, 50U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_PAUSED && g_laser_permille == 0U);
    /* 补齐最后 2 段 + FinishInput + Resume -> 完整收尾 */
    u1 = make_seg(41U, 17U, 17000, 0, 0, 40000U, 500U, 1U);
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
    /* Fault 后 Resume 必须拒绝，Tick 不得复活 */
    assert(PrintControl_Resume(50U) == PRINT_RESULT_BAD_STATE);
    tick_10ms(&now, 50U);
    PrintControl_GetStatus(&st);
    assert(st.state == PRINT_STATE_FAULT && g_laser_permille == 0U);

    /* Abort 同样立即关光并清空队列 */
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

    puts("print_control: 64-slot queue, idempotency/conflict, bounds/Z-55.5, corner dynamic PWM, laser boundary, Z-layer, pause/resume, underrun, settle & faults passed");
    return 0;
}
