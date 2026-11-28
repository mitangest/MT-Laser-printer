/**
  ******************************************************************************
  * @file    motion_manager.h
  * @brief   统一运动状态机仲裁器与单写者命令分发入口
  ******************************************************************************
  */

#ifndef __MOTION_MANAGER_H
#define __MOTION_MANAGER_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include "main.h"

typedef struct
{
    MotionToastCb_t       set_toast;
    MotionMenuReqCb_t     request_menu;
    MotionUiDirtyCb_t     mark_ui_dirty;      /* pos_only=0:普通脏, 1:仅坐标脏, 2:立即同步刷屏 */
    MotionUrgentTelemCb_t notify_urgent;
} MotionHooks_t;

/* 初始化运动状态机与全部下属子模块（CoreXY、Z轴、回零、轨迹插补） */
void Motion_Init(const MotionHooks_t *hooks);

/* 启动上电自动 XY 双轴精校流程 */
void Motion_StartBootHoming(uint32_t now);

/* ======================== 单写者统一命令分发入口 ======================== */
/* 未来迁移 FreeRTOS 时只需将本函数改为投递至 MotionCmdQueue 即可 */
HAL_StatusTypeDef Motion_DispatchCmd(const MotionCmd_t *cmd, uint32_t now);

/* ======================== 调度器周期驱动接口 ======================== */
/* 1 ms 高频安全守护：回零状态机、限位急停检查、点动保护、急停重锚定 */
void Motion_SafetyTick(uint32_t now);

/* 10 ms 运动控制周期：菜单1长按/摇杆插补、Z轴100Hz角度环、GOTO与多图形插补 */
void Motion_ControlTick(uint32_t now);

/* 500 ms 保活维护：首次操作前松轴守护、空闲时电机 0x42 真实细分自动重试 */
void Motion_KeepAliveTick(uint32_t now);

/* ======================== 与 UI 协同接口 ======================== */
void Motion_SetCoordMenuActive(uint8_t active, uint8_t wait_release);
void Motion_SetWaitRelease(void);
void Motion_MarkUserInteracted(void);
void Motion_ClearHomingDoneFlag(void);

/* ======================== 只读状态查询与快照 ======================== */
MotionMode_t Motion_GetMode(void);
uint8_t      Motion_IsBusyForMenuSwitch(void);
uint8_t      Motion_IsAllEnabled(void);
void         Motion_GetSnapshot(MotionSnapshot_t *out);

#ifdef __cplusplus
}
#endif

#endif /* __MOTION_MANAGER_H */
