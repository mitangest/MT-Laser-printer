/* 端到端测试：XYZ 一键回零串联（先 Z 向上碰撞回零，再 X -> Y 限位回零）与三轴原点防越界保护 */
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "app_config.h"
#include "app_os.h"
#include "bsp_reserved_io.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_motor.h"
#include "emm42_proto.h"
#include "motion_manager.h"

static uint32_t sim_tick = 100U;
static uint8_t  rx_ring[MOTOR_COUNT][256];
static uint16_t rx_head[MOTOR_COUNT], rx_tail[MOTOR_COUNT];

static float    phys_x = 30.0f, phys_y = 20.0f;
static uint8_t  drv_z_fail, drv_z_homing, force_x_lim_broken;
static uint16_t drv_m1_ma = 220U, drv_m2_ma = 210U;
static uint32_t drv_z_done_tick;
static int32_t  m_last_p[MOTOR_COUNT];

static char     evt_log[1024];
static unsigned urgent_cnt, laser_off_cnt;

uint32_t HAL_GetTick(void) { return sim_tick; }
void HAL_Delay(uint32_t ms) { sim_tick += ms; }

uint8_t BspReservedIO_IsXLimitTriggered(void) { return (!force_x_lim_broken && phys_x <= 0.0f) ? 1U : 0U; }
uint8_t BspReservedIO_IsYLimitTriggered(void) { return (phys_y <= 0.0f) ? 1U : 0U; }

static void push_rx(MotorId_t id, const uint8_t *d, uint16_t n)
{
    for (uint16_t i = 0U; i < n; i++)
    {
        uint16_t next = (uint16_t)((rx_head[id] + 1U) % 256U);
        assert(next != rx_tail[id]);
        rx_ring[id][rx_head[id]] = d[i];
        rx_head[id] = next;
    }
}

static void handle_tx(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if ((ch >= BSP_UART_COUNT) || (len < 3U)) return;
    MotorId_t id = (MotorId_t)ch;
    uint8_t cmd = buf[1];

    if (cmd == EMM_CMD_CLEAR_POS)
    {
        m_last_p[id] = 0;
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_POS_CTRL)
    {
        uint8_t hw_dir = buf[2];
        uint32_t pulses = ((uint32_t)buf[6] << 24) | ((uint32_t)buf[7] << 16) |
                          ((uint32_t)buf[8] << 8)  | (uint32_t)buf[9];
        int32_t sp = (hw_dir != 0U) ? (int32_t)pulses : -(int32_t)pulses;
        int32_t dp = sp - m_last_p[id];
        m_last_p[id] = sp;
        /* 从 M1/M2 反推 CoreXY 物理位移 */
        float dmm = ((float)dp / (float)MOTOR_PULSES_PER_REV) * COREXY_BELT_MM_PER_REV;
        if (id == MOTOR_1)
        {
            /* M1 = -(dx) - dy (COREXY_INVERT_X=1) */
            phys_x -= 0.5f * dmm;
            phys_y -= 0.5f * dmm;
        }
        else if (id == MOTOR_2)
        {
            /* M2 = -(dx) + dy */
            phys_x -= 0.5f * dmm;
            phys_y += 0.5f * dmm;
        }
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if ((id == MOTOR_3) && (cmd == EMM_CMD_MODIFY_ORIGIN_CFG))
    {
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if ((id == MOTOR_3) && (cmd == EMM_CMD_TRIGGER_ORIGIN))
    {
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
        drv_z_homing    = 1U;
        drv_z_done_tick = sim_tick + 200U;
    }
    else if ((id == MOTOR_3) && (cmd == EMM_CMD_READ_ORIGIN_FLAGS))
    {
        uint8_t fl = EMM_ORIGIN_FLAG_ENC_READY | EMM_ORIGIN_FLAG_CAL_READY;
        if (drv_z_fail)
        {
            fl |= EMM_ORIGIN_FLAG_FAILED;
            drv_z_homing = 0U;
        }
        else if (drv_z_homing)
        {
            if (sim_tick >= drv_z_done_tick) drv_z_homing = 0U;
            else fl |= EMM_ORIGIN_FLAG_HOMING;
        }
        uint8_t r[4] = { 0x01U, cmd, fl, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_READ_PHASE_CUR)
    {
        uint16_t ma = 180U;
        if (id == MOTOR_1) ma = (force_x_lim_broken && phys_x <= 0.0f) ? 1150U : drv_m1_ma;
        if (id == MOTOR_2) ma = (force_x_lim_broken && phys_x <= 0.0f) ? 1120U : drv_m2_ma;
        uint8_t r[5] = { 0x01U, cmd, (uint8_t)(ma >> 8), (uint8_t)(ma & 0xFFU), 0x6BU };
        push_rx(id, r, 5U);
    }
    else
    {
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
}

HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
HAL_StatusTypeDef BspUart_SendUrgent(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
HAL_StatusTypeDef BspUart_FlushTx(BspUartCh_t ch, uint32_t ms) { (void)ch; (void)ms; return HAL_OK; }
uint8_t BspUart_IsTxReady(BspUartCh_t ch) { (void)ch; return 1U; }
void BspUart_EnsureRxArmed(BspUartCh_t ch) { (void)ch; }
uint8_t BspUart_ReadByte(BspUartCh_t ch, uint8_t *out)
{
    if ((ch >= BSP_UART_COUNT) || (rx_tail[ch] == rx_head[ch])) return 0U;
    *out = rx_ring[ch][rx_tail[ch]];
    rx_tail[ch] = (uint16_t)((rx_tail[ch] + 1U) % 256U);
    return 1U;
}

static void on_evt(const char *code, const char *detail)
{
    size_t cur = strlen(evt_log);
    if (cur + 64U < sizeof(evt_log))
    {
        snprintf(evt_log + cur, sizeof(evt_log) - cur, "%s:%s;", code ? code : "", detail ? detail : "");
    }
}
static void on_urgent(void) { urgent_cnt++; }
static void on_laser_off(void) { laser_off_cnt++; }

static void step_all(uint32_t ms)
{
    for (uint32_t i = 0U; i < ms; i++)
    {
        sim_tick++;
        Emm42Motor_ProcessAllRx(sim_tick);
        Motion_SafetyTick(sim_tick);
        if ((sim_tick % 10U) == 0U)
        {
            Motion_ControlTick(sim_tick);
        }
    }
}

static void reset_all(void)
{
    sim_tick = 100U;
    memset(rx_head, 0, sizeof(rx_head));
    memset(rx_tail, 0, sizeof(rx_tail));
    memset(m_last_p, 0, sizeof(m_last_p));
    phys_x = 18.0f;
    phys_y = 12.0f;
    drv_z_fail = drv_z_homing = force_x_lim_broken = 0U;
    drv_m1_ma = 220U;
    drv_m2_ma = 210U;
    evt_log[0] = '\0';
    urgent_cnt = laser_off_cnt = 0U;
    Emm42Motor_InitAll();
    MotionHooks_t hooks = { .notify_event = on_evt, .notify_urgent = on_urgent, .laser_off = on_laser_off };
    Motion_Init(&hooks);
}

int main(void)
{
    /* 1. 一键回零校准（HOME_AXES_XYZ）：先 Z 向上碰撞回零，完成后自动衔接 X -> Y 限位回零 */
    reset_all();
    MotionCmd_t cmd = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XYZ, .from_remote = 1U };
    assert(Motion_DispatchCmd(&cmd, sim_tick) == HAL_OK);
    MotionSnapshot_t snap;
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "HOMING") == 0 && snap.z_op_mode == Z_OP_HOME);
    /* Z 回零期间 XY 绝不提前启动 */
    step_all(100U);
    assert(fabsf(phys_x - 18.0f) < 0.01f && fabsf(phys_y - 12.0f) < 0.01f);
    /* 等待 Z + X + Y 全部完成 */
    step_all(8000U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0 && snap.z_op_mode == Z_OP_IDLE);
    assert(snap.origin_valid == 1U && snap.x_homed_ok == 1U && snap.y_homed_ok == 1U && snap.z_homed_ok == 1U);
    assert(strstr(evt_log, "HOME_START:XYZ;") != NULL);
    assert(strstr(evt_log, "Z_HOME_DONE:") != NULL);
    assert(strstr(evt_log, "HOME_DONE:XYZ;") != NULL);

    /* 2. 原点防越界保护：禁止越过已校准原点（X<0 / Y<0 / Z>0） */
    evt_log[0] = '\0';
    MotionCmd_t bad_x = { .type = MOTION_CMD_GOTO_ABS, .x = -1.0f, .y = 5.0f, .rpm = 40U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&bad_x, sim_tick) == HAL_ERROR);
    assert(strstr(evt_log, "SOFT_LIMIT:X_MIN;") != NULL);

    evt_log[0] = '\0';
    MotionCmd_t bad_y = { .type = MOTION_CMD_GOTO_REL, .x = 0.0f, .y = -2.0f, .rpm = 40U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&bad_y, sim_tick) == HAL_ERROR);
    assert(strstr(evt_log, "SOFT_LIMIT:Y_MIN;") != NULL);

    evt_log[0] = '\0';
    MotionCmd_t good_xy = { .type = MOTION_CMD_GOTO_ABS, .x = 5.0f, .y = 5.0f, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&good_xy, sim_tick) == HAL_OK);
    step_all(1200U);
    Motion_GetSnapshot(&snap);
    assert(fabsf(snap.x_mm - 5.0f) < 0.1f && fabsf(snap.y_mm - 5.0f) < 0.1f);

    /* 从 (5,5) 尝试相对移动 (-8, 0) -> 目标 -3 mm 越过原点，必须拒绝 */
    evt_log[0] = '\0';
    MotionCmd_t step_past = { .type = MOTION_CMD_GOTO_REL, .x = -8.0f, .y = 0.0f, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&step_past, sim_tick) == HAL_ERROR);
    assert(strstr(evt_log, "SOFT_LIMIT:X_MIN;") != NULL);

    /* Z 在 0.0 mm 时尝试向上越界 -> 立即拦截保护 */
    evt_log[0] = '\0';
    MotionCmd_t z_up = { .type = MOTION_CMD_Z_HOLD_SET, .z_dir = Z_HOLD_UP, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&z_up, sim_tick) == HAL_OK);
    step_all(80U);
    Motion_GetSnapshot(&snap);
    assert(snap.z_mm <= 0.001f);
    assert(strstr(evt_log, "SOFT_LIMIT:Z_ORIGIN;") != NULL);

    /* 3. 清除标定后同步解除 XYZ 三轴软限位 */
    MotionCmd_t stop_z = { .type = MOTION_CMD_Z_HOLD_STOP, .from_remote = 1U };
    assert(Motion_DispatchCmd(&stop_z, sim_tick) == HAL_OK);
    step_all(20U);
    evt_log[0] = '\0';
    MotionCmd_t clr = { .type = MOTION_CMD_SET_ZERO, .param_u8 = (uint8_t)ZERO_MODE_CLEAR, .from_remote = 1U };
    assert(Motion_DispatchCmd(&clr, sim_tick) == HAL_OK);
    Motion_GetSnapshot(&snap);
    assert(snap.origin_valid == 0U && snap.x_homed_ok == 0U && snap.y_homed_ok == 0U && snap.z_homed_ok == 0U);
    assert(strstr(evt_log, "ORIGIN_CLEARED:XYZ;") != NULL);

    /* 4. 一键回零若 Z 失败则绝不启动 XY */
    reset_all();
    drv_z_fail = 1U;
    assert(Motion_DispatchCmd(&cmd, sim_tick) == HAL_OK);
    step_all(400U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0);
    assert(fabsf(phys_x - 18.0f) < 0.01f && fabsf(phys_y - 12.0f) < 0.01f);
    assert(strstr(evt_log, "HOME_FAIL:") != NULL);

    /* 5. 限位开关失效场景：回零撞框后 XY 过流保护立即关光、急停双电机并上报 HOME_FAIL + OVERCURRENT */
    reset_all();
    force_x_lim_broken = 1U;
    MotionCmd_t hxy = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XY, .from_remote = 1U };
    assert(Motion_DispatchCmd(&hxy, sim_tick) == HAL_OK);
    step_all(2500U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0);
    assert(snap.x_homed_ok == 0U && laser_off_cnt >= 1U);
    assert(strstr(evt_log, "HOME_FAIL:XY_OVERCURRENT;") != NULL);
    assert(strstr(evt_log, "OVERCURRENT:XY,MA=1150,M1=1150,M2=1120;") != NULL);

    /* 6. 手动长按期间抗屏蔽窗/短尖峰干扰，持续超阈值后立即急停关光 */
    reset_all();
    MotionCmd_t j_r = { .type = MOTION_CMD_REM_HOLD_SET, .hold_dir = COORD_HOLD_RIGHT, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&j_r, sim_tick) == HAL_OK);
    /* 启动前 200 ms 屏蔽窗内尖峰不误触 */
    drv_m1_ma = 1400U;
    step_all(140U);
    drv_m1_ma = 220U;
    step_all(120U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "JOG_R") == 0 && laser_off_cnt == 0U);
    /* 屏蔽窗后持续 150 ms >= 80 ms 过流：必须急停关光 */
    drv_m2_ma = 1050U;
    assert(Motion_DispatchCmd(&j_r, sim_tick) == HAL_OK);
    step_all(200U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0 && laser_off_cnt >= 1U);
    assert(strstr(evt_log, "OVERCURRENT:XY,MA=1050,") != NULL);

    puts("origin_guard: XYZ one-click homing (Z->X->Y), Z-fail abort, strict X/Y/Z origin protection, XY overcurrent protection & clear passed");
    return 0;
}
