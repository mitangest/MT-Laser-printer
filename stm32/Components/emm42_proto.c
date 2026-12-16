/**
  ******************************************************************************
  * @file    emm42_proto.c
  * @brief   张大头 Emm_V5 / X42_V2 闭环步进电机协议帧打包实现
  ******************************************************************************
  */

#include "emm42_proto.h"
#include "app_config.h"

uint8_t EmmProto_ExpectedRespLen(uint8_t cmd_code)
{
    switch (cmd_code)
    {
    case EMM_CMD_READ_CONFIG:
        return EMM_CONFIG_RESP_LEN;
    case EMM_CMD_READ_ORIGIN_CFG:
        return EMM_ORIGIN_CFG_RESP_LEN;
    case EMM_CMD_READ_PID:
        return EMM_PID_RESP_LEN;
    case EMM_CMD_READ_POS:
        return EMM_POS_RESP_LEN;
    case EMM_CMD_READ_SPEED:
        return EMM_SPEED_RESP_LEN;
    case EMM_CMD_READ_PHASE_CUR:
        return EMM_PHASE_CUR_RESP_LEN;
    case EMM_CMD_READ_VERSION:
        return EMM_VERSION_RESP_LEN;
    case EMM_CMD_ERROR_REPLY:
    case EMM_CMD_CLEAR_POS:
    case EMM_CMD_CLEAR_STALL:
    case EMM_CMD_READ_FLAGS:
    case EMM_CMD_READ_ORIGIN_FLAGS:
    case EMM_CMD_MODIFY_OPEN_CUR:
    case EMM_CMD_SWITCH_LOOP_MODE:
    case EMM_CMD_MODIFY_PID:
    case EMM_CMD_MODIFY_ORIGIN_CFG:
    case EMM_CMD_MODIFY_MICROSTEP:
    case EMM_CMD_TRIGGER_ORIGIN:
    case EMM_CMD_INTERRUPT_ORIGIN:
    case EMM_CMD_ENABLE_CTRL:
    case EMM_CMD_VEL_CTRL:
    case EMM_CMD_POS_BYPASS_V2:
    case EMM_CMD_POS_CTRL:
    case EMM_CMD_STOP_NOW:
        return 4U;
    default:
        return 0U;
    }
}

uint16_t EmmProto_PackEnable(uint8_t *out_buf, uint8_t addr, uint8_t enable)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_ENABLE_CTRL;
    out_buf[2] = 0xABU;
    out_buf[3] = (enable != 0U) ? 0x01U : 0x00U;
    out_buf[4] = 0x00U;
    out_buf[5] = MOTOR_CHECKSUM_FIXED;
    return 6U;
}

uint16_t EmmProto_PackStopNow(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_STOP_NOW;
    out_buf[2] = 0x98U;
    out_buf[3] = 0x00U;
    out_buf[4] = MOTOR_CHECKSUM_FIXED;
    return 5U;
}

uint16_t EmmProto_PackVelocity(uint8_t *out_buf, Emm42_Protocol_t proto, uint8_t addr,
                               uint8_t hw_dir, uint16_t rpm, uint8_t acc)
{
    if (proto == EMM42_PROTO_X42_V2)
    {
        uint16_t v_ramp = MOTOR_DEFAULT_VRAMP;
        out_buf[0] = addr;
        out_buf[1] = EMM_CMD_VEL_CTRL;
        out_buf[2] = hw_dir;
        out_buf[3] = (uint8_t)(v_ramp >> 8);
        out_buf[4] = (uint8_t)(v_ramp & 0xFFU);
        out_buf[5] = (uint8_t)(rpm >> 8);
        out_buf[6] = (uint8_t)(rpm & 0xFFU);
        out_buf[7] = 0x00U;
        out_buf[8] = MOTOR_CHECKSUM_FIXED;
        return 9U;
    }

    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_VEL_CTRL;
    out_buf[2] = hw_dir;
    out_buf[3] = (uint8_t)(rpm >> 8);
    out_buf[4] = (uint8_t)(rpm & 0xFFU);
    out_buf[5] = acc;
    out_buf[6] = 0x00U;
    out_buf[7] = MOTOR_CHECKSUM_FIXED;
    return 8U;
}

uint16_t EmmProto_PackPosPulses(uint8_t *out_buf, Emm42_Protocol_t proto, uint8_t addr,
                                uint8_t hw_dir, uint16_t rpm, uint8_t acc,
                                uint32_t pulses, uint32_t ppr, uint8_t is_absolute)
{
    if (proto == EMM42_PROTO_X42_V2)
    {
        uint32_t safe_ppr = (ppr > 0UL) ? ppr : MOTOR_PULSES_PER_REV;
        uint32_t deg_x10  = (uint32_t)(((uint64_t)pulses * 3600ULL) / safe_ppr);
        uint16_t vel_x10  = (rpm > 6500U) ? 65000U : (uint16_t)(rpm * 10U);

        out_buf[0]  = addr;
        out_buf[1]  = EMM_CMD_POS_BYPASS_V2;
        out_buf[2]  = hw_dir;
        out_buf[3]  = (uint8_t)(vel_x10 >> 8);
        out_buf[4]  = (uint8_t)(vel_x10 & 0xFFU);
        out_buf[5]  = (uint8_t)(deg_x10 >> 24);
        out_buf[6]  = (uint8_t)(deg_x10 >> 16);
        out_buf[7]  = (uint8_t)(deg_x10 >> 8);
        out_buf[8]  = (uint8_t)(deg_x10 & 0xFFU);
        out_buf[9]  = (is_absolute != 0U) ? 0x01U : 0x00U;
        out_buf[10] = 0x00U;
        out_buf[11] = MOTOR_CHECKSUM_FIXED;
        return 12U;
    }

    out_buf[0]  = addr;
    out_buf[1]  = EMM_CMD_POS_CTRL;
    out_buf[2]  = hw_dir;
    out_buf[3]  = (uint8_t)(rpm >> 8);
    out_buf[4]  = (uint8_t)(rpm & 0xFFU);
    out_buf[5]  = acc;
    out_buf[6]  = (uint8_t)(pulses >> 24);
    out_buf[7]  = (uint8_t)(pulses >> 16);
    out_buf[8]  = (uint8_t)(pulses >> 8);
    out_buf[9]  = (uint8_t)(pulses & 0xFFU);
    out_buf[10] = (is_absolute != 0U) ? 0x01U : 0x00U;
    out_buf[11] = 0x00U;
    out_buf[12] = MOTOR_CHECKSUM_FIXED;
    return 13U;
}

uint16_t EmmProto_PackReadFlags(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_FLAGS;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackReadPhaseCurrent(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_PHASE_CUR;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackReadSpeed(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_SPEED;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackReadPos(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_POS;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackReadConfig(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_CONFIG;
    out_buf[2] = 0x6CU;
    out_buf[3] = MOTOR_CHECKSUM_FIXED;
    return 4U;
}

uint16_t EmmProto_PackReadVersion(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_VERSION;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackModifyOpenCurrent(uint8_t *out_buf, uint8_t addr, uint8_t save_flash, uint16_t current_ma)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_MODIFY_OPEN_CUR;
    out_buf[2] = 0x33U;
    out_buf[3] = (save_flash != 0U) ? 0x01U : 0x00U;
    out_buf[4] = (uint8_t)(current_ma >> 8);
    out_buf[5] = (uint8_t)(current_ma & 0xFFU);
    out_buf[6] = MOTOR_CHECKSUM_FIXED;
    return 7U;
}

uint16_t EmmProto_PackSwitchLoopMode(uint8_t *out_buf, uint8_t addr, uint8_t save_flash, uint8_t mode)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_SWITCH_LOOP_MODE;
    out_buf[2] = 0x69U;
    out_buf[3] = (save_flash != 0U) ? 0x01U : 0x00U;
    out_buf[4] = mode;
    out_buf[5] = MOTOR_CHECKSUM_FIXED;
    return 6U;
}

uint16_t EmmProto_PackModifyMicrostep(uint8_t *out_buf, uint8_t addr, uint8_t save_flash, uint8_t mstep_byte)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_MODIFY_MICROSTEP;
    out_buf[2] = 0x8AU;
    out_buf[3] = (save_flash != 0U) ? 0x01U : 0x00U;
    out_buf[4] = mstep_byte;
    out_buf[5] = MOTOR_CHECKSUM_FIXED;
    return 6U;
}

uint16_t EmmProto_PackReadPid(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_PID;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackModifyPid(uint8_t *out_buf, uint8_t addr, uint8_t save_flash,
                                uint32_t kp, uint32_t ki, uint32_t kd)
{
    out_buf[0]  = addr;
    out_buf[1]  = EMM_CMD_MODIFY_PID;
    out_buf[2]  = 0xC3U;
    out_buf[3]  = (save_flash != 0U) ? 0x01U : 0x00U;
    out_buf[4]  = (uint8_t)(kp >> 24);
    out_buf[5]  = (uint8_t)(kp >> 16);
    out_buf[6]  = (uint8_t)(kp >> 8);
    out_buf[7]  = (uint8_t)(kp & 0xFFU);
    out_buf[8]  = (uint8_t)(ki >> 24);
    out_buf[9]  = (uint8_t)(ki >> 16);
    out_buf[10] = (uint8_t)(ki >> 8);
    out_buf[11] = (uint8_t)(ki & 0xFFU);
    out_buf[12] = (uint8_t)(kd >> 24);
    out_buf[13] = (uint8_t)(kd >> 16);
    out_buf[14] = (uint8_t)(kd >> 8);
    out_buf[15] = (uint8_t)(kd & 0xFFU);
    out_buf[16] = MOTOR_CHECKSUM_FIXED;
    return 17U;
}

uint16_t EmmProto_PackReadOriginConfig(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_ORIGIN_CFG;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackReadOriginFlags(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_READ_ORIGIN_FLAGS;
    out_buf[2] = MOTOR_CHECKSUM_FIXED;
    return 3U;
}

uint16_t EmmProto_PackModifyOriginConfig(uint8_t *out_buf, uint8_t addr, uint8_t save_flash,
                                         uint8_t o_mode, uint8_t hw_dir, uint16_t o_vel,
                                         uint32_t o_tm_ms, uint16_t sl_vel, uint16_t sl_ma,
                                         uint16_t sl_ms, uint8_t pot_en)
{
    out_buf[0]  = addr;
    out_buf[1]  = EMM_CMD_MODIFY_ORIGIN_CFG;
    out_buf[2]  = 0xAEU;
    out_buf[3]  = (save_flash != 0U) ? 0x01U : 0x00U;
    out_buf[4]  = o_mode;
    out_buf[5]  = (hw_dir != 0U) ? 0x01U : 0x00U;
    out_buf[6]  = (uint8_t)(o_vel >> 8);
    out_buf[7]  = (uint8_t)(o_vel & 0xFFU);
    out_buf[8]  = (uint8_t)(o_tm_ms >> 24);
    out_buf[9]  = (uint8_t)(o_tm_ms >> 16);
    out_buf[10] = (uint8_t)(o_tm_ms >> 8);
    out_buf[11] = (uint8_t)(o_tm_ms & 0xFFU);
    out_buf[12] = (uint8_t)(sl_vel >> 8);
    out_buf[13] = (uint8_t)(sl_vel & 0xFFU);
    out_buf[14] = (uint8_t)(sl_ma >> 8);
    out_buf[15] = (uint8_t)(sl_ma & 0xFFU);
    out_buf[16] = (uint8_t)(sl_ms >> 8);
    out_buf[17] = (uint8_t)(sl_ms & 0xFFU);
    out_buf[18] = (pot_en != 0U) ? 0x01U : 0x00U;
    out_buf[19] = MOTOR_CHECKSUM_FIXED;
    return 20U;
}

uint16_t EmmProto_PackTriggerOrigin(uint8_t *out_buf, uint8_t addr, uint8_t o_mode, uint8_t sync_flag)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_TRIGGER_ORIGIN;
    out_buf[2] = o_mode;
    out_buf[3] = (sync_flag != 0U) ? 0x01U : 0x00U;
    out_buf[4] = MOTOR_CHECKSUM_FIXED;
    return 5U;
}

uint16_t EmmProto_PackInterruptOrigin(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_INTERRUPT_ORIGIN;
    out_buf[2] = 0x48U;
    out_buf[3] = MOTOR_CHECKSUM_FIXED;
    return 4U;
}

uint16_t EmmProto_PackClearPos(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_CLEAR_POS;
    out_buf[2] = 0x6DU;
    out_buf[3] = MOTOR_CHECKSUM_FIXED;
    return 4U;
}

uint16_t EmmProto_PackClearStall(uint8_t *out_buf, uint8_t addr)
{
    out_buf[0] = addr;
    out_buf[1] = EMM_CMD_CLEAR_STALL;
    out_buf[2] = 0x52U;
    out_buf[3] = MOTOR_CHECKSUM_FIXED;
    return 4U;
}
