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

#define RX_MAX_FRAME_LEN            36U
#define RX_FRAME_TIMEOUT_MS         25U

/* ======================== 3. 点动、长按与 Z 轴参数 ======================== */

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
#define MOTION_LOOKAHEAD_MS         25U     /* 流式 0xFD 连续前瞻缓冲时长 (ms)，消除周期末提前急刹 */
#define GOTO_LOOKAHEAD_MS           30U     /* GOTO 50 Hz 流式 0xFD 连续前瞻缓冲时长 (ms) */
#define HOLD_RAMP_START_RPM         12.0f   /* 手动长按软启动起步转速 (RPM) */
#define HOLD_RAMP_RATE_RPM_PER_MS   0.6f    /* 手动长按软启动爬坡斜率 (0.6 RPM/ms，12->60 RPM 约 80 ms) */
#define HOME_CURVE_ACC              220U    /* 回零/Z测高单次长目标 0xFD 原生曲线加减速档位 ((256-220)*50us=1.8ms/RPM) */

/* Z 轴丝杆长按、导程标定、原点上下限保护与混合电流检测参数 */
#define Z_LEAD_MM_PER_REV           12.0f   /* Z 轴丝杆导程：12.0 mm / 圈 */
#define Z_MAX_DOWN_MM               55.5f   /* 回零校准后 Z 轴到底板最大安全行程 (mm)，向下严禁超过 -55.5 mm */
#define Z_MIN_LIMIT_TURNS           (-(Z_MAX_DOWN_MM / Z_LEAD_MM_PER_REV)) /* -4.625 圈 */
#define Z_HOLD_DEFAULT_RPM          60U     /* 电机3 默认转速 */
#define Z_HOLD_MAX_RPM              300U    /* 电机3 转速上限 */
#define Z_ORIGIN_SLOW_ZONE_MM       4.0f    /* 靠近已校准上/下限 (0.0 / -55.5 mm) 前自动平滑降速区间 */
#define Z_ORIGIN_SLOW_MIN_RPM       8U      /* 贴近 Z 轴限位时的最低缓触转速 */

/* Z 轴实时相电流 (0x27) 轮询节拍 */
#define Z_CUR_POLL_IDLE_MS          200U    /* 空闲状态 5 Hz 轮询相电流 */
#define Z_CUR_POLL_JOG_MS           80U     /* 手动长按期间约 12 Hz 轮询相电流（便于实机观察） */
#define Z_CUR_STALE_MS              1200U   /* 超过该时间无新采样则遥测显示 NA */

/* Z 轴向上碰撞回零（Emm42 V5.0 内置 0x9A 模式 2）默认参数 */
#define Z_HOME_DEFAULT_RPM          40U     /* 向上回零转速 (40 RPM = 8.0 mm/s) */
#define Z_HOME_MIN_RPM              10U
#define Z_HOME_MAX_RPM              200U
#define Z_HOME_DEFAULT_SL_RPM       300U    /* 驱动内置碰撞检测转速阈值 O_SL_Rpm */
#define Z_HOME_MIN_SL_RPM           10U
#define Z_HOME_MAX_SL_RPM           600U
#define Z_HOME_DEFAULT_SL_MA        300U    /* 驱动内置碰撞检测相电流阈值 O_SL_Ma (mA) */
#define Z_HOME_MIN_SL_MA            50U
#define Z_HOME_MAX_SL_MA            1000U
#define Z_HOME_DEFAULT_SL_MS        60U     /* 驱动内置碰撞检测持续时间 O_SL_Ms (ms) */
#define Z_HOME_MIN_SL_MS            1U
#define Z_HOME_MAX_SL_MS            200U
#define Z_HOME_DEFAULT_TIMEOUT_MS   20000UL /* 驱动内置回零超时时间 O_Tmo_Ms (ms) */
#define Z_HOME_DEFAULT_BACKOFF_MM   2.0f    /* 触顶完成后向下回退释放应力距离 (mm) */
#define Z_HOME_MAX_BACKOFF_MM       20.0f
#define Z_HOME_BACKOFF_RPM          25U     /* 回退释放转速 (5.0 mm/s) */
#define Z_HOME_FINE_RPM             12U     /* 二次轻触精校顶零转速 (12 RPM = 2.4 mm/s) */
#define Z_HOME_FINE_MAX_MS          30U     /* 二次轻触精校确认时间上限 (<=30 ms，极低过冲) */
#define Z_HOME_RETOUCH_MM           3.0f    /* 首触后微退重测距离 (mm)，释放顶部机械应力 */
#define Z_HOME_RETOUCH_EXCESS_MS    1000U   /* 二次触顶耗时远超预期时判定首触半空误触并补测 */
#define Z_HOME_MAX_TOUCHES          3U      /* Z 向上回零最多触碰轮次（正常 2 轮，首触误触自动补至 3 轮） */
#define Z_HOME_POLL_MS              40U     /* 回零期间交替轮询 0x3B/0x27 间隔 */
#define Z_HOME_START_GRACE_MS       100U    /* 触发 0x9A 后等待驱动置位正在回零标志 */
#define Z_HOME_OFFLINE_MS           800U    /* 连续无 0x3B 应答判定电机离线 */
#define Z_HOME_SETTLE_MS            100U    /* 触顶/回退后机械稳定延时 */

/* Z 轴向下测料板高度（STM32 主动 0x27 相电流检测，支持低阈值轻触 + 多次高度一致性确认） */
#define Z_PROBE_DEFAULT_RPM         25U     /* 向下粗寻转速 (25 RPM = 5.0 mm/s) */
#define Z_PROBE_MIN_RPM             8U
#define Z_PROBE_MAX_RPM             150U
#define Z_PROBE_FINE_RPM            10U     /* 复测轻触超慢转速 (10 RPM = 2.0 mm/s，防压变形) */
#define Z_PROBE_FINE_POLL_MS        10U     /* 复测轻触 100 Hz (10 ms) 高频采样 0x27，大幅降低过冲 */
#define Z_PROBE_FINE_MAX_MS         25U     /* 复测轻触确认时间上限 (<=25 ms，2.0 mm/s 下最大下压仅 0.05 mm) */
#define Z_PROBE_FINE_BLANK_MS       100U    /* 复测慢速起步加速电流屏蔽窗 (10 RPM 仅 18 ms 加速) */
#define Z_PROBE_RETOUCH_MM          2.5f    /* 触碰后向上微退距离 (mm)，让料板完全回弹再慢速复测 */
#define Z_PROBE_CONFIRM_TOL_MM      0.35f   /* 连续两次轻触高度一致性确认容差 (mm) */
#define Z_PROBE_MAX_TOUCHES         5U      /* 单次测高最多触碰尝试次数（支持空中误触自动恢复） */
#define Z_PROBE_DEFAULT_MA          250U    /* 向下轻触相电流阈值 (mA) */
#define Z_PROBE_MIN_MA              50U
#define Z_PROBE_MAX_MA              1000U
#define Z_PROBE_DEFAULT_MS          60U     /* 持续超阈值确认时间 (ms) */
#define Z_PROBE_MIN_MS              1U
#define Z_PROBE_MAX_MS              200U
#define Z_PROBE_BLANK_MS            220U    /* 首触起步加速电流屏蔽窗，防启动尖峰误触 */
#define Z_PROBE_DEFAULT_MAX_MM      Z_MAX_DOWN_MM /* 默认最大下探行程保护 (55.5 mm，与底板安全距离对齐) */
#define Z_PROBE_MIN_MAX_MM          5.0f
#define Z_PROBE_MAX_MAX_MM          300.0f
#define Z_PROBE_DEFAULT_RETRACT_MM  2.0f    /* 触碰确认后向上回退距离 (mm) */
#define Z_PROBE_MAX_RETRACT_MM      50.0f
#define Z_PROBE_RETRACT_RPM         30U     /* 触碰后向上回退转速 (6.0 mm/s) */
#define Z_PROBE_STEP_DT_MS          20U     /* 首触阶段 0x27 电流采样周期 (50 Hz) */
#define Z_PROBE_CUR_TIMEOUT_MS      300U    /* 下探期间相电流无新采样超时保护 */
#define Z_PROBE_TIMEOUT_MS          45000UL /* 多触下探总超时保护 */
#define Z_PROBE_SETTLE_MS           80U     /* 触碰急停后机械稳定延时 */

/* ======================== 4. 基础定位与 XY 自动回零参数 ======================== */

#define GOTO_STEP_DT_MS           20U     /* 轨迹插补周期 20 ms (50 Hz) */
#define MOTION_MAX_RPM              220U    /* 插补单步转速上限 */

/* XY 轴双电机（M1/M2）实时相电流 (0x27) 过流防撞保护参数（防止限位开关失效） */
#define XY_CUR_POLL_IDLE_MS         250U    /* 空闲状态 4 Hz 轮询 M1/M2 相电流 */
#define XY_CUR_POLL_MOTION_MS       40U     /* 回零/手动运动期间 25 Hz 交错轮询 M1/M2 相电流 */
#define XY_CUR_POLL_PRINT_MS        80U     /* 矢量单次长目标 0xFD 打印期间 12.5 Hz 非谐波低扰动轮询（错开 ~10 Hz 共振同时保留防撞保护） */
#define XY_CUR_STALE_MS             1200U   /* 超过该时间无新采样则遥测显示 NA */
#define XY_OC_DEFAULT_MA            900U    /* XY 过流防撞相电流阈值默认 900 mA */
#define XY_OC_MIN_MA                50U
#define XY_OC_MAX_MA                1000U
#define XY_OC_DEFAULT_MS            80U     /* XY 过流连续确认时间默认 80 ms */
#define XY_OC_MIN_MS                1U
#define XY_OC_MAX_MS                200U
#define XY_OC_BLANK_MS              200U    /* XY 起步/换向加速电流屏蔽窗，防启动尖峰误触 */

/* CoreXY 正交斜切软件补偿（Klipper [skew_correction] 原理，单位 1e-5：±10000 对应 ±0.10000 ≈ ±5.71°） */
#define XY_SKEW_DEFAULT_E5          0       /* 默认 0.0000（无斜切补偿） */
#define XY_SKEW_MIN_E5              (-10000)
#define XY_SKEW_MAX_E5              10000

/* CoreXY ZV/EI 输入整形共振频率可调参数（单位 0.1 Hz：50..300 对应 5.0..30.0 Hz） */
#define XY_SHAPER_HZ_DEFAULT_X10    100U    /* 默认 10.0 Hz (T0=100.0 ms) */
#define XY_SHAPER_HZ_MIN_X10        50U     /* 最低 5.0 Hz */
#define XY_SHAPER_HZ_MAX_X10        300U    /* 最高 30.0 Hz */

/* 硬件光栅扫描相位时间滞后与机械双向回差补偿（精确双参数跨速公式：lag_eff(v) = RLAG + 500*RBL/v） */
#define XY_RASTER_LAG_DEFAULT_X10   20U     /* 默认 2.0 ms（与既有 UART 对齐值兼容） */
#define XY_RASTER_LAG_MIN_X10       0U      /* 最低 0.0 ms */
#define XY_RASTER_LAG_MAX_X10       250U    /* 最高 25.0 ms */
#define XY_RASTER_BL_DEFAULT_UM     0U      /* 默认 0.00 mm（无额外机械双向回差） */
#define XY_RASTER_BL_MAX_UM         3000U   /* 最高 3.00 mm */

/* 左上角常开限位（PB1=X、PB0=Y，低电平触发）双段自动回零参数 */
#define HOME_LIMIT_DEBOUNCE_MS      5U      /* 限位 1 kHz 采样连续 5 ms 消抖 */
#define HOME_STEP_DT_MS             10U     /* 回零步进周期 10 ms (100 Hz) */
#define HOME_FAST_RPM               45U     /* 一段粗寻零转速 (30.0 mm/s) */
#define HOME_BACKOFF_RPM            20U     /* 退离与回零释放转速 (13.3 mm/s) */
#define HOME_SLOW_RPM               12U     /* 二段慢速精准触发转速 (8.0 mm/s) */
#define HOME_SETTLE_MS              100U    /* 触发急停/换向后的机械稳定延时 */
#define HOME_BACKOFF_EXTRA_MM       4.0f    /* 一段触发后开关释放后再退离距离 */
#define HOME_BACKOFF_MAX_MM         15.0f   /* 开关卡死保护最大退离距离 */
#define HOME_SLOW_MAX_MM            20.0f   /* 二段慢寻零最大行程保护 */
#define HOME_PULLOFF_MM             1.5f    /* 二段触发后脱离微动开关的清零停靠距 */
#define HOME_PULLOFF_MAX_MM         6.0f    /* 脱离阶段仍未释放的卡死上限 */
#define HOME_X_SEEK_MAX_MM          (COREXY_MAX_X_MM + 40.0f) /* 320 mm 行程保护 */
#define HOME_Y_SEEK_MAX_MM          (COREXY_MAX_Y_MM + 40.0f) /* 220 mm 行程保护 */
#define HOME_AXIS_TIMEOUT_MS        25000U  /* 单轴寻零最大超时保护 */

/* ======================== 4.5 弱光瞄准、过温保护与实时打印队列参数 ======================== */
#define AIM_DEFAULT_PERMILLE        50U     /* 5% 激光弱光瞄准默认功率 (40W -> 2.0 W) */
#define AIM_MIN_PERMILLE            5U      /* 0.5% 最小瞄准弱光 */
#define AIM_MAX_PERMILLE            50U     /* 5.0% 弱光瞄准固件硬上限，严禁超限 */
#define AIM_IDLE_TIMEOUT_MS         30000UL /* 瞄准模式连续 30 s 无操作自动关光 */
#define OVER_TEMP_TRIP_DECI_C       550     /* SHT4x 舱温超限保护阈值：> 55.0 °C 停光强排风 */
#define OVER_TEMP_CLEAR_DECI_C      500     /* 舱温回滞恢复阈值：<= 50.0 °C */

/* ======================== 5. 版本与通信定时参数 ======================== */

#define BOOT_DISABLE_GUARD_MS       500U
#define CFG_RETRY_INTERVAL_MS       1000U
#define ESTOP_REANCHOR_DELAY_MS     45U

/* 固件版本与 USB 主机通信协议版本 */
#define APP_FW_VER_MAJOR            3U
#define APP_FW_VER_MINOR            0U
#define APP_FW_VER_PATCH            0U
#define APP_FW_VERSION_U32          (((uint32_t)APP_FW_VER_MAJOR << 16) | \
                                     ((uint32_t)APP_FW_VER_MINOR << 8)  | \
                                     ((uint32_t)APP_FW_VER_PATCH))
#define APP_FW_VERSION_STR          "3.0.0"

#define HOST_TELEM_INTERVAL_MS       80U
#define HOST_TELEM_MOTION_MS         55U
#define HOST_TELEM_URGENT_MIN_MS     25U
#define REM_HOLD_WATCHDOG_MS        450U

/* 运行状态指示灯（PB10 高电平亮）：App 运行时 0.5 Hz（亮 1000 ms / 灭 1000 ms） */
#define APP_LED_HALF_PERIOD_MS      1000U

/* ======================== 6. 调度器与数学常量 ======================== */

#define SCHED_MAX_TASKS             10U
#define MATH_PI_F                   3.14159265f

#ifdef __cplusplus
}
#endif

#endif /* __APP_CONFIG_H */
