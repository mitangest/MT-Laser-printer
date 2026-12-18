/**
  ******************************************************************************
  * @file    corexy_kinematics.h
  * @brief   CoreXY 运动学正逆解、毫米↔脉冲换算、绝对锚点与双电机同步控制
  ******************************************************************************
  */

#ifndef __COREXY_KINEMATICS_H
#define __COREXY_KINEMATICS_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include "main.h"

typedef struct
{
    float    cur_x_mm;
    float    cur_y_mm;
    float    abs_anchor_x_mm;
    float    abs_anchor_y_mm;
    int32_t  last_cmd_abs_p[2];
    int32_t  last_disp_x_mm10;
    int32_t  last_disp_y_mm10;
    uint32_t reanchor_after_estop_ms;
    uint8_t  x_homed_ok;
    uint8_t  y_homed_ok;
    uint8_t  origin_valid;
    float    skew_xy;        /* XY 正交斜切补偿系数 tan(Δθ)，正值抵消左下↔右上 BD>AC 拉长 */
    uint8_t  skew_bypass;    /* 1=回零寻限位期间临时旁路斜切补偿，避免单轴寻零误触另一轴限位 */
} CoreXYKinState_t;

void CoreXYKin_Init(void);
CoreXYKinState_t *CoreXYKin_GetStateMut(void);
const CoreXYKinState_t *CoreXYKin_GetState(void);

/* 数学与方向辅助 */
int32_t CoreXYKin_RoundToInt32(float val);
CoordHoldDir_t CoreXYKin_NearestOctant(float ux, float uy);
void CoreXYKin_DirToUnitVec(CoordHoldDir_t dir, float rem_ux, float rem_uy,
                            float *out_ux, float *out_uy);
float CoreXYKin_MotorSpeedScale(float ux, float uy);

/* Emm42 V5.0 原生加减速曲线时间与实时位移/速度正演（供光栅/矢量单次长目标 0xFD 共用） */
uint32_t CoreXYKin_CalcCurveMoveTimeMs(float motor_dist_mm, uint16_t dom_rpm, uint8_t acc);
void     CoreXYKin_EvalCurveState(float elapsed_ms, float total_dist_mm, float total_ms,
                                  float cruise_v_mms, float t_acc_ms,
                                  float *out_dist_mm, float *out_vel_mms);

/* 编码器绝对零点同步与位置变动通知（返回 1 表示 0.1mm 显示值变化） */
uint8_t CoreXYKin_CheckCoordDispChanged(void);
void CoreXYKin_SyncCmdAbsPulsesToCurrent(void);
void CoreXYKin_SyncZeroAnchorHere(void);
void CoreXYKin_ScheduleReanchorAfterEstop(uint32_t now);
void CoreXYKin_ClearPendingReanchor(void);
void CoreXYKin_ProcessPendingReanchor(uint32_t now, uint8_t system_is_idle);

/* 双电机绝对脉冲闭环直达指定目标坐标 (target_x_mm, target_y_mm)，与真实规划坐标解耦 */
HAL_StatusTypeDef CoreXYKin_MoveToAbsTargetMM(float target_x_mm, float target_y_mm,
                                              uint16_t rpm, uint8_t acc, uint8_t force_send);

/* 双电机绝对脉冲闭环直达当前 (cur_x_mm, cur_y_mm) */
HAL_StatusTypeDef CoreXYKin_MoveToAbsCurrentMM(uint16_t rpm, uint8_t acc, uint8_t force_send);

/* 记录/查询最近一次向 M1/M2 发送串口帧的时间戳（供 0x0A/0xFD/0x27 防粘包间隔判断） */
void     CoreXYKin_NoteTx(uint32_t now);
uint8_t  CoreXYKin_HasTxTimestamp(void);
uint32_t CoreXYKin_GetLastTxMs(void);

/* 查询最近一次 CoreXYKin_MoveToAbsTargetMM 实际双电机（含 skew_xy 斜切补偿与整数 RPM 取整）最大曲线耗时 (ms) */
uint32_t CoreXYKin_GetLastCurveMoveMs(void);

/* 双电机独立角度相对运动（用于回零释放微动开关等） */
HAL_StatusTypeDef CoreXYKin_DualMoveAngleDeg(uint8_t dir1, float angle1_deg,
                                             uint8_t dir2, float angle2_deg,
                                             uint16_t rpm, uint8_t acc);

/* XY 正交斜切补偿参数读写与回零旁路控制 */
void  CoreXYKin_SetSkewXY(float skew_xy);
float CoreXYKin_GetSkewXY(void);
void  CoreXYKin_SetSkewBypass(uint8_t bypass);

#ifdef __cplusplus
}
#endif

#endif /* __COREXY_KINEMATICS_H */
