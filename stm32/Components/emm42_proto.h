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
#define EMM_CMD_READ_POS            0x36U
#define EMM_CMD_READ_FLAGS          0x3AU
#define EMM_CMD_READ_CONFIG         0x42U
#define EMM_CMD_ENABLE_CTRL         0xF3U
#define EMM_CMD_VEL_CTRL            0xF6U
#define EMM_CMD_POS_BYPASS_V2       0xFBU
#define EMM_CMD_POS_CTRL            0xFDU
#define EMM_CMD_STOP_NOW            0xFEU

/* 应答状态码 */
#define EMM_STATUS_OK               0x02U
#define EMM_STATUS_IN_POS           0x9FU
#define EMM_STATUS_COND_NOT_MET     0xE2U
#define EMM_STATUS_BAD_FORMAT       0xEEU

/* 固定长度定义 */
#define EMM_POS_RESP_LEN            8U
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
uint16_t EmmProto_PackReadPos(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackReadConfig(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackClearPos(uint8_t *out_buf, uint8_t addr);
uint16_t EmmProto_PackClearStall(uint8_t *out_buf, uint8_t addr);

#ifdef __cplusplus
}
#endif

#endif /* __EMM42_PROTO_H */
