/* Z 轴混合电流检测（向上 Emm42 0x9A 碰撞回零 + 向下 STM32 0x27 相电流测料板高度）宿主机测试 */
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "app_config.h"
#include "bsp_uart_bus.h"
#include "corexy_kinematics.h"
#include "emm42_motor.h"
#include "emm42_proto.h"
#include "z_axis_ctrl.h"

/* ======================== 虚拟 UART5 + Emm42 V5.0 仿真驱动器 ======================== */

static uint32_t sim_tick;
static uint8_t  rx_ring[512];
static uint16_t rx_head, rx_tail;

static uint8_t  drv_offline;
static uint8_t  drv_drop_cur;
static uint8_t  drv_trig_reject;
static uint8_t  drv_home_fail;
static uint8_t  drv_stall_prot;
static uint8_t  drv_homing_active;
static uint32_t drv_homing_done_tick;
static uint32_t drv_homing_dur_ms;
static uint32_t drv_homing_dur_round2_ms;
static uint16_t drv_cur_ma;

/* 记录发给 M3 的协议命令与时间戳，验证字节准确性、0 丢拍与 >=4 ms 间隔 */
static uint8_t  last_4c_frame[24];
static uint16_t last_4c_len;
static uint16_t round_4c_rpm[8];
static uint16_t round_4c_ms[8];
static unsigned cnt_4c, cnt_9a, cnt_9c, cnt_fe, cnt_0a, cnt_27, cnt_3b, cnt_fd;
static uint32_t last_9c_tick, last_fe_tick, last_0a_tick;

#define Z_MAX_TX_LOG 512U
typedef struct
{
    uint32_t tick;
    uint8_t  cmd;
    uint16_t rpm;
    uint8_t  acc;
    int32_t  target_p;
    float    phys_target_mm;
} ZTxLog_t;
static ZTxLog_t z_tx_log[Z_MAX_TX_LOG];
static unsigned z_tx_cnt;

static char     last_evt_code[32];
static char     last_evt_detail[96];
static unsigned urgent_calls;

/* 物理料板位置与 1 ms 增量电机仿真状态：当物理 z_mm <= board_z_mm 时触碰料板，相电流跃升 */
static float    phys_z_mm;
static float    anchor_phys_z_mm;
static float    board_z_mm;
static float    board_shift_per_hit_mm;
static uint8_t  enable_board_contact;
static uint8_t  snag_once_armed;
static float    snag_z_mm;
static uint32_t snag_end_tick;
static uint16_t board_contact_ma;
static uint16_t transient_spike_ma;
static uint32_t spike_start_ms, spike_end_ms;
static double   drv_pos_p;
static int32_t  drv_target_p;
static uint16_t drv_target_rpm;
static uint8_t  drv_acc;
static double   drv_cur_rpm;
static uint8_t  drv_moving;

uint32_t HAL_GetTick(void) { return sim_tick; }
void HAL_Delay(uint32_t ms) { sim_tick += ms; }

int32_t CoreXYKin_RoundToInt32(float v)
{
    return (v >= 0.0f) ? (int32_t)(v + 0.5f) : (int32_t)(v - 0.5f);
}

static void push_rx(const uint8_t *data, uint16_t len)
{
    for (uint16_t i = 0U; i < len; i++)
    {
        uint16_t next = (uint16_t)((rx_head + 1U) % sizeof(rx_ring));
        assert(next != rx_tail);
        rx_ring[rx_head] = data[i];
        rx_head = next;
    }
}

static void z_record_tx(uint8_t cmd, uint16_t rpm, uint8_t acc, int32_t target_p)
{
    if (z_tx_cnt < Z_MAX_TX_LOG)
    {
        z_tx_log[z_tx_cnt].tick           = sim_tick;
        z_tx_log[z_tx_cnt].cmd            = cmd;
        z_tx_log[z_tx_cnt].rpm            = rpm;
        z_tx_log[z_tx_cnt].acc            = acc;
        z_tx_log[z_tx_cnt].target_p       = target_p;
        z_tx_log[z_tx_cnt].phys_target_mm = anchor_phys_z_mm +
                                            (((float)target_p / (float)MOTOR_PULSES_PER_REV) * Z_LEAD_MM_PER_REV);
        z_tx_cnt++;
    }
}

static void z_clear_tx_log(void)
{
    z_tx_cnt = 0U;
}

static void assert_z_min_fd_27_gap(uint32_t min_gap_ms)
{
    for (unsigned i = 0U; i < z_tx_cnt; i++)
    {
        if (z_tx_log[i].cmd != EMM_CMD_READ_PHASE_CUR) continue;
        for (unsigned j = 0U; j < z_tx_cnt; j++)
        {
            if (z_tx_log[j].cmd != EMM_CMD_POS_CTRL) continue;
            uint32_t diff = (z_tx_log[i].tick >= z_tx_log[j].tick)
                                ? (z_tx_log[i].tick - z_tx_log[j].tick)
                                : (z_tx_log[j].tick - z_tx_log[i].tick);
            assert(diff >= min_gap_ms);
        }
    }
}

static void sim_z_motor_tick_1ms(void)
{
    if (drv_moving == 0U) return;
    double rem = (double)drv_target_p - drv_pos_p;
    if (fabs(rem) < 0.5)
    {
        drv_pos_p   = (double)drv_target_p;
        drv_cur_rpm = 0.0;
        drv_moving  = 0U;
        return;
    }
    if (drv_acc == 0U)
    {
        drv_cur_rpm = (double)drv_target_rpm;
    }
    else
    {
        double accel_rpm_ms = 1.0 / ((double)(256U - (uint32_t)drv_acc) * 0.05);
        double v_p_ms       = (drv_cur_rpm * (double)MOTOR_PULSES_PER_REV) / 60000.0;
        double t_stop_ms    = drv_cur_rpm / accel_rpm_ms;
        double d_stop_p     = 0.5 * v_p_ms * t_stop_ms;
        if ((fabs(rem) <= d_stop_p) && (drv_cur_rpm > accel_rpm_ms))
        {
            drv_cur_rpm -= accel_rpm_ms;
            if (drv_cur_rpm < 2.0) drv_cur_rpm = 2.0;
        }
        else if (drv_cur_rpm < (double)drv_target_rpm)
        {
            drv_cur_rpm += accel_rpm_ms;
            if (drv_cur_rpm > (double)drv_target_rpm) drv_cur_rpm = (double)drv_target_rpm;
        }
        else
        {
            drv_cur_rpm = (double)drv_target_rpm;
        }
    }

    double step_p = (drv_cur_rpm * (double)MOTOR_PULSES_PER_REV) / 60000.0;
    if (step_p >= fabs(rem))
    {
        step_p      = fabs(rem);
        drv_moving  = 0U;
        drv_cur_rpm = 0.0;
    }
    double dp = (rem > 0.0) ? step_p : -step_p;
    drv_pos_p += dp;
    float dmm = (float)((dp / (double)MOTOR_PULSES_PER_REV) * (double)Z_LEAD_MM_PER_REV);
    phys_z_mm += dmm;
    if (enable_board_contact && (phys_z_mm < board_z_mm))
    {
        phys_z_mm = board_z_mm; /* 料板物理阻挡继续下行 */
    }
}

static void handle_m3_tx(const uint8_t *buf, uint16_t len)
{
    if (len < 3U) return;
    uint8_t cmd = buf[1];
    if (cmd == EMM_CMD_MODIFY_ORIGIN_CFG)
    {
        assert(len == 20U);
        memcpy(last_4c_frame, buf, len);
        last_4c_len = len;
        if (cnt_4c < 8U)
        {
            round_4c_rpm[cnt_4c] = (uint16_t)(((uint16_t)buf[6] << 8) | (uint16_t)buf[7]);
            round_4c_ms[cnt_4c]  = (uint16_t)(((uint16_t)buf[16] << 8) | (uint16_t)buf[17]);
        }
        cnt_4c++;
        if (!drv_offline)
        {
            uint8_t r[4] = { 0x01U, EMM_CMD_MODIFY_ORIGIN_CFG, EMM_STATUS_OK, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_TRIGGER_ORIGIN)
    {
        assert(len == 5U);
        assert(buf[2] == EMM_ORIGIN_MODE_SENLESS);
        cnt_9a++;
        if (!drv_offline)
        {
            uint8_t st = drv_trig_reject ? EMM_STATUS_COND_NOT_MET : EMM_STATUS_OK;
            uint8_t r[4] = { 0x01U, EMM_CMD_TRIGGER_ORIGIN, st, 0x6BU };
            push_rx(r, 4U);
            if (!drv_trig_reject)
            {
                uint32_t dur = ((cnt_9a == 2U) && (drv_homing_dur_round2_ms > 0U))
                                   ? drv_homing_dur_round2_ms
                                   : drv_homing_dur_ms;
                drv_homing_active    = 1U;
                drv_homing_done_tick = sim_tick + dur;
            }
        }
    }
    else if (cmd == EMM_CMD_INTERRUPT_ORIGIN)
    {
        assert(len == 4U && buf[2] == 0x48U);
        cnt_9c++;
        last_9c_tick = sim_tick;
        drv_homing_active = 0U;
        if (!drv_offline)
        {
            uint8_t r[4] = { 0x01U, EMM_CMD_INTERRUPT_ORIGIN, EMM_STATUS_OK, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_STOP_NOW)
    {
        cnt_fe++;
        last_fe_tick = sim_tick;
        drv_target_p = (int32_t)llround(drv_pos_p);
        drv_cur_rpm  = 0.0;
        drv_moving   = 0U;
        if (board_shift_per_hit_mm != 0.0f)
        {
            board_z_mm += board_shift_per_hit_mm;
        }
        if (!drv_offline)
        {
            uint8_t r[4] = { 0x01U, EMM_CMD_STOP_NOW, EMM_STATUS_OK, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_CLEAR_POS)
    {
        cnt_0a++;
        last_0a_tick     = sim_tick;
        anchor_phys_z_mm = phys_z_mm;
        drv_pos_p        = 0.0;
        drv_target_p     = 0;
        drv_cur_rpm      = 0.0;
        drv_moving       = 0U;
        if (!drv_offline)
        {
            uint8_t r[4] = { 0x01U, EMM_CMD_CLEAR_POS, EMM_STATUS_OK, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_READ_ORIGIN_FLAGS)
    {
        cnt_3b++;
        if (!drv_offline)
        {
            uint8_t flags = EMM_ORIGIN_FLAG_ENC_READY | EMM_ORIGIN_FLAG_CAL_READY;
            if (drv_home_fail)
            {
                flags |= EMM_ORIGIN_FLAG_FAILED;
                drv_homing_active = 0U;
            }
            else if (drv_homing_active)
            {
                if (sim_tick >= drv_homing_done_tick)
                {
                    drv_homing_active = 0U;
                    phys_z_mm = 0.0f;
                }
                else
                {
                    flags |= EMM_ORIGIN_FLAG_HOMING;
                }
            }
            uint8_t r[4] = { 0x01U, EMM_CMD_READ_ORIGIN_FLAGS, flags, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_READ_PHASE_CUR)
    {
        cnt_27++;
        z_record_tx(cmd, 0U, 0U, 0);
        if (!drv_offline && !drv_drop_cur)
        {
            uint16_t ma = drv_cur_ma;
            if ((transient_spike_ma > 0U) && (sim_tick >= spike_start_ms) && (sim_tick < spike_end_ms))
            {
                ma = transient_spike_ma;
            }
            if ((snag_once_armed != 0U) && (phys_z_mm <= snag_z_mm))
            {
                snag_once_armed = 0U;
                snag_end_tick   = sim_tick + 120U;
            }
            if ((snag_end_tick > 0U) && (sim_tick < snag_end_tick))
            {
                ma = board_contact_ma;
            }
            if (enable_board_contact && (phys_z_mm <= board_z_mm))
            {
                ma = board_contact_ma;
            }
            uint8_t r[5] = { 0x01U, EMM_CMD_READ_PHASE_CUR, (uint8_t)(ma >> 8), (uint8_t)(ma & 0xFFU), 0x6BU };
            push_rx(r, 5U);
        }
    }
    else if (cmd == EMM_CMD_READ_FLAGS)
    {
        if (!drv_offline)
        {
            uint8_t fl = 0x03U | (drv_stall_prot ? 0x0CU : 0x00U);
            uint8_t r[4] = { 0x01U, EMM_CMD_READ_FLAGS, fl, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_POS_CTRL)
    {
        cnt_fd++;
        uint8_t  hw_dir = buf[2];
        uint16_t rpm    = (uint16_t)(((uint16_t)buf[3] << 8) | (uint16_t)buf[4]);
        uint8_t  acc    = buf[5];
        /* MOTOR3_DIR_INVERT=1: hw_dir==0(CW) 为逻辑上升(+)，hw_dir==1(CCW) 为逻辑下降(-) */
        uint32_t pulses = ((uint32_t)buf[6] << 24) | ((uint32_t)buf[7] << 16) |
                          ((uint32_t)buf[8] << 8)  | (uint32_t)buf[9];
        uint8_t  is_abs = buf[10];
        int32_t signed_p = (hw_dir == 0U) ? (int32_t)pulses : -(int32_t)pulses;
        drv_target_p   = (is_abs != 0U) ? signed_p : ((int32_t)llround(drv_pos_p) + signed_p);
        drv_target_rpm = rpm;
        drv_acc        = acc;
        drv_moving     = 1U;
        z_record_tx(cmd, rpm, acc, drv_target_p);
        if (!drv_offline)
        {
            uint8_t r[4] = { 0x01U, EMM_CMD_POS_CTRL, EMM_STATUS_OK, 0x6BU };
            push_rx(r, 4U);
        }
    }
    else if (cmd == EMM_CMD_ENABLE_CTRL || cmd == EMM_CMD_CLEAR_STALL)
    {
        if (cmd == EMM_CMD_CLEAR_STALL) drv_stall_prot = 0U;
        if (!drv_offline)
        {
            uint8_t r[4] = { 0x01U, cmd, EMM_STATUS_OK, 0x6BU };
            push_rx(r, 4U);
        }
    }
}

HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if (ch == BSP_UART_M3) handle_m3_tx(buf, len);
    return HAL_OK;
}
HAL_StatusTypeDef BspUart_SendUrgent(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if (ch == BSP_UART_M3) handle_m3_tx(buf, len);
    return HAL_OK;
}
HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if (ch == BSP_UART_M3) handle_m3_tx(buf, len);
    return HAL_OK;
}
HAL_StatusTypeDef BspUart_EnqueueOnly(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if (ch == BSP_UART_M3) handle_m3_tx(buf, len);
    return HAL_OK;
}
void BspUart_KickDualTx(BspUartCh_t ch1, BspUartCh_t ch2) { (void)ch1; (void)ch2; }
HAL_StatusTypeDef BspUart_FlushTx(BspUartCh_t ch, uint32_t ms) { (void)ch; (void)ms; return HAL_OK; }
uint8_t BspUart_IsTxReady(BspUartCh_t ch) { (void)ch; return 1U; }
void BspUart_EnsureRxArmed(BspUartCh_t ch) { (void)ch; }
uint8_t BspUart_ReadByte(BspUartCh_t ch, uint8_t *out)
{
    if ((ch != BSP_UART_M3) || (rx_tail == rx_head)) return 0U;
    *out = rx_ring[rx_tail];
    rx_tail = (uint16_t)((rx_tail + 1U) % sizeof(rx_ring));
    return 1U;
}

static void on_event(const char *code, const char *detail)
{
    snprintf(last_evt_code, sizeof(last_evt_code), "%s", code ? code : "");
    snprintf(last_evt_detail, sizeof(last_evt_detail), "%s", detail ? detail : "");
}
static void on_urgent(void) { urgent_calls++; }

static void step_sim(uint32_t total_ms)
{
    for (uint32_t i = 0U; i < total_ms; i++)
    {
        sim_tick++;
        sim_z_motor_tick_1ms();
        Emm42Motor_ProcessRx(MOTOR_3, sim_tick);
        ZAxis_SafetyTick(sim_tick);
        if ((sim_tick % 10U) == 0U)
        {
            ZAxis_Update(sim_tick);
        }
    }
}

static void reset_env(void)
{
    sim_tick = 100U;
    rx_head = rx_tail = 0U;
    drv_offline = drv_drop_cur = drv_trig_reject = drv_home_fail = drv_stall_prot = 0U;
    drv_homing_active = 0U;
    drv_homing_done_tick = 0U;
    drv_homing_dur_ms = 300U;
    drv_homing_dur_round2_ms = 0U;
    drv_cur_ma = 140U;
    memset(last_4c_frame, 0, sizeof(last_4c_frame));
    memset(round_4c_rpm, 0, sizeof(round_4c_rpm));
    memset(round_4c_ms, 0, sizeof(round_4c_ms));
    last_4c_len = 0U;
    cnt_4c = cnt_9a = cnt_9c = cnt_fe = cnt_0a = cnt_27 = cnt_3b = cnt_fd = 0U;
    last_9c_tick = last_fe_tick = last_0a_tick = 0U;
    z_clear_tx_log();
    last_evt_code[0] = last_evt_detail[0] = '\0';
    urgent_calls = 0U;
    phys_z_mm = -25.0f;
    anchor_phys_z_mm = -25.0f;
    board_z_mm = -12.0f;
    board_shift_per_hit_mm = 0.0f;
    enable_board_contact = 0U;
    snag_once_armed = 0U;
    snag_z_mm = 0.0f;
    snag_end_tick = 0U;
    board_contact_ma = 320U;
    transient_spike_ma = 0U;
    spike_start_ms = spike_end_ms = 0U;
    drv_pos_p = 0.0;
    drv_target_p = 0;
    drv_target_rpm = 0U;
    drv_acc = 0U;
    drv_cur_rpm = 0.0;
    drv_moving = 0U;

    Emm42Motor_InitAll();
    ZAxisHooks_t hooks = { .notify_event = on_event, .notify_urgent = on_urgent };
    ZAxis_Init(&hooks);
}

int main(void)
{
    /* 1. 验证 0x4C / 0x27 / 0x35 / 0x36 / 0x3A / 0x3B 编解码准确性 */
    {
        uint8_t f[24];
        uint16_t n = EmmProto_PackModifyOriginConfig(f, 0x01U, 0x00U, EMM_ORIGIN_MODE_SENLESS, 0x00U,
                                                     40U, 20000UL, 300U, 800U, 60U, 0x00U);
        assert(n == 20U);
        assert(f[0] == 0x01U && f[1] == 0x4CU && f[2] == 0xAEU && f[3] == 0x00U);
        assert(f[4] == 0x02U && f[5] == 0x00U);
        assert(f[6] == 0x00U && f[7] == 40U);
        assert(f[8] == 0x00U && f[9] == 0x00U && f[10] == 0x4EU && f[11] == 0x20U);
        assert(f[12] == 0x01U && f[13] == 0x2CU);
        assert(f[14] == 0x03U && f[15] == 0x20U);
        assert(f[16] == 0x00U && f[17] == 0x3CU);
        assert(f[18] == 0x00U && f[19] == 0x6BU);
        assert(EmmProto_ExpectedRespLen(EMM_CMD_READ_PHASE_CUR) == 5U);
        assert(EmmProto_ExpectedRespLen(EMM_CMD_READ_ORIGIN_CFG) == 18U);
        assert(EmmProto_ExpectedRespLen(EMM_CMD_READ_ORIGIN_FLAGS) == 4U);
    }

    /* 2. 向上碰撞回零（Emm42 内置 0x9A 模式 2）：粗触顶 -> 微退 3mm -> 慢速二次轻触精校 -> 下退 2mm 设零 */
    reset_env();
    drv_cur_ma = 210U;
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    assert(ZAxis_GetOpMode() == Z_OP_HOME);
    assert(last_4c_len == 20U);
    assert(last_4c_frame[3] == 0x00U); /* svF=0 不擦写 Flash */
    assert(last_4c_frame[4] == EMM_ORIGIN_MODE_SENLESS);
    assert(last_4c_frame[5] == 0x00U); /* MOTOR3_DIR_INVERT=1 -> 向上(logical=1)映射为 hw_dir=0(CW) */
    step_sim(3500U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(ZAxis_IsHomed() == 1U);
    assert(fabsf(ZAxis_GetCurrentMm()) < 0.05f);
    assert(fabsf(phys_z_mm - (-2.0f)) < 0.2f); /* 终触顶后单次连续 0xFD 向下回退 2.0 mm 释放应力 */
    assert(strcmp(last_evt_code, "Z_HOME_DONE") == 0);
    assert(strstr(last_evt_detail, "N=2") != NULL);
    /* 验证 2 轮碰撞回零：第 1 轮 40 RPM / 60 ms，第 2 轮自动降为 12 RPM / 30 ms 轻触精校，2 次单帧曲线回退 */
    assert(cnt_4c == 2U && cnt_9a == 2U && cnt_3b >= 4U && cnt_27 >= 2U && cnt_fd == 2U);
    assert(round_4c_rpm[0] == Z_HOME_DEFAULT_RPM && round_4c_ms[0] == Z_HOME_DEFAULT_SL_MS);
    assert(round_4c_rpm[1] == Z_HOME_FINE_RPM && round_4c_ms[1] == Z_HOME_FINE_MAX_MS);
    assert_z_min_fd_27_gap(4U);

    /* 2b. Z 回零首触半空卡滞自动补测第 3 轮确认：第 2 轮耗时远超 3mm 预期时自动下退再轻触确认 */
    reset_env();
    drv_homing_dur_round2_ms = 2600U; /* 12 RPM 走 3mm 预期 1250ms，2600ms > 1250+1000ms -> 判定首触误触 */
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(7000U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE && ZAxis_IsHomed() == 1U);
    assert(strcmp(last_evt_code, "Z_HOME_DONE") == 0 && strstr(last_evt_detail, "N=3") != NULL);
    assert(cnt_4c == 3U && cnt_9a == 3U && cnt_fd == 3U);
    assert(round_4c_rpm[2] == Z_HOME_FINE_RPM && round_4c_ms[2] == Z_HOME_FINE_MAX_MS);

    /* 3. 向上回零中断：必须发送 0x9C + >=3ms IDLE + 0xFE 并发出 Z_HOME_ABORT，且 45ms 后自动 0x0A 重锚定 */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(100U);
    assert(ZAxis_GetOpMode() == Z_OP_HOME);
    unsigned cnt_0a_before_abort = cnt_0a;
    ZAxis_AbortAll(sim_tick, 1U, "STOP");
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(cnt_9c == 1U && cnt_fe >= 1U);
    assert((last_fe_tick - last_9c_tick) >= 3U); /* 防止 UART5 0x9C+0xFE 粘包被丢弃 */
    assert(strcmp(last_evt_code, "Z_HOME_ABORT") == 0 && strcmp(last_evt_detail, "STOP") == 0);
    step_sim(60U);
    assert(cnt_0a > cnt_0a_before_abort); /* 停稳后自动 0x0A 重锚定 */

    /* 4. 向上回零异常：驱动条件不满足(0xE2) / 驱动回零失败标志(0x08) / 电机离线 */
    reset_env();
    drv_trig_reject = 1U;
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(120U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE && strcmp(last_evt_code, "Z_HOME_FAIL") == 0 && strcmp(last_evt_detail, "COND_ERR") == 0);

    reset_env();
    drv_home_fail = 1U;
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(200U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE && strcmp(last_evt_code, "Z_HOME_FAIL") == 0 && strcmp(last_evt_detail, "DRV_FAIL") == 0);

    reset_env();
    drv_offline = 1U;
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(1100U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE && strcmp(last_evt_code, "Z_HOME_FAIL") == 0 && strcmp(last_evt_detail, "OFFLINE") == 0);

    /* 5. 向下测料板高度（STM32 主动 0x27 多触轻触确认）：屏蔽窗抗干扰 + 短尖峰滤除 +
     *    首触微退 2.5mm + 超慢速(10 RPM / 100Hz / <=25ms)复测一致性确认 + 回退 2mm */
    reset_env();
    /* 先回零建立顶部零点，再在 -12.0 mm 放置虚拟料板 */
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    assert(ZAxis_IsHomed() == 1U);
    phys_z_mm = 0.0f;
    board_z_mm = -12.0f;
    enable_board_contact = 1U;
    board_contact_ma = 320U;
    drv_cur_ma = 140U;
    /* 构造一个启动屏蔽窗内尖峰（sim_tick+60..+170）及运行期 25ms 短干扰（<60ms 首触阈值），均不应误触 */
    transient_spike_ma = 420U;
    spike_start_ms = sim_tick + 60U;
    spike_end_ms   = sim_tick + 170U;
    z_clear_tx_log();
    unsigned fd_probe_start = cnt_fd;
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    assert(ZAxis_GetOpMode() == Z_OP_PROBE);
    step_sim(400U);
    assert(ZAxis_GetOpMode() == Z_OP_PROBE); /* 屏蔽窗内尖峰没有误触 */
    transient_spike_ma = 380U;
    spike_start_ms = sim_tick + 20U;
    spike_end_ms   = sim_tick + 45U; /* 仅 25 ms < 60 ms */
    step_sim(120U);
    assert(ZAxis_GetOpMode() == Z_OP_PROBE); /* 短尖峰被消抖滤除 */
    /* 继续下行直至首触 -12.0 mm -> 微退 2.5mm -> 10 RPM 复测确认 -> 回退 2.0 mm */
    step_sim(6500U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(strcmp(last_evt_code, "Z_PROBE_DONE") == 0);
    assert(strstr(last_evt_detail, "N=2") != NULL);
    float probed_mm = 0.0f, probed_turns = 0.0f;
    assert(ZAxis_GetLastProbeMm(&probed_mm, &probed_turns) == 1U);
    assert(fabsf(probed_mm - (-12.0f)) < 0.35f);
    assert(fabsf(probed_turns - (-1.0f)) < 0.03f);
    /* 确认后应向上回退约 2.0 mm（停在约 -10.0 mm） */
    assert(fabsf(ZAxis_GetCurrentMm() - (-10.0f)) < 0.40f);
    assert(fabsf(phys_z_mm - (-10.0f)) < 0.40f);
    assert(cnt_fe >= 2U);
    /* 2 触完整流程共 4 帧单次曲线 0xFD：首触下探(25 RPM) + 微退(30 RPM) + 复测轻触(10 RPM) + 最终回退(30 RPM) */
    assert((cnt_fd - fd_probe_start) == 4U);
    {
        uint16_t probe_rpms[4] = { 0 };
        unsigned idx = 0U;
        for (unsigned i = 0U; i < z_tx_cnt; i++)
        {
            if (z_tx_log[i].cmd == EMM_CMD_POS_CTRL)
            {
                assert(z_tx_log[i].acc == HOME_CURVE_ACC);
                if (idx < 4U) probe_rpms[idx++] = z_tx_log[i].rpm;
            }
        }
        assert(idx == 4U);
        assert(probe_rpms[0] == Z_PROBE_DEFAULT_RPM);
        assert(probe_rpms[1] == Z_PROBE_RETRACT_RPM);
        assert(probe_rpms[2] == Z_PROBE_FINE_RPM);
        assert(probe_rpms[3] == Z_PROBE_RETRACT_RPM);
    }
    assert_z_min_fd_27_gap(4U);

    /* 5b. 向下测高空中误触自动恢复：在 -4.5 mm 注入一次性丝杆卡滞误触，复测穿过 -4.5 mm 继续下探至真实料板 -12.0 mm 并第 3 触确认 */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    phys_z_mm = 0.0f;
    board_z_mm = -12.0f;
    enable_board_contact = 1U;
    board_contact_ma = 320U;
    drv_cur_ma = 140U;
    snag_once_armed = 1U;
    snag_z_mm = -4.5f;
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    step_sim(11000U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(strcmp(last_evt_code, "Z_PROBE_DONE") == 0);
    assert(strstr(last_evt_detail, "N=3") != NULL);
    assert(ZAxis_GetLastProbeMm(&probed_mm, &probed_turns) == 1U);
    assert(fabsf(probed_mm - (-12.0f)) < 0.45f);
    assert_z_min_fd_27_gap(4U);

    /* 5c. 向下测高连续高度不一致保护：每次触碰料板下沉 1.5 mm（超过 0.35 mm 容差），满 5 次安全报错 INCONSISTENT */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    phys_z_mm = 0.0f;
    board_z_mm = -6.0f;
    board_shift_per_hit_mm = -1.5f;
    enable_board_contact = 1U;
    board_contact_ma = 320U;
    drv_cur_ma = 140U;
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    step_sim(15000U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(strcmp(last_evt_code, "Z_PROBE_FAIL") == 0 && strcmp(last_evt_detail, "INCONSISTENT") == 0);

    /* 6. 向下测高异常：启动离线拒绝盲行 / 行进中丢电流超时 / 超过最大下探行程 / 堵转保护 */
    reset_env();
    drv_offline = 1U;
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    step_sim(500U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE && cnt_fd == 0U); /* 离线期间绝对不能发出下行步进 */
    assert(strcmp(last_evt_code, "Z_PROBE_FAIL") == 0 && strcmp(last_evt_detail, "OFFLINE") == 0);

    reset_env();
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    step_sim(100U);
    assert(ZAxis_GetOpMode() == Z_OP_PROBE);
    drv_drop_cur = 1U;
    step_sim(400U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(strcmp(last_evt_code, "Z_PROBE_FAIL") == 0 && strcmp(last_evt_detail, "CUR_TIMEOUT") == 0);

    reset_env();
    ZCurrentConfig_t cfg;
    ZAxis_GetConfig(&cfg);
    cfg.probe_max_mm = 8.0f;
    assert(ZAxis_SetConfig(&cfg) == HAL_OK);
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    step_sim(3000U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(strcmp(last_evt_code, "Z_PROBE_FAIL") == 0 && strcmp(last_evt_detail, "MAX_TRAVEL") == 0);

    /* 7. 在线配置合法性校验（50..1000 mA、1..200 ms 边界与个位数精度）与空闲相电流上报 */
    reset_env();
    ZAxis_GetConfig(&cfg);
    cfg.probe_ma = 49U; /* 低于下限 50 mA */
    assert(ZAxis_SetConfig(&cfg) == HAL_ERROR);
    ZAxis_GetConfig(&cfg);
    cfg.home_sl_ma = 1001U; /* 高于上限 1000 mA */
    assert(ZAxis_SetConfig(&cfg) == HAL_ERROR);
    ZAxis_GetConfig(&cfg);
    cfg.probe_ms = 0U; /* 低于下限 1 ms */
    assert(ZAxis_SetConfig(&cfg) == HAL_ERROR);
    ZAxis_GetConfig(&cfg);
    cfg.home_sl_ms = 201U; /* 高于上限 200 ms */
    assert(ZAxis_SetConfig(&cfg) == HAL_ERROR);
    ZAxis_GetConfig(&cfg);
    cfg.probe_ma = 53U;
    cfg.probe_ms = 1U;
    cfg.home_sl_ma = 997U;
    cfg.home_sl_ms = 199U;
    assert(ZAxis_SetConfig(&cfg) == HAL_OK);
    drv_cur_ma = 175U;
    step_sim(250U);
    uint16_t live_ma = 0U;
    assert(ZAxis_GetLiveCurrentMa(sim_tick, &live_ma) == 1U && live_ma == 175U);

    /* 8. Z 轴顶部校准原点防越界保护（禁止 Z > 0.0 mm） */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    assert(ZAxis_IsHomed() == 1U && fabsf(ZAxis_GetCurrentMm()) < 0.05f);
    unsigned fd_before = cnt_fd;
    last_evt_code[0] = last_evt_detail[0] = '\0';
    /* 已在顶部 0.0 mm 时按住上升：必须立即拦截并上报 SOFT_LIMIT,Z_ORIGIN，严禁发送上升脉冲 */
    assert(ZAxis_SetRemoteHold(Z_HOLD_UP, 60U, sim_tick) == HAL_OK);
    step_sim(100U);
    assert(cnt_fd == fd_before);
    assert(ZAxis_GetCurrentMm() <= 0.001f);
    assert(strcmp(last_evt_code, "SOFT_LIMIT") == 0 && strcmp(last_evt_detail, "Z_ORIGIN") == 0);
    /* 向下移动不受阻，随后再向上移动必须在 0.0 mm 精准停住，绝不越过原点 */
    assert(ZAxis_SetRemoteHold(Z_HOLD_DOWN, 60U, sim_tick) == HAL_OK);
    step_sim(300U);
    ZAxis_StopRemote();
    step_sim(30U);
    assert(ZAxis_GetCurrentMm() < -1.5f);
    last_evt_code[0] = last_evt_detail[0] = '\0';
    for (int k = 0; k < 15; k++)
    {
        assert(ZAxis_SetRemoteHold(Z_HOLD_UP, 60U, sim_tick) == HAL_OK);
        step_sim(100U);
    }
    assert(ZAxis_GetCurrentMm() <= 0.001f && ZAxis_GetCurrentMm() >= -0.05f);
    assert(strcmp(last_evt_code, "SOFT_LIMIT") == 0 && strcmp(last_evt_detail, "Z_ORIGIN") == 0);
    ZAxis_StopRemote();
    step_sim(30U);
    /* 清除标定后允许向上自由调整 */
    ZAxis_ClearHomed();
    assert(ZAxis_IsHomed() == 0U);
    assert(ZAxis_SetRemoteHold(Z_HOLD_UP, 60U, sim_tick) == HAL_OK);
    step_sim(150U);
    assert(ZAxis_GetCurrentMm() > 0.5f);

    /* 9. Z 轴手动长按平滑性验收：0x27 中点轮询 0 丢拍、>=4 ms 帧间隔、软启动 12->60 RPM 无超速、
     *    25 ms 前瞻缓冲、松手零回抽零漂移收口、回顶绝不越过 Z=0.0 mm */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    assert(ZAxis_IsHomed() == 1U);
    phys_z_mm = 0.0f;
    z_clear_tx_log();

    assert(ZAxis_SetRemoteHold(Z_HOLD_DOWN, 60U, sim_tick) == HAL_OK);
    step_sim(350U);
    /* 检查运动期 0xFD：严格每 10 ms 0 丢拍、软启动 12->60 RPM 无 1.12x+2 超速、0x27 正常轮询且 >= 4 ms 隔离 */
    {
        unsigned fd_cnt = 0U, cur_cnt = 0U;
        uint32_t prev_fd_tick = 0U;
        uint16_t prev_rpm = 0U, max_rpm = 0U;
        for (unsigned i = 0U; i < z_tx_cnt; i++)
        {
            if (z_tx_log[i].cmd == EMM_CMD_POS_CTRL)
            {
                if (fd_cnt == 0U)
                {
                    assert(z_tx_log[i].rpm == 12U);
                }
                else
                {
                    assert((z_tx_log[i].tick - prev_fd_tick) == 10U);
                    assert(z_tx_log[i].rpm >= prev_rpm);
                }
                if (z_tx_log[i].rpm > max_rpm) max_rpm = z_tx_log[i].rpm;
                prev_rpm     = z_tx_log[i].rpm;
                prev_fd_tick = z_tx_log[i].tick;
                fd_cnt++;
            }
            else if (z_tx_log[i].cmd == EMM_CMD_READ_PHASE_CUR)
            {
                cur_cnt++;
            }
        }
        assert(fd_cnt >= 30U);
        assert(cur_cnt >= 3U);
        assert(max_rpm == 60U); /* 精确 60 RPM，无 1.12x+2 (69 RPM) 超速 */
        assert_z_min_fd_27_gap(4U);
        /* 运动中硬件前瞻目标应领先当前规划位置（向下更负） */
        float hw_target_mm = ((float)drv_target_p / (float)MOTOR_PULSES_PER_REV) * Z_LEAD_MM_PER_REV;
        assert(hw_target_mm < ZAxis_GetCurrentMm() - 0.15f);
    }

    /* 松手平滑收口：验证零回抽且物理/硬件目标与软件坐标完全一致 */
    float phys_z_at_rel = phys_z_mm;
    ZAxis_StopRemote();
    float max_phys_z_after_rel = phys_z_at_rel;
    for (unsigned k = 0U; k < 100U; k++)
    {
        step_sim(1U);
        if (phys_z_mm > max_phys_z_after_rel) max_phys_z_after_rel = phys_z_mm;
    }
    assert(max_phys_z_after_rel <= phys_z_at_rel + 0.001f); /* 向下松手零上抽 */
    {
        int32_t exp_p3 = CoreXYKin_RoundToInt32(ZAxis_GetCurrentTurns() * (float)MOTOR_PULSES_PER_REV);
        assert(drv_target_p == exp_p3);
        assert(fabsf(phys_z_mm - ZAxis_GetCurrentMm()) < 0.05f);
    }
    assert_z_min_fd_27_gap(4U);

    /* 向上回顶：起步自动重锚定后，所有前瞻物理目标与最终位置均严格 <= 0.0 mm */
    z_clear_tx_log();
    unsigned cnt_0a_before_up = cnt_0a;
    for (int k = 0; k < 15; k++)
    {
        assert(ZAxis_SetRemoteHold(Z_HOLD_UP, 60U, sim_tick) == HAL_OK);
        step_sim(100U);
    }
    assert(cnt_0a > cnt_0a_before_up);
    assert(ZAxis_GetCurrentMm() <= 0.001f && ZAxis_GetCurrentMm() >= -0.05f);
    for (unsigned i = 0U; i < z_tx_cnt; i++)
    {
        if (z_tx_log[i].cmd == EMM_CMD_POS_CTRL)
        {
            assert(z_tx_log[i].phys_target_mm <= 0.01f); /* 严禁越过 Z=0.0 mm */
        }
    }

    /* 10. Z 轴单向狂奔根因回归：
     *    (a) 驱动器残留巨大历史脉冲偏移(+100000)时，新手动 Z 长按起步自动 0x0A 零锚定，严禁向旧编码器零点狂奔；
     *    (b) 即使软件侧认为 Z 轴空闲，显式 ZAxis_ForceHardwareStop 仍下发 0x9C + >=3ms + 0xFE 立即刹停孤儿运动并重锚定 */
    reset_env();
    phys_z_mm        = -20.0f;
    anchor_phys_z_mm = -20.0f;
    drv_pos_p        = 100000.0; /* 模拟上次急停/回零中断后未清零的历史编码器大偏移 */
    unsigned cnt_0a_runaway = cnt_0a;
    assert(ZAxis_SetRemoteHold(Z_HOLD_DOWN, 60U, sim_tick) == HAL_OK);
    step_sim(160U);
    assert(cnt_0a > cnt_0a_runaway);         /* 起步前已同步发 0x0A 清零编码器 */
    assert(phys_z_mm < -20.5f);              /* 严格按预期向下运动，绝不反向狂奔 */
    ZAxis_StopRemote();
    step_sim(60U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);

    /* (b) 孤儿硬件运动兜底强停 */
    drv_homing_active = 1U;
    drv_moving        = 1U;
    drv_target_p      = 200000;
    unsigned cnt_9c_before = cnt_9c;
    unsigned cnt_fe_before = cnt_fe;
    unsigned cnt_0a_before = cnt_0a;
    ZAxis_ForceHardwareStop(sim_tick);
    assert(cnt_9c == cnt_9c_before + 1U);
    assert(cnt_fe == cnt_fe_before + 1U);
    assert((last_fe_tick - last_9c_tick) >= 3U);
    assert(drv_homing_active == 0U && drv_moving == 0U);
    step_sim(60U);
    assert(cnt_0a > cnt_0a_before);

    /* 11. Z 轴底板最大行程软限位保护（回零校准后向下严禁超过 -55.5 mm）：
     *    (a) 手动长按持续向下：前瞻与实际物理目标全程 >= -55.5 mm，触底报 SOFT_LIMIT,Z_MIN 并锁死下行；
     *    (b) 触底状态下尝试再次下行或启动 Z_PROBE 立即拦截，但向上脱离立即放行；
     *    (c) 即使配置 PMAX=180 mm，回零后向下测高无料板时也在 -55.5 mm 精准停机报 Z_LIMIT */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    assert(ZAxis_IsHomed() == 1U && fabsf(ZAxis_GetCurrentMm()) < 0.05f);
    phys_z_mm        = 0.0f;
    anchor_phys_z_mm = 0.0f;
    z_clear_tx_log();
    last_evt_code[0] = last_evt_detail[0] = '\0';
    for (int k = 0; k < 25; k++)
    {
        assert(ZAxis_SetRemoteHold(Z_HOLD_DOWN, 180U, sim_tick) == HAL_OK);
        step_sim(150U);
    }
    assert(ZAxis_GetCurrentMm() >= -(Z_MAX_DOWN_MM + 0.01f) && ZAxis_GetCurrentMm() <= -(Z_MAX_DOWN_MM - 0.05f));
    assert(phys_z_mm >= -(Z_MAX_DOWN_MM + 0.05f));
    assert(strcmp(last_evt_code, "SOFT_LIMIT") == 0 && strcmp(last_evt_detail, "Z_MIN") == 0);
    for (unsigned i = 0U; i < z_tx_cnt; i++)
    {
        if (z_tx_log[i].cmd == EMM_CMD_POS_CTRL)
        {
            assert(z_tx_log[i].phys_target_mm >= -(Z_MAX_DOWN_MM + 0.02f));
        }
    }
    ZAxis_StopRemote();
    step_sim(30U);

    /* (b) 已在 -55.5 mm 触底：继续下行与启动测高均拦截，向上脱离不受阻 */
    unsigned fd_at_bottom = cnt_fd;
    last_evt_code[0] = last_evt_detail[0] = '\0';
    assert(ZAxis_SetRemoteHold(Z_HOLD_DOWN, 60U, sim_tick) == HAL_OK);
    step_sim(100U);
    assert(cnt_fd == fd_at_bottom);
    assert(strcmp(last_evt_code, "SOFT_LIMIT") == 0 && strcmp(last_evt_detail, "Z_MIN") == 0);
    ZAxis_StopRemote();
    step_sim(20U);
    assert(ZAxis_StartProbe(sim_tick) == HAL_ERROR);
    assert(cnt_fd == fd_at_bottom);

    /* 向上脱离 -55.5 mm 正常放行 */
    assert(ZAxis_SetRemoteHold(Z_HOLD_UP, 60U, sim_tick) == HAL_OK);
    step_sim(250U);
    ZAxis_StopRemote();
    step_sim(40U);
    assert(ZAxis_GetCurrentMm() > -(Z_MAX_DOWN_MM - 1.0f));

    /* (c) 即使配置 PMAX=180 mm，已回零后无料板下探也严格限制在 -55.5 mm，绝不撞穿底板 */
    reset_env();
    assert(ZAxis_StartHome(sim_tick) == HAL_OK);
    step_sim(3500U);
    phys_z_mm        = 0.0f;
    anchor_phys_z_mm = 0.0f;
    ZAxis_GetConfig(&cfg);
    cfg.probe_max_mm = 180.0f;
    cfg.probe_rpm    = 60U;
    assert(ZAxis_SetConfig(&cfg) == HAL_OK);
    z_clear_tx_log();
    assert(ZAxis_StartProbe(sim_tick) == HAL_OK);
    step_sim(8000U);
    assert(ZAxis_GetOpMode() == Z_OP_IDLE);
    assert(strcmp(last_evt_code, "Z_PROBE_FAIL") == 0 && strcmp(last_evt_detail, "Z_LIMIT") == 0);
    assert(ZAxis_GetCurrentMm() >= -(Z_MAX_DOWN_MM + 0.01f));
    assert(phys_z_mm >= -(Z_MAX_DOWN_MM + 0.05f));
    for (unsigned i = 0U; i < z_tx_cnt; i++)
    {
        if (z_tx_log[i].cmd == EMM_CMD_POS_CTRL)
        {
            assert(z_tx_log[i].phys_target_mm >= -(Z_MAX_DOWN_MM + 0.02f));
        }
    }

    puts("z_ctrl: Emm42 0x4C/0x9A upward homing, single-0xFD 0x27 downward probe, smooth Z manual hold, -55.5mm bottom limit & runaway prevention passed");
    return 0;
}
