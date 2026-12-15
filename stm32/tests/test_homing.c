#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "app_config.h"
#include "homing_ctrl.h"
#include "corexy_kinematics.h"
#include "bsp_reserved_io.h"
#include "bsp_uart_bus.h"

/* 虚拟物理台面：限位开关位于左上角 (phys_x <= 0.0 -> PB1 低电平触发, phys_y <= 0.0 -> PB0 低电平触发)
 * 增量速度仿真桩：收到单次长目标 0xFD 后按真实转速与曲线加减速逐 ms 推进，收到急停立即刹停 */
static CoreXYKinState_t s_kin;
static float            phys_x, phys_y;
static float            anchor_phys_x, anchor_phys_y;
static float            cmd_target_x, cmd_target_y;
static float            sim_cur_rpm;
static uint16_t         cmd_rpm;
static uint8_t          cmd_acc;
static uint8_t          sim_moving;
static uint8_t          force_x_stuck, force_y_never;
static unsigned         enable_calls, stop_calls, sync_calls, urgent_calls, move_calls;
static unsigned         move_acc220_calls;
static char             last_event_code[32];
static char             last_event_detail[32];
static uint32_t         sim_tick;
static uint32_t         enable_delay_ms;
static uint32_t         last_sync_tick, last_tx_tick;
static uint8_t          has_tx_ts;

uint32_t HAL_GetTick(void) { return sim_tick; }
void HAL_Delay(uint32_t ms) { sim_tick += ms; }
HAL_StatusTypeDef BspUart_FlushTx(BspUartCh_t ch, uint32_t ms) { (void)ch; (void)ms; return HAL_OK; }
uint8_t BspUart_IsTxReady(BspUartCh_t ch) { (void)ch; return 1U; }
void CoreXYKin_NoteTx(uint32_t now) { last_tx_tick = now; has_tx_ts = 1U; }
uint8_t CoreXYKin_HasTxTimestamp(void) { return has_tx_ts; }
uint32_t CoreXYKin_GetLastTxMs(void) { return last_tx_tick; }

uint8_t BspReservedIO_IsXLimitTriggered(void)
{
    if (force_x_stuck) return 1U;
    return (phys_x <= 0.0f) ? 1U : 0U;
}

uint8_t BspReservedIO_IsYLimitTriggered(void)
{
    if (force_y_never) return 0U;
    return (phys_y <= 0.0f) ? 1U : 0U;
}

CoreXYKinState_t *CoreXYKin_GetStateMut(void) { return &s_kin; }
const CoreXYKinState_t *CoreXYKin_GetState(void) { return &s_kin; }
uint8_t CoreXYKin_CheckCoordDispChanged(void) { return 1U; }

void CoreXYKin_SyncZeroAnchorHere(void)
{
    sync_calls++;
    last_sync_tick        = sim_tick;
    last_tx_tick          = sim_tick;
    has_tx_ts             = 1U;
    s_kin.abs_anchor_x_mm = s_kin.cur_x_mm;
    s_kin.abs_anchor_y_mm = s_kin.cur_y_mm;
    anchor_phys_x         = phys_x;
    anchor_phys_y         = phys_y;
    sim_moving            = 0U;
    sim_cur_rpm           = 0.0f;
}

HAL_StatusTypeDef CoreXYKin_MoveToAbsTargetMM(float target_x_mm, float target_y_mm,
                                              uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    (void)force_send;
    /* 严格校验：任何 0xFD 绝不可与前序 0x0A 清零帧粘包（间隔必须 >= 5 ms） */
    assert((uint32_t)(sim_tick - last_sync_tick) >= 5U);
    last_tx_tick = sim_tick;
    has_tx_ts    = 1U;
    move_calls++;
    if (acc == HOME_CURVE_ACC)
    {
        move_acc220_calls++;
    }
    cmd_target_x = anchor_phys_x + (target_x_mm - s_kin.abs_anchor_x_mm);
    cmd_target_y = anchor_phys_y + (target_y_mm - s_kin.abs_anchor_y_mm);
    cmd_rpm      = rpm;
    cmd_acc      = acc;
    sim_moving   = 1U;
    return HAL_OK;
}

HAL_StatusTypeDef CoreXYKin_MoveToAbsCurrentMM(uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    return CoreXYKin_MoveToAbsTargetMM(s_kin.cur_x_mm, s_kin.cur_y_mm, rpm, acc, force_send);
}

void CoreXYKin_SetSkewBypass(uint8_t bypass)
{
    s_kin.skew_bypass = (bypass != 0U) ? 1U : 0U;
}

static void on_enable(void)
{
    enable_calls++;
    if (enable_delay_ms > 0U)
    {
        HAL_Delay(enable_delay_ms);
    }
}
static void on_stop(void)
{
    stop_calls++;
    sim_moving   = 0U;
    sim_cur_rpm  = 0.0f;
    cmd_target_x = phys_x;
    cmd_target_y = phys_y;
}
static void on_urgent(void) { urgent_calls++; }
static void on_rpm(uint16_t rpm) { (void)rpm; }
static void on_event(const char *code, const char *detail)
{
    snprintf(last_event_code, sizeof(last_event_code), "%s", code ? code : "");
    snprintf(last_event_detail, sizeof(last_event_detail), "%s", detail ? detail : "");
}

static void sim_phys_tick_1ms(void)
{
    if (sim_moving == 0U)
    {
        return;
    }
    float rx   = cmd_target_x - phys_x;
    float ry   = cmd_target_y - phys_y;
    float dist = sqrtf(rx * rx + ry * ry);
    if (dist < 1e-4f)
    {
        phys_x      = cmd_target_x;
        phys_y      = cmd_target_y;
        sim_moving  = 0U;
        sim_cur_rpm = 0.0f;
        return;
    }

    if (cmd_acc == 0U)
    {
        sim_cur_rpm = (float)cmd_rpm;
    }
    else
    {
        float accel_rpm_ms = 1.0f / ((float)(256U - (uint32_t)cmd_acc) * 0.05f);
        float v_mm_ms      = (sim_cur_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
        float t_stop_ms    = sim_cur_rpm / accel_rpm_ms;
        float d_stop_mm    = 0.5f * v_mm_ms * t_stop_ms;
        if ((dist <= d_stop_mm) && (sim_cur_rpm > accel_rpm_ms))
        {
            sim_cur_rpm -= accel_rpm_ms;
            if (sim_cur_rpm < 2.0f) sim_cur_rpm = 2.0f;
        }
        else if (sim_cur_rpm < (float)cmd_rpm)
        {
            sim_cur_rpm += accel_rpm_ms;
            if (sim_cur_rpm > (float)cmd_rpm) sim_cur_rpm = (float)cmd_rpm;
        }
        else
        {
            sim_cur_rpm = (float)cmd_rpm;
        }
    }

    float step_mm = (sim_cur_rpm * COREXY_BELT_MM_PER_REV) / 60000.0f;
    if (step_mm >= dist)
    {
        phys_x      = cmd_target_x;
        phys_y      = cmd_target_y;
        sim_moving  = 0U;
        sim_cur_rpm = 0.0f;
    }
    else
    {
        phys_x += (rx / dist) * step_mm;
        phys_y += (ry / dist) * step_mm;
    }
}

static void step_sim(uint32_t total_ms)
{
    for (uint32_t i = 0U; i < total_ms; i++)
    {
        sim_tick++;
        sim_phys_tick_1ms();
        Homing_SafetyTick(sim_tick);
        if ((sim_tick % 10U) == 0U)
        {
            Homing_Update(sim_tick);
        }
    }
}

static void reset_sim(float x, float y)
{
    memset(&s_kin, 0, sizeof(s_kin));
    s_kin.cur_x_mm        = x;
    s_kin.cur_y_mm        = y;
    s_kin.abs_anchor_x_mm = x;
    s_kin.abs_anchor_y_mm = y;
    phys_x                = x;
    phys_y                = y;
    anchor_phys_x         = x;
    anchor_phys_y         = y;
    cmd_target_x          = x;
    cmd_target_y          = y;
    sim_cur_rpm           = 0.0f;
    cmd_rpm               = 0U;
    cmd_acc               = 0U;
    sim_moving            = 0U;
    force_x_stuck         = 0U;
    force_y_never         = 0U;
    enable_calls = stop_calls = sync_calls = urgent_calls = move_calls = move_acc220_calls = 0U;
    last_event_code[0]   = '\0';
    last_event_detail[0] = '\0';
    sim_tick             = 0U;
    enable_delay_ms      = 0U;
    last_sync_tick       = 0U;
    last_tx_tick         = 0U;
    has_tx_ts            = 0U;
    HomingHooks_t hooks  = {
        .ensure_enabled_anchored = on_enable,
        .force_reenable_xy       = on_enable,
        .stop_xy_motors          = on_stop,
        .snapshot_xy_pos_ack     = NULL,
        .check_xy_pos_ack        = NULL,
        .notify_event            = on_event,
        .notify_urgent           = on_urgent,
        .update_rt_rpm           = on_rpm
    };
    Homing_Init(&hooks);
}

int main(void)
{
    /* 1. 正常双段 XY 自动回零：从 (45, 30) 顺序完成 X 与 Y 回零并脱离开关 1.5 mm */
    reset_sim(45.0f, 30.0f);
    assert(Homing_Start(HOME_AXES_XY, sim_tick) == HAL_OK);
    assert(Homing_IsActive() == 1U);
    assert(Homing_Start(HOME_AXES_XY, sim_tick) == HAL_BUSY);
    step_sim(8000U);
    assert(Homing_IsActive() == 0U);
    assert(strcmp(last_event_code, "HOME_DONE") == 0 && strcmp(last_event_detail, "XY") == 0);
    assert(s_kin.x_homed_ok == 1U && s_kin.y_homed_ok == 1U && s_kin.origin_valid == 1U);
    assert(fabsf(s_kin.cur_x_mm) < 0.001f && fabsf(s_kin.cur_y_mm) < 0.001f);
    assert(phys_x >= 1.35f && phys_x <= 1.85f);
    assert(phys_y >= 1.35f && phys_y <= 1.85f);
    assert(Homing_IsXLimitTriggered() == 0U && Homing_IsYLimitTriggered() == 0U);
    /* 验证每阶段仅下发单次连续 0xFD（2 轴 x 4 阶段 = 8 次）且均采用 acc=220 曲线加减速 */
    assert(move_calls == 8U && move_acc220_calls == 8U);

    /* 2. 启动时 X 开关已压下 (-1.0 mm)：跳过快寻零直接退离再慢速精准二次触发 */
    reset_sim(-1.0f, 15.0f);
    assert(Homing_IsXLimitTriggered() == 1U);
    assert(Homing_Start(HOME_AXES_X, sim_tick) == HAL_OK);
    step_sim(4000U);
    assert(Homing_IsActive() == 0U);
    assert(strcmp(last_event_code, "HOME_DONE") == 0 && strcmp(last_event_detail, "X") == 0);
    assert(s_kin.x_homed_ok == 1U && s_kin.y_homed_ok == 0U && s_kin.origin_valid == 0U);
    assert(phys_x >= 1.35f && Homing_IsXLimitTriggered() == 0U);
    /* 跳过 FAST_SEEK，仅 BACKOFF + SLOW_SEEK + PULLOFF 共 3 次单次 0xFD */
    assert(move_calls == 3U && move_acc220_calls == 3U);

    /* 3. X 限位卡死/短接保护：退离 15 mm 仍未释放立即报错停机 */
    reset_sim(10.0f, 10.0f);
    force_x_stuck = 1U;
    step_sim(10U);
    assert(Homing_Start(HOME_AXES_X, sim_tick) == HAL_OK);
    step_sim(3000U);
    assert(Homing_IsActive() == 0U);
    assert(strcmp(last_event_code, "HOME_FAIL") == 0 && strcmp(last_event_detail, "X_STUCK") == 0);
    assert(s_kin.x_homed_ok == 0U);

    /* 4. Y 限位缺失/断线行程保护：超过 220 mm 未触发报错停机 */
    reset_sim(10.0f, 50.0f);
    force_y_never = 1U;
    assert(Homing_Start(HOME_AXES_Y, sim_tick) == HAL_OK);
    step_sim(12000U);
    assert(Homing_IsActive() == 0U);
    assert(strcmp(last_event_code, "HOME_FAIL") == 0 && strcmp(last_event_detail, "Y_NOT_FOUND") == 0);
    assert(s_kin.y_homed_ok == 0U);

    /* 5. 回零途中急停/停止中止：不错误标记为已回零 */
    reset_sim(80.0f, 60.0f);
    assert(Homing_Start(HOME_AXES_XY, sim_tick) == HAL_OK);
    step_sim(300U);
    assert(Homing_IsActive() == 1U);
    Homing_Abort(1U, "ESTOP");
    assert(Homing_IsActive() == 0U);
    assert(strcmp(last_event_code, "HOME_ABORT") == 0 && strcmp(last_event_detail, "ESTOP") == 0);
    assert(s_kin.x_homed_ok == 0U && s_kin.y_homed_ok == 0U && s_kin.origin_valid == 0U);

    /* 6. 复现上电首次回零使能阻塞 19 ms：确保 0x0A 清零后仍有 >= 8 ms 纯空闲间隙才发 0xFD，严禁粘包 */
    reset_sim(35.0f, 20.0f);
    sim_tick        = 1000U;
    enable_delay_ms = 19U; /* 使能后 sim_tick=1019，仅 1 ms 后即到下一个 10 ms 节拍 1020 */
    assert(Homing_Start(HOME_AXES_XY, sim_tick) == HAL_OK);
    step_sim(8000U);
    assert(Homing_IsActive() == 0U);
    assert(strcmp(last_event_code, "HOME_DONE") == 0 && strcmp(last_event_detail, "XY") == 0);
    assert(move_calls == 8U);

    puts("homing: 2-stage CoreXY XY homing, pre-pressed backoff, boot-enable gap guard, stuck/missing switch guards & abort passed");
    return 0;
}
