/**
  ******************************************************************************
  * @file    z_axis_ctrl.h
  * @brief   电机 3（Z 轴丝杆）独立 100Hz 0xFD 绝对脉冲角度环控制模块
  ******************************************************************************
  */

#ifndef __Z_AXIS_CTRL_H
#define __Z_AXIS_CTRL_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stdint.h>

void ZAxis_Init(void);
void ZAxis_SetUrgentTelemCallback(MotionUrgentTelemCb_t cb);

/* 远程按住升降与清零指令接口 */
void ZAxis_SetRemoteHold(ZHoldDir_t dir, uint16_t rpm, uint32_t now);
void ZAxis_StopRemote(void);
void ZAxis_Zero(void);

/* 锚点同步、中止坐标锁存与急停 */
void ZAxis_SyncZeroAnchorHere(void);
void ZAxis_LatchAbortPosition(uint32_t now);
void ZAxis_AbortAll(uint32_t now, uint8_t send_estop);

/* 周期更新（建议 10ms 调度） */
void ZAxis_Update(uint32_t now);

/* 只读状态查询 */
ZHoldDir_t ZAxis_GetHoldDir(void);
float      ZAxis_GetCurrentTurns(void);
uint8_t    ZAxis_IsActive(void);

#ifdef __cplusplus
}
#endif

#endif /* __Z_AXIS_CTRL_H */
