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
#include "print_control.h"
#include "raster_engine.h"

typedef struct
{
    MotionEventCb_t       notify_event;
    MotionUrgentTelemCb_t notify_urgent;
    void                (*laser_off)(void);
    void                (*set_laser)(uint16_t permille);
    void                (*set_fan)(uint8_t enabled);
} MotionHooks_t;

/* 初始化运动状态机与全部下属子模块（CoreXY、Z轴、轨迹插补） */
void Motion_Init(const MotionHooks_t *hooks);

/* ======================== 单写者统一命令分发入口 ======================== */
/* 未来迁移 FreeRTOS 时只需将本函数改为投递至 MotionCmdQueue 即可 */
HAL_StatusTypeDef Motion_DispatchCmd(const MotionCmd_t *cmd, uint32_t now);

/* ======================== 调度器周期驱动接口 ======================== */
/* 1 ms 高频守护：急停后编码器重锚定、软限位保护 */
void Motion_SafetyTick(uint32_t now);

/* 10 ms 运动控制周期：远程八向与摇杆插补、Z轴100Hz角度环、GOTO定位插补 */
void Motion_ControlTick(uint32_t now);

/* 500 ms 保活维护：首次操作前松轴守护、空闲时电机 0x42 真实细分自动重试 */
void Motion_KeepAliveTick(uint32_t now);

/* ======================== 状态协同接口 ======================== */
void        Motion_SetWaitRelease(void);
void        Motion_MarkUserInteracted(void);

/* ======================== 只读状态查询与快照 ======================== */
MotionMode_t Motion_GetMode(void);
uint8_t      Motion_IsAllEnabled(void);
void         Motion_GetSnapshot(MotionSnapshot_t *out);

/* Z 轴、XY 过流与正交斜切补偿参数读写（线程安全） */
void              Motion_GetZConfig(ZCurrentConfig_t *out_cfg);
HAL_StatusTypeDef Motion_SetZConfig(const ZCurrentConfig_t *cfg);
void              Motion_GetXYOvercurrentConfig(XYOvercurrentConfig_t *out_cfg);
uint8_t           Motion_ValidateXYOvercurrentConfig(const XYOvercurrentConfig_t *cfg);
HAL_StatusTypeDef Motion_SetXYOvercurrentConfig(const XYOvercurrentConfig_t *cfg);

/* XY 双电机 Emm42 V5.0 细分与位置环 PID (0x21 / 0x4A) 在线读取与调优 */
typedef struct
{
    uint16_t m1_microsteps;
    uint16_t m2_microsteps;
    uint8_t  m1_pid_valid;
    uint32_t m1_kp;
    uint32_t m1_ki;
    uint32_t m1_kd;
    uint8_t  m2_pid_valid;
    uint32_t m2_kp;
    uint32_t m2_ki;
    uint32_t m2_kd;
} MotorPidSnapshot_t;

HAL_StatusTypeDef Motion_ReadXYPid(MotorPidSnapshot_t *out);
HAL_StatusTypeDef Motion_SetXYPid(uint8_t mask, uint8_t save_flash,
                                  uint32_t kp, uint32_t ki, uint32_t kd,
                                  MotorPidSnapshot_t *out);

/* XY 双电机 Emm42 V5.0 驱动配置诊断 (0x42/0x1F)、细分切换 (0x84) 与开闭环切换 (0x46/0x44) */
typedef struct
{
    uint8_t  m1_cfg_valid;
    uint8_t  m1_ver_valid;
    uint8_t  m1_fw_ver;
    uint8_t  m1_hw_ver;
    uint8_t  m1_pul_mode;
    uint16_t m1_microsteps;
    uint8_t  m1_mstep_interp;
    uint16_t m1_open_ma;
    uint16_t m1_limit_ma;
    uint16_t m1_pos_win_ddeg;
    uint8_t  m2_cfg_valid;
    uint8_t  m2_ver_valid;
    uint8_t  m2_fw_ver;
    uint8_t  m2_hw_ver;
    uint8_t  m2_pul_mode;
    uint16_t m2_microsteps;
    uint8_t  m2_mstep_interp;
    uint16_t m2_open_ma;
    uint16_t m2_limit_ma;
    uint16_t m2_pos_win_ddeg;
} MotorDrvSnapshot_t;

HAL_StatusTypeDef Motion_ReadXYDrvConfig(MotorDrvSnapshot_t *out);
HAL_StatusTypeDef Motion_SetXYMicrostep(uint16_t mstep, uint8_t save_flash,
                                        MotorDrvSnapshot_t *out);
HAL_StatusTypeDef Motion_SetXYLoopMode(uint8_t mode_closed, uint16_t open_ma,
                                       uint8_t save_flash, MotorDrvSnapshot_t *out);

/* 实时打印队列与执行器接口（线程安全） */
PrintResult_t Motion_PrintBegin(const PrintJob_t *job);
PrintResult_t Motion_PrintSubmit(const PrintSegment_t *segment);
PrintResult_t Motion_PrintStart(uint32_t job_id);
PrintResult_t Motion_PrintPause(uint32_t job_id);
PrintResult_t Motion_PrintResume(uint32_t job_id);
PrintResult_t Motion_PrintFinishInput(uint32_t job_id);
void          Motion_PrintAbort(void);
void          Motion_PrintGetStatus(PrintStatus_t *out);
PrintResult_t Motion_PrintSetMinPower(uint16_t min_power_permille);
void          Motion_PrintNotifyFault(PrintFaultCode_t fault, const char *detail);
uint8_t       Motion_PrintIsActive(void);

/* 硬件光栅扫描引擎接口（线程安全，复用 PRINT_PAUSE/RESUME/ABORT/STAT 与遥测） */
PrintResult_t Motion_RasterBegin(const RasterSessionCfg_t *cfg);
PrintResult_t Motion_RasterSubmitRow(const RasterRowHeader_t *hdr, const char *hex_data,
                                     uint8_t *out_row_done, uint16_t *out_received_px);
PrintResult_t Motion_RasterSubmitRowCont(uint32_t job_id, uint32_t row_id, uint16_t offset_px,
                                         const char *hex_data,
                                         uint8_t *out_row_done, uint16_t *out_received_px);
PrintResult_t Motion_RasterFinishInput(uint32_t job_id);

/* 弱光瞄准与 SHT4x 过温保护协同接口 */
void          Motion_ClearAim(void);
void          Motion_TouchAimActivity(uint32_t now);
void          Motion_UpdateTemperature(int16_t temp_deci_c, uint8_t valid, uint32_t now);
uint8_t       Motion_IsOverTemp(void);

#ifdef __cplusplus
}
#endif

#endif /* __MOTION_MANAGER_H */
