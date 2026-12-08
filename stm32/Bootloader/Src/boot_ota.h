/**
  ******************************************************************************
  * @file    boot_ota.h
  * @brief   Bootloader 二进制分片升级协议解析与会话状态机
  ******************************************************************************
  */

#ifndef __BOOT_OTA_H
#define __BOOT_OTA_H

#ifdef __cplusplus
extern "C" {
#endif

#include "boot_shared.h"
#include "ota_proto.h"
#include <stdint.h>

/* 初始化 OTA 会话状态机 */
void BootOta_Init(BootReason_t enter_reason, uint8_t app_valid, uint32_t cur_app_ver, uint8_t reserved);

/* 主动发送 OTA_EVT_READY (0x80) 就绪广播帧 */
void BootOta_SendReadyEvent(void);

/* 轮询解析 USB 接收字节并推进 OTA 状态机；断连后需重新 BEGIN */
void BootOta_Poll(uint32_t now);

/* 查询主机是否已与 Bootloader 成功握手（收到过任意合法帧） */
uint8_t BootOta_IsHostConnected(void);

/* 查询是否正在接收固件数据（用于 LED 快闪指示） */
uint8_t BootOta_IsReceiving(void);

/* 查询主机是否请求重启进入新 App */
uint8_t BootOta_IsRebootRequested(void);

#ifdef __cplusplus
}
#endif

#endif /* __BOOT_OTA_H */
