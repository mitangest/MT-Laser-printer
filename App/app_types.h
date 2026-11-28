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
    MOTOR_1 = 0,        /* 电机 1（CoreXY A）：USART1 (PB6=TX, PB7=RX)        */
    MOTOR_2 = 1,        /* 电机 2（CoreXY B）：USART3 (PB10=TX, PB11=RX)      */
    MOTOR_3 = 2,        /* 电机 3（Z轴丝杆）：PD1=TX(DWT), PD2=RX(UART5_RX)   */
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
    uint8_t          pos_valid;
    uint16_t         microsteps;
    uint32_t         pulses_per_rev;
    uint8_t          hw_enabled_flag;
    uint8_t          in_position_flag;
    uint8_t          last_cmd;
    uint8_t          last_status;
    uint32_t         rx_frames;
} MotorState_t;

/* ======================== OLED 菜单与图形类型 ======================== */

typedef enum
{
    UI_MENU_COORD = 0,  /* 菜单 1（默认页）：实时 X/Y 坐标 + 长按连续移动 */
    UI_MENU_HOME  = 1,  /* 菜单 2：X / Y / XY 限位精校 */
    UI_MENU_DEMO  = 2,  /* 菜单 3：多图形轨迹演示 */
    UI_MENU_COUNT = 3
} UiMenu_t;

typedef enum
{
    DEMO_SHAPE_CIRCLE    = 0, /* 1. 圆形 (1.95圈) */
    DEMO_SHAPE_TRIANGLE  = 1, /* 2. 正三角形 */
    DEMO_SHAPE_TRAPEZOID = 2, /* 3. 等腰梯形 */
    DEMO_SHAPE_SQUARE    = 3, /* 4. 正方形 */
    DEMO_SHAPE_DIAMOND   = 4, /* 5. 菱形 */
    DEMO_SHAPE_FIGURE8   = 5, /* 6. 横八字形 */
    DEMO_SHAPE_STAR      = 6, /* 7. 五角星 */
    DEMO_SHAPE_COUNT     = 7
} DemoShape_t;

/* ======================== 统一运动状态机枚举 ======================== */

typedef enum
{
    MOTION_MODE_IDLE   = 0, /* 空闲待机 */
    MOTION_MODE_HOMING = 1, /* 上电/手动回零精校 */
    MOTION_MODE_JOG    = 2, /* 实体长按/上位机八向/摇杆360°连续移动 */
    MOTION_MODE_GOTO   = 3, /* S曲线绝对/相对定点移动 */
    MOTION_MODE_DEMO   = 4  /* 多图形轨迹演示 */
} MotionMode_t;

typedef enum
{
    HOMING_IDLE = 0,
    HOMING_BOOT_WAIT,       /* 上电等待驱动器就绪后自动启动 XY 连校 */
    HOMING_X_FAST,          /* 阶段1：40 RPM 快速左移找 X 限位 */
    HOMING_X_BACKOFF_START, /* 初撞停稳后向右回退 3.2 mm 释放微动开关 */
    HOMING_X_BACKOFF_WAIT,  /* 等待右退完成并确认 LIMIT_X 释放 */
    HOMING_X_SLOW,          /* 阶段2：8 RPM 慢速精触 X 零点 */
    HOMING_SETTLE_X_DONE,   /* X 精触停稳清零编码器锚点 */
    HOMING_XY_WAIT_Y,       /* 双轴连校：X 完成后切入 Y 轴 */
    HOMING_Y_FAST,          /* 阶段1：40 RPM 快速前移找 Y 限位 */
    HOMING_Y_BACKOFF_START, /* 初撞停稳后向下回退 3.2 mm 释放微动开关 */
    HOMING_Y_BACKOFF_WAIT,  /* 等待下退完成并确认 LIMIT_Y 释放 */
    HOMING_Y_SLOW,          /* 阶段2：8 RPM 慢速精触 Y 零点 */
    HOMING_SETTLE_Y_DONE,   /* Y 精触停稳清零编码器锚点 */
    HOMING_SETTLE_XY_DONE,  /* XY 双轴精触完成后统一置 (0.0, 0.0) */
    HOMING_DONE
} HomingState_t;

typedef enum
{
    DEMO_IDLE = 0,
    DEMO_TO_CENTER,         /* 范围不足时先平滑移至工作区正中间 */
    DEMO_CENTER_SETTLE,     /* 抵达正中后停稳 120 ms 再开画 */
    DEMO_RAMP_IN,           /* 启动余弦旋出 */
    DEMO_CRUISE,            /* 稳态循环绘制 */
    DEMO_RAMP_OUT           /* 停止平滑复位回起点 */
} DemoPhase_t;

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

/* ======================== 统一运动命令与状态快照 ======================== */

typedef enum
{
    MOTION_CMD_NONE = 0,
    MOTION_CMD_ESTOP,          /* 急停所有电机并锁存坐标 */
    MOTION_CMD_STOP_ALL,       /* 常规停止当前运动/定位/演示 */
    MOTION_CMD_ENABLE_SET,     /* param_u8: 1=锁轴, 0=松轴 */
    MOTION_CMD_ENABLE_TOGGLE,  /* 全局锁轴/松轴翻转 */
    MOTION_CMD_HOME_START,     /* param_u8: 0=X, 1=Y, 2=XY */
    MOTION_CMD_HOME_ABORT,     /* 中止当前回零 */
    MOTION_CMD_GOTO_ABS,       /* x, y, rpm */
    MOTION_CMD_GOTO_REL,       /* x=dx, y=dy, rpm */
    MOTION_CMD_GOTO_STOP,      /* 停止 GOTO */
    MOTION_CMD_DEMO_START,     /* shape */
    MOTION_CMD_DEMO_STOP,      /* 平滑停止演示 */
    MOTION_CMD_REM_HOLD_SET,   /* hold_dir, ux, uy, rpm (含 450ms 看门狗) */
    MOTION_CMD_REM_HOLD_STOP,  /* 停止远程 XY 长按 */
    MOTION_CMD_Z_HOLD_SET,     /* z_dir, rpm (含 450ms 看门狗) */
    MOTION_CMD_Z_HOLD_STOP,    /* 停止远程 Z 长按 */
    MOTION_CMD_Z_ZERO          /* 清零 Z 轴圈数与编码器零点 */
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
    DemoShape_t     shape;
    uint8_t         from_remote; /* 1=来自 ESP32-B 远程命令, 0=本地按键/API */
} MotionCmd_t;

typedef struct
{
    MotionMode_t    mode;
    HomingState_t   homing_state;
    uint8_t         homing_is_xy_seq;
    uint8_t         is_boot_homing;
    DemoPhase_t     demo_phase;
    DemoShape_t     demo_shape;
    uint8_t         goto_active;
    CoordHoldDir_t  hold_dir;
    float           hold_ux;
    float           hold_uy;
    ZHoldDir_t      z_hold_dir;
    float           x_mm;
    float           y_mm;
    float           z_turns;
    uint16_t        rt_rpm;
    uint8_t         locked;
    uint8_t         origin_valid;
    uint8_t         x_homed_ok;
    uint8_t         y_homed_ok;
    uint8_t         limit_x_trig;
    uint8_t         limit_y_trig;
    const char     *state_code;
} MotionSnapshot_t;

/* 运动层向 UI / 遥测发布的解耦事件回调 */
typedef void (*MotionToastCb_t)(const char *msg);
typedef void (*MotionMenuReqCb_t)(UiMenu_t menu, uint8_t sub_idx, uint8_t wait_release);
typedef void (*MotionUrgentTelemCb_t)(void);
typedef void (*MotionUiDirtyCb_t)(uint8_t pos_only);

#ifdef __cplusplus
}
#endif

#endif /* __APP_TYPES_H */
