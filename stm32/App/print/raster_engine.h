/**
  ******************************************************************************
  * @file    raster_engine.h
  * @brief   STM32 硬件光栅扫描引擎（16 行静态环缓冲 + 4-bit 16级灰度 + 1 kHz TIM6 亚像素实时调光）
  *
  * 参考成熟激光雕刻机硬件扫描架构：
  *   - 逐行高速空移至过冲起点 -> 25 ms 机械阻尼稳定 -> 单次长目标 0xFD 原生曲线扫描（可选 10 ms 线性流回退）
  *   - 扫描期间由 TIM6 1.000 kHz 中断按实时位置亚像素直写 TIM5->CCR4（10 kHz PWM），零串口抖动
  *   - 支持双向回差补偿 (backlash_um)、二值/16级灰度像素格式、暂停续打（不重烧已曝光像素）与全安全联锁
  ******************************************************************************
  */

#ifndef RASTER_ENGINE_H
#define RASTER_ENGINE_H

#include "print_control.h"
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define RASTER_QUEUE_CAP          16U     /* 静态行缓冲槽位数 */
#define RASTER_MAX_ROW_PX         2240U   /* 单行最大像素数（0.125 mm/px 覆盖 280 mm 全幅面，0.05 mm/px 覆盖 112 mm） */
#define RASTER_ROW_PIXEL_BYTES    RASTER_MAX_ROW_PX /* 2240 B/行，每字节存 1 个 8-bit 256 级灰度像素 (0..255) */
#define RASTER_MIN_RPM            15U
#define RASTER_MAX_RPM            300U
#define RASTER_MIN_PW_UM          50UL    /* 0.05 mm 最小像素步距 */
#define RASTER_MAX_PW_UM          1000UL  /* 1.00 mm 最大像素步距 */
#define RASTER_MIN_OVERSCAN_UM    1000UL  /* 1.0 mm 最小过冲 */
#define RASTER_MAX_OVERSCAN_UM    15000UL /* 15.0 mm 最大过冲 */
#define RASTER_MAX_BACKLASH_UM    3000UL  /* 3.0 mm 最大双向回差补偿 */
#define RASTER_SETTLE_MS             45U     /* X/Y 常规微步换行后的机械阻尼稳定窗 (ms，兼顾防振与高速二维码精雕效率) */
#define RASTER_DIAG_MICRO_SETTLE_MS  25U     /* 45°/135° 单电机极微步换行 (<=0.40 mm) 轻量阻尼窗 (ms，零双轴激振) */
#define RASTER_RAPID_BIG_SETTLE_MS   100U    /* 跨区/大跳变空移后的完整周期阻尼窗 (ms，覆盖 ~1 个 10 Hz 周期) */
#define RASTER_FINAL_SETTLE_MS       60U     /* 末行完成后机械到位稳态窗 (ms) */
#define RASTER_INPOS_WAIT_MAX_MS     250U    /* 单次 0xFD 到位确认上限超时 (ms，适配 64 细分重载整定) */
#define RASTER_SWEEP_CURVE_ACC       236U    /* 扫描基准/兜底曲线加减速档位 (低速回退) */
#define RASTER_RAPID_CURVE_ACC       216U    /* 空移默认柔和曲线加减速档位 (2.0 ms/RPM) */
#define RASTER_MICRO_STEP_RPM        25U     /* 常规微小换行 (<=0.5 mm) 极柔和转速 (16.7 mm/s)，零悬臂冲击 */
#define RASTER_RAPID_Y_MAX_RPM       68U     /* 含 Y 分量跨区空移转速上限 (45 mm/s) */
#define RASTER_RAPID_MAX_RPM         100U    /* 纯 X 跨区空移最大转速 (66.7 mm/s) */
#define RASTER_ZV_SHAPER_PERIOD_MS   100.0f  /* 单周期 ZV 零振动目标斜坡时长 (10 Hz 零点，窄过冲回退) */
#define RASTER_EI_SHAPER_PERIOD_MS   200.0f  /* 宽带双周期 EI 等效零振斜坡时长 (同时归零 10 Hz 与 15 Hz 分裂共振双峰) */
#define RASTER_DIODE_THRESH_PERMILLE 45U     /* 40W 蓝光二极管起辉死区线性化偏置 (4.5%，16 级灰度过渡更细腻) */

typedef enum
{
    RASTER_FMT_BINARY_1BIT = 0U, /* 'B': 1 hex = 4 pixels MSB-first (0 -> 0, 1 -> 255) */
    RASTER_FMT_GRAY_4BIT   = 1U, /* 'G': 1 hex = 1 pixel (0..15 -> 0..255 兼容 16 级灰度) */
    RASTER_FMT_GRAY_8BIT   = 2U  /* '8': 2 hex = 1 pixel (0x00..0xFF 256 级真灰度) */
} RasterPixelFmt_t;

typedef enum
{
    RASTER_SWEEP_SINGLE_SHOT = 0U, /* 默认：单次长目标 0xFD 原生 20 kHz FOC 曲线扫描（最丝滑） */
    RASTER_SWEEP_LINEAR_10MS = 1U  /* 回退：10 ms 零前瞻绝对位置流式扫描（与 lc 方案一致） */
} RasterSweepMode_t;

typedef enum
{
    RASTER_AXIS_X    = 0U, /* 默认：沿 X 轴横向逐行扫描，Y 轴微步换行 */
    RASTER_AXIS_Y    = 1U, /* 沿 Y 轴纵向逐列扫描，X 轴微步换列（抑制 X 轴微振） */
    RASTER_AXIS_D45  = 2U, /* 沿 +45° 斜向单电机扫描（左上->右下，主用 M1 电机，无双电机波浪） */
    RASTER_AXIS_D135 = 3U  /* 沿 135° 斜向单电机扫描（左下->右上，主用 M2 电机，无双电机波浪） */
} RasterScanAxis_t;

typedef struct
{
    uint32_t job_id;
    uint32_t total_rows;
    uint16_t rpm;
    uint16_t max_permille;
    uint32_t overscan_um;
    uint32_t backlash_um;
    uint8_t  sweep_mode; /* RasterSweepMode_t */
    uint8_t  scan_axis;  /* RasterScanAxis_t: 0=X横向, 1=Y纵向, 2=45°斜扫, 3=135°斜扫 */
} RasterSessionCfg_t;

typedef struct
{
    uint32_t job_id;
    uint32_t row_id;   /* 1..total_rows */
    int32_t  y_um;     /* 物理首像素 Y 坐标 (µm，[0..180000]；45°/135° 为本条斜线第 0 像素物理 Y) */
    int32_t  x0_um;    /* 物理首像素 X 坐标 (µm，[0..280000]；45°/135° 为本条斜线第 0 像素物理 X) */
    uint32_t pw_um;
    uint16_t npix;
    uint8_t  dir;      /* 0=+轴向(L->R / T->B / 45°正向), 1=-轴向(反向) */
    uint8_t  fmt;      /* RasterPixelFmt_t */
} RasterRowHeader_t;

typedef struct
{
    uint8_t  (*check_interlock)(void);
    void     (*get_current_pos_um)(int32_t *x_um, int32_t *y_um, int32_t *z_um);
    void     (*sync_pos_mm)(float cur_x_mm, float cur_y_mm);
    uint8_t  (*move_xy_curve)(float target_x_mm, float target_y_mm,
                              uint16_t rpm, uint8_t acc, uint8_t force_send);
    uint8_t  (*is_xy_in_position)(void);
    void     (*poll_xy_flags)(void);
    void     (*stop_all_motors)(uint32_t now_ms);
    void     (*set_laser)(uint16_t permille);
    void     (*set_laser_isr)(uint16_t permille);
    void     (*set_fan)(uint8_t enabled);
    void     (*update_rt_rpm)(uint16_t rpm);
    void     (*notify_event)(const char *code, const char *detail);
    void     (*notify_urgent)(void);
    float    (*get_skew_xy)(void); /* 可选：返回当前 CoreXY 斜切系数，用于 Y 扫主电机速度时间对齐 */
    void     (*snapshot_xy_pos_ack)(uint32_t *m1_seq, uint32_t *m2_seq);
    uint8_t  (*check_xy_pos_ack)(uint32_t m1_base, uint32_t m2_base, uint8_t *out_rejected);
} RasterHooks_t;

/* 生命周期与会话流控 */
void RasterEngine_Init(void);
void RasterEngine_SetHooks(const RasterHooks_t *hooks);
void  RasterEngine_SetShaperFreqHz(float hz);
float RasterEngine_GetShaperFreqHz(void);
void  RasterEngine_SetPhaseLagMs(float lag_ms);
float RasterEngine_GetPhaseLagMs(void);
void  RasterEngine_SetMechBacklashMm(float bl_mm);
float RasterEngine_GetMechBacklashMm(void);
float RasterEngine_CalcEffectiveLagMs(float speed_mms);
PrintResult_t RasterEngine_Begin(const RasterSessionCfg_t *cfg);
PrintResult_t RasterEngine_SubmitRow(const RasterRowHeader_t *hdr, const char *hex_data,
                                     uint8_t *out_row_done, uint16_t *out_received_px);
PrintResult_t RasterEngine_SubmitRowCont(uint32_t job_id, uint32_t row_id, uint16_t offset_px,
                                         const char *hex_data,
                                         uint8_t *out_row_done, uint16_t *out_received_px);
PrintResult_t RasterEngine_FinishInput(uint32_t job_id);
PrintResult_t RasterEngine_Pause(uint32_t job_id);
PrintResult_t RasterEngine_Resume(uint32_t job_id);
void RasterEngine_Abort(void);
void RasterEngine_NotifyFault(PrintFaultCode_t fault, const char *detail);

/* 10 ms 主运动环调度 & 1 kHz TIM6 中断实时调光 */
void RasterEngine_Tick(uint32_t now_ms);
void RasterEngine_Isr1kHz(void);

/* 状态查询（兼容 PrintStatus_t 供 PRINT_STAT 与遥测统一上报） */
void    RasterEngine_GetPrintStatus(PrintStatus_t *out);
uint8_t RasterEngine_IsActive(void);
uint8_t RasterEngine_IsExecuting(void);
uint8_t RasterEngine_IsSweeping(void);
uint8_t RasterEngine_IsRapidMoving(void);
uint8_t RasterEngine_IsPollingFlags(void);

#ifdef __cplusplus
}
#endif

#endif /* RASTER_ENGINE_H */
