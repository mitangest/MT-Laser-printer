/**
  ******************************************************************************
  * @file    emm42_ctrl.h
  * @brief   张大头 X42_V1.3 双电机 CoreXY + 0.96寸 OLED 三级菜单 + 自动限位精校 + 实时坐标控制 + 多图形演示驱动
  ******************************************************************************
  * 完整硬件引脚与接线说明：
  *
  * 1. 双电机串口（115200, 8N1, 地址 0x01, 校验 0x6B, En=Hold, P_Serial=UART_FUN）
  *    - 电机 1 (USART1) : PB6 (TX -> 电机1 R/A/H), PB7 (RX -> 电机1 T/B/L), GND 共地
  *    - 电机 2 (USART3) : PB10(TX -> 电机2 R/A/H), PB11(RX -> 电机2 T/B/L), GND 共地
  *
  * 2. 0.96寸 4针 I2C OLED 屏幕（江协科技同款 SSD1306）
  *    - OLED_SCL : PB12（内部开漏上拉，接屏幕 SCL）
  *    - OLED_SDA : PB13（内部开漏上拉，接屏幕 SDA）
  *    - VCC / GND: 接 3.3V 与 GND
  *
  * 3. 双轴限位开关（断线安全型常闭 NC 接法，单向防卡死保护）
  *    - LIMIT_X  : PC4（左限位 -X，开启内部上拉 GPIO_PULLUP）
  *      * 正常未撞到时：常闭触点导通接 GND（PC4 读到低电平 0 = 正常）
  *      * 被撞开 或 断线未接时：内部上拉为高电平 1 = 撞左限位急停，仅禁止继续往左(-X)，允许按 KEY6 往右(+X)及上下退回
  *    - LIMIT_Y  : PE2（前/上限位 -Y，开启内部上拉 GPIO_PULLUP）
  *      * 正常未撞到时：常闭触点导通接 GND（PE2 读到低电平 0 = 正常）
  *      * 被撞开 或 断线未接时：内部上拉为高电平 1 = 撞前限位急停，仅禁止继续往上/前(-Y)，允许按 KEY5 往下/后(+Y)及左右退回
  *
  * 4. 六个按键与状态灯（TIM6 1ms 中断消抖轮询，另一端均接 GND）
  *    - KEY1 (PA6) : 全局双电机 使能锁轴 / 失能松轴（任何模式下按下均可急停松轴）
  *    - KEY3 (PB1) : 切换菜单（1/3 坐标 -> 2/3 校准 -> 3/3 演示）
  *    - KEY2 (PA5) : 菜单1=长按往上(前)连续移动松手即停 | 菜单2/3=向上选择
  *    - KEY5 (PA7) : 菜单1=长按往下(后)连续移动松手即停 | 菜单2/3=向下选择
  *    - KEY4 (PB0) : 菜单1=长按往左连续移动松手即停     | 菜单2=确认/中止 | 菜单3=启停画图
  *    - KEY6 (PC5) : 菜单1=长按往右连续移动松手即停
  *    - LED_G(PA15): 上电双闪自检；任一按键有效按下时翻转
  *
  * 5. ESP32-B 无线遥测与反向远控串口（USART2, 115200 8N1, 双向全双工，选用 PD0-PD7 中的 PD5/PD6）
  *    - ESP_UART_TX : PD5 (STM32 TX -> 接 ESP32-B G26 / GPIO26 RX2)
  *    - ESP_UART_RX : PD6 (STM32 RX <- 接 ESP32-B G27 / GPIO27 TX2)
  *    - GND         : 与 ESP32-B GND 共地
  ******************************************************************************
  */

#ifndef __EMM42_CTRL_H
#define __EMM42_CTRL_H

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"
#include <stdbool.h>
#include <stdint.h>

/* ======================== 枚举定义 ======================== */

typedef enum
{
    MOTOR_1 = 0,        /* 电机 1（A电机）：USART1 (PB6=TX, PB7=RX)        */
    MOTOR_2 = 1,        /* 电机 2（B电机）：USART3 (PB10=TX, PB11=RX)      */
    MOTOR_3 = 2,        /* 电机 3（Z丝杆）：PD1=TX(DWT), PD2=RX(UART5_RX) */
    MOTOR_COUNT = 3
} MotorId_t;

typedef enum
{
    EMM42_PROTO_EMM_V5 = 0,
    EMM42_PROTO_X42_V2 = 1
} Emm42_Protocol_t;

typedef enum
{
    UI_MENU_COORD = 0, /* 菜单 1（默认页）：实时 X/Y 毫米坐标显示 + 长按四向移动松手即停 */
    UI_MENU_HOME  = 1, /* 菜单 2：限位开关位置校准模式（校准完成后自动跳回菜单 1） */
    UI_MENU_DEMO  = 2, /* 菜单 3：多图形轨迹演示模式（范围不够自动移至正中间再开画） */
    UI_MENU_COUNT = 3  /* K3 循环菜单总页数 */
} UiMenu_t;

typedef enum
{
    DEMO_SHAPE_CIRCLE    = 0, /* 1. 圆形（保持原 1.95 圈平滑圆算法不变） */
    DEMO_SHAPE_TRIANGLE  = 1, /* 2. 正三角形 */
    DEMO_SHAPE_TRAPEZOID = 2, /* 3. 等腰梯形 */
    DEMO_SHAPE_SQUARE    = 3, /* 4. 正方形 */
    DEMO_SHAPE_DIAMOND   = 4, /* 5. 菱形 */
    DEMO_SHAPE_FIGURE8   = 5, /* 6. 横八字形 */
    DEMO_SHAPE_STAR      = 6, /* 7. 五角星 */
    DEMO_SHAPE_COUNT     = 7
} DemoShape_t;

/* ======================== CoreXY 标定与运动参数宏 ======================== */

/* 1. 电机原始转向极性与已标定 CoreXY 坐标系 (+X=右, -X=左, +Y=前, -Y=后) */
#define MOTOR1_DIR_INVERT           0U
#define MOTOR2_DIR_INVERT           0U
#define MOTOR3_DIR_INVERT           0U
#define Z_HOLD_DEFAULT_RPM          60U     /* 电机3 丝杆长按默认转速：60 RPM */
#define Z_HOLD_MAX_RPM              300U    /* 电机3 丝杆转速上限：300 RPM */
#define COREXY_SWAP_XY              0U
#define COREXY_INVERT_X             1U
#define COREXY_INVERT_Y             1U
#define COREXY_GT2_TEETH            20U     /* GT2-20齿同步轮（齿距 2.0mm -> 节圆周长 40.0mm/圈） */
#define COREXY_GT2_PITCH_MM         2.0f
#define COREXY_BELT_MM_PER_REV      ((float)COREXY_GT2_TEETH * COREXY_GT2_PITCH_MM)

/* 2. 菜单 1 单次点动、菜单 2 找限位、菜单 4 长按连续移动参数 */
#define COREXY_JOG_TURNS            1.0f    /* 菜单1 默认单次点动圈数：1.0 圈 (40.0 mm) */
#define MOTOR_DEFAULT_RPM           60U     /* 菜单1 点动默认转速：60 RPM */
#define MOTOR_DEFAULT_DIR           0U
#define MOTOR_DEFAULT_ACC           8U      /* 柔和曲线加减速档位 */
#define MOTOR_DEFAULT_DEC           MOTOR_DEFAULT_ACC
#define MOTOR_DEFAULT_VRAMP         80U
#define HOMING_RPM                  40U     /* 菜单2 初次快找限位转速：40 RPM (26.7 mm/s) */
#define HOMING_ACC                  8U
#define HOMING_BACKOFF_MM           3.2f    /* 初次撞限位后自动后退释放微动开关距离：3.2 mm */
#define HOMING_BACKOFF_RPM          30U     /* 后退释放微动开关转速：30 RPM */
#define HOMING_SLOW_RPM             8U      /* 二次慢速精触限位转速：8 RPM (5.33 mm/s)，消除惯性与弹片行程误差 */
#define HOMING_X_RPM                HOMING_RPM
#define HOMING_X_ACC                HOMING_ACC
#define COORD_HOLD_RPM              60U     /* 菜单1 常规长按移动转速：60 RPM (40.0 mm/s) */
#define COORD_HOLD_DT_MS            10U     /* 菜单1 长按流式插补步进周期：10 ms (100 Hz) */
#define COORD_SLOW_ZONE_MM          6.0f    /* 靠近零点/上限前自动平滑降速缓触区间：6.0 mm */
#define COORD_HOLD_ACC              15U

/* 2.5 右上限 / 下上限软件行程限位（单位：mm，左上角校准点为 (0,0)，向右 X+，向下 Y+） */
#define COREXY_SOFT_LIMIT_ENABLE    1U      /* 1U=启用右下软件行程硬上限保护，到达即自动平顺停机 */
#define COREXY_MAX_X_MM             280.0f  /* 右上限最大 X 坐标：280.0 mm */
#define COREXY_MAX_Y_MM             180.0f  /* 下上限最大 Y 坐标：180.0 mm */

/* 3. 菜单 3 多图形演示参数（所有图形均严格限制在 2.0 圈范围内，停止自动平滑回起始原点） */
#define CIRCLE_DIAMETER_TURNS       1.95f   /* 圆形总直径范围：1.95 圈 (< 2.0 圈，半径 ±0.975 圈) */
#define CIRCLE_PERIOD_MS            5000U   /* 圆形单圈周期：5000 ms */
#define CIRCLE_STEP_DT_MS           20U     /* 轨迹流式插补周期：20 ms (50 Hz) */
#define CIRCLE_RAMP_IN_MS           900U    /* 启动平滑旋出时长：900 ms */
#define CIRCLE_RAMP_OUT_MS          800U    /* 停止平滑复位回原点时长：800 ms */
#define CIRCLE_MAX_RPM              220U    /* 轨迹插补单步限速上限 (RPM) */

/* 4. 串口协议与默认细分备用值（接好 RX 后自动发 0x42 读取真实细分覆盖） */
#define EMM42_DEFAULT_PROTOCOL      EMM42_PROTO_EMM_V5
#define EMM42_AUTO_ADAPT_PROTOCOL   1U
#define MOTOR_DEFAULT_ADDR          0x01U
#define MOTOR_CHECKSUM_FIXED        0x6BU
#define MOTOR_UART_TX_TIMEOUT_MS    20U

#define MOTOR_FULL_STEPS_PER_REV    200UL
#define MOTOR_MICROSTEPS            64UL
#define MOTOR_PULSES_PER_REV        (MOTOR_FULL_STEPS_PER_REV * MOTOR_MICROSTEPS)

/* 5. 按键与限位开关滤波参数 */
#define KEY_PRESSED_LEVEL           GPIO_PIN_RESET
#define KEY_INTEGRATOR_MAX          12U     /* 按键 12ms 消抖，兼顾零误触与松手极速响应 */
#define LIMIT_TRIG_LEVEL            GPIO_PIN_SET /* PC4/PE2 上拉高电平 = 撞到限位或未接开关断线保护 */
#define LIMIT_FILTER_MAX            2U      /* 限位开关 2ms 硬件中断极速滤波（8 RPM 下延迟仅 0.01mm） */

/* ======================== 电机运行状态结构体 ======================== */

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

extern volatile uint32_t g_key_press_cnt[6];

/* ======================== 对外控制接口 ======================== */

void Emm42_Init(void);
void Emm42_Process(void);

/* 单电机控制接口 */
HAL_StatusTypeDef Emm42_MotorEnable(MotorId_t id, uint8_t enable);
HAL_StatusTypeDef Emm42_MotorMovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                        uint32_t pulses, uint8_t is_absolute);
HAL_StatusTypeDef Emm42_MotorMoveAngleDeg(MotorId_t id, uint8_t dir, float angle_deg,
                                          uint16_t rpm, uint8_t acc, uint8_t is_absolute);
HAL_StatusTypeDef Emm42_MotorSetVelocity(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef Emm42_MotorStart(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorStop(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorEmergencyStop(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorToggleRun(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorReadStatusFlags(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorReadPosition(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorReadConfig(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorClearPosition(MotorId_t id);
HAL_StatusTypeDef Emm42_MotorClearStall(MotorId_t id);

/* CoreXY 四向点动与二维坐标接口 */
HAL_StatusTypeDef Emm42_DualMoveAngleDeg(uint8_t dir1, float angle1_deg,
                                         uint8_t dir2, float angle2_deg,
                                         uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef CoreXY_MoveLeftTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveRightTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveBackTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveFrontTurns(float turns);
HAL_StatusTypeDef CoreXY_MoveDeltaXY_MM(float dx_mm, float dy_mm, uint16_t rpm, uint8_t acc);
HAL_StatusTypeDef CoreXY_StartGotoMM(float target_x_mm, float target_y_mm, uint16_t max_rpm);
void CoreXY_StopGoto(void);
uint8_t CoreXY_IsGotoActive(void);

/* 菜单 3 图形演示控制接口（兼容原 Circle 接口名） */
void CoreXY_DemoStart(DemoShape_t shape);
void CoreXY_DemoStop(void);
void CoreXY_DemoToggle(DemoShape_t shape);
uint8_t CoreXY_IsDemoActive(void);
void CoreXY_CircleStart(void);
void CoreXY_CircleStop(void);
void CoreXY_CircleToggle(void);
uint8_t CoreXY_IsCircleActive(void);

/* 限位开关与实时坐标状态查询（左上角校准点为 (0,0)，向右 X+，向下 Y+，单位 mm） */
uint8_t CoreXY_IsLimitXTriggered(void);
uint8_t CoreXY_IsLimitYTriggered(void);
void CoreXY_GetCurrentPositionMM(float *out_x_mm, float *out_y_mm);

/* 参数配置与全局使能急停接口 */
void Emm42_MotorSetTargetRPM(MotorId_t id, uint16_t rpm);
void Emm42_MotorSetDirection(MotorId_t id, uint8_t dir);
void Emm42_MotorSetProtocol(MotorId_t id, Emm42_Protocol_t proto);
const MotorState_t *Emm42_GetMotorState(MotorId_t id);

void Emm42_SetAllEnable(uint8_t enable);
void Emm42_ToggleAllEnable(void);
void Emm42_StopAll(void);
void Emm42_EmergencyStopAll(void);
uint8_t Emm42_IsAllEnabled(void);

#ifdef __cplusplus
}
#endif

#endif /* __EMM42_CTRL_H */
