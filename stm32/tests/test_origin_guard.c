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

typedef struct
{
    double   pos_p;
    int32_t  target_p;
    uint16_t target_rpm;
    uint8_t  acc;
    double   cur_rpm;
    uint8_t  moving;
} SimMotor_t;

static SimMotor_t sim_m[MOTOR_COUNT];

/* 记录 0xFD / 0x27 时间戳与参数，用于验证 0 丢拍、>=4ms 帧间空闲、无超速与软启动 */
#define MAX_TX_LOG 512U
typedef struct
{
    uint32_t tick;
    uint8_t  cmd;
    uint16_t rpm;
    uint8_t  acc;
    int32_t  target_p;
} TxLogEntry_t;

static TxLogEntry_t tx_log[MOTOR_COUNT][MAX_TX_LOG];
static unsigned     tx_log_cnt[MOTOR_COUNT];

static char     evt_log[1024];
static unsigned urgent_cnt, laser_off_cnt;
static uint16_t sim_laser_permille;
static uint8_t  sim_fan_en;
static unsigned m3_cnt_9c, m3_cnt_fe, m3_cnt_0a;
static uint32_t m3_last_9c_tick, m3_last_fe_tick;
static uint32_t last_0a_tick[MOTOR_COUNT];
static uint32_t last_f3_tick[MOTOR_COUNT];
static uint8_t  enforce_strict_xy_uart_gap;
static uint8_t  m1_reject_fd_cnt;
static uint8_t  m1_drop_fd_cnt;
static uint8_t  m1_always_drop_fd;
static uint32_t drv_pid_kp[MOTOR_COUNT] = { 62000UL, 62000UL, 62000UL };
static uint32_t drv_pid_ki[MOTOR_COUNT] = { 100UL, 100UL, 100UL };
static uint32_t drv_pid_kd[MOTOR_COUNT] = { 62000UL, 62000UL, 62000UL };
static uint8_t  drv_fw_ver[MOTOR_COUNT] = { 0x7DU, 0x7DU, 0x7DU };
static uint8_t  drv_hw_ver[MOTOR_COUNT] = { 0x6FU, 0x6FU, 0x6FU };
static uint8_t  drv_pul_mode[MOTOR_COUNT] = { 2U, 2U, 2U };
static uint16_t drv_mstep[MOTOR_COUNT] = { 64U, 64U, 64U };
static uint8_t  drv_mstep_interp[MOTOR_COUNT] = { 1U, 1U, 1U };
static uint16_t drv_open_ma[MOTOR_COUNT] = { 1000U, 1000U, 1000U };
static uint16_t drv_limit_ma[MOTOR_COUNT] = { 2000U, 2000U, 2000U };
static uint16_t drv_pos_win[MOTOR_COUNT] = { 8U, 8U, 8U };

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

static void record_tx(MotorId_t id, uint8_t cmd, uint16_t rpm, uint8_t acc, int32_t target_p)
{
    if ((id < MOTOR_COUNT) && (tx_log_cnt[id] < MAX_TX_LOG))
    {
        TxLogEntry_t *e = &tx_log[id][tx_log_cnt[id]++];
        e->tick     = sim_tick;
        e->cmd      = cmd;
        e->rpm      = rpm;
        e->acc      = acc;
        e->target_p = target_p;
    }
}

static void handle_tx(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if ((ch >= BSP_UART_COUNT) || (len < 3U)) return;
    MotorId_t id = (MotorId_t)ch;
    uint8_t cmd = buf[1];

    if (cmd == EMM_CMD_CLEAR_POS)
    {
        if (id == MOTOR_3) m3_cnt_0a++;
        last_0a_tick[id]     = sim_tick;
        sim_m[id].pos_p      = 0.0;
        sim_m[id].target_p   = 0;
        sim_m[id].cur_rpm    = 0.0;
        sim_m[id].moving     = 0U;
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_ENABLE_CTRL)
    {
        last_f3_tick[id] = sim_tick;
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_INTERRUPT_ORIGIN)
    {
        if (id == MOTOR_3)
        {
            m3_cnt_9c++;
            m3_last_9c_tick = sim_tick;
            drv_z_homing    = 0U;
        }
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_STOP_NOW)
    {
        if (id == MOTOR_3)
        {
            m3_cnt_fe++;
            m3_last_fe_tick = sim_tick;
        }
        sim_m[id].target_p = (int32_t)llround(sim_m[id].pos_p);
        sim_m[id].cur_rpm  = 0.0;
        sim_m[id].moving   = 0U;
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_POS_CTRL)
    {
        if ((enforce_strict_xy_uart_gap != 0U) && ((id == MOTOR_1) || (id == MOTOR_2)))
        {
            /* 模拟真实 Emm42 V5.0 串口帧间空闲要求：0xFD 距 0x0A < 5 ms 或距 0xF3 < 15 ms 视作粘包/未就绪直接丢弃！ */
            if (((last_0a_tick[id] != 0U) && ((uint32_t)(sim_tick - last_0a_tick[id]) < 5U)) ||
                ((last_f3_tick[id] != 0U) && ((uint32_t)(sim_tick - last_f3_tick[id]) < 15U)))
            {
                uint8_t err_r[4] = { 0x01U, EMM_CMD_ERROR_REPLY, EMM_STATUS_BAD_FORMAT, 0x6BU };
                push_rx(id, err_r, 4U);
                return;
            }
        }
        if (id == MOTOR_1)
        {
            if (m1_always_drop_fd != 0U)
            {
                return; /* 模拟 M1 断电/断线完全无应答 */
            }
            if (m1_reject_fd_cnt > 0U)
            {
                m1_reject_fd_cnt--;
                uint8_t rej_r[4] = { 0x01U, cmd, EMM_STATUS_COND_NOT_MET, 0x6BU };
                push_rx(id, rej_r, 4U);
                return;
            }
            if (m1_drop_fd_cnt > 0U)
            {
                m1_drop_fd_cnt--;
                return; /* 模拟单帧丢失无应答 */
            }
        }
        uint8_t  hw_dir = buf[2];
        uint16_t rpm    = (uint16_t)(((uint16_t)buf[3] << 8) | (uint16_t)buf[4]);
        uint8_t  acc    = buf[5];
        uint32_t pulses = ((uint32_t)buf[6] << 24) | ((uint32_t)buf[7] << 16) |
                          ((uint32_t)buf[8] << 8)  | (uint32_t)buf[9];
        uint8_t  is_abs = buf[10];
        int32_t sp;
        if (id == MOTOR_3)
        {
            sp = (hw_dir == 0U) ? (int32_t)pulses : -(int32_t)pulses;
        }
        else
        {
            sp = (hw_dir != 0U) ? (int32_t)pulses : -(int32_t)pulses;
        }
        int32_t tp = (is_abs != 0U) ? sp : ((int32_t)llround(sim_m[id].pos_p) + sp);
        sim_m[id].target_p   = tp;
        sim_m[id].target_rpm = rpm;
        sim_m[id].acc        = acc;
        sim_m[id].moving     = 1U;
        record_tx(id, cmd, rpm, acc, tp);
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
    else if (cmd == EMM_CMD_READ_PID)
    {
        uint32_t kp = drv_pid_kp[id], ki = drv_pid_ki[id], kd = drv_pid_kd[id];
        uint8_t r[15] = {
            0x01U, cmd,
            (uint8_t)(kp >> 24), (uint8_t)(kp >> 16), (uint8_t)(kp >> 8), (uint8_t)(kp & 0xFFU),
            (uint8_t)(ki >> 24), (uint8_t)(ki >> 16), (uint8_t)(ki >> 8), (uint8_t)(ki & 0xFFU),
            (uint8_t)(kd >> 24), (uint8_t)(kd >> 16), (uint8_t)(kd >> 8), (uint8_t)(kd & 0xFFU),
            0x6BU
        };
        push_rx(id, r, 15U);
    }
    else if ((cmd == EMM_CMD_MODIFY_PID) && (len == 17U) && (buf[2] == 0xC3U))
    {
        drv_pid_kp[id] = ((uint32_t)buf[4] << 24) | ((uint32_t)buf[5] << 16) | ((uint32_t)buf[6] << 8) | buf[7];
        drv_pid_ki[id] = ((uint32_t)buf[8] << 24) | ((uint32_t)buf[9] << 16) | ((uint32_t)buf[10] << 8) | buf[11];
        drv_pid_kd[id] = ((uint32_t)buf[12] << 24) | ((uint32_t)buf[13] << 16) | ((uint32_t)buf[14] << 8) | buf[15];
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_READ_CONFIG)
    {
        uint8_t r[EMM_CONFIG_RESP_LEN];
        memset(r, 0, sizeof(r));
        r[0]  = 0x01U;
        r[1]  = EMM_CMD_READ_CONFIG;
        r[2]  = EMM_CONFIG_RESP_LEN;
        r[3]  = EMM_CONFIG_PARAM_COUNT;
        r[4]  = 25U; /* 1.8° 步进电机 */
        r[5]  = drv_pul_mode[id];
        r[9]  = (drv_mstep[id] == 256U) ? 0U : (uint8_t)drv_mstep[id];
        r[10] = drv_mstep_interp[id];
        r[12] = (uint8_t)(drv_open_ma[id] >> 8);
        r[13] = (uint8_t)(drv_open_ma[id] & 0xFFU);
        r[14] = (uint8_t)(drv_limit_ma[id] >> 8);
        r[15] = (uint8_t)(drv_limit_ma[id] & 0xFFU);
        r[30] = (uint8_t)(drv_pos_win[id] >> 8);
        r[31] = (uint8_t)(drv_pos_win[id] & 0xFFU);
        r[32] = 0x6BU;
        push_rx(id, r, EMM_CONFIG_RESP_LEN);
    }
    else if (cmd == EMM_CMD_READ_VERSION)
    {
        uint8_t r[EMM_VERSION_RESP_LEN] = { 0x01U, EMM_CMD_READ_VERSION, drv_fw_ver[id], drv_hw_ver[id], 0x6BU };
        push_rx(id, r, EMM_VERSION_RESP_LEN);
    }
    else if ((cmd == EMM_CMD_MODIFY_MICROSTEP) && (len == 6U) && (buf[2] == 0x8AU))
    {
        drv_mstep[id] = (buf[4] == 0U) ? 256U : (uint16_t)buf[4];
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if ((cmd == EMM_CMD_SWITCH_LOOP_MODE) && (len == 6U) && (buf[2] == 0x69U))
    {
        drv_pul_mode[id] = buf[4];
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if ((cmd == EMM_CMD_MODIFY_OPEN_CUR) && (len == 7U) && (buf[2] == 0x33U))
    {
        drv_open_ma[id] = (uint16_t)(((uint16_t)buf[4] << 8) | (uint16_t)buf[5]);
        uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
        push_rx(id, r, 4U);
    }
    else if (cmd == EMM_CMD_READ_PHASE_CUR)
    {
        record_tx(id, cmd, 0U, 0U, 0);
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

static void sim_motors_tick_1ms(void)
{
    for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
    {
        SimMotor_t *m = &sim_m[i];
        if (m->moving == 0U) continue;
        double rem = (double)m->target_p - m->pos_p;
        if (fabs(rem) < 0.5)
        {
            m->pos_p   = (double)m->target_p;
            m->cur_rpm = 0.0;
            m->moving  = 0U;
            continue;
        }
        if (m->acc == 0U)
        {
            m->cur_rpm = (double)m->target_rpm;
        }
        else
        {
            double accel_rpm_ms = 1.0 / ((double)(256U - (uint32_t)m->acc) * 0.05);
            double v_p_ms       = (m->cur_rpm * (double)MOTOR_PULSES_PER_REV) / 60000.0;
            double t_stop_ms    = m->cur_rpm / accel_rpm_ms;
            double d_stop_p     = 0.5 * v_p_ms * t_stop_ms;
            if ((fabs(rem) <= d_stop_p) && (m->cur_rpm > accel_rpm_ms))
            {
                m->cur_rpm -= accel_rpm_ms;
                if (m->cur_rpm < 2.0) m->cur_rpm = 2.0;
            }
            else if (m->cur_rpm < (double)m->target_rpm)
            {
                m->cur_rpm += accel_rpm_ms;
                if (m->cur_rpm > (double)m->target_rpm) m->cur_rpm = (double)m->target_rpm;
            }
            else
            {
                m->cur_rpm = (double)m->target_rpm;
            }
        }
        double step_p = (m->cur_rpm * (double)MOTOR_PULSES_PER_REV) / 60000.0;
        if (step_p >= fabs(rem))
        {
            step_p     = fabs(rem);
            m->moving  = 0U;
            m->cur_rpm = 0.0;
        }
        double dp = (rem > 0.0) ? step_p : -step_p;
        m->pos_p += dp;
        float dmm = (float)((dp / (double)MOTOR_PULSES_PER_REV) * (double)COREXY_BELT_MM_PER_REV);
        if (i == (uint8_t)MOTOR_1)
        {
            phys_x -= 0.5f * dmm;
            phys_y -= 0.5f * dmm;
        }
        else if (i == (uint8_t)MOTOR_2)
        {
            phys_x -= 0.5f * dmm;
            phys_y += 0.5f * dmm;
        }
    }
}

HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
HAL_StatusTypeDef BspUart_SendUrgent(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
HAL_StatusTypeDef BspUart_EnqueueOnly(BspUartCh_t ch, const uint8_t *buf, uint16_t len) { handle_tx(ch, buf, len); return HAL_OK; }
void BspUart_KickDualTx(BspUartCh_t ch1, BspUartCh_t ch2) { (void)ch1; (void)ch2; }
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
static void on_laser_off(void) { sim_laser_permille = 0U; laser_off_cnt++; }
static void on_set_laser(uint16_t permille) { sim_laser_permille = permille; if (permille == 0U) laser_off_cnt++; }
HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille) { on_set_laser(permille); return HAL_OK; }
static void on_set_fan(uint8_t enabled) { sim_fan_en = enabled; }

static void step_all(uint32_t ms)
{
    for (uint32_t i = 0U; i < ms; i++)
    {
        sim_tick++;
        sim_motors_tick_1ms();
        Emm42Motor_ProcessAllRx(sim_tick);
        Motion_SafetyTick(sim_tick);
        if ((sim_tick % 10U) == 0U)
        {
            Motion_ControlTick(sim_tick);
        }
    }
}

static void clear_tx_log(void)
{
    memset(tx_log, 0, sizeof(tx_log));
    memset(tx_log_cnt, 0, sizeof(tx_log_cnt));
}

static void assert_min_fd_27_gap(MotorId_t id, uint32_t min_gap_ms)
{
    for (unsigned i = 0U; i < tx_log_cnt[id]; i++)
    {
        if (tx_log[id][i].cmd != EMM_CMD_READ_PHASE_CUR) continue;
        for (unsigned j = 0U; j < tx_log_cnt[id]; j++)
        {
            if (tx_log[id][j].cmd != EMM_CMD_POS_CTRL) continue;
            uint32_t diff = (tx_log[id][i].tick >= tx_log[id][j].tick)
                                ? (tx_log[id][i].tick - tx_log[id][j].tick)
                                : (tx_log[id][j].tick - tx_log[id][i].tick);
            assert(diff >= min_gap_ms);
        }
    }
}

static void reset_all(void)
{
    sim_tick = 100U;
    memset(rx_head, 0, sizeof(rx_head));
    memset(rx_tail, 0, sizeof(rx_tail));
    memset(sim_m, 0, sizeof(sim_m));
    clear_tx_log();
    phys_x = 18.0f;
    phys_y = 12.0f;
    drv_z_fail = drv_z_homing = force_x_lim_broken = 0U;
    drv_m1_ma = 220U;
    drv_m2_ma = 210U;
    evt_log[0] = '\0';
    urgent_cnt = laser_off_cnt = 0U;
    sim_laser_permille = 0U;
    sim_fan_en = 0U;
    m3_cnt_9c = m3_cnt_fe = m3_cnt_0a = 0U;
    m3_last_9c_tick = m3_last_fe_tick = 0U;
    memset(last_0a_tick, 0, sizeof(last_0a_tick));
    memset(last_f3_tick, 0, sizeof(last_f3_tick));
    enforce_strict_xy_uart_gap = 0U;
    m1_reject_fd_cnt = m1_drop_fd_cnt = m1_always_drop_fd = 0U;
    Emm42Motor_InitAll();
    MotionHooks_t hooks = {
        .notify_event  = on_evt,
        .notify_urgent = on_urgent,
        .laser_off     = on_laser_off,
        .set_laser     = on_set_laser,
        .set_fan       = on_set_fan
    };
    Motion_Init(&hooks);
    urgent_cnt = laser_off_cnt = 0U;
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
    /* 等待 Z(2 轮轻触确认 + 停靠 -1.0 mm) + X + Y 全部完成 */
    step_all(10000U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0 && snap.z_op_mode == Z_OP_IDLE);
    assert(snap.origin_valid == 1U && snap.x_homed_ok == 1U && snap.y_homed_ok == 1U && snap.z_homed_ok == 1U);
    assert(fabsf(snap.z_mm - (-1.0f)) < 0.05f);
    assert(strstr(evt_log, "HOME_START:XYZ;") != NULL);
    assert(strstr(evt_log, "Z_HOME_DONE:") != NULL && strstr(evt_log, "N=2") != NULL);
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

    /* Z 从回零停靠位 -1.0 mm 持续按住向上移动（每 100 ms 续保远程长按）-> 到达 0.0 mm 原点立即拦截保护 */
    evt_log[0] = '\0';
    MotionCmd_t z_up = { .type = MOTION_CMD_Z_HOLD_SET, .z_dir = Z_HOLD_UP, .rpm = 60U, .from_remote = 1U };
    for (uint32_t k = 0U; k < 20U && strstr(evt_log, "SOFT_LIMIT:Z_ORIGIN;") == NULL; ++k) {
        assert(Motion_DispatchCmd(&z_up, sim_tick) == HAL_OK);
        step_all(100U);
    }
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

    /* 7. 手动长按平滑性全面验收：0x27 中点轮询 0 丢拍、>=4ms 帧间隔、无 1.12x+2 超速、软启动、
     *    25 ms 前瞻、松手零回抽零漂移收口、HOLD 续租去噪与已校准原点防越界 */
    reset_all();
    /* 先完成 XY 回零建立校准原点 (0,0) */
    MotionCmd_t hxy2 = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XY, .from_remote = 1U };
    assert(Motion_DispatchCmd(&hxy2, sim_tick) == HAL_OK);
    step_all(6500U);
    Motion_GetSnapshot(&snap);
    assert(snap.origin_valid == 1U && fabsf(snap.x_mm) < 0.01f);
    /* 验证回零全过程 0x27 与 0xFD 间隔 >= 4 ms，且仅下发每阶段单次 0xFD（M1/M2 各 8 帧） */
    assert_min_fd_27_gap(MOTOR_1, 4U);
    assert_min_fd_27_gap(MOTOR_2, 4U);
    {
        unsigned m1_fd = 0U, m1_27 = 0U;
        for (unsigned i = 0U; i < tx_log_cnt[MOTOR_1]; i++)
        {
            if (tx_log[MOTOR_1][i].cmd == EMM_CMD_POS_CTRL)
            {
                assert(tx_log[MOTOR_1][i].acc == HOME_CURVE_ACC);
                m1_fd++;
            }
            else if (tx_log[MOTOR_1][i].cmd == EMM_CMD_READ_PHASE_CUR)
            {
                m1_27++;
            }
        }
        assert(m1_fd == 8U && m1_27 >= 20U);
    }

    /* 手动长按向右 60 RPM 持续 320 ms，中途续租 HOLD 两次 */
    clear_tx_log();
    float origin_phys_x = phys_x;
    MotionCmd_t hold_r = { .type = MOTION_CMD_REM_HOLD_SET, .hold_dir = COORD_HOLD_RIGHT, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&hold_r, sim_tick) == HAL_OK);
    step_all(130U);
    unsigned urg_before_renew = urgent_cnt;
    assert(Motion_DispatchCmd(&hold_r, sim_tick) == HAL_OK); /* 纯同方向同转速续租 */
    assert(urgent_cnt == urg_before_renew);                  /* 续租不触发紧急遥测 */
    step_all(130U);
    assert(Motion_DispatchCmd(&hold_r, sim_tick) == HAL_OK);
    assert(urgent_cnt == urg_before_renew);
    step_all(60U);

    /* 在运动过程中确认前瞻目标领先当前规划坐标 */
    Motion_GetSnapshot(&snap);
    {
        const CoreXYKinState_t *kin = CoreXYKin_GetState();
        float hw_target_x = -((float)kin->last_cmd_abs_p[MOTOR_1] / (float)MOTOR_PULSES_PER_REV) * COREXY_BELT_MM_PER_REV;
        assert(hw_target_x > snap.x_mm + 0.5f);
    }

    /* 检查 0xFD 序列：每 10 ms 必有 1 帧（0 丢拍）、软启动 12->60 RPM 且无 1.12x+2 超速、0x27 >= 4 ms 隔离 */
    {
        unsigned fd_cnt = 0U, cur_cnt = 0U;
        uint32_t prev_fd_tick = 0U;
        uint16_t prev_rpm = 0U;
        uint16_t max_rpm_seen = 0U;
        for (unsigned i = 0U; i < tx_log_cnt[MOTOR_1]; i++)
        {
            TxLogEntry_t *e = &tx_log[MOTOR_1][i];
            if (e->cmd == EMM_CMD_POS_CTRL)
            {
                if (fd_cnt == 0U)
                {
                    assert(e->rpm == 12U); /* 软启动首拍 12 RPM */
                }
                else
                {
                    assert((e->tick - prev_fd_tick) == 10U); /* 严格每 10 ms 0 丢拍 */
                    assert(e->rpm >= prev_rpm);              /* 软启动单调上升 */
                }
                if (e->rpm > max_rpm_seen) max_rpm_seen = e->rpm;
                prev_rpm     = e->rpm;
                prev_fd_tick = e->tick;
                fd_cnt++;
            }
            else if (e->cmd == EMM_CMD_READ_PHASE_CUR)
            {
                cur_cnt++;
            }
        }
        assert(fd_cnt >= 25U);
        assert(cur_cnt >= 6U);           /* 运动期间 25 Hz 0x27 正常轮询 */
        assert(max_rpm_seen == 60U);     /* 精确 60 RPM，绝无 1.12x+2 (69 RPM) 超速 */
        assert_min_fd_27_gap(MOTOR_1, 4U);
        assert_min_fd_27_gap(MOTOR_2, 4U);
    }

    /* 松手平滑收口：验证无回抽、软件坐标与硬件目标脉冲完全一致 */
    float phys_x_at_release = phys_x;
    MotionCmd_t hold_stop = { .type = MOTION_CMD_REM_HOLD_STOP, .from_remote = 1U };
    assert(Motion_DispatchCmd(&hold_stop, sim_tick) == HAL_OK);
    float min_phys_x_after_rel = phys_x_at_release;
    for (unsigned k = 0U; k < 100U; k++)
    {
        step_all(1U);
        if (phys_x < min_phys_x_after_rel) min_phys_x_after_rel = phys_x;
    }
    assert(min_phys_x_after_rel >= phys_x_at_release - 0.001f); /* 零回抽 */
    Motion_GetSnapshot(&snap);
    {
        const CoreXYKinState_t *kin = CoreXYKin_GetState();
        int32_t exp_p1 = CoreXYKin_RoundToInt32(((-snap.x_mm - snap.y_mm) / COREXY_BELT_MM_PER_REV) * (float)MOTOR_PULSES_PER_REV);
        int32_t exp_p2 = CoreXYKin_RoundToInt32(((-snap.x_mm + snap.y_mm) / COREXY_BELT_MM_PER_REV) * (float)MOTOR_PULSES_PER_REV);
        assert(kin->last_cmd_abs_p[MOTOR_1] == exp_p1);
        assert(kin->last_cmd_abs_p[MOTOR_2] == exp_p2);
        assert(fabsf((phys_x - origin_phys_x) - snap.x_mm) < 0.05f); /* 零坐标漂移 */
    }
    assert_min_fd_27_gap(MOTOR_1, 4U);

    /* 反向长按向左返回原点：验证前瞻目标与最终坐标绝不越过已校准原点 X=0.0 mm */
    clear_tx_log();
    evt_log[0] = '\0';
    MotionCmd_t hold_l = { .type = MOTION_CMD_REM_HOLD_SET, .hold_dir = COORD_HOLD_LEFT, .rpm = 60U, .from_remote = 1U };
    for (unsigned k = 0U; k < 15U; k++)
    {
        assert(Motion_DispatchCmd(&hold_l, sim_tick) == HAL_OK);
        step_all(120U);
    }
    Motion_GetSnapshot(&snap);
    assert(snap.x_mm >= -0.001f && snap.x_mm <= 0.01f);
    assert(strstr(evt_log, "SOFT_LIMIT:X_MIN;") != NULL);
    /* 验证所有下发的 M1 脉冲目标均未越过 0.0 mm（COREXY_INVERT_X=1 -> X>=0 对应 target_p <= 0） */
    for (unsigned i = 0U; i < tx_log_cnt[MOTOR_1]; i++)
    {
        if (tx_log[MOTOR_1][i].cmd == EMM_CMD_POS_CTRL)
        {
            assert(tx_log[MOTOR_1][i].target_p <= 0);
        }
    }

    /* 8. GOTO S 曲线前瞻平滑性验证：单调前进零回抽、0x27 >= 4 ms 隔离、精确到达目标 */
    MotionCmd_t stop_l = { .type = MOTION_CMD_REM_HOLD_STOP, .from_remote = 1U };
    assert(Motion_DispatchCmd(&stop_l, sim_tick) == HAL_OK);
    step_all(40U);
    clear_tx_log();
    float goto_start_phys_x = phys_x;
    MotionCmd_t g_far = { .type = MOTION_CMD_GOTO_ABS, .x = 24.0f, .y = 12.0f, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&g_far, sim_tick) == HAL_OK);
    float prev_px = phys_x;
    for (unsigned k = 0U; k < 2000U; k++)
    {
        step_all(1U);
        assert(phys_x >= prev_px - 0.001f); /* 全程单调前进，末段绝不回抽 */
        prev_px = phys_x;
    }
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0);
    assert(fabsf(snap.x_mm - 24.0f) < 0.05f && fabsf(snap.y_mm - 12.0f) < 0.05f);
    assert(fabsf((phys_x - goto_start_phys_x) - 24.0f) < 0.08f);
    assert_min_fd_27_gap(MOTOR_1, 4U);
    assert_min_fd_27_gap(MOTOR_2, 4U);

    /* 9. 显式 MOTION_CMD_STOP_ALL（STOP）硬件强停兜底：即使 Z 轴软件空闲，也能立即刹停孤儿运动并重锚定 */
    sim_m[MOTOR_3].moving   = 1U;
    sim_m[MOTOR_3].target_p = 80000;
    unsigned prev_m3_9c = m3_cnt_9c;
    unsigned prev_m3_fe = m3_cnt_fe;
    unsigned prev_m3_0a = m3_cnt_0a;
    MotionCmd_t stop_all = { .type = MOTION_CMD_STOP_ALL, .from_remote = 1U };
    assert(Motion_DispatchCmd(&stop_all, sim_tick) == HAL_OK);
    assert(m3_cnt_9c == prev_m3_9c + 1U);
    assert(m3_cnt_fe == prev_m3_fe + 1U);
    assert((m3_last_fe_tick - m3_last_9c_tick) >= 3U);
    assert(sim_m[MOTOR_3].moving == 0U);
    step_all(60U);
    assert(m3_cnt_0a > prev_m3_0a);

    /* 10a. 复现重启/烧录后首次回零（M1/M2 初始未使能）且开启严格 Emm42 帧间隔校验（0x0A->0xFD >=5ms, 0xF3->0xFD >=15ms）：
     *      确认一键回零首试即一次通过，绝不因 0x0A+0xFD 粘包导致 X 不动假走坐标 */
    reset_all();
    enforce_strict_xy_uart_gap = 1U;
    MotionCmd_t home_xyz_boot = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XYZ, .from_remote = 1U };
    assert(Motion_DispatchCmd(&home_xyz_boot, sim_tick) == HAL_OK);
    step_all(9500U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0);
    assert(snap.origin_valid == 1U && snap.x_homed_ok == 1U && snap.y_homed_ok == 1U && snap.z_homed_ok == 1U);
    assert(strstr(evt_log, "HOME_DONE:XYZ;") != NULL);

    /* 10b. 闭环 0xFD 应答自愈：模拟 M1 首帧 0xFD 返回 0xE2（未就绪）且次帧静默丢失 -> 自动重使能并第 3 次成功回零 */
    reset_all();
    enforce_strict_xy_uart_gap = 1U;
    m1_reject_fd_cnt = 1U;
    m1_drop_fd_cnt   = 1U;
    MotionCmd_t home_xy_retry = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XY, .from_remote = 1U };
    assert(Motion_DispatchCmd(&home_xy_retry, sim_tick) == HAL_OK);
    step_all(7500U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0 && snap.origin_valid == 1U);
    assert(strstr(evt_log, "HOME_DONE:XY;") != NULL);

    /* 10c. M1 彻底离线/掉线：回零应在 < 500 ms 内快速报 HOME_FAIL:M1_NO_ACK，严禁假走坐标至 -300 mm */
    reset_all();
    m1_always_drop_fd = 1U;
    assert(Motion_DispatchCmd(&home_xy_retry, sim_tick) == HAL_OK);
    step_all(500U);
    Motion_GetSnapshot(&snap);
    assert(strcmp(snap.state_code, "IDLE") == 0 && snap.x_homed_ok == 0U);
    assert(fabsf(snap.x_mm) < 0.05f); /* 绝不假走 X 坐标 */
    assert(strstr(evt_log, "HOME_FAIL:M1_NO_ACK;") != NULL);

    /* 11. AIM 5% 弱光瞄准联锁、30 s 静止自动关光与 Z_GOTO 精准定位及底板 -56.0 mm 拦截 */
    reset_all();
    MotionCmd_t aim_on = { .type = MOTION_CMD_AIM_SET, .param_u8 = 1U, .rpm = 40U, .from_remote = 1U };
    /* 未回零时严禁开启 AIM */
    assert(Motion_DispatchCmd(&aim_on, sim_tick) == HAL_ERROR && sim_laser_permille == 0U);
    MotionCmd_t home_all = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XYZ, .from_remote = 1U };
    assert(Motion_DispatchCmd(&home_all, sim_tick) == HAL_OK);
    step_all(9500U);
    /* 超出 5% 硬上限 (51) 必拒绝 */
    MotionCmd_t aim_bad = { .type = MOTION_CMD_AIM_SET, .param_u8 = 1U, .rpm = 51U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&aim_bad, sim_tick) == HAL_ERROR && sim_laser_permille == 0U);
    /* 合法 4% 弱光开启，20 s 时点动刷新计时，再静止 30.05 s 后自动关光并发 AIM_TIMEOUT */
    evt_log[0] = '\0';
    assert(Motion_DispatchCmd(&aim_on, sim_tick) == HAL_OK && sim_laser_permille == 40U);
    step_all(20000U);
    assert(sim_laser_permille == 40U);
    MotionCmd_t aim_jog = { .type = MOTION_CMD_GOTO_ABS, .x = 10.0f, .y = 10.0f, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&aim_jog, sim_tick) == HAL_OK);
    step_all(1200U);
    assert(sim_laser_permille == 40U); /* GOTO 到位后仍保持弱光常亮 */
    step_all(28500U);
    assert(sim_laser_permille == 40U);
    step_all(1600U);
    assert(sim_laser_permille == 0U);
    assert(strstr(evt_log, "AIM_TIMEOUT:IDLE_30S;") != NULL);

    /* Z_GOTO：-56.1 mm 越界拒绝，-56.0 mm 与 -24.0 mm 连续精准到达并停稳回 IDLE */
    MotionCmd_t zg_bad = { .type = MOTION_CMD_Z_GOTO, .x = -56.1f, .rpm = 40U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&zg_bad, sim_tick) == HAL_ERROR);
    MotionCmd_t zg_bed = { .type = MOTION_CMD_Z_GOTO, .x = -56.0f, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&zg_bed, sim_tick) == HAL_OK);
    step_all(5500U);
    Motion_GetSnapshot(&snap);
    assert(snap.z_op_mode == Z_OP_IDLE && fabsf(snap.z_mm - (-56.0f)) < 0.05f);
    MotionCmd_t zg_ok = { .type = MOTION_CMD_Z_GOTO, .x = -24.0f, .rpm = 60U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&zg_ok, sim_tick) == HAL_OK);
    step_all(3500U);
    Motion_GetSnapshot(&snap);
    assert(snap.z_op_mode == Z_OP_IDLE && fabsf(snap.z_mm - (-24.0f)) < 0.05f);

    /* 12. 打印队列全链路联锁：打印期拒绝手动操作 + 过温 (>55°C) 瞬时停光开排风故障 + 打印期 XY 过流保护 */
    PrintJob_t pj = { .job_id = 101U, .total_segments = 2U };
    assert(Motion_PrintBegin(&pj) == PRINT_RESULT_OK);
    PrintSegment_t ps1 = { .job_id = 101U, .segment_id = 1U, .x_um = 60000, .y_um = 10000, .z_um = -24000, .feed_um_s = 30000U, .laser_permille = 600U, .fan_permille = 1U };
    PrintSegment_t ps2 = { .job_id = 101U, .segment_id = 2U, .x_um = 60000, .y_um = 40000, .z_um = -24000, .feed_um_s = 30000U, .laser_permille = 600U, .fan_permille = 1U };
    assert(Motion_PrintSubmit(&ps1) == PRINT_RESULT_OK);
    assert(Motion_PrintSubmit(&ps2) == PRINT_RESULT_OK);
    assert(Motion_PrintFinishInput(101U) == PRINT_RESULT_OK);
    assert(Motion_PrintStart(101U) == PRINT_RESULT_OK);
    step_all(120U);
    assert(sim_laser_permille > 0U && sim_fan_en == 1U);
    /* 打印期手动点动/回零/松轴必须全部返回 HAL_BUSY */
    MotionCmd_t try_jog = { .type = MOTION_CMD_REM_HOLD_SET, .hold_dir = COORD_HOLD_RIGHT, .rpm = 40U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&try_jog, sim_tick) == HAL_BUSY);
    MotionCmd_t try_dis = { .type = MOTION_CMD_ENABLE_SET, .param_u8 = 0U, .from_remote = 1U };
    assert(Motion_DispatchCmd(&try_dis, sim_tick) == HAL_BUSY);
    /* 注入 XY 过流：必须瞬时关光并进入 PRINT_STATE_FAULT(XY_OVERCURRENT) */
    evt_log[0] = '\0';
    drv_m1_ma = 1200U;
    step_all(250U);
    Motion_GetSnapshot(&snap);
    assert(sim_laser_permille == 0U && snap.print_state == (uint8_t)PRINT_STATE_FAULT);
    assert(snap.print_fault_code == (uint32_t)PRINT_FAULT_XY_OVERCURRENT);
    assert(strstr(evt_log, "PRINT_FAULT:XY_OVERCURRENT;") != NULL);

    /* 过温保护：SHT4x 56.0°C (>55.0°C) 立即关光、强开排风并中止打印，降至 50.0°C 后恢复 */
    drv_m1_ma = 220U;
    sim_fan_en = 0U;
    PrintJob_t pj2 = { .job_id = 102U, .total_segments = 1U };
    assert(Motion_PrintBegin(&pj2) == PRINT_RESULT_OK);
    PrintSegment_t ps3 = { .job_id = 102U, .segment_id = 1U, .x_um = 100000, .y_um = 10000, .z_um = -24000, .feed_um_s = 30000U, .laser_permille = 500U, .fan_permille = 0U };
    assert(Motion_PrintSubmit(&ps3) == PRINT_RESULT_OK);
    assert(Motion_PrintFinishInput(102U) == PRINT_RESULT_OK);
    assert(Motion_PrintStart(102U) == PRINT_RESULT_OK);
    step_all(80U);
    assert(sim_laser_permille > 0U);
    evt_log[0] = '\0';
    Motion_UpdateTemperature(560, 1U, sim_tick); /* 56.0°C */
    Motion_GetSnapshot(&snap);
    assert(sim_laser_permille == 0U && sim_fan_en == 1U && snap.over_temp == 1U);
    assert(snap.print_state == (uint8_t)PRINT_STATE_FAULT && snap.print_fault_code == (uint32_t)PRINT_FAULT_OVER_TEMP);
    assert(strstr(evt_log, "OVER_TEMP:C=56.0;") != NULL);
    /* 过温锁存期间禁止开启新打印或 AIM */
    assert(Motion_PrintBegin(&pj) == PRINT_RESULT_INTERLOCK);
    assert(Motion_DispatchCmd(&aim_on, sim_tick) == HAL_ERROR);
    /* 降温至 50.0°C 自动解除过温锁存 */
    Motion_UpdateTemperature(500, 1U, sim_tick + 1000U);
    assert(Motion_IsOverTemp() == 0U);

    /* 13. Klipper 风格 XY 正交斜切补偿 (skew_xy = +0.0280) + 回零自动旁路 + Emm42 0x21/0x4A PID 闭环验证 */
    {
        XYOvercurrentConfig_t xy_skew = {
            .oc_ma = 900U, .oc_ms = 80U, .skew_e5 = 2800,
            .shaper_hz_x10 = XY_SHAPER_HZ_DEFAULT_X10,
            .raster_lag_x10 = XY_RASTER_LAG_DEFAULT_X10
        }; /* +0.0280 */
        assert(Motion_SetXYOvercurrentConfig(&xy_skew) == HAL_OK);
        assert(fabsf(CoreXYKin_GetSkewXY() - 0.0280f) < 1e-5f);

        /* 带非零 skew_xy 执行 XY 回零：必须自动旁路斜切补偿，精准归零至物理 (0,0) */
        MotionCmd_t rehome = { .type = MOTION_CMD_HOME, .param_u8 = (uint8_t)HOME_AXES_XY, .from_remote = 1U };
        assert(Motion_DispatchCmd(&rehome, sim_tick) == HAL_OK);
        step_all(12000U);
        Motion_GetSnapshot(&snap);
        assert(snap.origin_valid == 1U && fabsf(snap.x_mm) < 0.05f && fabsf(snap.y_mm) < 0.05f);
        float base_x = phys_x;
        float base_y = phys_y;

        /* 命令纯向下 (+Y = 100 mm, X = 10 mm) -> 物理 X 增量应自动补偿为 10 + 0.028*100 = 12.80 mm */
        MotionCmd_t go_sk = { .type = MOTION_CMD_GOTO_ABS, .x = 10.0f, .y = 100.0f, .rpm = 60U, .from_remote = 1U };
        assert(Motion_DispatchCmd(&go_sk, sim_tick) == HAL_OK);
        step_all(6000U);
        assert(fabsf((phys_y - base_y) - 100.0f) < 0.15f);
        assert(fabsf((phys_x - base_x) - 12.80f) < 0.15f);

        /* 负向斜切在 X=0 边缘必须严格钳位 >= base_x，绝不越过已校准原点撞限位 */
        xy_skew.skew_e5 = -3000;
        assert(Motion_SetXYOvercurrentConfig(&xy_skew) == HAL_OK);
        MotionCmd_t go_edge = { .type = MOTION_CMD_GOTO_ABS, .x = 0.0f, .y = 100.0f, .rpm = 60U, .from_remote = 1U };
        assert(Motion_DispatchCmd(&go_edge, sim_tick) == HAL_OK);
        step_all(4000U);
        assert((phys_x - base_x) >= -0.10f);

        /* 恢复 skew=0 并校验 0x21 / 0x4A PID 读写 */
        xy_skew.skew_e5 = 0;
        assert(Motion_SetXYOvercurrentConfig(&xy_skew) == HAL_OK);
        MotorPidSnapshot_t pid_snap;
        assert(Motion_ReadXYPid(&pid_snap) == HAL_OK);
        assert(pid_snap.m1_pid_valid == 1U && pid_snap.m1_kp == 62000UL && pid_snap.m2_kd == 62000UL);
        assert(Motion_SetXYPid(0x03U, 0U, 30000UL, 50UL, 45000UL, &pid_snap) == HAL_OK);
        assert(pid_snap.m1_kp == 30000UL && pid_snap.m1_ki == 50UL && pid_snap.m1_kd == 45000UL);
        assert(pid_snap.m2_kp == 30000UL && pid_snap.m2_ki == 50UL && pid_snap.m2_kd == 45000UL);
        /* 允许 Kd=0 低微分降噪测试 */
        assert(Motion_SetXYPid(0x03U, 0U, 10000UL, 5UL, 0UL, &pid_snap) == HAL_OK);
        assert(pid_snap.m1_kd == 0UL && pid_snap.m2_kd == 0UL);
    }

    /* 14. Emm42 安全定向诊断/改细分/切开闭环 (0x1F/0x42/0x84/0x46/0x44) + 改细分清原点 + SHZ 动态整形联动 */
    {
        uint8_t pkt[16];
        assert(EmmProto_ExpectedRespLen(EMM_CMD_READ_VERSION) == EMM_VERSION_RESP_LEN);
        assert(EmmProto_PackReadVersion(pkt, 1U) == 3U && pkt[1] == 0x1FU && pkt[2] == 0x6BU);
        assert(EmmProto_PackModifyMicrostep(pkt, 1U, 0U, 32U) == 6U && pkt[1] == 0x84U && pkt[2] == 0x8AU && pkt[4] == 32U);
        assert(EmmProto_PackSwitchLoopMode(pkt, 1U, 0U, EMM_LOOP_MODE_OPEN) == 6U && pkt[1] == 0x46U && pkt[2] == 0x69U && pkt[4] == 1U);
        assert(EmmProto_PackModifyOpenCurrent(pkt, 1U, 0U, 1000U) == 7U && pkt[1] == 0x44U && pkt[2] == 0x33U && pkt[4] == 0x03U && pkt[5] == 0xE8U);

        /* 14a. 读取 0x42 + 0x1F 全字段诊断快照 */
        MotorDrvSnapshot_t drv;
        assert(Motion_ReadXYDrvConfig(&drv) == HAL_OK);
        assert(drv.m1_cfg_valid == 1U && drv.m2_cfg_valid == 1U);
        assert(drv.m1_ver_valid == 1U && drv.m1_fw_ver == 0x7DU && drv.m1_hw_ver == 0x6FU);
        assert(drv.m1_pul_mode == 2U && drv.m1_microsteps == 64U && drv.m1_mstep_interp == 1U);
        assert(drv.m1_open_ma == 1000U && drv.m1_limit_ma == 2000U && drv.m1_pos_win_ddeg == 8U);

        /* 14b. 修改细分为 32：重读 0x42 刷新 pulses_per_rev=6400、强制清除原点标志并上报 MDRV_REHOME_REQ */
        assert(Motion_SetXYMicrostep(24U, 0U, &drv) == HAL_ERROR);
        Motion_GetSnapshot(&snap);
        assert(snap.origin_valid == 1U);
        evt_log[0] = '\0';
        assert(Motion_SetXYMicrostep(32U, 0U, &drv) == HAL_OK);
        assert(drv.m1_microsteps == 32U && drv.m2_microsteps == 32U);
        assert(Emm42Motor_GetState(MOTOR_1)->pulses_per_rev == 6400UL);
        assert(Emm42Motor_GetState(MOTOR_2)->pulses_per_rev == 6400UL);
        Motion_GetSnapshot(&snap);
        assert(snap.origin_valid == 0U && snap.x_homed_ok == 0U && snap.y_homed_ok == 0U);
        assert(strstr(evt_log, "MDRV_REHOME_REQ:MS=32;") != NULL);

        /* 14c. 切临时开环 (SAVE=0, 1050 mA) 与恢复闭环 FOC，均经 0x42 回读确认 */
        assert(Motion_SetXYLoopMode(0U, 300U, 0U, &drv) == HAL_ERROR);
        assert(Motion_SetXYLoopMode(0U, 1050U, 0U, &drv) == HAL_OK);
        assert(drv.m1_pul_mode == 1U && drv.m2_pul_mode == 1U);
        assert(drv.m1_open_ma == 1050U && drv.m2_open_ma == 1050U);
        assert(Motion_SetXYLoopMode(1U, 0U, 0U, &drv) == HAL_OK);
        assert(drv.m1_pul_mode == 2U && drv.m2_pul_mode == 2U);

        /* 14d. SHZ 共振频率与 RLAG 光栅相位延迟修改同步下发至矢量/光栅引擎 */
        XYOvercurrentConfig_t xy_shz;
        Motion_GetXYOvercurrentConfig(&xy_shz);
        xy_shz.shaper_hz_x10 = 140U; /* 14.0 Hz */
        xy_shz.raster_lag_x10 = 85U; /* 8.5 ms */
        assert(Motion_SetXYOvercurrentConfig(&xy_shz) == HAL_OK);
        assert(fabsf(PrintControl_GetShaperFreqHz() - 14.0f) < 0.01f);
        assert(fabsf(RasterEngine_GetShaperFreqHz() - 14.0f) < 0.01f);
        assert(fabsf(PrintControl_GetPhaseLagMs() - 8.5f) < 0.01f);
        assert(fabsf(RasterEngine_GetPhaseLagMs() - 8.5f) < 0.01f);

        /* 14e. 45° 斜线叠加 skew_xy=0.034 时，从轴极低转速 (<6 RPM) 向上取整绝不退化为 1 RPM 拖尾拉长总耗时 */
        CoreXYKin_SetSkewXY(0.034f);
        CoreXYKin_SetSkewBypass(0U);
        CoreXYKin_SyncZeroAnchorHere();
        CoreXYKinState_t *ks = CoreXYKin_GetStateMut();
        float x0 = ks->cur_x_mm, y0 = ks->cur_y_mm;
        assert(CoreXYKin_MoveToAbsTargetMM(x0 + 10.0f, y0 + 10.0f, 85U, 232U, 1U) == HAL_OK);
        uint32_t diag_ms = CoreXYKin_GetLastCurveMoveMs();
        /* 主轴 20.34 mm @ 85 RPM, acc=232 耗时约 461 ms；旧 round->1 RPM 会暴涨至 ~525 ms，新 ceil->2 RPM 严格 < 480 ms */
        assert(diag_ms >= 440U && diag_ms <= 480U);
        CoreXYKin_SetSkewXY(0.0f);
    }

    puts("origin_guard: XYZ homing, skew compensation, Emm42 PID/MDRV/SHZ, smooth 0xFD, AIM/Z_GOTO/PRINT/OVER_TEMP guards passed");
    return 0;
}
