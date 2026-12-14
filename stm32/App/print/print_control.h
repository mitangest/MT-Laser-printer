/**
 * @file    print_control.h
 * @brief   STM32 实时打印队列、前瞻衔接规划、40W 速度联动动态调光与硬安全执行契约
 *
 * 保留全部既定 C 接口与数据结构，扩展故障码枚举、最小动态功率配置与硬件钩子注入，
 * 既支持 STM32 FreeRTOS 10 ms 运动环实时驱动，也支持宿主机独立单元测试全路径验证。
 */
#ifndef PRINT_CONTROL_H
#define PRINT_CONTROL_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define PRINT_QUEUE_CAPACITY        64U       /* 静态环形规划队列容量（段） */
#define PRINT_PREFILL_MIN_SEGMENTS  16U       /* Start 前最小预填充段数（不足总段数时取 total_segments） */
#define PRINT_IDEMP_HISTORY_SIZE    16U       /* 最近 16 段 (segment_id, crc32) 幂等去重历史表 */
#define PRINT_MIN_FEED_UM_S         500UL     /* 0.5 mm/s 最小合法路径速度 */
#define PRINT_MAX_FEED_UM_S         100000UL  /* 100.0 mm/s 最大合法路径速度 */
#define PRINT_FINAL_SETTLE_MS       60U       /* 末段完成后机械到位稳定窗 (ms) */

typedef enum {
    PRINT_RESULT_OK = 0,
    PRINT_RESULT_BAD_ARGUMENT,
    PRINT_RESULT_BAD_STATE,
    PRINT_RESULT_BUSY,
    PRINT_RESULT_QUEUE_FULL,
    PRINT_RESULT_SEQUENCE,
    PRINT_RESULT_INTERLOCK,
    PRINT_RESULT_UNSUPPORTED
} PrintResult_t;

typedef enum {
    PRINT_STATE_IDLE = 0,
    PRINT_STATE_BUFFERING,
    PRINT_STATE_RUNNING,
    PRINT_STATE_PAUSING,
    PRINT_STATE_PAUSED,
    PRINT_STATE_COMPLETED,
    PRINT_STATE_ABORTED,
    PRINT_STATE_FAULT
} PrintState_t;

typedef enum {
    PRINT_FAULT_NONE           = 0U,
    PRINT_FAULT_HARD_LIMIT     = 1U,
    PRINT_FAULT_XY_OVERCURRENT = 2U,
    PRINT_FAULT_OVER_TEMP      = 3U,
    PRINT_FAULT_MOTOR_FAULT    = 4U,
    PRINT_FAULT_UNDERRUN       = 5U,
    PRINT_FAULT_LINK_LOST      = 6U
} PrintFaultCode_t;

/* Host supplies ordered absolute endpoints; firmware performs real-time
 * coordinated execution. All positions are work-coordinate micrometres.
 * Feed is path speed in micrometres/second, NOT motor RPM. */
typedef struct {
    uint32_t job_id;          /* nonzero, unique for this connected session */
    uint32_t segment_id;      /* 1..total_segments, no wrap */
    int32_t x_um;
    int32_t y_um;
    int32_t z_um;
    uint32_t feed_um_s;       /* >0; validated against machine limits */
    uint16_t laser_permille;  /* 0..1000; 0 means travel with laser off */
    uint16_t fan_permille;    /* 0..1000 */
} PrintSegment_t;

typedef struct {
    uint32_t job_id;
    uint32_t total_segments; /* >0, known before Begin; no infinite stream */
} PrintJob_t;

typedef struct {
    PrintState_t state;
    uint32_t job_id;
    uint32_t accepted_segment_id;  /* copied into queue, not yet executed */
    uint32_t completed_segment_id; /* completed by defined execution criterion */
    uint32_t active_segment_id;    /* 0 if none */
    uint32_t queue_free;
    uint32_t fault_code;           /* PrintFaultCode_t */
    uint8_t input_closed;          /* FinishInput received successfully */
} PrintStatus_t;

/* 底层运动、激光、排烟与事件回调注入（由 motion_manager 或宿主机单测注册） */
typedef struct {
    uint8_t  (*check_interlock)(void);
    void     (*get_current_pos_um)(int32_t *x_um, int32_t *y_um, int32_t *z_um);
    uint8_t  (*move_xy_abs)(float cur_x_mm, float cur_y_mm, float look_x_mm, float look_y_mm,
                            uint16_t rpm, uint8_t force_send);
    uint8_t  (*start_z_goto)(float z_mm, uint16_t rpm, uint32_t now_ms);
    uint8_t  (*is_z_busy)(void);
    void     (*stop_all_motors)(uint32_t now_ms);
    void     (*set_laser)(uint16_t permille);
    void     (*set_fan)(uint8_t enabled);
    void     (*update_rt_rpm)(uint16_t rpm);
    void     (*notify_event)(const char *code, const char *detail);
    void     (*notify_urgent)(void);
} PrintControlHooks_t;

/* 核心生命周期与流控执行接口 */
void PrintControl_Init(void);
void PrintControl_SetHooks(const PrintControlHooks_t *hooks);
PrintResult_t PrintControl_Begin(const PrintJob_t *job);
PrintResult_t PrintControl_Submit(const PrintSegment_t *segment);
PrintResult_t PrintControl_Start(uint32_t job_id);
PrintResult_t PrintControl_Pause(uint32_t job_id);
PrintResult_t PrintControl_Resume(uint32_t job_id);
PrintResult_t PrintControl_FinishInput(uint32_t job_id);
/* Abort: laser off, queued work invalidated, stop motion; never auto-resume. */
void PrintControl_Abort(void);
void PrintControl_GetStatus(PrintStatus_t *status);
void PrintControl_Tick(uint32_t now_ms);

/* 扩展状态、40W 动态功率底限与外部硬故障注入接口 */
uint8_t PrintControl_IsActive(void);
uint8_t PrintControl_IsExecuting(void);
PrintResult_t PrintControl_SetMinPower(uint16_t min_power_permille);
void PrintControl_NotifyFault(PrintFaultCode_t fault, const char *detail);
const char *PrintControl_StateName(PrintState_t state);
const char *PrintControl_FaultName(PrintFaultCode_t fault);

#ifdef __cplusplus
}
#endif
#endif
