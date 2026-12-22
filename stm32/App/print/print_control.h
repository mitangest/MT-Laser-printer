/**
 * @file    print_control.h
 * @brief   STM32 精准闭环矢量打印引擎（64 段规划队列 + 单次长目标 0xFD 曲线直达 + 零前瞻微曲线流 + 1 kHz 动态 PWM）
 *
 * 保留全部既定 C 接口与数据结构，扩展单次曲线直达、到位闭环确认、机械阻尼稳态窗与 TIM6 1 kHz 中断调光，
 * 既支持 STM32 FreeRTOS 10 ms 运动环 + 1 kHz TIM6 中断实时驱动，也支持宿主机独立单元测试全路径验证。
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
#define PRINT_MIN_FEED_UM_S         500UL     /* 0.5 mm/s 最小合法路径速度（实机 1 RPM ≈ 0.67 mm/s） */
#define PRINT_MAX_FEED_UM_S         100000UL  /* 100.0 mm/s 最大合法路径速度 */
#define PRINT_XY_MIN_RPM            1U        /* 矢量慢速切割最小驱动转速 (1 RPM ≈ 0.67 mm/s，不再被 8 RPM = 5.33 mm/s 卡死) */
#define PRINT_FINAL_SETTLE_MS       60U       /* 末段完成后机械到位稳定窗 (ms) */
#define PRINT_SHORT_RAPID_SETTLE_MS 15U       /* 极短空移 (<0.8 mm，如密集排线换行) 后快速机械阻尼窗 (ms) */
#define PRINT_RAPID_SETTLE_MS       50U       /* 常规空移到位后开光前机械阻尼稳定窗 (ms) */
#define PRINT_RAPID_Y_SETTLE_MS     100U      /* 含显著 Y 向高速运动后阻尼稳定窗 (ms，覆盖 ~1 个 10 Hz 周期) */
#define PRINT_CORNER_SETTLE_MS      35U       /* 锐角 (>35°) 低速拐角机械阻尼稳定窗 (ms) */
#define PRINT_VEC_CURVE_ACC         232U      /* 矢量雕刻默认/基准 0xFD 曲线加减速档位 (1.2 ms/RPM) */
#define PRINT_VEC_SHORT_ACC_MAX     252U      /* 高速短雕刻段最大曲线加速档位 (0.2 ms/RPM，防止 80 mm/s 短线加速拖成 102 ms 压死激光功率) */
#define PRINT_RAPID_CURVE_ACC       216U      /* 空移段默认柔和曲线加减速档位 (2.0 ms/RPM，抑制 Y 龙门急停悬臂冲击) */
#define PRINT_ZV_SHAPER_PERIOD_MS   100.0f    /* 连续时间 ZV 零振动输入整形目标周期 T0 (实测 Y 向主共振 ~10.0 Hz) */
#define PRINT_DIODE_THRESH_PERMILLE 45U       /* 40W 蓝光二极管起辉死区线性化偏置 (4.5%，借鉴 FluidNC speed_map) */
#define PRINT_UART_ALIGN_MS         2U        /* 默认 0xFD 串口发射+Emm42 起转响应对齐延时 (ms，可通过 RLAG 实时覆盖) */
#define PRINT_LASER_ON_DWELL_MS       4U        /* 矢量起笔/出角激光起辉预热等待 (ms，防止电光延迟导致起笔虚断) */
#define PRINT_LASER_OFF_HOLD_MS       3U        /* 高速雕刻 (>15 mm/s) 终点极短温和收口等待 (ms，闭合细字拐角且绝不烧穿排线边缘) */
#define PRINT_ENGRAVE_HOLD_MAX_PERMILLE 90U     /* 高速雕刻默认 M4 模式下起止点托底功率上限 (90‰，防高功率密排线边缘积热烧穿) */
#define PRINT_SLOW_CUT_OFF_HOLD_MS    10U       /* 慢速切割 (<=15 mm/s) 确认到位后拐角收口保持等待 (ms，确保拐角完全切透) */
#define PRINT_SLOW_CUT_V_MMS          15.0f     /* 慢速切割判定速度阈值 (mm/s) */
#define PRINT_INPOS_WAIT_MAX_MS       250U      /* 闭环到位标志 in_position_flag 基础等待上限 (ms) */
#define PRINT_INPOS_WAIT_HARD_CAP_MS  2500U     /* 长行程慢速切割闭环到位等待硬安全上限 (ms，防失联无限开光) */
#define PRINT_INPOS_POLL_INTERVAL_MS  20U       /* 理论终点后周期性轮询 0x3A 真实到位标志间隔 (ms) */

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

    /* 精准闭环矢量引擎扩展钩子（可为 NULL，未注册时自动兼容回退至 move_xy_abs） */
    void     (*sync_pos_mm)(float cur_x_mm, float cur_y_mm);
    uint8_t  (*move_xy_curve)(float target_x_mm, float target_y_mm,
                              uint16_t rpm, uint8_t acc, uint8_t force_send);
    uint8_t  (*is_xy_in_position)(void);
    void     (*poll_xy_flags)(void);
    void     (*set_laser_isr)(uint16_t permille);
    uint32_t (*get_last_curve_ms)(void);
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
void PrintControl_Isr1kHz(void);

/* 扩展状态、40W 动态功率底限与外部硬故障注入接口 */
uint8_t PrintControl_IsActive(void);
uint8_t PrintControl_IsExecuting(void);
uint8_t PrintControl_IsSingleShotMoving(void);
uint8_t PrintControl_IsPollingFlags(void);
PrintResult_t PrintControl_SetMinPower(uint16_t min_power_permille);
void  PrintControl_SetShaperFreqHz(float hz);
float PrintControl_GetShaperFreqHz(void);
void  PrintControl_SetPhaseLagMs(float lag_ms);
float PrintControl_GetPhaseLagMs(void);
void  PrintControl_SetMechBacklashMm(float bl_mm);
float PrintControl_GetMechBacklashMm(void);
float PrintControl_CalcEffectiveLagMs(float speed_mms);
void PrintControl_NotifyFault(PrintFaultCode_t fault, const char *detail);
const char *PrintControl_StateName(PrintState_t state);
const char *PrintControl_FaultName(PrintFaultCode_t fault);

#ifdef __cplusplus
}
#endif
#endif
