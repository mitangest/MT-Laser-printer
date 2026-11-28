/**
  ******************************************************************************
  * @file    motion_traj.h
  * @brief   CoreXY 轨迹插补引擎（S 曲线定点 GOTO + 7 种 2 圈内多图形演示）
  ******************************************************************************
  */

#ifndef __MOTION_TRAJ_H
#define __MOTION_TRAJ_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include "main.h"

typedef struct
{
    void (*ensure_enabled_anchored)(void);
    void (*estop_all)(void);
    void (*set_toast)(const char *msg);
    void (*mark_ui_dirty)(uint8_t immediate_flush);
    void (*notify_coord_changed)(void);
    void (*notify_urgent)(void);
    void (*update_rt_rpm)(uint16_t rpm);
} TrajHooks_t;

void MotionTraj_Init(const TrajHooks_t *hooks);

/* ---------- GOTO 定点 S 曲线插补 ---------- */
HAL_StatusTypeDef MotionTraj_GotoStart(float target_x_mm, float target_y_mm, uint16_t max_rpm);
void    MotionTraj_GotoStop(void);
void    MotionTraj_GotoForceIdle(void);
void    MotionTraj_GotoLatchAbort(uint32_t now);
void    MotionTraj_GotoSafetyCheck(uint32_t now);
void    MotionTraj_GotoUpdate(uint32_t now);
uint8_t MotionTraj_IsGotoActive(void);

/* ---------- 7 种图形轨迹演示 ---------- */
uint8_t     MotionTraj_DemoStart(DemoShape_t shape);
void        MotionTraj_DemoStop(void);
void        MotionTraj_DemoForceIdle(void);
void        MotionTraj_DemoLatchAbort(uint32_t now);
void        MotionTraj_DemoSafetyCheck(uint32_t now);
void        MotionTraj_DemoUpdate(uint32_t now);
DemoPhase_t MotionTraj_GetDemoPhase(void);
DemoShape_t MotionTraj_GetDemoShape(void);
uint8_t     MotionTraj_IsDemoActive(void);

/* 获取图形菜单显示名称 */
const char *MotionTraj_GetShapeName(DemoShape_t shape);

#ifdef __cplusplus
}
#endif

#endif /* __MOTION_TRAJ_H */
