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
/* 物理坐标系：左上角限位交点为 (0,0)，向右 X+，向下/后 Y+，向左 X-，向上/前 Y- */

#define MOTOR1_DIR_INVERT           0U      /* 电机1 (CoreXY A) 转向反转标志 */
#define MOTOR2_DIR_INVERT           0U      /* 电机2 (CoreXY B) 转向反转标志 */
#define MOTOR3_DIR_INVERT           0U      /* 电机3 (Z轴丝杆)  转向反转标志 */

#define COREXY_SWAP_XY              0U
#define COREXY_INVERT_X             1U
#define COREXY_INVERT_Y             1U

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

/* ======================== 3. 点动、长按、回零与 Z 轴参数 ======================== */

#define COREXY_JOG_TURNS            1.0f    /* 单次点动默认圈数 (40.0 mm) */
#define MOTOR_DEFAULT_RPM           60U     /* 默认点动转速 */
#define MOTOR_DEFAULT_DIR           0U
#define MOTOR_DEFAULT_ACC           8U      /* 柔和加减速档位 */
#define MOTOR_DEFAULT_DEC           MOTOR_DEFAULT_ACC
#define MOTOR_DEFAULT_VRAMP         80U

/* 二段式高精度限位回零参数 */
#define HOMING_RPM                  40U     /* 阶段1：快速找限位转速 (26.7 mm/s) */
#define HOMING_ACC                  8U
#define HOMING_BACKOFF_MM           3.2f    /* 撞限位后自动回退释放距离 */
#define HOMING_BACKOFF_RPM          30U     /* 回退释放转速 */
#define HOMING_SLOW_RPM             8U      /* 阶段2：慢速精触限位转速 (5.33 mm/s) */
#define HOMING_X_RPM                HOMING_RPM
#define HOMING_X_ACC                HOMING_ACC
#define HOMING_FAST_SETTLE_MS       120U
#define HOMING_BACKOFF_WAIT_MS      300U
#define HOMING_BACKOFF_MAX_TRIES    3U
#define HOMING_XY_SETTLE_MS         160U
#define HOMING_ZERO_SETTLE_MS       80U

/* 菜单 1 长按 / 摇杆连续移动参数 */
#define COORD_HOLD_RPM              60U     /* 常规长按转速 (40.0 mm/s) */
#define COORD_HOLD_DT_MS            10U     /* 流式插补步进周期 10 ms (100 Hz) */
#define COORD_SLOW_ZONE_MM          6.0f    /* 靠近限位前自动平滑降速缓触区间 */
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

/* ======================== 5. 按键、限位、UI 与通信定时参数 ======================== */

#define KEY_PRESSED_LEVEL           GPIO_PIN_RESET
#define KEY_INTEGRATOR_MAX          12U     /* 按键 12 ms 饱和积分消抖 */
#define LIMIT_TRIG_LEVEL            GPIO_PIN_SET /* 常闭 NC 上拉：高电平=撞限位或断线 */
#define LIMIT_FILTER_MAX            2U      /* 限位 2 ms 极速硬件定时滤波 */

#define BOOT_DISABLE_GUARD_MS       500U
#define CFG_RETRY_INTERVAL_MS       1000U
#define ESTOP_REANCHOR_DELAY_MS     45U
#define COORD_UI_REFRESH_MS         60U
#define UI_TOAST_DURATION_MS        1300U

#define ESP_RX_RING_SIZE            256U
#define ESP_LINE_MAX_LEN            160U
#define ESP_TELEM_INTERVAL_MS       80U
#define ESP_TELEM_MOTION_MS         55U
#define ESP_TELEM_URGENT_MIN_MS     25U
#define REM_HOLD_WATCHDOG_MS        450U

/* OLED 硬件 I2C1 参数配置 (PB8=SCL, PB9=SDA, AF4, Fast Mode 400kHz) */
#define OLED_I2C_INSTANCE           I2C1
#define OLED_I2C_GPIO_PORT          GPIOB
#define OLED_I2C_SCL_PIN            GPIO_PIN_8
#define OLED_I2C_SDA_PIN            GPIO_PIN_9
#define OLED_I2C_GPIO_AF            GPIO_AF4_I2C1
#define OLED_I2C_CLOCK_HZ           400000UL
#define OLED_I2C_TIMEOUT_MS         4U

/* ======================== 6. 调度器与数学常量 ======================== */

#define SCHED_MAX_TASKS             10U
#define MATH_PI_F                   3.14159265f
#define MATH_TWO_PI_F               6.28318531f

#ifdef __cplusplus
}
#endif

#endif /* __APP_CONFIG_H */
