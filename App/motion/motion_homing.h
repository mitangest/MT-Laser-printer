/**
  ******************************************************************************
  * @file    motion_homing.h
  * @brief   二段式高精度限位回零状态机（含上电自动校准 + 快找/回退/慢触精校）
  ******************************************************************************
  */

#ifndef __MOTION_HOMING_H
#define __MOTION_HOMING_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stdint.h>

typedef struct
{
    void (*enable_all)(uint8_t enable);
    void (*estop_all)(void);
    void (*set_toast)(const char *msg);
    void (*request_menu)(UiMenu_t menu, uint8_t sub_idx, uint8_t wait_release);
    void (*mark_ui_dirty)(uint8_t immediate_flush);
    void (*notify_urgent)(void);
} HomingHooks_t;

void MotionHoming_Init(const HomingHooks_t *hooks);

/* 配置上电自动执行一次 XY 双轴精校 */
void MotionHoming_StartBootAuto(uint32_t now);

/* 手动启动回零模式：0=X左限位, 1=Y前限位, 2=XY双轴连校 */
void MotionHoming_StartMode(uint8_t mode_idx, uint32_t now);

/* 中止正在进行的回零并重置状态 */
void MotionHoming_Abort(uint32_t now, uint8_t schedule_reanchor);

/* 将 HOMING_DONE 复位为 HOMING_IDLE（切页或切换选项时调用） */
void MotionHoming_ClearDoneFlag(void);

/* 周期驱动回零状态机 */
void MotionHoming_Update(uint32_t now);

/* 状态查询 */
uint8_t       MotionHoming_IsBusy(void);
HomingState_t MotionHoming_GetState(void);
uint8_t       MotionHoming_IsXYSeq(void);
uint8_t       MotionHoming_IsBootHoming(void);

#ifdef __cplusplus
}
#endif

#endif /* __MOTION_HOMING_H */
