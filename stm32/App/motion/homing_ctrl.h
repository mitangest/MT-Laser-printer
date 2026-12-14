/**
  ******************************************************************************
  * @file    homing_ctrl.h
  * @brief   CoreXY 左上角常开限位（PB1=X、PB0=Y）消抖监控与双段精准自动回零控制器
  *
  * 回零序列（顺序执行 X -> Y，不动 Z 轴）：
  *   1. 若启动时限位已触发：直接进入退离阶段（防卡死/短接保护）
  *   2. 一段粗寻零（-X/-Y, 45 rpm）：1 ms 消抖捕获限位后立即停双电机并稳定 100 ms
  *   3. 退离微动开关（+X/+Y, 20 rpm）：等待限位释放后再退离 4.0 mm
  *   4. 二段慢寻零（-X/-Y, 12 rpm）：高精度二次触碰后停稳
  *   5. 释放清零（+X/+Y, 1.5 mm）：脱离微动开关压片并设该轴为 0.0 mm、重锚定编码器零点
  ******************************************************************************
  */
#ifndef __HOMING_CTRL_H
#define __HOMING_CTRL_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include "main.h"

typedef struct
{
    void    (*ensure_enabled_anchored)(void);
    void    (*force_reenable_xy)(void);
    void    (*stop_xy_motors)(void);
    void    (*snapshot_xy_pos_ack)(uint32_t *m1_seq, uint32_t *m2_seq);
    uint8_t (*check_xy_pos_ack)(uint32_t m1_base, uint32_t m2_base, uint8_t *out_rejected);
    void    (*notify_event)(const char *event_code, const char *detail);
    void    (*notify_urgent)(void);
    void    (*update_rt_rpm)(uint16_t rpm);
} HomingHooks_t;

void Homing_Init(const HomingHooks_t *hooks);

/* 1 ms 高频采样：刷新 PB1/PB0 消抖限位状态；若正在回零且触碰目标限位则立即刹停双电机 */
void Homing_SafetyTick(uint32_t now);

/* 10 ms 运动控制周期：推进双段回零状态机 */
void Homing_Update(uint32_t now);

/* 启动自动回零（仅支持 XY / X / Y，不触碰 Z 轴） */
HAL_StatusTypeDef Homing_Start(HomeAxes_t axes, uint32_t now);

/* 中止回零（ESTOP / STOP / 松轴时调用；emit_event=1 时发送 HOME_ABORT 事件） */
void Homing_Abort(uint8_t emit_event, const char *reason);

/* 状态查询 */
uint8_t Homing_IsActive(void);
uint8_t Homing_IsXLimitTriggered(void);
uint8_t Homing_IsYLimitTriggered(void);

#ifdef __cplusplus
}
#endif

#endif /* __HOMING_CTRL_H */
