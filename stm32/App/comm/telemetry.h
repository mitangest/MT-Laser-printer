/**
  ******************************************************************************
  * @file    telemetry.h
  * @brief   USB 非阻塞状态遥测上报模块（@3,TEL,...*CRC16\r\n）
  ******************************************************************************
  */

#ifndef __TELEMETRY_H
#define __TELEMETRY_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* 初始化遥测模块（默认关闭周期遥测，HELLO 后显式 TEL=ON） */
void Telemetry_Init(void);

/* 开启或暂停周期遥测推送（OTA 切换前或静默调试时可关闭） */
void Telemetry_SetEnabled(uint8_t enabled);
uint8_t Telemetry_IsEnabled(void);

/* 标记发生状态跳变或按键事件，下一帧按 25ms 最小间隔尽快上报 */
void Telemetry_RequestUrgent(void);

/* 忽略周期节流，立即发送一帧当前遥测（响应 TEL=NOW 指令） */
void Telemetry_ForceSendNow(void);

/* 周期推送遥测帧（内部自带空闲 80ms / 运动 55ms / 紧急 25ms 节流与异步发包检查） */
void Telemetry_Tick(uint32_t now);

#ifdef __cplusplus
}
#endif

#endif /* __TELEMETRY_H */
