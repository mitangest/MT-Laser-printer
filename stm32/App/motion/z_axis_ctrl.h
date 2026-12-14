/**
  ******************************************************************************
  * @file    z_axis_ctrl.h
  * @brief   电机 3（Z 轴丝杆，12 mm/圈）独立控制、向上碰撞回零(0x9A)与向下电流测高(0x27)模块
  ******************************************************************************
  */

#ifndef __Z_AXIS_CTRL_H
#define __Z_AXIS_CTRL_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include "main.h"
#include <stdint.h>

typedef struct
{
    MotionEventCb_t       notify_event;
    MotionUrgentTelemCb_t notify_urgent;
} ZAxisHooks_t;

void ZAxis_Init(const ZAxisHooks_t *hooks);

/* 远程按住升降、设零与清除标定接口 */
HAL_StatusTypeDef ZAxis_SetRemoteHold(ZHoldDir_t dir, uint16_t rpm, uint32_t now);
void              ZAxis_StopRemote(void);
HAL_StatusTypeDef ZAxis_Zero(void);
void              ZAxis_ClearHomed(void);

/* 混合电流检测任务接口：
 *   - ZAxis_StartHome : 向上回零（Emm42 V5.0 内置 0x9A 无限位碰撞回零 + 向下微退设零）
 *   - ZAxis_StartProbe: 向下检测料板高度（STM32 50Hz 轮询 0x27 相电流 + 触碰即停记录高度 + 向上安全回退）
 */
HAL_StatusTypeDef ZAxis_StartHome(uint32_t now);
HAL_StatusTypeDef ZAxis_StartProbe(uint32_t now);
/* 精准毫米绝对定位（打印前料高就位与多遍切割换层，严格限制在 [-Z_MAX_DOWN_MM, 0.0]） */
HAL_StatusTypeDef ZAxis_GotoMm(float z_mm, uint16_t rpm, uint32_t now);

/* 在线参数读写与校验 */
void              ZAxis_GetConfig(ZCurrentConfig_t *out_cfg);
uint8_t           ZAxis_ValidateConfig(const ZCurrentConfig_t *cfg);
HAL_StatusTypeDef ZAxis_SetConfig(const ZCurrentConfig_t *cfg);

/* 锚点同步、中止坐标锁存、延迟重锚定、强停与急停 */
void ZAxis_SyncZeroAnchorHere(void);
void ZAxis_ScheduleReanchor(uint32_t now);
void ZAxis_LatchAbortPosition(uint32_t now);
void ZAxis_AbortAll(uint32_t now, uint8_t send_estop, const char *reason);
void ZAxis_ForceHardwareStop(uint32_t now);

/* 1 ms 高频安全守护（下探相电流超阈值即时刹停）与 10 ms 周期状态机更新 */
void ZAxis_SafetyTick(uint32_t now);
void ZAxis_Update(uint32_t now);

/* 只读状态查询（供遥测与未来打印执行器读取） */
ZHoldDir_t ZAxis_GetHoldDir(void);
void       ZAxis_GetRemoteTarget(ZHoldDir_t *out_dir, uint16_t *out_rpm);
ZOpMode_t  ZAxis_GetOpMode(void);
float      ZAxis_GetCurrentTurns(void);
float      ZAxis_GetCurrentMm(void);
uint8_t    ZAxis_IsActive(void);
uint8_t    ZAxis_IsAutoOpActive(void);
uint8_t    ZAxis_IsHomed(void);
uint8_t    ZAxis_GetLiveCurrentMa(uint32_t now, uint16_t *out_ma);
uint8_t    ZAxis_GetLastProbeMm(float *out_mm, float *out_turns);

#ifdef __cplusplus
}
#endif

#endif /* __Z_AXIS_CTRL_H */
