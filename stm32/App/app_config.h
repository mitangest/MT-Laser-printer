/**
  ******************************************************************************
  * @file    app_config.h
  * @brief   CoreXY + Z轴丝杆三电机控制系统集中参数配置中心
  ******************************************************************************
  */

#ifndef __APP_CONFIG_H
#define __APP_CONFIG_H

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"

/* ======================== 1. 机械标定与坐标系参数 ======================== */
/* 物理坐标系：软件标定原点为 (0,0)，向右 X+，向下/后 Y+，向左 X-，向上/前 Y- */

#define MOTOR1_DIR_INVERT           0U      /* 电机1 (CoreXY A) 转向反转标志 */
#define MOTOR2_DIR_INVERT           0U      /* 电机2 (CoreXY B) 转向反转标志 */
#define MOTOR3_DIR_INVERT           1U      /* 电机3 (Z轴丝杆)  转向反转标志（修正上下反向） */

#define COREXY_INVERT_X             1U      /* 1=反转 CoreXY X 轴映射（修正左右移动反向） */
#define COREXY_INVERT_Y             0U      /* 0=保持 CoreXY Y 轴映射不变 */

#define COREXY_GT2_TEETH            20U     /* GT2-20 齿同步轮 */
#define COREXY_GT2_PITCH_MM         2.0f    /* 同步带齿距 2.0 mm */
#define COREXY_BELT_MM_PER_REV      ((float)COREXY_GT2_TEETH * COREXY_GT2_PITCH_MM) /* 40.0 mm/圈 */

/* 软件行程上限保护（单位：mm） */
#define COREXY_SOFT_LIMIT_ENABLE    1U
#define COREXY_MAX_X_MM             280.0f  /* 右上限最大 X 坐标 */
#define COREXY_MAX_Y_MM             180.0f  /* 下上限最大 Y 坐标 */

/* ======================== 2. 电机通信协议与串口 DMA 缓冲区 ======================== */

#define MOTOR_UART_BAUD             115200UL
#define ESP_UART_BAUD               115200UL
#define EMM42_DEFAULT_PROTOCOL      EMM42_PROTO_EMM_V5
#define EMM42_AUTO_ADAPT_PROTOCOL   1U
#define MOTOR_DEFAULT_ADDR          0x01U
#define MOTOR_CHECKSUM_FIXED        0x6BU
#define MOTOR_UART_TX_TIMEOUT_MS    20U

#define MOTOR_FULL_STEPS_PER_REV    200UL
#define MOTOR_MICROSTEPS            64UL
#define MOTOR_PULSES_PER_REV        (MOTOR_FULL_STEPS_PER_REV * MOTOR_MICROSTEPS)

#define MOTOR_UART_RX_DMA_SIZE      128U    /* M1/M2/M3 Circular DMA 接收环形缓冲 */
#define MOTOR_UART_TX_RING_SIZE     128U    /* M1/M2/M3 软件发送队列 */
#define MOTOR_UART_TX_DMA_SIZE      64U     /* M1/M2/M3 单次 TX DMA 发送块缓冲 */
#define ESP_UART_RX_DMA_SIZE        512U    /* ESP32-B Circular DMA 接收环形缓冲 */
#define ESP_UART_TX_RING_SIZE       512U    /* ESP32-B 软件发送队列 */
#define ESP_UART_TX_DMA_SIZE        256U    /* ESP32-B 单次 TX DMA 发送块缓冲 */

#define RX_RING_SIZE                MOTOR_UART_RX_DMA_SIZE
#define RX_MAX_FRAME_LEN            36U
#define RX_FRAME_TIMEOUT_MS         25U

/* ======================== 3. 点动、长按与 Z 轴参数 ======================== */

#define COREXY_JOG_TURNS            1.0f    /* 单次点动默认圈数 (40.0 mm) */
#define MOTOR_DEFAULT_RPM           60U     /* 默认点动转速 */
#define MOTOR_DEFAULT_DIR           0U
#define MOTOR_DEFAULT_ACC           8U      /* 柔和加减速档位 */
#define MOTOR_DEFAULT_DEC           MOTOR_DEFAULT_ACC
#define MOTOR_DEFAULT_VRAMP         80U

/* 远程长按 / 摇杆连续移动参数 */
#define COORD_HOLD_RPM              60U     /* 常规长按转速 (40.0 mm/s) */
#define COORD_HOLD_DT_MS            10U     /* 流式插补步进周期 10 ms (100 Hz) */
#define COORD_SLOW_ZONE_MM          6.0f    /* 靠近软件边界前自动平滑降速缓触区间 */
#define COORD_SLOW_MIN_RPM          8U      /* 贴近 0.0mm 软件下限时的最低缓触转速 */
#define COORD_HOLD_ACC              15U

/* Z 轴丝杆长按参数 */
#define Z_HOLD_DEFAULT_RPM          60U     /* 电机3 默认转速 */
#define Z_HOLD_MAX_RPM              300U    /* 电机3 转速上限 */

/* ======================== 4. 图形演示与轨迹插补参数 ======================== */

#define CIRCLE_DIAMETER_TURNS       1.95f   /* 圆形直径 (< 2.0 圈) */
#define CIRCLE_PERIOD_MS            5000U   /* 圆形单圈周期 */
#define CIRCLE_STEP_DT_MS           20U     /* 轨迹插补周期 20 ms (50 Hz) */
#define CIRCLE_RAMP_IN_MS           900U    /* 启动平滑旋出时长 */
#define CIRCLE_RAMP_OUT_MS          800U    /* 停止平滑回中时长 */
#define CIRCLE_MAX_RPM              220U    /* 插补单步转速上限 */
#define DEMO_SAFE_MARGIN_MM         3.0f    /* 图形包络与边界安全余量 */

/* ======================== 5. 版本与通信定时参数 ======================== */

#define BOOT_DISABLE_GUARD_MS       500U
#define CFG_RETRY_INTERVAL_MS       1000U
#define ESTOP_REANCHOR_DELAY_MS     45U

/* 固件版本与 ESP32 文本通信协议版本 */
#define APP_FW_VER_MAJOR            2U
#define APP_FW_VER_MINOR            1U
#define APP_FW_VER_PATCH            0U
#define APP_FW_VERSION_U32          (((uint32_t)APP_FW_VER_MAJOR << 16) | \
                                     ((uint32_t)APP_FW_VER_MINOR << 8)  | \
                                     ((uint32_t)APP_FW_VER_PATCH))
#define APP_FW_VERSION_STR          "2.1.0"
#define ESP_TEXT_PROTO_VER          2U

#define ESP_LINE_MAX_LEN            192U
#define ESP_TELEM_INTERVAL_MS       80U
#define ESP_TELEM_MOTION_MS         55U
#define ESP_TELEM_URGENT_MIN_MS     25U
#define REM_HOLD_WATCHDOG_MS        450U

/* ======================== 6. 调度器与数学常量 ======================== */

#define SCHED_MAX_TASKS             10U
#define MATH_PI_F                   3.14159265f
#define MATH_TWO_PI_F               6.28318531f

#ifdef __cplusplus
}
#endif

#endif /* __APP_CONFIG_H */
