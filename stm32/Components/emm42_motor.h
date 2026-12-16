/**
  ******************************************************************************
  * @file    emm42_motor.h
  * @brief   三路张大头闭环步进电机对象驱动层（协议收发、状态管理、自动适配）
  ******************************************************************************
  */

#ifndef __EMM42_MOTOR_H
#define __EMM42_MOTOR_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include "main.h"

/* 初始化三台电机上下文并预读配置 */
void Emm42Motor_InitAll(void);

/* 排空并解析指定/全部电机串口应答帧 */
void Emm42Motor_ProcessRx(MotorId_t id, uint32_t now);
void Emm42Motor_ProcessAllRx(uint32_t now);

/* 单电机控制接口 */
HAL_StatusTypeDef Emm42Motor_Enable(MotorId_t id, uint8_t enable);
HAL_StatusTypeDef Emm42Motor_EnableDirect(MotorId_t id, uint8_t enable);
HAL_StatusTypeDef Emm42Motor_MovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                        uint32_t pulses, uint8_t is_absolute);
/* 仅将位置模式 0xFD 帧装入串口发送队列（配合 BspUart_KickDualTx 实现 CoreXY 双轴同步启动） */
HAL_StatusTypeDef Emm42Motor_QueueMovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                             uint32_t pulses, uint8_t is_absolute);
HAL_StatusTypeDef Emm42Motor_MoveAngleDeg(MotorId_t id, uint8_t dir, float angle_deg,
                                          uint16_t rpm, uint8_t acc, uint8_t is_absolute);
HAL_StatusTypeDef Emm42Motor_SetVelocity(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef Emm42Motor_Start(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_Stop(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_EmergencyStop(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ToggleRun(MotorId_t id);

/* 查询与辅助命令 */
HAL_StatusTypeDef Emm42Motor_ReadStatusFlags(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ReadStatusFlagsAsync(MotorId_t id);
uint8_t           Emm42Motor_IsInPosition(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ReadPhaseCurrent(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ReadSpeed(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ReadPosition(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ReadConfig(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ReadVersion(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ModifyMicrostep(MotorId_t id, uint8_t save_flash, uint16_t mstep);
HAL_StatusTypeDef Emm42Motor_SwitchLoopMode(MotorId_t id, uint8_t save_flash, uint8_t mode);
HAL_StatusTypeDef Emm42Motor_ModifyOpenCurrent(MotorId_t id, uint8_t save_flash, uint16_t current_ma);
HAL_StatusTypeDef Emm42Motor_ReadPid(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ModifyPid(MotorId_t id, uint8_t save_flash,
                                       uint32_t kp, uint32_t ki, uint32_t kd);
HAL_StatusTypeDef Emm42Motor_ReadOriginFlags(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ModifyOriginConfig(MotorId_t id, uint8_t save_flash, uint8_t o_mode,
                                                uint8_t logical_dir, uint16_t o_vel, uint32_t o_tm_ms,
                                                uint16_t sl_vel, uint16_t sl_ma, uint16_t sl_ms,
                                                uint8_t pot_en);
HAL_StatusTypeDef Emm42Motor_TriggerOrigin(MotorId_t id, uint8_t o_mode, uint8_t sync_flag);
HAL_StatusTypeDef Emm42Motor_InterruptOrigin(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ClearPosition(MotorId_t id);
HAL_StatusTypeDef Emm42Motor_ClearStall(MotorId_t id);

/* 参数与状态访问 */
void Emm42Motor_SetTargetRPM(MotorId_t id, uint16_t rpm);
void Emm42Motor_SetDirection(MotorId_t id, uint8_t dir);
void Emm42Motor_SetProtocol(MotorId_t id, Emm42_Protocol_t proto);
void Emm42Motor_SetRunningFlag(MotorId_t id, uint8_t running);
void Emm42Motor_ClearEnabledFlag(MotorId_t id);
uint32_t Emm42Motor_GetPulsesPerRev(MotorId_t id);
uint8_t  Emm42Motor_IsAnyEnabled(void);
const MotorState_t *Emm42Motor_GetState(MotorId_t id);

#ifdef __cplusplus
}
#endif

#endif /* __EMM42_MOTOR_H */
