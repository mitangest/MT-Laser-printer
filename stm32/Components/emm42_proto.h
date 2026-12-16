/**
  ******************************************************************************
  * @file    emm42_proto.h
  * @brief   张大头 Emm_V5 / X42_V2 闭环步进电机串口协议编解码定义
  ******************************************************************************
  */

#ifndef __EMM42_PROTO_H
#define __EMM42_PROTO_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stdint.h>

/* 协议功能码 */
#define EMM_CMD_ERROR_REPLY         0x00U
#define EMM_CMD_CLEAR_POS           0x0AU
#define EMM_CMD_CLEAR_STALL         0x0EU
#define EMM_CMD_READ_VERSION        0x1FU
#define EMM_CMD_READ_PID            0x21U
#define EMM_CMD_READ_ORIGIN_CFG     0x22U
#define EMM_CMD_READ_PHASE_CUR      0x27U
#define EMM_CMD_READ_SPEED          0x35U
#define EMM_CMD_READ_POS            0x36U
#define EMM_CMD_READ_FLAGS          0x3AU
#define EMM_CMD_READ_ORIGIN_FLAGS   0x3BU
#define EMM_CMD_READ_CONFIG         0x42U
#define EMM_CMD_MODIFY_OPEN_CUR     0x44U
#define EMM_CMD_SWITCH_LOOP_MODE    0x46U
#define EMM_CMD_MODIFY_PID          0x4AU
#define EMM_CMD_MODIFY_ORIGIN_CFG   0x4CU
#define EMM_CMD_MODIFY_MICROSTEP    0x84U
#define EMM_CMD_TRIGGER_ORIGIN      0x9AU
#define EMM_CMD_INTERRUPT_ORIGIN    0x9CU
#define EMM_CMD_ENABLE_CTRL         0xF3U
#define EMM_CMD_VEL_CTRL            0xF6U
#define EMM_CMD_POS_BYPASS_V2       0xFBU
#define EMM_CMD_POS_CTRL            0xFDU
#define EMM_CMD_STOP_NOW            0xFEU

/* 原点回零模式与标志位（0x9A / 0x3B） */
#define EMM_ORIGIN_MODE_NEAREST     0x00U
#define EMM_ORIGIN_MODE_DIR         0x01U
#define EMM_ORIGIN_MODE_SENLESS     0x02U   /* 多圈无限位碰撞回零 */
#define EMM_ORIGIN_MODE_ENDSTOP     0x03U

#define EMM_ORIGIN_FLAG_ENC_READY   0x01U
#define EMM_ORIGIN_FLAG_CAL_READY   0x02U
#define EMM_ORIGIN_FLAG_HOMING      0x04U
#define EMM_ORIGIN_FLAG_FAILED      0x08U

/* 应答状态码 */
#define EMM_STATUS_OK               0x02U
#define EMM_STATUS_IN_POS           0x9FU
#define EMM_STATUS_COND_NOT_MET     0xE2U
#define EMM_STATUS_BAD_FORMAT       0xEEU

/* 开环/闭环控制模式（0x46 0x69） */
#define EMM_LOOP_MODE_OPEN          0x01U
#define EMM_LOOP_MODE_CLOSED        0x02U

/* 固定长度定义 */
#define EMM_VERSION_RESP_LEN        5U
#define EMM_PHASE_CUR_RESP_LEN      5U
#define EMM_SPEED_RESP_LEN          6U
#define EMM_POS_RESP_LEN            8U
#define EMM_PID_RESP_LEN            15U
#define EMM_ORIGIN_CFG_RESP_LEN     18U
#define EMM_CONFIG_RESP_LEN         33U
#define EMM_CONFIG_PARAM_COUNT      21U

/* 根据功能码返回期望应答帧长度（未知返回 0） */
uint8_t EmmProto_ExpectedRespLen(uint8_t cmd_code);

/* 构建各类控制与查询帧，返回写入字节数 */
uint16_t EmmProto_PackEnable(uint8_t *out_buf, uint8_t addr, uint8_t enable);
uint16_t EmmProto_PackStopNow(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackVelocity(uint8_t *out_buf, Emm42_Protocol_t proto, uint8_t addr,
                               uint8_t hw_dir, uint16_t rpm, uint8_t acc);
uint16_t EmmProto_PackPosPulses(uint8_t *out_buf, Emm42_Protocol_t proto, uint8_t addr,
                                uint8_t hw_dir, uint16_t rpm, uint8_t acc,
                                uint32_t pulses, uint32_t ppr, uint8_t is_absolute);
uint16_t EmmProto_PackReadFlags(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadPhaseCurrent(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadSpeed(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadPos(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadConfig(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadVersion(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackModifyOpenCurrent(uint8_t *out_buf, uint8_t addr, uint8_t save_flash, uint16_t current_ma);
uint16_t EmmProto_PackSwitchLoopMode(uint8_t *out_buf, uint8_t addr, uint8_t save_flash, uint8_t mode);
uint16_t EmmProto_PackModifyMicrostep(uint8_t *out_buf, uint8_t addr, uint8_t save_flash, uint8_t mstep_byte);
uint16_t EmmProto_PackReadPid(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackModifyPid(uint8_t *out_buf, uint8_t addr, uint8_t save_flash,
                                uint32_t kp, uint32_t ki, uint32_t kd);
uint16_t EmmProto_PackReadOriginConfig(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadOriginFlags(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackModifyOriginConfig(uint8_t *out_buf, uint8_t addr, uint8_t save_flash,
                                         uint8_t o_mode, uint8_t hw_dir, uint16_t o_vel,
                                         uint32_t o_tm_ms, uint16_t sl_vel, uint16_t sl_ma,
                                         uint16_t sl_ms, uint8_t pot_en);
uint16_t EmmProto_PackTriggerOrigin(uint8_t *out_buf, uint8_t addr, uint8_t o_mode, uint8_t sync_flag);
uint16_t EmmProto_PackInterruptOrigin(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackClearPos(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackClearStall(uint8_t *out_buf, uint8_t addr);

#ifdef __cplusplus
}
#endif

#endif /* __EMM42_PROTO_H */
