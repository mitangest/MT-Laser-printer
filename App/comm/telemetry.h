/**
  ******************************************************************************
  * @file    telemetry.h
  * @brief   ESP32-B 非阻塞状态遥测上报模块（$CXY,...*CS\r\n）
  ******************************************************************************
  */

#ifndef __TELEMETRY_H
#define __TELEMETRY_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stdint.h>

typedef struct
{
    UiMenu_t    (*get_cur_menu)(void);
    DemoShape_t (*get_demo_cursor)(void);
} TelemetryUiHooks_t;

void Telemetry_Init(const TelemetryUiHooks_t *ui_hooks);

/* 标记发生状态跳变或按键事件，下一帧按 25ms 最小间隔尽快上报 */
void Telemetry_RequestUrgent(void);

/* 周期推送遥测帧（内部自带空闲 80ms / 运动 55ms / 紧急 25ms 节流与异步发包检查） */
void Telemetry_Tick(uint32_t now);

#ifdef __cplusplus
}
#endif

#endif /* __TELEMETRY_H */
