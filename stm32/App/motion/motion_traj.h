/**
  ******************************************************************************
  * @file    motion_traj.h
  * @brief   CoreXY S 曲线定点 GOTO 插补接口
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
    void (*notify_event)(const char *event_code, const char *detail);
    void (*notify_urgent)(void);
    void (*update_rt_rpm)(uint16_t rpm);
} TrajHooks_t;

void MotionTraj_Init(const TrajHooks_t *hooks);

/* ---------- GOTO 定点 S 曲线插补 ---------- */
HAL_StatusTypeDef MotionTraj_GotoStart(float target_x_mm, float target_y_mm, uint16_t max_rpm);
void    MotionTraj_GotoStop(void);
void    MotionTraj_GotoForceIdle(void);
void    MotionTraj_GotoLatchAbort(uint32_t now);
void    MotionTraj_GotoUpdate(uint32_t now);
uint8_t MotionTraj_IsGotoActive(void);
uint8_t MotionTraj_IsMovingNegX(void);
uint8_t MotionTraj_IsMovingNegY(void);

#ifdef __cplusplus
}
#endif

#endif /* __MOTION_TRAJ_H */
