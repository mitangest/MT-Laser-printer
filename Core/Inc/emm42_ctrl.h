/**
  ******************************************************************************
  * @file    emm42_ctrl.h
  * @brief   CoreXY + Z轴丝杆三电机控制系统对外兼容门面头文件
  *          所有配置宏已收敛至 App/app_config.h，公共类型收敛至 App/app_types.h，
  *          实现已按分层架构解耦至 BSP/、Components/ 与 App/ 目录。
  ******************************************************************************
  */

#ifndef __EMM42_CTRL_H
#define __EMM42_CTRL_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_config.h"
#include "app_types.h"
#include "bsp_input.h"
#include "main.h"

/* ======================== 对外控制接口（兼容原有调用方） ======================== */

void Emm42_Init(void);
void Emm42_Process(void);

/* 单电机控制接口 */
HAL_StatusTypeDef Emm42_MotorEnable(MotorId_t id, uint8_t enable);
HAL_StatusTypeDef Emm42_MotorMovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                        uint32_t pulses, uint8_t is_absolute);
HAL_StatusTypeDef Emm42_MotorMoveAngleDeg(MotorId_t id, uint8_t dir, float angle_deg,
                                          uint16_t rpm, uint8_t acc, uint8_t is_absolute);
HAL_StatusTypeDef Emm42_MotorSetVelocity(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef Emm42_MotorStart(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorStop(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorEmergencyStop(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorToggleRun(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorReadStatusFlags(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorReadPosition(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorReadConfig(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorClearPosition(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorClearStall(MotorId_t id);

/* CoreXY 四向点动与二维坐标接口 */
HAL_StatusTypeDef Emm42_DualMoveAngleDeg(uint8_t dir1, float angle1_deg,
                                         uint8_t dir2, float angle2_deg,
                                         uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef CoreXY_MoveLeftTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveRightTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveBackTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveFrontTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveDeltaXY_MM(float dx_mm, float dy_mm, uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef CoreXY_StartGotoMM(float target_x_mm, float target_y_mm, uint16_t max_rpm);
void CoreXY_StopGoto(void);
uint8_t CoreXY_IsGotoActive(void);

/* 菜单 3 图形演示控制接口（兼容原 Circle 接口名） */
void CoreXY_DemoStart(DemoShape_t shape);
void CoreXY_DemoStop(void);
void CoreXY_DemoToggle(DemoShape_t shape);
uint8_t CoreXY_IsDemoActive(void);
void CoreXY_CircleStart(void);
void CoreXY_CircleStop(void);
void CoreXY_CircleToggle(void);
uint8_t CoreXY_IsCircleActive(void);

/* 限位开关与实时坐标状态查询（左上角校准点为 (0,0)，向右 X+，向下 Y+，单位 mm） */
uint8_t CoreXY_IsLimitXTriggered(void);
uint8_t CoreXY_IsLimitYTriggered(void);
void CoreXY_GetCurrentPositionMM(float *out_x_mm, float *out_y_mm);

/* 参数配置与全局使能急停接口 */
void Emm42_MotorSetTargetRPM(MotorId_t id, uint16_t rpm);
void Emm42_MotorSetDirection(MotorId_t id, uint8_t dir);
void Emm42_MotorSetProtocol(MotorId_t id, Emm42_Protocol_t proto);
const MotorState_t *Emm42_GetMotorState(MotorId_t id);

void Emm42_SetAllEnable(uint8_t enable);
void Emm42_ToggleAllEnable(void);
void Emm42_StopAll(void);
void Emm42_EmergencyStopAll(void);
uint8_t Emm42_IsAllEnabled(void);

#ifdef __cplusplus
}
#endif

#endif /* __EMM42_CTRL_H */
