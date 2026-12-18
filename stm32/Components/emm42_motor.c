/**
  ******************************************************************************
  * @file    emm42_motor.c
  * @brief   三路张大头闭环步进电机对象管理、协议自动适配与收发实现
  ******************************************************************************
  */

#include "emm42_motor.h"
#include "app_config.h"
#include "bsp_uart_bus.h"
#include "emm42_proto.h"
#include <string.h>

typedef enum
{
    MOTOR_ACT_NONE = 0,
    MOTOR_ACT_ENABLE,
    MOTOR_ACT_DISABLE,
    MOTOR_ACT_VEL,
    MOTOR_ACT_POS,
    MOTOR_ACT_STOP
} MotorLastAction_t;

typedef struct
{
    BspUartCh_t       uart_ch;
    MotorState_t      state;
    uint8_t           dir_invert;
    uint8_t           frame_buf[RX_MAX_FRAME_LEN];
    uint8_t           frame_len;
    uint8_t           expected_len;
    uint32_t          last_rx_tick;
    MotorLastAction_t last_action;
    uint8_t           last_acc;
    uint32_t          last_pulses;
    uint8_t           last_abs;
    uint8_t           protocol_adapted;
    uint8_t           bad_fmt_streak;
} MotorObj_t;

static MotorObj_t s_motors[MOTOR_COUNT];

static uint8_t IsValidMicrostep(uint32_t mstep)
{
    return ((mstep == 1UL) || (mstep == 2UL) || (mstep == 4UL) ||
            (mstep == 8UL) || (mstep == 16UL) || (mstep == 32UL) ||
            (mstep == 64UL) || (mstep == 128UL) || (mstep == 256UL)) ? 1U : 0U;
}

static inline uint8_t MapHwDir(const MotorObj_t *obj, uint8_t logical_dir)
{
    uint8_t d = (logical_dir != 0U) ? 1U : 0U;
    return (obj->dir_invert != 0U) ? (uint8_t)(d ^ 1U) : d;
}

static uint32_t AngleToPulses(const MotorObj_t *obj, float angle_deg)
{
    if (angle_deg <= 0.0f)
    {
        return 0U;
    }
    uint32_t ppr = (obj->state.pulses_per_rev > 0UL) ? obj->state.pulses_per_rev : MOTOR_PULSES_PER_REV;
    float pulses_f = (angle_deg * (float)ppr) / 360.0f + 0.5f;
    if (pulses_f >= 4294967000.0f)
    {
        return 0xFFFFFFFFUL;
    }
    return (uint32_t)pulses_f;
}

static void RetryAdaptedAction(MotorId_t id)
{
    MotorObj_t *obj = &s_motors[id];
    switch (obj->last_action)
    {
    case MOTOR_ACT_ENABLE:
        (void)Emm42Motor_Enable(id, 1U);
        break;
    case MOTOR_ACT_DISABLE:
        (void)Emm42Motor_Enable(id, 0U);
        break;
    case MOTOR_ACT_VEL:
        (void)Emm42Motor_SetVelocity(id, obj->state.dir, obj->state.target_rpm, obj->last_acc);
        break;
    case MOTOR_ACT_POS:
        (void)Emm42Motor_MovePulses(id, obj->state.dir, obj->state.target_rpm,
                                    obj->last_acc, obj->last_pulses, obj->last_abs);
        break;
    case MOTOR_ACT_STOP:
        (void)Emm42Motor_Stop(id);
        break;
    default:
        break;
    }
}

void Emm42Motor_InitAll(void)
{
    memset(s_motors, 0, sizeof(s_motors));

    s_motors[MOTOR_1].uart_ch    = BSP_UART_M1;
    s_motors[MOTOR_1].dir_invert = MOTOR1_DIR_INVERT;

    s_motors[MOTOR_2].uart_ch    = BSP_UART_M2;
    s_motors[MOTOR_2].dir_invert = MOTOR2_DIR_INVERT;

    s_motors[MOTOR_3].uart_ch    = BSP_UART_M3;
    s_motors[MOTOR_3].dir_invert = MOTOR3_DIR_INVERT;

    for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
    {
        s_motors[i].state.addr             = MOTOR_DEFAULT_ADDR;
        s_motors[i].state.protocol         = EMM42_DEFAULT_PROTOCOL;
        s_motors[i].state.enabled          = 0U;
        s_motors[i].state.running          = 0U;
        s_motors[i].state.dir              = MOTOR_DEFAULT_DIR;
        s_motors[i].state.target_rpm       = MOTOR_DEFAULT_RPM;
        s_motors[i].state.microsteps       = (uint16_t)MOTOR_MICROSTEPS;
        s_motors[i].state.pulses_per_rev   = MOTOR_PULSES_PER_REV;
        s_motors[i].state.in_position_flag = 1U;
        s_motors[i].last_acc               = MOTOR_DEFAULT_ACC;
    }
}

void Emm42Motor_ProcessRx(MotorId_t id, uint32_t now)
{
    if (id >= MOTOR_COUNT)
    {
        return;
    }

    MotorObj_t *obj = &s_motors[id];
    BspUart_EnsureRxArmed(obj->uart_ch);

    if ((obj->frame_len > 0U) && ((now - obj->last_rx_tick) > RX_FRAME_TIMEOUT_MS))
    {
        obj->frame_len    = 0U;
        obj->expected_len = 0U;
    }

    uint8_t b = 0U;
    while (BspUart_ReadByte(obj->uart_ch, &b) != 0U)
    {
        obj->last_rx_tick = now;

        if (obj->frame_len == 0U)
        {
            if (b == obj->state.addr)
            {
                obj->frame_buf[0] = b;
                obj->frame_len    = 1U;
            }
            continue;
        }

        if (obj->frame_len == 1U)
        {
            obj->expected_len = EmmProto_ExpectedRespLen(b);
            if (obj->expected_len == 0U)
            {
                obj->frame_len = (b == obj->state.addr) ? 1U : 0U;
                continue;
            }
        }

        if (obj->frame_len < RX_MAX_FRAME_LEN)
        {
            obj->frame_buf[obj->frame_len++] = b;
        }
        else
        {
            obj->frame_len    = 0U;
            obj->expected_len = 0U;
            continue;
        }

        if ((obj->frame_len == 4U) &&
            (obj->frame_buf[1] == EMM_CMD_READ_CONFIG) &&
            (obj->frame_buf[3] == MOTOR_CHECKSUM_FIXED) &&
            (obj->frame_buf[2] != EMM_CONFIG_RESP_LEN))
        {
            obj->frame_len    = 0U;
            obj->expected_len = 0U;
            continue;
        }

        if (obj->frame_len < obj->expected_len)
        {
            continue;
        }

        if (obj->frame_buf[obj->expected_len - 1U] == MOTOR_CHECKSUM_FIXED)
        {
            obj->state.online   = 1U;
            obj->state.last_cmd = obj->frame_buf[1];
            obj->state.rx_frames++;

            if (obj->frame_buf[1] == EMM_CMD_READ_CONFIG)
            {
                if ((obj->frame_buf[2] == EMM_CONFIG_RESP_LEN) &&
                    (obj->frame_buf[3] == EMM_CONFIG_PARAM_COUNT))
                {
                    uint32_t full_steps = (obj->frame_buf[4] == 50U) ? 400UL : 200UL;
                    uint32_t mstep      = (obj->frame_buf[9] == 0U) ? 256UL : (uint32_t)obj->frame_buf[9];
                    obj->state.motor_type_code  = obj->frame_buf[4];
                    obj->state.pul_mode         = obj->frame_buf[5];
                    obj->state.mstep_interp     = obj->frame_buf[10];
                    obj->state.open_current_ma  = (uint16_t)(((uint16_t)obj->frame_buf[12] << 8) |
                                                             (uint16_t)obj->frame_buf[13]);
                    obj->state.limit_current_ma = (uint16_t)(((uint16_t)obj->frame_buf[14] << 8) |
                                                             (uint16_t)obj->frame_buf[15]);
                    obj->state.pos_window_ddeg  = (uint16_t)(((uint16_t)obj->frame_buf[30] << 8) |
                                                             (uint16_t)obj->frame_buf[31]);
                    if (IsValidMicrostep(mstep) != 0U)
                    {
                        obj->state.microsteps     = (uint16_t)mstep;
                        obj->state.pulses_per_rev = full_steps * mstep;
                        obj->state.cfg_valid      = 1U;
                        obj->state.cfg_seq++;
                        obj->bad_fmt_streak       = 0U;
                    }
                }
            }
            else if (obj->frame_buf[1] == EMM_CMD_READ_VERSION)
            {
                obj->state.fw_ver    = obj->frame_buf[2];
                obj->state.hw_ver    = obj->frame_buf[3];
                obj->state.ver_valid = 1U;
                obj->state.ver_seq++;
                obj->bad_fmt_streak  = 0U;
            }
            else if (obj->frame_buf[1] == EMM_CMD_READ_PHASE_CUR)
            {
                obj->state.phase_current_ma    = (uint16_t)(((uint16_t)obj->frame_buf[2] << 8) |
                                                            (uint16_t)obj->frame_buf[3]);
                obj->state.phase_current_valid = 1U;
                obj->state.phase_current_seq++;
                obj->state.phase_current_tick  = now;
                obj->bad_fmt_streak            = 0U;
            }
            else if (obj->frame_buf[1] == EMM_CMD_READ_SPEED)
            {
                uint16_t mag = (uint16_t)(((uint16_t)obj->frame_buf[3] << 8) | (uint16_t)obj->frame_buf[4]);
                int16_t  sv  = (mag > 32767U) ? 32767 : (int16_t)mag;
                obj->state.rt_speed_rpm = (obj->frame_buf[2] != 0U) ? (int16_t)(-sv) : sv;
                obj->bad_fmt_streak     = 0U;
            }
            else if (obj->frame_buf[1] == EMM_CMD_READ_PID)
            {
                obj->state.pid_kp = ((uint32_t)obj->frame_buf[2] << 24) |
                                    ((uint32_t)obj->frame_buf[3] << 16) |
                                    ((uint32_t)obj->frame_buf[4] << 8)  |
                                    (uint32_t)obj->frame_buf[5];
                obj->state.pid_ki = ((uint32_t)obj->frame_buf[6] << 24) |
                                    ((uint32_t)obj->frame_buf[7] << 16) |
                                    ((uint32_t)obj->frame_buf[8] << 8)  |
                                    (uint32_t)obj->frame_buf[9];
                obj->state.pid_kd = ((uint32_t)obj->frame_buf[10] << 24) |
                                    ((uint32_t)obj->frame_buf[11] << 16) |
                                    ((uint32_t)obj->frame_buf[12] << 8)  |
                                    (uint32_t)obj->frame_buf[13];
                obj->state.pid_valid = 1U;
                obj->state.pid_seq++;
                obj->bad_fmt_streak  = 0U;
            }
            else if (obj->frame_buf[1] == EMM_CMD_READ_ORIGIN_CFG)
            {
                obj->bad_fmt_streak = 0U;
            }
            else if (obj->frame_buf[1] == EMM_CMD_READ_POS)
            {
                uint32_t mag = ((uint32_t)obj->frame_buf[3] << 24) |
                               ((uint32_t)obj->frame_buf[4] << 16) |
                               ((uint32_t)obj->frame_buf[5] << 8)  |
                               (uint32_t)obj->frame_buf[6];
                int32_t sv = (mag > 0x7FFFFFFFUL) ? (int32_t)0x7FFFFFFFL : (int32_t)mag;
                obj->state.rt_pos_raw = (obj->frame_buf[2] != 0U) ? -sv : sv;
                obj->state.pos_valid  = 1U;
                obj->bad_fmt_streak   = 0U;
            }
            else
            {
                obj->state.last_status = obj->frame_buf[2];

                if (obj->frame_buf[1] == EMM_CMD_READ_FLAGS)
                {
                    obj->state.hw_enabled_flag    = (obj->frame_buf[2] & 0x01U) ? 1U : 0U;
                    obj->state.in_position_flag   = (obj->frame_buf[2] & 0x02U) ? 1U : 0U;
                    obj->state.stall_flag         = (obj->frame_buf[2] & 0x04U) ? 1U : 0U;
                    obj->state.stall_protect_flag = (obj->frame_buf[2] & 0x08U) ? 1U : 0U;
                    obj->bad_fmt_streak           = 0U;
                }
                else if (obj->frame_buf[1] == EMM_CMD_READ_ORIGIN_FLAGS)
                {
                    obj->state.origin_flags       = obj->frame_buf[2];
                    obj->state.origin_flags_valid = 1U;
                    obj->state.origin_flags_seq++;
                    obj->state.origin_flags_tick  = now;
                    obj->bad_fmt_streak           = 0U;
                }
                else if (obj->frame_buf[1] == EMM_CMD_MODIFY_PID)
                {
                    obj->state.pid_write_status = obj->frame_buf[2];
                    obj->state.pid_write_seq++;
                    obj->bad_fmt_streak         = 0U;
                }
                else if ((obj->frame_buf[1] == EMM_CMD_MODIFY_MICROSTEP) ||
                         (obj->frame_buf[1] == EMM_CMD_SWITCH_LOOP_MODE) ||
                         (obj->frame_buf[1] == EMM_CMD_MODIFY_OPEN_CUR))
                {
                    obj->state.drv_write_status = obj->frame_buf[2];
                    obj->state.drv_write_seq++;
                    obj->bad_fmt_streak         = 0U;
                }
                else if ((obj->frame_buf[1] == EMM_CMD_MODIFY_ORIGIN_CFG) ||
                         (obj->frame_buf[1] == EMM_CMD_TRIGGER_ORIGIN) ||
                         (obj->frame_buf[1] == EMM_CMD_INTERRUPT_ORIGIN))
                {
                    obj->state.origin_cmd_code   = obj->frame_buf[1];
                    obj->state.origin_cmd_status = obj->frame_buf[2];
                    obj->state.origin_cmd_seq++;
                    obj->bad_fmt_streak          = 0U;
                }
                else if ((obj->frame_buf[1] == EMM_CMD_POS_CTRL) ||
                         (obj->frame_buf[1] == EMM_CMD_POS_BYPASS_V2))
                {
                    if (obj->frame_buf[2] == EMM_STATUS_IN_POS)
                    {
                        obj->state.in_position_flag = 1U;
                    }
                    else if ((obj->frame_buf[2] == EMM_STATUS_OK) ||
                             (obj->frame_buf[2] == EMM_STATUS_COND_NOT_MET))
                    {
                        if (obj->frame_buf[2] == EMM_STATUS_OK)
                        {
                            /* 收到新 0xFD 受理应答时再次清零到位标志，消除前序滞留 0x3A 帧导致的假到位竞态 */
                            obj->state.in_position_flag = 0U;
                        }
                        obj->state.pos_ack_status = obj->frame_buf[2];
                        obj->state.pos_ack_seq++;
                    }
                    obj->bad_fmt_streak = 0U;
                }
                else if (obj->frame_buf[1] != EMM_CMD_ERROR_REPLY)
                {
                    obj->bad_fmt_streak = 0U;
                }

#if (EMM42_AUTO_ADAPT_PROTOCOL != 0U)
                /* 防误翻保护：仅在尚未通过 0x42 验真且连续 2 次收到 00 EE 6B 时才自动切换 V5<->V2 */
                if ((obj->frame_buf[1] == EMM_CMD_ERROR_REPLY) &&
                    (obj->frame_buf[2] == EMM_STATUS_BAD_FORMAT) &&
                    (obj->protocol_adapted == 0U) &&
                    (obj->state.cfg_valid == 0U))
                {
                    obj->bad_fmt_streak++;
                    if (obj->bad_fmt_streak >= 2U)
                    {
                        obj->protocol_adapted = 1U;
                        obj->bad_fmt_streak   = 0U;
                        obj->state.protocol   = (obj->state.protocol == EMM42_PROTO_EMM_V5)
                                                    ? EMM42_PROTO_X42_V2
                                                    : EMM42_PROTO_EMM_V5;
                        obj->frame_len    = 0U;
                        obj->expected_len = 0U;
                        RetryAdaptedAction(id);
                        return;
                    }
                }
#endif
            }
        }

        obj->frame_len    = 0U;
        obj->expected_len = 0U;
    }
}

void Emm42Motor_ProcessAllRx(uint32_t now)
{
    for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
    {
        Emm42Motor_ProcessRx((MotorId_t)i, now);
    }
}

HAL_StatusTypeDef Emm42Motor_EnableDirect(MotorId_t id, uint8_t enable)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorObj_t *obj = &s_motors[id];
    uint8_t cmd[8];
    uint16_t len = EmmProto_PackEnable(cmd, obj->state.addr, enable);

    obj->last_action = (enable != 0U) ? MOTOR_ACT_ENABLE : MOTOR_ACT_DISABLE;
    HAL_StatusTypeDef ret = BspUart_SendBlocking(obj->uart_ch, cmd, len);
    if (ret == HAL_OK)
    {
        obj->state.enabled = (enable != 0U) ? 1U : 0U;
        if (enable == 0U)
        {
            obj->state.running = 0U;
        }
    }
    return ret;
}

HAL_StatusTypeDef Emm42Motor_Enable(MotorId_t id, uint8_t enable)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorObj_t *obj = &s_motors[id];
    if (enable != 0U)
    {
        if (obj->state.enabled == 0U)
        {
            (void)Emm42Motor_ClearPosition(id);
            (void)BspUart_FlushTx(obj->uart_ch, 5U);
            HAL_Delay(3U);
        }
    }
    else
    {
        if (obj->state.enabled != 0U)
        {
            (void)Emm42Motor_EmergencyStop(id);
            (void)BspUart_FlushTx(obj->uart_ch, 5U);
            HAL_Delay(2U);
        }
    }

    return Emm42Motor_EnableDirect(id, enable);
}

static HAL_StatusTypeDef MovePulsesInternal(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                            uint32_t pulses, uint8_t is_absolute, uint8_t queue_only)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    if ((pulses == 0U) && (is_absolute == 0U))
    {
        return HAL_OK;
    }

    MotorObj_t *obj = &s_motors[id];
    if (obj->state.enabled == 0U)
    {
        (void)Emm42Motor_Enable(id, 1U);
        (void)BspUart_FlushTx(obj->uart_ch, 5U);
        HAL_Delay(3U);
    }

    obj->state.dir              = (dir != 0U) ? 1U : 0U;
    obj->state.target_rpm       = rpm;
    obj->state.in_position_flag = 0U;
    obj->last_acc               = acc;
    obj->last_pulses            = pulses;
    obj->last_abs               = is_absolute;
    obj->last_action            = MOTOR_ACT_POS;

    uint8_t hw_dir = MapHwDir(obj, obj->state.dir);
    uint8_t cmd[16];
    uint16_t len = EmmProto_PackPosPulses(cmd, obj->state.protocol, obj->state.addr,
                                          hw_dir, rpm, acc, pulses,
                                          obj->state.pulses_per_rev, is_absolute);
    if (queue_only != 0U)
    {
        return BspUart_EnqueueOnly(obj->uart_ch, cmd, len);
    }
    return BspUart_SendBlocking(obj->uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_MovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                        uint32_t pulses, uint8_t is_absolute)
{
    return MovePulsesInternal(id, dir, rpm, acc, pulses, is_absolute, 0U);
}

HAL_StatusTypeDef Emm42Motor_QueueMovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                             uint32_t pulses, uint8_t is_absolute)
{
    return MovePulsesInternal(id, dir, rpm, acc, pulses, is_absolute, 1U);
}

HAL_StatusTypeDef Emm42Motor_MoveAngleDeg(MotorId_t id, uint8_t dir, float angle_deg,
                                          uint16_t rpm, uint8_t acc, uint8_t is_absolute)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint32_t pulses = AngleToPulses(&s_motors[id], angle_deg);
    return Emm42Motor_MovePulses(id, dir, rpm, acc, pulses, is_absolute);
}

HAL_StatusTypeDef Emm42Motor_SetVelocity(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorObj_t *obj = &s_motors[id];
    obj->state.dir        = (dir != 0U) ? 1U : 0U;
    obj->state.target_rpm = rpm;
    obj->last_acc         = acc;

    if (rpm == 0U)
    {
        return Emm42Motor_Stop(id);
    }

    obj->last_action = MOTOR_ACT_VEL;
    uint8_t hw_dir   = MapHwDir(obj, obj->state.dir);
    uint8_t cmd[12];
    uint16_t len = EmmProto_PackVelocity(cmd, obj->state.protocol, obj->state.addr,
                                         hw_dir, rpm, acc);
    return BspUart_SendBlocking(obj->uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_Start(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorObj_t *obj = &s_motors[id];
    if (obj->state.enabled == 0U)
    {
        (void)Emm42Motor_Enable(id, 1U);
        (void)BspUart_FlushTx(obj->uart_ch, 5U);
        HAL_Delay(3U);
    }

    uint16_t rpm = (obj->state.target_rpm > 0U) ? obj->state.target_rpm : MOTOR_DEFAULT_RPM;
    HAL_StatusTypeDef ret = Emm42Motor_SetVelocity(id, obj->state.dir, rpm, obj->last_acc);
    if (ret == HAL_OK)
    {
        obj->state.running = 1U;
    }
    return ret;
}

HAL_StatusTypeDef Emm42Motor_Stop(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorObj_t *obj = &s_motors[id];
    obj->last_action = MOTOR_ACT_STOP;
    uint8_t hw_dir   = MapHwDir(obj, obj->state.dir);
    uint8_t dec      = (obj->last_acc > 0U) ? obj->last_acc : MOTOR_DEFAULT_DEC;
    uint8_t cmd[12];
    uint16_t len = EmmProto_PackVelocity(cmd, obj->state.protocol, obj->state.addr,
                                         hw_dir, 0U, dec);
    HAL_StatusTypeDef ret = BspUart_SendBlocking(obj->uart_ch, cmd, len);
    obj->state.running = 0U;
    return ret;
}

HAL_StatusTypeDef Emm42Motor_EmergencyStop(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorObj_t *obj = &s_motors[id];
    obj->last_action = MOTOR_ACT_STOP;
    uint8_t cmd[8];
    uint16_t len = EmmProto_PackStopNow(cmd, obj->state.addr);
    HAL_StatusTypeDef ret = BspUart_SendUrgent(obj->uart_ch, cmd, len);
    obj->state.running = 0U;
    return ret;
}

HAL_StatusTypeDef Emm42Motor_ToggleRun(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }
    return (s_motors[id].state.running != 0U) ? Emm42Motor_Stop(id) : Emm42Motor_Start(id);
}

HAL_StatusTypeDef Emm42Motor_ReadStatusFlags(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadFlags(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadStatusFlagsAsync(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadFlags(cmd, s_motors[id].state.addr);
    return BspUart_SendAsyncIT(s_motors[id].uart_ch, cmd, len);
}

uint8_t Emm42Motor_IsInPosition(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return 1U;
    return s_motors[id].state.in_position_flag;
}

HAL_StatusTypeDef Emm42Motor_ReadPhaseCurrent(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadPhaseCurrent(cmd, s_motors[id].state.addr);
    return BspUart_SendAsyncIT(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadSpeed(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadSpeed(cmd, s_motors[id].state.addr);
    return BspUart_SendAsyncIT(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadPosition(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadPos(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadConfig(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[6];
    uint16_t len = EmmProto_PackReadConfig(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadVersion(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadVersion(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ModifyMicrostep(MotorId_t id, uint8_t save_flash, uint16_t mstep)
{
    if ((id >= MOTOR_COUNT) || (IsValidMicrostep((uint32_t)mstep) == 0U))
    {
        return HAL_ERROR;
    }
    uint8_t mstep_byte = (mstep == 256U) ? 0U : (uint8_t)mstep;
    uint8_t cmd[8];
    uint16_t len = EmmProto_PackModifyMicrostep(cmd, s_motors[id].state.addr, save_flash, mstep_byte);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_SwitchLoopMode(MotorId_t id, uint8_t save_flash, uint8_t mode)
{
    if ((id >= MOTOR_COUNT) ||
        ((mode != EMM_LOOP_MODE_OPEN) && (mode != EMM_LOOP_MODE_CLOSED)))
    {
        return HAL_ERROR;
    }
    uint8_t cmd[8];
    uint16_t len = EmmProto_PackSwitchLoopMode(cmd, s_motors[id].state.addr, save_flash, mode);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ModifyOpenCurrent(MotorId_t id, uint8_t save_flash, uint16_t current_ma)
{
    if ((id >= MOTOR_COUNT) || (current_ma < 200U) || (current_ma > 3000U))
    {
        return HAL_ERROR;
    }
    uint8_t cmd[8];
    uint16_t len = EmmProto_PackModifyOpenCurrent(cmd, s_motors[id].state.addr, save_flash, current_ma);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadPid(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadPid(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ModifyPid(MotorId_t id, uint8_t save_flash,
                                       uint32_t kp, uint32_t ki, uint32_t kd)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[20];
    uint16_t len = EmmProto_PackModifyPid(cmd, s_motors[id].state.addr, save_flash, kp, ki, kd);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ReadOriginFlags(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[4];
    uint16_t len = EmmProto_PackReadOriginFlags(cmd, s_motors[id].state.addr);
    return BspUart_SendAsyncIT(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ModifyOriginConfig(MotorId_t id, uint8_t save_flash, uint8_t o_mode,
                                                uint8_t logical_dir, uint16_t o_vel, uint32_t o_tm_ms,
                                                uint16_t sl_vel, uint16_t sl_ma, uint16_t sl_ms,
                                                uint8_t pot_en)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    MotorObj_t *obj = &s_motors[id];
    uint8_t hw_dir  = MapHwDir(obj, logical_dir);
    uint8_t cmd[24];
    uint16_t len = EmmProto_PackModifyOriginConfig(cmd, obj->state.addr, save_flash, o_mode,
                                                   hw_dir, o_vel, o_tm_ms, sl_vel, sl_ma, sl_ms, pot_en);
    return BspUart_SendBlocking(obj->uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_TriggerOrigin(MotorId_t id, uint8_t o_mode, uint8_t sync_flag)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[6];
    uint16_t len = EmmProto_PackTriggerOrigin(cmd, s_motors[id].state.addr, o_mode, sync_flag);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_InterruptOrigin(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[6];
    uint16_t len = EmmProto_PackInterruptOrigin(cmd, s_motors[id].state.addr);
    return BspUart_SendUrgent(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ClearPosition(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[6];
    uint16_t len = EmmProto_PackClearPos(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

HAL_StatusTypeDef Emm42Motor_ClearStall(MotorId_t id)
{
    if (id >= MOTOR_COUNT) return HAL_ERROR;
    uint8_t cmd[6];
    uint16_t len = EmmProto_PackClearStall(cmd, s_motors[id].state.addr);
    return BspUart_SendBlocking(s_motors[id].uart_ch, cmd, len);
}

void Emm42Motor_SetTargetRPM(MotorId_t id, uint16_t rpm)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.target_rpm = rpm;
        if (s_motors[id].state.running != 0U)
        {
            (void)Emm42Motor_SetVelocity(id, s_motors[id].state.dir, rpm, s_motors[id].last_acc);
        }
    }
}

void Emm42Motor_SetDirection(MotorId_t id, uint8_t dir)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.dir = (dir != 0U) ? 1U : 0U;
        if (s_motors[id].state.running != 0U)
        {
            (void)Emm42Motor_SetVelocity(id, s_motors[id].state.dir,
                                         s_motors[id].state.target_rpm, s_motors[id].last_acc);
        }
    }
}

void Emm42Motor_SetProtocol(MotorId_t id, Emm42_Protocol_t proto)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.protocol = proto;
    }
}

void Emm42Motor_SetRunningFlag(MotorId_t id, uint8_t running)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.running = (running != 0U) ? 1U : 0U;
    }
}

void Emm42Motor_ClearEnabledFlag(MotorId_t id)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.enabled = 0U;
    }
}

uint32_t Emm42Motor_GetPulsesPerRev(MotorId_t id)
{
    if ((id < MOTOR_COUNT) && (s_motors[id].state.pulses_per_rev > 0UL))
    {
        return s_motors[id].state.pulses_per_rev;
    }
    return MOTOR_PULSES_PER_REV;
}

uint8_t Emm42Motor_IsAnyEnabled(void)
{
    for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
    {
        if (s_motors[i].state.enabled != 0U)
        {
            return 1U;
        }
    }
    return 0U;
}

const MotorState_t *Emm42Motor_GetState(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return NULL;
    }
    return &s_motors[id].state;
}
