/**
  ******************************************************************************
  * @file    app_types.h
  * @brief   跨模块共享枚举、统一运动命令结构与只读状态快照定义
  ******************************************************************************
  */

#ifndef __APP_TYPES_H
#define __APP_TYPES_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdbool.h>
#include <stdint.h>

/* ======================== 电机与协议类型 ======================== */

typedef enum
{
    MOTOR_1 = 0,        /* 电机 1（CoreXY A）：USART6 (PC6=TX, PC7=RX)  */
    MOTOR_2 = 1,        /* 电机 2（CoreXY B）：USART3 (PC10=TX, PC11=RX) */
    MOTOR_3 = 2,        /* 电机 3（Z轴丝杆）：UART5  (PC12=TX, PD2=RX)   */
    MOTOR_COUNT = 3
} MotorId_t;

typedef enum
{
    EMM42_PROTO_EMM_V5 = 0,
    EMM42_PROTO_X42_V2 = 1
} Emm42_Protocol_t;

typedef struct
{
    uint8_t          addr;
    Emm42_Protocol_t protocol;
    uint8_t          enabled;
    uint8_t          running;
    uint8_t          dir;
    uint16_t         target_rpm;
    uint8_t          online;
    uint8_t          cfg_valid;
    uint32_t         cfg_seq;
    uint8_t          pos_valid;
    uint16_t         microsteps;
    uint32_t         pulses_per_rev;
    uint8_t          fw_ver;
    uint8_t          hw_ver;
    uint8_t          ver_valid;
    uint32_t         ver_seq;
    uint8_t          motor_type_code;   /* 50=0.9°, 25=1.8° */
    uint8_t          pul_mode;          /* 0=PUL_OFF, 1=PUL_OPEN, 2=PUL_FOC, 3=ESI_RCO */
    uint8_t          mstep_interp;      /* MPlyer 细分插补开关 0/1 */
    uint16_t         open_current_ma;   /* 开环工作电流 Ma (mA) */
    uint16_t         limit_current_ma;  /* 闭环最大电流/堵转限流 Ma_Limit (mA) */
    uint16_t         pos_window_ddeg;   /* 位置到达窗口 PosWindow (0.1° 单位) */
    uint8_t          drv_write_status;
    uint32_t         drv_write_seq;
    uint8_t          hw_enabled_flag;
    uint8_t          in_position_flag;
    uint8_t          stall_flag;
    uint8_t          stall_protect_flag;
    uint16_t         phase_current_ma;
    uint8_t          phase_current_valid;
    uint32_t         phase_current_seq;
    uint32_t         phase_current_tick;
    uint8_t          origin_flags;
    uint8_t          origin_flags_valid;
    uint32_t         origin_flags_seq;
    uint32_t         origin_flags_tick;
    uint8_t          origin_cmd_code;
    uint8_t          origin_cmd_status;
    uint32_t         origin_cmd_seq;
    uint8_t          pos_ack_status;
    uint32_t         pos_ack_seq;
    int32_t          rt_pos_raw;
    int16_t          rt_speed_rpm;
    uint32_t         pid_kp;
    uint32_t         pid_ki;
    uint32_t         pid_kd;
    uint8_t          pid_valid;
    uint32_t         pid_seq;
    uint8_t          pid_write_status;
    uint32_t         pid_write_seq;
    uint8_t          last_cmd;
    uint8_t          last_status;
    uint32_t         rx_frames;
} MotorState_t;

/* ======================== 统一运动状态机枚举 ======================== */

typedef enum
{
    MOTION_MODE_IDLE   = 0, /* 空闲待机 */
    MOTION_MODE_JOG    = 1, /* 上位机八向/摇杆360°连续移动 */
    MOTION_MODE_GOTO   = 2, /* S曲线绝对/相对定点移动 */
    MOTION_MODE_HOMING = 3, /* XY 限位自动回零校准中 */
    MOTION_MODE_PRINT  = 4  /* 实时打印队列执行/缓冲/暂停中 */
} MotionMode_t;

typedef enum
{
    HOME_AXES_XY  = 0,      /* 先 X 后 Y 自动回零至左上角 (0,0) */
    HOME_AXES_X   = 1,      /* 仅 X 轴回零 */
    HOME_AXES_Y   = 2,      /* 仅 Y 轴回零 */
    HOME_AXES_XYZ = 3       /* 一键回零校准：先 Z 向上碰撞回零，再 X -> Y 限位回零 */
} HomeAxes_t;

typedef enum
{
    ZERO_MODE_X     = 0,    /* 将当前 X 位置设为 0.0 mm 软件原点 */
    ZERO_MODE_Y     = 1,    /* 将当前 Y 位置设为 0.0 mm 软件原点 */
    ZERO_MODE_XY    = 2,    /* 将当前 XY 位置设为 (0.0, 0.0) 软件原点 */
    ZERO_MODE_ALL   = 3,    /* 同时清零 XY 软件原点与 Z 轴圈数 */
    ZERO_MODE_CLEAR = 4     /* 清除软件原点标定标志，解除双向软限位以便自由调整 */
} ZeroMode_t;

typedef enum
{
    COORD_HOLD_NONE = 0,
    COORD_HOLD_UP,
    COORD_HOLD_DOWN,
    COORD_HOLD_LEFT,
    COORD_HOLD_RIGHT,
    COORD_HOLD_UL,
    COORD_HOLD_UR,
    COORD_HOLD_DL,
    COORD_HOLD_DR,
    COORD_HOLD_VEC
} CoordHoldDir_t;

typedef enum
{
    Z_HOLD_NONE = 0,
    Z_HOLD_UP   = 1,
    Z_HOLD_DOWN = 2
} ZHoldDir_t;

typedef enum
{
    Z_OP_IDLE  = 0, /* Z 轴空闲 */
    Z_OP_JOG   = 1, /* Z 轴远程按住升降 */
    Z_OP_HOME  = 2, /* Z 轴向上碰撞回零（Emm42 内置 0x9A） */
    Z_OP_PROBE = 3, /* Z 轴向下检测料板高度（STM32 0x27 相电流监测） */
    Z_OP_GOTO  = 4  /* Z 轴精准毫米绝对定位（Z_GOTO / 打印换层） */
} ZOpMode_t;

typedef struct
{
    /* 向上碰撞回零（Emm42 内置 0x9A 模式 2）参数 */
    uint16_t home_rpm;          /* 回零转速 (RPM) */
    uint16_t home_sl_rpm;       /* 碰撞检测转速阈值 O_SL_Rpm (RPM) */
    uint16_t home_sl_ma;        /* 碰撞检测相电流阈值 O_SL_Ma (mA) */
    uint16_t home_sl_ms;        /* 碰撞检测持续时间 O_SL_Ms (ms) */
    uint32_t home_timeout_ms;   /* 驱动内置回零超时 O_Tmo_Ms (ms) */
    float    home_backoff_mm;   /* 触顶后向下回退释放距离 (mm) */

    /* 向下测料板高度（STM32 0x27 相电流检测）参数 */
    uint16_t probe_rpm;         /* 向下测高转速 (RPM) */
    uint16_t probe_ma;          /* 触碰相电流阈值 (mA) */
    uint16_t probe_ms;          /* 连续超阈值确认时间 (ms) */
    float    probe_max_mm;      /* 最大下探行程保护 (mm) */
    float    probe_retract_mm;  /* 触碰后向上回退距离 (mm) */
} ZCurrentConfig_t;

/* ======================== 统一运动命令与状态快照 ======================== */

typedef enum
{
    MOTION_CMD_NONE = 0,
    MOTION_CMD_ESTOP,          /* 急停所有电机并锁存坐标 */
    MOTION_CMD_STOP_ALL,       /* 常规停止当前运动/定位 */
    MOTION_CMD_ENABLE_SET,     /* param_u8: 1=锁轴, 0=松轴 */
    MOTION_CMD_ENABLE_TOGGLE,  /* 全局锁轴/松轴翻转 */
    MOTION_CMD_SET_ZERO,       /* param_u8: ZeroMode_t（软件设零/清零原点） */
    MOTION_CMD_GOTO_ABS,       /* x, y, rpm */
    MOTION_CMD_GOTO_REL,       /* x=dx, y=dy, rpm */
    MOTION_CMD_GOTO_STOP,      /* 停止 GOTO */
    MOTION_CMD_REM_HOLD_SET = 11,   /* hold_dir, ux, uy, rpm (含 450ms 看门狗) */
    MOTION_CMD_REM_HOLD_STOP,  /* 停止远程 XY 长按 */
    MOTION_CMD_Z_HOLD_SET,     /* z_dir, rpm (含 450ms 看门狗) */
    MOTION_CMD_Z_HOLD_STOP,    /* 停止远程 Z 长按 */
    MOTION_CMD_Z_ZERO,         /* 清零 Z 轴圈数与编码器零点 */
    MOTION_CMD_HOME,           /* param_u8: HomeAxes_t（XY 限位自动回零，不动 Z 轴） */
    MOTION_CMD_Z_HOME,         /* Z 轴向上碰撞回零（Emm42 0x9A 模式 2） */
    MOTION_CMD_Z_PROBE,        /* Z 轴向下测料板高度（STM32 0x27 电流检测） */
    MOTION_CMD_Z_GOTO,         /* x=target z_mm (-55.5..0.0), rpm (8..150) */
    MOTION_CMD_AIM_SET         /* param_u8: 1=开弱光瞄准, 0=关; rpm=permille (5..50) */
} MotionCmdType_t;

typedef struct
{
    MotionCmdType_t type;
    uint8_t         param_u8;
    uint16_t        rpm;
    float           x;
    float           y;
    CoordHoldDir_t  hold_dir;
    ZHoldDir_t      z_dir;
    uint8_t         from_remote; /* 1=来自 USB 主机命令, 0=本地 API */
} MotionCmd_t;

typedef struct
{
    uint16_t oc_ma;             /* XY 双电机过流防撞相电流阈值 (mA) */
    uint16_t oc_ms;             /* XY 过流连续确认时间 (ms) */
    int16_t  skew_e5;           /* XY 正交斜切补偿系数 (单位 1e-5，正值抵消左下↔右上 BD>AC 拉长) */
    uint16_t shaper_hz_x10;     /* ZV/EI 输入整形共振频率 (0.1 Hz 单位，范围 50..300 即 5.0..30.0 Hz) */
    uint16_t raster_lag_x10;    /* 光栅/矢量纯时间相位延迟 (0.1 ms 单位，范围 0..250 即 0.0..25.0 ms) */
    uint16_t raster_bl_um;      /* 机械双向回差补偿 (µm 单位，范围 0..3000 即 0.00..3.00 mm) */
} XYOvercurrentConfig_t;

typedef struct
{
    MotionMode_t    mode;
    uint8_t         goto_active;
    uint8_t         homing_active;
    CoordHoldDir_t  hold_dir;
    float           hold_ux;
    float           hold_uy;
    ZHoldDir_t      z_hold_dir;
    ZOpMode_t       z_op_mode;
    uint8_t         z_active;
    float           x_mm;
    float           y_mm;
    float           z_turns;
    float           z_mm;
    uint8_t         z_homed_ok;
    uint8_t         z_current_valid;
    uint16_t        z_current_ma;
    uint8_t         z_probe_valid;
    float           z_probe_mm;
    uint8_t         m1_current_valid;
    uint16_t        m1_current_ma;
    uint8_t         m2_current_valid;
    uint16_t        m2_current_ma;
    uint16_t        rt_rpm;
    uint8_t         locked;
    uint8_t         origin_valid;
    uint8_t         x_homed_ok;
    uint8_t         y_homed_ok;
    uint8_t         x_limit_hit;
    uint8_t         y_limit_hit;
    uint8_t         aim_active;
    uint16_t        aim_permille;
    uint8_t         over_temp;
    uint8_t         print_state;
    uint32_t        print_job_id;
    uint32_t        print_accepted;
    uint32_t        print_completed;
    uint32_t        print_queue_free;
    uint32_t        print_fault_code;
    const char     *state_code;
} MotionSnapshot_t;

/* 运动层向通信/遥测发布的解耦事件回调 */
typedef void (*MotionEventCb_t)(const char *event_code, const char *detail);
typedef void (*MotionUrgentTelemCb_t)(void);

#ifdef __cplusplus
}
#endif

#endif /* __APP_TYPES_H */
