/**
  ******************************************************************************
  * @file    emm42_ctrl.c
  * @brief   张大头 X42_V1.3 双电机 CoreXY + 0.96寸 OLED 三级菜单 + 限位校准 + 多图形演示驱动
  ******************************************************************************
  */

#include "emm42_ctrl.h"
#include "oled_ssd1306.h"
#include "tim.h"
#include "usart.h"
#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ======================== 协议功能码与数学常量 ======================== */

#define CMD_ERROR_REPLY             0x00U
#define CMD_CLEAR_POS               0x0AU
#define CMD_CLEAR_STALL             0x0EU
#define CMD_READ_POS                0x36U
#define CMD_READ_FLAGS              0x3AU
#define CMD_READ_CONFIG             0x42U
#define CMD_ENABLE_CTRL             0xF3U
#define CMD_VEL_CTRL                0xF6U
#define CMD_POS_BYPASS_V2           0xFBU
#define CMD_POS_CTRL                0xFDU
#define CMD_STOP_NOW                0xFEU

#define STM32_M3_BAUD               115200UL

#define STATUS_OK                   0x02U
#define STATUS_IN_POS               0x9FU
#define STATUS_COND_NOT_MET         0xE2U
#define STATUS_BAD_FORMAT           0xEEU

#define POS_RESP_LEN                8U
#define CONFIG_RESP_LEN             33U
#define CONFIG_PARAM_COUNT          21U

#define RX_RING_SIZE                128U
#define RX_MAX_FRAME_LEN            36U
#define RX_FRAME_TIMEOUT_MS         25U
#define BOOT_DISABLE_GUARD_MS       500U
#define POS_POLL_INTERVAL_MS        35U
#define CFG_RETRY_INTERVAL_MS       1000U
#define MEASURE_UI_REFRESH_MS       60U
#define UI_TOAST_DURATION_MS        1300U

#define MATH_PI_F                   3.14159265f
#define MATH_TWO_PI_F               6.28318531f

/* ======================== 内部数据结构 ======================== */

typedef enum
{
    ACT_NONE = 0,
    ACT_ENABLE,
    ACT_DISABLE,
    ACT_VEL,
    ACT_POS,
    ACT_STOP
} LastAction_t;

typedef enum
{
    DEMO_IDLE = 0,
    DEMO_TO_CENTER,     /* 范围不够时先自动平滑移至工作区正中间 (140.0, 90.0) */
    DEMO_CENTER_SETTLE, /* 抵达正中间后停稳 120ms 再无缝切入图形绘制 */
    DEMO_RAMP_IN,
    DEMO_CRUISE,
    DEMO_RAMP_OUT
} DemoPhase_t;

#define HOME_ITEM_COUNT             3U
#define HOMING_FAST_SETTLE_MS       120U
#define HOMING_BACKOFF_WAIT_MS      300U
#define HOMING_BACKOFF_MAX_TRIES    3U
#define HOMING_XY_SETTLE_MS         160U
#define HOMING_ZERO_SETTLE_MS       80U
#define ESTOP_REANCHOR_DELAY_MS     45U
#define COORD_UI_REFRESH_MS         60U

typedef enum
{
    HOMING_IDLE = 0,
    HOMING_BOOT_WAIT,       /* 上电等待双闭环驱动器就绪并同步真实细分后自动启动一次 XY 连校 */
    HOMING_X_FAST,          /* 阶段1：40 RPM 快速左移找 X 限位 */
    HOMING_X_BACKOFF_START, /* 初撞停稳后：向右后退 3.2mm 释放微动开关弹片 */
    HOMING_X_BACKOFF_WAIT,  /* 等待右退完成并确认 LIMIT_X 恢复低电平(0) */
    HOMING_X_SLOW,          /* 阶段2：8 RPM (5.33 mm/s) 慢速精触 X 零点 */
    HOMING_SETTLE_X_DONE,   /* X 精触停稳后清零硬件编码器锚点 */
    HOMING_XY_WAIT_Y,       /* 双轴连校：X 完成后转入 Y 轴校准 */
    HOMING_Y_FAST,          /* 阶段1：40 RPM 快速前移找 Y 限位 */
    HOMING_Y_BACKOFF_START, /* 初撞停稳后：向下后退 3.2mm 释放微动开关弹片 */
    HOMING_Y_BACKOFF_WAIT,  /* 等待下退完成并确认 LIMIT_Y 恢复低电平(0) */
    HOMING_Y_SLOW,          /* 阶段2：8 RPM (5.33 mm/s) 慢速精触 Y 零点 */
    HOMING_SETTLE_Y_DONE,   /* Y 精触停稳后清零硬件编码器锚点 */
    HOMING_SETTLE_XY_DONE,  /* XY 双轴精触全部完成后统一置 (0.0, 0.0) */
    HOMING_DONE
} HomingState_t;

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

typedef struct
{
    float x;
    float y;
} Vec2f_t;

typedef struct
{
    DemoPhase_t state;
    DemoShape_t shape;
    uint32_t    last_step_tick;
    uint32_t    last_step_dt_ms;
    uint32_t    ramp_elapsed_ms;
    uint32_t    center_move_ms;
    float       center_start_x_mm;
    float       center_start_y_mm;
    float       center_target_x_mm;
    float       center_target_y_mm;
    float       step_prev_x_mm;
    float       step_prev_y_mm;
    float       theta_rad;
    float       env;
    float       stop_start_env;
    float       prev_dx_turns;
    float       prev_dy_turns;
    float       cur_dx_turns;
    float       cur_dy_turns;
    float       stop_dx_turns;
    float       stop_dy_turns;
} DemoCtrl_t;

typedef struct
{
    GPIO_TypeDef    *port;
    uint16_t         pin;
    volatile uint8_t stable_pressed;
    volatile uint8_t integrator;
} KeyFilter_t;

typedef struct
{
    UART_HandleTypeDef *huart;
    GPIO_TypeDef       *sw_tx_port;
    uint16_t            sw_tx_pin;
    MotorState_t        state;
    uint8_t             dir_invert;
    uint8_t             rx_byte;
    volatile uint8_t    rx_ring[RX_RING_SIZE];
    volatile uint8_t    rx_head;
    volatile uint8_t    rx_tail;
    volatile uint8_t    rx_rearm_needed;
    uint8_t             frame_buf[RX_MAX_FRAME_LEN];
    uint8_t             frame_len;
    uint8_t             expected_len;
    uint32_t            last_rx_tick;
    LastAction_t        last_action;
    uint8_t             last_acc;
    uint32_t            last_pulses;
    uint8_t             last_abs;
    uint8_t             protocol_adapted;
} MotorCtx_t;

/* ======================== 多图形顶点表（均严格限制在 2.0 圈范围内） ======================== */

/* 2. 正三角形（外接圆半径 0.95 圈，总跨度 < 1.90 圈） */
static const Vec2f_t s_verts_triangle[3] = {
    {  0.000f,  0.950f },
    { -0.823f, -0.475f },
    {  0.823f, -0.475f }
};

/* 3. 等腰梯形（上底宽 0.96 圈，下底宽 1.90 圈 < 2.0 圈，高 1.44 圈） */
static const Vec2f_t s_verts_trapezoid[4] = {
    { -0.480f,  0.720f },
    {  0.480f,  0.720f },
    {  0.950f, -0.720f },
    { -0.950f, -0.720f }
};

/* 4. 正方形（边长 1.80 圈 < 2.0 圈） */
static const Vec2f_t s_verts_square[4] = {
    { -0.900f,  0.900f },
    {  0.900f,  0.900f },
    {  0.900f, -0.900f },
    { -0.900f, -0.900f }
};

/* 5. 菱形（对角线 1.90 圈 < 2.0 圈） */
static const Vec2f_t s_verts_diamond[4] = {
    {  0.000f,  0.950f },
    {  0.950f,  0.000f },
    {  0.000f, -0.950f },
    { -0.950f,  0.000f }
};

/* 7. 一笔画五角星（外接圆直径 1.90 圈 < 2.0 圈，按 0->2->4->1->3 连线） */
static const Vec2f_t s_verts_star[5] = {
    {  0.000f,  0.950f },
    { -0.558f, -0.769f },
    {  0.904f,  0.294f },
    { -0.904f,  0.294f },
    {  0.558f, -0.769f }
};

static const char *const s_demo_item_names[DEMO_SHAPE_COUNT] = {
    "1.圆形  (2圈内)",
    "2.三角形(2圈内)",
    "3.梯形  (2圈内)",
    "4.正方形(2圈内)",
    "5.菱形  (2圈内)",
    "6.八字形(2圈内)",
    "7.五角星(2圈内)"
};

/* ======================== 全局与静态状态变量 ======================== */

volatile uint32_t g_key_press_cnt[6] = { 0U, 0U, 0U, 0U, 0U, 0U };

static MotorCtx_t    s_motors[MOTOR_COUNT];
static DemoCtrl_t    s_demo;
static volatile uint8_t s_all_enabled = 0U;

/* 按键与左限位开关状态 */
static KeyFilter_t s_key1 = { KEY1_GPIO_Port, KEY1_Pin, 0U, 0U };
static KeyFilter_t s_key2 = { KEY2_GPIO_Port, KEY2_Pin, 0U, 0U };
static KeyFilter_t s_key3 = { KEY3_GPIO_Port, KEY3_Pin, 0U, 0U };
static KeyFilter_t s_key4 = { KEY4_GPIO_Port, KEY4_Pin, 0U, 0U };
static KeyFilter_t s_key5 = { KEY5_GPIO_Port, KEY5_Pin, 0U, 0U };
static KeyFilter_t s_key6 = { KEY6_GPIO_Port, KEY6_Pin, 0U, 0U };

static volatile uint8_t s_ev_key1 = 0U;
static volatile uint8_t s_ev_key2 = 0U;
static volatile uint8_t s_ev_key3 = 0U;
static volatile uint8_t s_ev_key4 = 0U;
static volatile uint8_t s_ev_key5 = 0U;
static volatile uint8_t s_ev_key6 = 0U;

/* PC4 左限位(-X) 与 PE2 前限位(+Y) 实时滤波状态（1 = 高电平触发或断线未接，0 = 低电平接 GND 正常） */
static volatile uint8_t s_limit_x_cnt       = 0U;
static volatile uint8_t s_limit_x_triggered = 1U;
static uint8_t          s_last_ui_limit_x   = 0xFFU;

static volatile uint8_t s_limit_y_cnt       = 0U;
static volatile uint8_t s_limit_y_triggered = 1U;
static uint8_t          s_last_ui_limit_y   = 0xFFU;

/* 菜单与校准状态 */
static UiMenu_t       s_cur_menu                 = UI_MENU_COORD;
static uint8_t        s_home_cursor              = 0U;   /* 0=X左限位校准, 1=Y前限位校准, 2=XY双轴连校 */
static uint8_t        s_home_top_idx             = 0U;   /* 菜单2 双行滚动窗口顶部索引 */
static HomingState_t  s_homing_state             = HOMING_IDLE;
static uint8_t        s_is_boot_homing           = 0U;   /* 1=上电自动校准流程中，完成后自动切回默认菜单1 */
static uint8_t        s_boot_online_mask         = 0U;   /* 上电启动校准瞬间的双电机在线掩码，兼容后开24V电源 */
static uint32_t       s_boot_force_start_ms      = 0U;
static uint32_t       s_boot_last_probe_ms       = 0U;
static uint8_t        s_homing_is_xy_seq         = 0U;   /* 1=双轴连校流程, 0=单轴校准流程 */
static uint8_t        s_homing_backoff_tries     = 0U;   /* 二次精校前微动开关回退释放重试计数 */
static uint32_t       s_homing_wait_ms           = 0U;
static uint8_t        s_x_homed_ok               = 0U;
static uint8_t        s_y_homed_ok               = 0U;
static uint8_t        s_origin_valid             = 0U;
static const char    *s_home_done_msg            = "校准完成!已置00";
static DemoShape_t    s_demo_cursor              = DEMO_SHAPE_CIRCLE;
static uint8_t        s_demo_top_idx             = 0U;   /* 菜单3 双行滚动窗口顶部索引 */
static uint32_t       s_neg_x_jog_guard_until_ms = 0U;
static uint32_t       s_pos_y_jog_guard_until_ms = 0U;
static uint32_t       s_pos_x_jog_guard_until_ms = 0U;
static uint32_t       s_neg_y_jog_guard_until_ms = 0U;
static uint32_t       s_jog_start_ms             = 0U;
static uint32_t       s_jog_expected_ms          = 0U;
static float          s_jog_delta_mm             = 0.0f;

/* 菜单 1 长按/摇杆连续移动控制与硬件编码器绝对坐标锚点（左上角校准点为 (0,0)，右边 X+，下边 Y+）
 * 采用独立正交 (X, Y) + 0xFD(Mode=0x01) 磁编码器硬件绝对脉冲角度环直达控制，彻底消除多按启停滞后、累计误差与撞机风险
 */
static CoordHoldDir_t s_coord_hold_dir            = COORD_HOLD_NONE;
static uint8_t        s_coord_wait_release        = 0U;
static uint8_t        s_hold_sent_any_step        = 0U;
static uint32_t       s_hold_last_step_tick       = 0U;
static uint32_t       s_hold_last_dt_ms           = 0U;
static float          s_hold_ux                   = 0.0f;
static float          s_hold_uy                   = 0.0f;
static float          s_hold_last_dx_mm           = 0.0f;
static float          s_hold_last_dy_mm           = 0.0f;

static float          s_cur_x_mm                  = 0.0f;
static float          s_cur_y_mm                  = 0.0f;
static float          s_abs_anchor_x_mm           = 0.0f;
static float          s_abs_anchor_y_mm           = 0.0f;
static int32_t        s_last_cmd_abs_p[MOTOR_COUNT] = { 0, 0 };
static uint32_t       s_reanchor_after_estop_ms   = 0U;
static int32_t        s_last_disp_x_mm10          = 0;
static int32_t        s_last_disp_y_mm10          = 0;
static float          s_demo_origin_x_mm          = 0.0f;
static float          s_demo_origin_y_mm          = 0.0f;

/* OLED 刷新与临时提示条 */
static uint8_t        s_ui_dirty                  = 1U;
static uint8_t        s_pos_ui_dirty              = 0U;
static uint32_t       s_last_coord_ui_tick        = 0U;
static uint32_t       s_last_cfg_retry_tick       = 0U;
static const char    *s_ui_toast                  = NULL;
static uint32_t       s_ui_toast_expire_ms        = 0U;

/* 上电静默失能守护计时 */
static uint32_t s_last_guard_tick     = 0U;
static uint8_t  s_user_touched_enable = 0U;

/* ======================== 上位机快捷定点移动 (GOTO) 与 ESP32-B 双向通信状态 ======================== */

#define ESP_RX_RING_SIZE            256U
#define ESP_LINE_MAX_LEN            160U
#define ESP_TELEM_INTERVAL_MS       80U
#define ESP_TELEM_URGENT_MIN_MS     25U
#define REM_HOLD_WATCHDOG_MS        450U

typedef struct
{
    uint8_t  active;
    uint32_t last_step_tick;
    uint32_t last_step_dt_ms;
    uint32_t elapsed_ms;
    uint32_t move_ms;
    uint16_t max_rpm;
    float    start_x_mm;
    float    start_y_mm;
    float    step_prev_x_mm;
    float    step_prev_y_mm;
    float    target_x_mm;
    float    target_y_mm;
} GotoCtrl_t;

static GotoCtrl_t     s_goto                      = { 0 };
static CoordHoldDir_t s_rem_hold_dir              = COORD_HOLD_NONE;
static float          s_rem_hold_ux               = 0.0f;
static float          s_rem_hold_uy               = 0.0f;
static uint32_t       s_rem_hold_expire_ms        = 0U;
static uint16_t       s_rem_hold_rpm              = COORD_HOLD_RPM;

/* 电机 3（Z 轴丝杆上下升降）：100Hz 0xFD(Mode=0x01) 磁编码器硬件绝对脉冲角度环状态 */
static ZHoldDir_t     s_z_hold_dir                = Z_HOLD_NONE;
static ZHoldDir_t     s_z_rem_dir                 = Z_HOLD_NONE;
static uint32_t       s_z_rem_expire_ms           = 0U;
static uint16_t       s_z_rem_rpm                 = Z_HOLD_DEFAULT_RPM;
static uint8_t        s_z_sent_any_step           = 0U;
static uint32_t       s_z_last_step_tick          = 0U;
static uint32_t       s_z_last_dt_ms              = 0U;
static float          s_z_last_dturns             = 0.0f;
static float          s_z_cur_turns               = 0.0f;
static float          s_z_anchor_turns            = 0.0f;
static int32_t        s_z_last_cmd_abs_p          = 0;

static uint8_t           s_esp_rx_byte            = 0U;
static volatile uint8_t  s_esp_rx_ring[ESP_RX_RING_SIZE];
static volatile uint16_t s_esp_rx_head            = 0U;
static volatile uint16_t s_esp_rx_tail            = 0U;
static volatile uint8_t  s_esp_rx_rearm           = 0U;
static char              s_esp_line_buf[ESP_LINE_MAX_LEN];
static uint16_t          s_esp_line_len           = 0U;
static uint32_t          s_esp_last_rx_byte_ms    = 0U;
static char              s_esp_tx_buf[240];
static uint32_t          s_last_esp_telem_tick    = 0U;
static volatile uint8_t  s_esp_telem_urgent       = 1U;

static volatile uint8_t  s_last_hw_key            = 0U;
static volatile uint32_t s_hw_key_seq             = 0U;
static uint32_t          s_vel_sample_tick        = 0U;
static float             s_vel_prev_x_mm          = 0.0f;
static float             s_vel_prev_y_mm          = 0.0f;
static float             s_rt_vx_mms              = 0.0f;
static float             s_rt_vy_mms              = 0.0f;
static float             s_rt_spd_mms             = 0.0f;
static uint16_t          s_rt_rpm                 = 0U;

/* ======================== 内部辅助函数 ======================== */

static CoordHoldDir_t CoordHold_NearestOctant(float ux, float uy)
{
    if ((fabsf(ux) < 0.05f) && (fabsf(uy) < 0.05f))
    {
        return COORD_HOLD_NONE;
    }
    float deg = atan2f(uy, ux) * (180.0f / MATH_PI_F);
    if (deg < 0.0f)
    {
        deg += 360.0f;
    }
    uint8_t idx = (uint8_t)(((int32_t)(deg + 22.5f) / 45) & 7);
    static const CoordHoldDir_t k_oct[8] = {
        COORD_HOLD_RIGHT, COORD_HOLD_DR, COORD_HOLD_DOWN, COORD_HOLD_DL,
        COORD_HOLD_LEFT,  COORD_HOLD_UL, COORD_HOLD_UP,   COORD_HOLD_UR
    };
    return k_oct[idx];
}

static void UI_UpdateDisplay(void);

static void UI_SetToast(const char *msg)
{
    s_ui_toast           = msg;
    s_ui_toast_expire_ms = HAL_GetTick() + UI_TOAST_DURATION_MS;
    s_ui_dirty           = 1U;
}

static inline uint8_t Motor_MapHwDir(const MotorCtx_t *ctx, uint8_t logical_dir)
{
    uint8_t d = (logical_dir != 0U) ? 1U : 0U;
    return (ctx->dir_invert != 0U) ? (uint8_t)(d ^ 1U) : d;
}

static uint32_t Motor_AngleToPulses(const MotorCtx_t *ctx, float angle_deg)
{
    if (angle_deg <= 0.0f)
    {
        return 0U;
    }
    uint32_t ppr = (ctx->state.pulses_per_rev > 0UL) ? ctx->state.pulses_per_rev : MOTOR_PULSES_PER_REV;
    float pulses_f = (angle_deg * (float)ppr) / 360.0f + 0.5f;
    if (pulses_f >= 4294967000.0f)
    {
        return 0xFFFFFFFFUL;
    }
    return (uint32_t)pulses_f;
}

static int32_t RoundToInt32(float val)
{
    return (val >= 0.0f) ? (int32_t)(val + 0.5f) : (int32_t)(val - 0.5f);
}

static void Key_InitState(KeyFilter_t *key)
{
    if (HAL_GPIO_ReadPin(key->port, key->pin) == KEY_PRESSED_LEVEL)
    {
        key->stable_pressed = 1U;
        key->integrator     = KEY_INTEGRATOR_MAX;
    }
    else
    {
        key->stable_pressed = 0U;
        key->integrator     = 0U;
    }
}

static uint8_t Key_Scan1ms(KeyFilter_t *key)
{
    if (HAL_GPIO_ReadPin(key->port, key->pin) == KEY_PRESSED_LEVEL)
    {
        if (key->integrator < KEY_INTEGRATOR_MAX)
        {
            key->integrator++;
        }
    }
    else
    {
        if (key->integrator > 0U)
        {
            key->integrator--;
        }
    }

    if ((key->integrator >= KEY_INTEGRATOR_MAX) && (key->stable_pressed == 0U))
    {
        key->stable_pressed = 1U;
        return 1U;
    }
    else if ((key->integrator == 0U) && (key->stable_pressed != 0U))
    {
        key->stable_pressed = 0U;
    }

    return 0U;
}

static MotorCtx_t *Motor_GetCtxFromUart(const UART_HandleTypeDef *huart)
{
    for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
    {
        if (s_motors[i].huart == huart)
        {
            return &s_motors[i];
        }
    }
    return NULL;
}

static void Motor_ArmRxIT(MotorCtx_t *ctx)
{
    if (ctx == NULL || ctx->huart == NULL)
    {
        return;
    }

    if (ctx->huart->RxState == HAL_UART_STATE_READY)
    {
        if (HAL_UART_Receive_IT(ctx->huart, &ctx->rx_byte, 1U) == HAL_OK)
        {
            ctx->rx_rearm_needed = 0U;
        }
        else
        {
            ctx->rx_rearm_needed = 1U;
        }
    }
}

static void Motor_SendSoftTx(GPIO_TypeDef *port, uint16_t pin, const uint8_t *buf, uint16_t len)
{
    const uint32_t bit_cycles = (SystemCoreClock + (STM32_M3_BAUD / 2UL)) / STM32_M3_BAUD;
    const uint32_t set_mask   = (uint32_t)pin;
    const uint32_t rst_mask   = (uint32_t)pin << 16U;

    for (uint16_t i = 0U; i < len; i++)
    {
        uint8_t  b       = buf[i];
        uint32_t primask = __get_PRIMASK();
        __disable_irq();

        uint32_t t0 = DWT->CYCCNT;
        /* Start bit (0) */
        port->BSRR = rst_mask;
        t0 += bit_cycles;
        while ((int32_t)(DWT->CYCCNT - t0) < 0) {}

        /* 8 Data bits (LSB first) */
        for (uint8_t bit = 0U; bit < 8U; bit++)
        {
            port->BSRR = ((b & 0x01U) != 0U) ? set_mask : rst_mask;
            b >>= 1U;
            t0 += bit_cycles;
            while ((int32_t)(DWT->CYCCNT - t0) < 0) {}
        }

        /* Stop bit (1)：拉高停止位瞬间立即放开中断窗口，确保每字节间隙零延迟响应 USART2/TIM6 */
        port->BSRR = set_mask;
        if (primask == 0U)
        {
            __enable_irq();
        }

        t0 += bit_cycles + (bit_cycles >> 2U);
        while ((int32_t)(DWT->CYCCNT - t0) < 0) {}
    }
}

static HAL_StatusTypeDef Motor_SendRaw(MotorCtx_t *ctx, const uint8_t *buf, uint16_t len)
{
    if (ctx == NULL || buf == NULL || len == 0U)
    {
        return HAL_ERROR;
    }

    if (ctx->sw_tx_port != NULL)
    {
        Motor_SendSoftTx(ctx->sw_tx_port, ctx->sw_tx_pin, buf, len);
        if ((ctx->huart != NULL) && (ctx->rx_rearm_needed != 0U || ctx->huart->RxState == HAL_UART_STATE_READY))
        {
            Motor_ArmRxIT(ctx);
        }
        return HAL_OK;
    }

    if (ctx->huart == NULL || ctx->huart->Instance == NULL)
    {
        return HAL_ERROR;
    }

    /* 寄存器级无锁串口直发：完全不触碰 huart->Lock，彻底杜绝发送期间阻塞 HAL_UART_Receive_IT 导致丢字节 */
    USART_TypeDef *uart = ctx->huart->Instance;
    uint32_t start_ms   = HAL_GetTick();

    for (uint16_t i = 0U; i < len; i++)
    {
        while ((uart->SR & USART_SR_TXE) == 0U)
        {
            if ((HAL_GetTick() - start_ms) >= MOTOR_UART_TX_TIMEOUT_MS)
            {
                return HAL_TIMEOUT;
            }
        }
        uart->DR = (uint16_t)buf[i];
    }

    while ((uart->SR & USART_SR_TC) == 0U)
    {
        if ((HAL_GetTick() - start_ms) >= MOTOR_UART_TX_TIMEOUT_MS)
        {
            return HAL_TIMEOUT;
        }
    }

    if (ctx->rx_rearm_needed != 0U || ctx->huart->RxState == HAL_UART_STATE_READY)
    {
        Motor_ArmRxIT(ctx);
    }

    return HAL_OK;
}

static uint8_t Motor_ExpectedRespLen(uint8_t code)
{
    switch (code)
    {
    case CMD_READ_CONFIG:
        return CONFIG_RESP_LEN;
    case CMD_READ_POS:
        return POS_RESP_LEN;
    case CMD_ERROR_REPLY:
    case CMD_CLEAR_POS:
    case CMD_CLEAR_STALL:
    case CMD_READ_FLAGS:
    case CMD_ENABLE_CTRL:
    case CMD_VEL_CTRL:
    case CMD_POS_BYPASS_V2:
    case CMD_POS_CTRL:
    case CMD_STOP_NOW:
        return 4U;
    default:
        return 0U;
    }
}

static void CoreXY_NotifyCoordChanged(void)
{
    int32_t disp_x10 = RoundToInt32(s_cur_x_mm * 10.0f);
    int32_t disp_y10 = RoundToInt32(s_cur_y_mm * 10.0f);
    if ((disp_x10 != s_last_disp_x_mm10) || (disp_y10 != s_last_disp_y_mm10))
    {
        s_last_disp_x_mm10 = disp_x10;
        s_last_disp_y_mm10 = disp_y10;
        if (s_cur_menu == UI_MENU_COORD)
        {
            s_pos_ui_dirty = 1U;
        }
    }
}

static void CoreXY_SyncCmdAbsPulsesToCurrent(void)
{
    float rel_x_mm = s_cur_x_mm - s_abs_anchor_x_mm;
    float rel_y_mm = s_cur_y_mm - s_abs_anchor_y_mm;

    uint32_t ppr1 = (s_motors[MOTOR_1].state.pulses_per_rev > 0UL)
                        ? s_motors[MOTOR_1].state.pulses_per_rev
                        : MOTOR_PULSES_PER_REV;
    uint32_t ppr2 = (s_motors[MOTOR_2].state.pulses_per_rev > 0UL)
                        ? s_motors[MOTOR_2].state.pulses_per_rev
                        : MOTOR_PULSES_PER_REV;

    s_last_cmd_abs_p[MOTOR_1] = RoundToInt32(((rel_x_mm - rel_y_mm) / COREXY_BELT_MM_PER_REV) * (float)ppr1);
    s_last_cmd_abs_p[MOTOR_2] = RoundToInt32(((rel_x_mm + rel_y_mm) / COREXY_BELT_MM_PER_REV) * (float)ppr2);
}

static void CoreXY_LatchAbortPosition(uint32_t now)
{
    if ((s_demo.state == DEMO_RAMP_IN) || (s_demo.state == DEMO_CRUISE) || (s_demo.state == DEMO_RAMP_OUT))
    {
        float frac = 1.0f;
        if (s_demo.last_step_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_demo.last_step_tick;
            if (elapsed < s_demo.last_step_dt_ms)
            {
                frac = (float)elapsed / (float)s_demo.last_step_dt_ms;
            }
        }
        float stop_dx          = s_demo.prev_dx_turns + (s_demo.cur_dx_turns - s_demo.prev_dx_turns) * frac;
        float stop_dy          = s_demo.prev_dy_turns + (s_demo.cur_dy_turns - s_demo.prev_dy_turns) * frac;
        s_cur_x_mm             = s_demo_origin_x_mm + stop_dx * COREXY_BELT_MM_PER_REV;
        s_cur_y_mm             = s_demo_origin_y_mm - stop_dy * COREXY_BELT_MM_PER_REV;
        s_demo.cur_dx_turns    = stop_dx;
        s_demo.cur_dy_turns    = stop_dy;
        s_demo.prev_dx_turns   = stop_dx;
        s_demo.prev_dy_turns   = stop_dy;
        s_demo.last_step_dt_ms = 0U;
        CoreXY_SyncCmdAbsPulsesToCurrent();
        CoreXY_NotifyCoordChanged();
    }
    else if (s_demo.state == DEMO_TO_CENTER)
    {
        if (s_demo.last_step_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_demo.last_step_tick;
            if (elapsed < s_demo.last_step_dt_ms)
            {
                float frac = (float)elapsed / (float)s_demo.last_step_dt_ms;
                s_cur_x_mm = s_demo.step_prev_x_mm + (s_cur_x_mm - s_demo.step_prev_x_mm) * frac;
                s_cur_y_mm = s_demo.step_prev_y_mm + (s_cur_y_mm - s_demo.step_prev_y_mm) * frac;
            }
            s_demo.last_step_dt_ms = 0U;
        }
        CoreXY_SyncCmdAbsPulsesToCurrent();
        CoreXY_NotifyCoordChanged();
    }
    else if (s_goto.active != 0U)
    {
        if (s_goto.last_step_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_goto.last_step_tick;
            if (elapsed < s_goto.last_step_dt_ms)
            {
                float frac = (float)elapsed / (float)s_goto.last_step_dt_ms;
                s_cur_x_mm = s_goto.step_prev_x_mm + (s_cur_x_mm - s_goto.step_prev_x_mm) * frac;
                s_cur_y_mm = s_goto.step_prev_y_mm + (s_cur_y_mm - s_goto.step_prev_y_mm) * frac;
            }
            s_goto.last_step_dt_ms = 0U;
        }
        CoreXY_SyncCmdAbsPulsesToCurrent();
        CoreXY_NotifyCoordChanged();
    }
    else if (s_coord_hold_dir != COORD_HOLD_NONE)
    {
        if (s_hold_last_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_hold_last_step_tick;
            if (elapsed < s_hold_last_dt_ms)
            {
                float undo_frac = (float)(s_hold_last_dt_ms - elapsed) / (float)s_hold_last_dt_ms;
                s_cur_x_mm -= s_hold_last_dx_mm * undo_frac;
                s_cur_y_mm -= s_hold_last_dy_mm * undo_frac;
            }
            s_hold_last_dt_ms = 0U;
            s_hold_last_dx_mm = 0.0f;
            s_hold_last_dy_mm = 0.0f;
        }
        CoreXY_SyncCmdAbsPulsesToCurrent();
        CoreXY_NotifyCoordChanged();
    }

    if (s_z_hold_dir != Z_HOLD_NONE)
    {
        if (s_z_last_dt_ms > 0U)
        {
            uint32_t elapsed = now - s_z_last_step_tick;
            if (elapsed < s_z_last_dt_ms)
            {
                float undo_frac = (float)(s_z_last_dt_ms - elapsed) / (float)s_z_last_dt_ms;
                s_z_cur_turns -= s_z_last_dturns * undo_frac;
            }
            s_z_last_dt_ms  = 0U;
            s_z_last_dturns = 0.0f;
        }
        uint32_t ppr3 = (s_motors[MOTOR_3].state.pulses_per_rev > 0UL)
                            ? s_motors[MOTOR_3].state.pulses_per_rev
                            : MOTOR_PULSES_PER_REV;
        s_z_last_cmd_abs_p = RoundToInt32((s_z_cur_turns - s_z_anchor_turns) * (float)ppr3);
    }
}

static void ZHold_SyncZeroAnchorHere(void)
{
    (void)Emm42_MotorClearPosition(MOTOR_3);
    s_z_anchor_turns   = s_z_cur_turns;
    s_z_last_cmd_abs_p = 0;
}

static void CoreXY_SyncZeroAnchorHere(void)
{
    (void)Emm42_MotorClearPosition(MOTOR_1);
    (void)Emm42_MotorClearPosition(MOTOR_2);
    s_abs_anchor_x_mm         = s_cur_x_mm;
    s_abs_anchor_y_mm         = s_cur_y_mm;
    s_last_cmd_abs_p[MOTOR_1] = 0;
    s_last_cmd_abs_p[MOTOR_2] = 0;
    s_reanchor_after_estop_ms = 0U;
}

static void CoreXY_EnsureEnabledAndAnchored(void)
{
    if ((s_motors[MOTOR_1].state.enabled == 0U) || (s_motors[MOTOR_2].state.enabled == 0U))
    {
        Emm42_SetAllEnable(1U);
        HAL_Delay(3U);
    }
    else if (s_reanchor_after_estop_ms != 0U)
    {
        if ((s_x_homed_ok == 0U) && (s_y_homed_ok == 0U))
        {
            CoreXY_SyncZeroAnchorHere();
            HAL_Delay(3U);
        }
        else
        {
            CoreXY_SyncCmdAbsPulsesToCurrent();
            s_reanchor_after_estop_ms = 0U;
        }
    }
}

static HAL_StatusTypeDef CoreXY_MoveToAbsCurrentMM(uint16_t rpm, uint8_t acc, uint8_t force_send)
{
    float rel_x_mm = s_cur_x_mm - s_abs_anchor_x_mm;
    float rel_y_mm = s_cur_y_mm - s_abs_anchor_y_mm;

    uint32_t ppr1 = (s_motors[MOTOR_1].state.pulses_per_rev > 0UL)
                        ? s_motors[MOTOR_1].state.pulses_per_rev
                        : MOTOR_PULSES_PER_REV;
    uint32_t ppr2 = (s_motors[MOTOR_2].state.pulses_per_rev > 0UL)
                        ? s_motors[MOTOR_2].state.pulses_per_rev
                        : MOTOR_PULSES_PER_REV;

    /* 已标定正交 CoreXY 磁编码器绝对脉冲映射：
     * 右(+X): M1=+1, M2=+1 | 左(-X): M1=-1, M2=-1
     * 下(+Y): M1=-1, M2=+1 | 上(-Y): M1=+1, M2=-1
     */
    int32_t target_p1 = RoundToInt32(((rel_x_mm - rel_y_mm) / COREXY_BELT_MM_PER_REV) * (float)ppr1);
    int32_t target_p2 = RoundToInt32(((rel_x_mm + rel_y_mm) / COREXY_BELT_MM_PER_REV) * (float)ppr2);

    int32_t dp1 = target_p1 - s_last_cmd_abs_p[MOTOR_1];
    int32_t dp2 = target_p2 - s_last_cmd_abs_p[MOTOR_2];
    uint32_t abs_dp1 = (dp1 >= 0) ? (uint32_t)dp1 : (uint32_t)(-dp1);
    uint32_t abs_dp2 = (dp2 >= 0) ? (uint32_t)dp2 : (uint32_t)(-dp2);

    uint16_t rpm1 = rpm;
    uint16_t rpm2 = rpm;
    if ((abs_dp1 > 0U) && (abs_dp2 > 0U))
    {
        if (abs_dp1 > abs_dp2)
        {
            rpm2 = (uint16_t)((((float)rpm * (float)abs_dp2) / (float)abs_dp1) + 0.5f);
            if (rpm2 == 0U) rpm2 = 1U;
        }
        else if (abs_dp2 > abs_dp1)
        {
            rpm1 = (uint16_t)((((float)rpm * (float)abs_dp1) / (float)abs_dp2) + 0.5f);
            if (rpm1 == 0U) rpm1 = 1U;
        }
    }

    uint8_t dir1 = (target_p1 > 0) ? 1U : 0U;
    uint8_t dir2 = (target_p2 > 0) ? 1U : 0U;
    uint32_t mag1 = (target_p1 >= 0) ? (uint32_t)target_p1 : (uint32_t)(-target_p1);
    uint32_t mag2 = (target_p2 >= 0) ? (uint32_t)target_p2 : (uint32_t)(-target_p2);

    HAL_StatusTypeDef r1 = HAL_OK;
    HAL_StatusTypeDef r2 = HAL_OK;

    if ((force_send != 0U) || (abs_dp1 > 0U))
    {
        r1 = Emm42_MotorMovePulses(MOTOR_1, dir1, rpm1, acc, mag1, 1U);
        if (r1 == HAL_OK)
        {
            s_last_cmd_abs_p[MOTOR_1] = target_p1;
        }
    }

    if ((force_send != 0U) || (abs_dp2 > 0U))
    {
        r2 = Emm42_MotorMovePulses(MOTOR_2, dir2, rpm2, acc, mag2, 1U);
        if (r2 == HAL_OK)
        {
            s_last_cmd_abs_p[MOTOR_2] = target_p2;
        }
    }

    return ((r1 == HAL_OK) && (r2 == HAL_OK)) ? HAL_OK : HAL_ERROR;
}

static void Motor_RetryAdaptedAction(MotorId_t id)
{
    MotorCtx_t *ctx = &s_motors[id];

    switch (ctx->last_action)
    {
    case ACT_ENABLE:
        (void)Emm42_MotorEnable(id, 1U);
        break;
    case ACT_DISABLE:
        (void)Emm42_MotorEnable(id, 0U);
        break;
    case ACT_VEL:
        (void)Emm42_MotorSetVelocity(id, ctx->state.dir, ctx->state.target_rpm, ctx->last_acc);
        break;
    case ACT_POS:
        (void)Emm42_MotorMovePulses(id, ctx->state.dir, ctx->state.target_rpm,
                                    ctx->last_acc, ctx->last_pulses, ctx->last_abs);
        break;
    case ACT_STOP:
        (void)Emm42_MotorStop(id);
        break;
    default:
        break;
    }
}

static void Motor_ProcessRx(MotorId_t id)
{
    MotorCtx_t *ctx = &s_motors[id];
    uint32_t now = HAL_GetTick();

    if (ctx->rx_rearm_needed != 0U || ctx->huart->RxState == HAL_UART_STATE_READY)
    {
        Motor_ArmRxIT(ctx);
    }

    if ((ctx->frame_len > 0U) && ((now - ctx->last_rx_tick) > RX_FRAME_TIMEOUT_MS))
    {
        ctx->frame_len    = 0U;
        ctx->expected_len = 0U;
    }

    while (ctx->rx_tail != ctx->rx_head)
    {
        uint8_t b = ctx->rx_ring[ctx->rx_tail];
        ctx->rx_tail = (uint8_t)((ctx->rx_tail + 1U) % RX_RING_SIZE);
        ctx->last_rx_tick = now;

        if (ctx->frame_len == 0U)
        {
            if (b == ctx->state.addr)
            {
                ctx->frame_buf[0] = b;
                ctx->frame_len    = 1U;
            }
            continue;
        }

        if (ctx->frame_len == 1U)
        {
            ctx->expected_len = Motor_ExpectedRespLen(b);
            if (ctx->expected_len == 0U)
            {
                ctx->frame_len = (b == ctx->state.addr) ? 1U : 0U;
                continue;
            }
        }

        if (ctx->frame_len < RX_MAX_FRAME_LEN)
        {
            ctx->frame_buf[ctx->frame_len++] = b;
        }
        else
        {
            ctx->frame_len    = 0U;
            ctx->expected_len = 0U;
            continue;
        }

        if ((ctx->frame_len == 4U) &&
            (ctx->frame_buf[1] == CMD_READ_CONFIG) &&
            (ctx->frame_buf[3] == MOTOR_CHECKSUM_FIXED) &&
            (ctx->frame_buf[2] != CONFIG_RESP_LEN))
        {
            ctx->frame_len    = 0U;
            ctx->expected_len = 0U;
            continue;
        }

        if (ctx->frame_len < ctx->expected_len)
        {
            continue;
        }

        if (ctx->frame_buf[ctx->expected_len - 1U] == MOTOR_CHECKSUM_FIXED)
        {
            ctx->state.online   = 1U;
            ctx->state.last_cmd = ctx->frame_buf[1];
            ctx->state.rx_frames++;

            if (ctx->frame_buf[1] == CMD_READ_CONFIG)
            {
                if ((ctx->frame_buf[2] == CONFIG_RESP_LEN) &&
                    (ctx->frame_buf[3] == CONFIG_PARAM_COUNT))
                {
                    uint32_t full_steps = (ctx->frame_buf[4] == 50U) ? 400UL : 200UL;
                    uint32_t mstep      = (ctx->frame_buf[9] == 0U) ? 256UL : (uint32_t)ctx->frame_buf[9];
                    ctx->state.microsteps     = (uint16_t)mstep;
                    ctx->state.pulses_per_rev = full_steps * mstep;
                    ctx->state.cfg_valid      = 1U;
                }
            }
            else if (ctx->frame_buf[1] == CMD_READ_POS)
            {
                ctx->state.pos_valid = 1U;
            }
            else
            {
                ctx->state.last_status = ctx->frame_buf[2];

                if (ctx->frame_buf[1] == CMD_READ_FLAGS)
                {
                    ctx->state.hw_enabled_flag  = (ctx->frame_buf[2] & 0x01U) ? 1U : 0U;
                    ctx->state.in_position_flag = (ctx->frame_buf[2] & 0x02U) ? 1U : 0U;
                }
                else if ((ctx->frame_buf[1] == CMD_POS_CTRL) && (ctx->frame_buf[2] == STATUS_IN_POS))
                {
                    ctx->state.in_position_flag = 1U;
                }

#if (EMM42_AUTO_ADAPT_PROTOCOL != 0U)
                if ((ctx->frame_buf[1] == CMD_ERROR_REPLY) &&
                    (ctx->frame_buf[2] == STATUS_BAD_FORMAT) &&
                    (ctx->protocol_adapted == 0U))
                {
                    ctx->protocol_adapted = 1U;
                    ctx->state.protocol = (ctx->state.protocol == EMM42_PROTO_EMM_V5)
                                              ? EMM42_PROTO_X42_V2
                                              : EMM42_PROTO_EMM_V5;
                    ctx->frame_len    = 0U;
                    ctx->expected_len = 0U;
                    Motor_RetryAdaptedAction(id);
                    return;
                }
#endif
            }
        }

        ctx->frame_len    = 0U;
        ctx->expected_len = 0U;
    }
}

/* ======================== 菜单 3 多图形轨迹插补引擎 ======================== */

static uint32_t Demo_GetShapePeriodMs(DemoShape_t shape)
{
    switch (shape)
    {
    case DEMO_SHAPE_CIRCLE:
        return CIRCLE_PERIOD_MS; /* 保持原圆形 5000ms 不变 */
    case DEMO_SHAPE_TRIANGLE:
        return 5400U;
    case DEMO_SHAPE_TRAPEZOID:
    case DEMO_SHAPE_SQUARE:
    case DEMO_SHAPE_FIGURE8:
        return 6000U;
    case DEMO_SHAPE_DIAMOND:
        return 5200U;
    case DEMO_SHAPE_STAR:
        return 7500U;
    default:
        return CIRCLE_PERIOD_MS;
    }
}

static void EvalClosedPolygon(const Vec2f_t *verts, uint8_t count, float theta_rad, float *out_x, float *out_y)
{
    float norm = theta_rad / MATH_TWO_PI_F;
    if (norm < 0.0f) norm = 0.0f;
    if (norm >= 1.0f) norm -= (float)((int32_t)norm);

    float pos = norm * (float)count;
    uint8_t idx0 = (uint8_t)pos;
    if (idx0 >= count) idx0 = 0U;
    uint8_t idx1 = (uint8_t)((idx0 + 1U) % count);
    float frac = pos - (float)idx0;

    /* 每条直线边采用余弦加减速过渡，顶点处速度平滑降为 0 再转向下一条边，既棱角分明又不抖皮带 */
    float mu = 0.5f * (1.0f - cosf(MATH_PI_F * frac));
    *out_x = verts[idx0].x + (verts[idx1].x - verts[idx0].x) * mu;
    *out_y = verts[idx0].y + (verts[idx1].y - verts[idx0].y) * mu;
}

static void Demo_EvalShapeXY(DemoShape_t shape, float theta_rad, float env, float *out_dx, float *out_dy)
{
    switch (shape)
    {
    case DEMO_SHAPE_CIRCLE:
    {
        /* 原汁原味保留经实测验证的 1.95 圈圆形公式 */
        float r = env * (0.5f * CIRCLE_DIAMETER_TURNS);
        *out_dx = r * cosf(theta_rad);
        *out_dy = r * sinf(theta_rad);
        break;
    }
    case DEMO_SHAPE_FIGURE8:
    {
        /* 横八字形 Lissajous 曲线：起点天然经过 (0,0)，全程光滑无穷阶可导 */
        *out_dx = env * 0.95f * sinf(theta_rad);
        *out_dy = env * 0.65f * sinf(2.0f * theta_rad);
        break;
    }
    case DEMO_SHAPE_TRIANGLE:
    {
        float px, py;
        EvalClosedPolygon(s_verts_triangle, 3U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_TRAPEZOID:
    {
        float px, py;
        EvalClosedPolygon(s_verts_trapezoid, 4U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_SQUARE:
    {
        float px, py;
        EvalClosedPolygon(s_verts_square, 4U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_DIAMOND:
    {
        float px, py;
        EvalClosedPolygon(s_verts_diamond, 4U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    case DEMO_SHAPE_STAR:
    default:
    {
        float px, py;
        EvalClosedPolygon(s_verts_star, 5U, theta_rad, &px, &py);
        *out_dx = env * px;
        *out_dy = env * py;
        break;
    }
    }
}

#define DEMO_SAFE_MARGIN_MM         3.0f    /* 图形包络与四周边限预留 3.0mm 安全余量 */

static void Demo_GetShapeBoundsMM(DemoShape_t shape,
                                  float *need_left_mm, float *need_right_mm,
                                  float *need_up_mm, float *need_down_mm)
{
    float min_dx = -0.975f, max_dx = 0.975f;
    float min_dy = -0.975f, max_dy = 0.975f;

    switch (shape)
    {
    case DEMO_SHAPE_CIRCLE:
    {
        float r = 0.5f * CIRCLE_DIAMETER_TURNS;
        min_dx = -r; max_dx = r;
        min_dy = -r; max_dy = r;
        break;
    }
    case DEMO_SHAPE_TRIANGLE:
        min_dx = -0.823f; max_dx = 0.823f;
        min_dy = -0.475f; max_dy = 0.950f;
        break;
    case DEMO_SHAPE_TRAPEZOID:
        min_dx = -0.950f; max_dx = 0.950f;
        min_dy = -0.720f; max_dy = 0.720f;
        break;
    case DEMO_SHAPE_SQUARE:
        min_dx = -0.900f; max_dx = 0.900f;
        min_dy = -0.900f; max_dy = 0.900f;
        break;
    case DEMO_SHAPE_DIAMOND:
        min_dx = -0.950f; max_dx = 0.950f;
        min_dy = -0.950f; max_dy = 0.950f;
        break;
    case DEMO_SHAPE_FIGURE8:
        min_dx = -0.950f; max_dx = 0.950f;
        min_dy = -0.650f; max_dy = 0.650f;
        break;
    case DEMO_SHAPE_STAR:
    default:
        min_dx = -0.904f; max_dx = 0.904f;
        min_dy = -0.769f; max_dy = 0.950f;
        break;
    }

    /* 轨迹坐标系中 +dx=右(X+), -dx=左(X-), +dy=上/前(Y-), -dy=下/后(Y+) */
    *need_left_mm  = (-min_dx) * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
    *need_right_mm =   max_dx  * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
    *need_up_mm    =   max_dy  * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
    *need_down_mm  = (-min_dy) * COREXY_BELT_MM_PER_REV + DEMO_SAFE_MARGIN_MM;
}

static uint8_t Demo_IsPolygonShape(DemoShape_t shape)
{
    return ((shape != DEMO_SHAPE_CIRCLE) && (shape != DEMO_SHAPE_FIGURE8)) ? 1U : 0U;
}

static void Demo_Update(void)
{
    if (s_demo.state == DEMO_IDLE)
    {
        return;
    }

    uint32_t now = HAL_GetTick();
    uint32_t dt_ms = now - s_demo.last_step_tick;
    if (dt_ms < CIRCLE_STEP_DT_MS)
    {
        return;
    }
    if (dt_ms > 100U)
    {
        dt_ms = CIRCLE_STEP_DT_MS;
    }
    s_demo.last_step_tick = now;

    /* 若当前位置范围不够，先沿余弦 S 曲线平滑移至工作区正中间 (140.0, 90.0) */
    if (s_demo.state == DEMO_TO_CENTER)
    {
        s_demo.ramp_elapsed_ms += dt_ms;
        float prev_x = s_cur_x_mm;
        float prev_y = s_cur_y_mm;

        if (s_demo.ramp_elapsed_ms >= s_demo.center_move_ms)
        {
            s_cur_x_mm             = s_demo.center_target_x_mm;
            s_cur_y_mm             = s_demo.center_target_y_mm;
            s_demo.last_step_dt_ms = 0U;
            (void)CoreXY_MoveToAbsCurrentMM(40U, 0U, 1U);
            CoreXY_NotifyCoordChanged();
            s_demo.ramp_elapsed_ms = 0U;
            s_demo.state           = DEMO_CENTER_SETTLE;
            return;
        }

        float u  = (float)s_demo.ramp_elapsed_ms / (float)s_demo.center_move_ms;
        float mu = 0.5f * (1.0f - cosf(MATH_PI_F * u));
        s_demo.step_prev_x_mm  = prev_x;
        s_demo.step_prev_y_mm  = prev_y;
        s_demo.last_step_dt_ms = dt_ms;
        s_cur_x_mm = s_demo.center_start_x_mm + (s_demo.center_target_x_mm - s_demo.center_start_x_mm) * mu;
        s_cur_y_mm = s_demo.center_start_y_mm + (s_demo.center_target_y_mm - s_demo.center_start_y_mm) * mu;

        float step_dx  = s_cur_x_mm - prev_x;
        float step_dy  = s_cur_y_mm - prev_y;
        float max_m_mm = fabsf(step_dx - step_dy);
        float m2_mm    = fabsf(step_dx + step_dy);
        if (m2_mm > max_m_mm) max_m_mm = m2_mm;

        float seg_rpm_f = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
        uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 2.0f);
        if (seg_rpm < 6U) seg_rpm = 6U;
        if (seg_rpm > CIRCLE_MAX_RPM) seg_rpm = CIRCLE_MAX_RPM;

        (void)CoreXY_MoveToAbsCurrentMM(seg_rpm, 0U, 0U);
        CoreXY_NotifyCoordChanged();
        return;
    }
    else if (s_demo.state == DEMO_CENTER_SETTLE)
    {
        s_demo.ramp_elapsed_ms += dt_ms;
        if (s_demo.ramp_elapsed_ms >= 120U)
        {
            if ((s_limit_x_triggered != 0U) || (s_limit_y_triggered != 0U))
            {
                s_demo.state = DEMO_IDLE;
                UI_SetToast((s_limit_x_triggered != 0U) ? "X未释放!查开关" : "Y未释放!查开关");
                return;
            }
            s_demo_origin_x_mm     = s_cur_x_mm;
            s_demo_origin_y_mm     = s_cur_y_mm;
            s_demo.theta_rad       = 0.0f;
            s_demo.env             = 0.0f;
            s_demo.stop_start_env  = 0.0f;
            s_demo.prev_dx_turns   = 0.0f;
            s_demo.prev_dy_turns   = 0.0f;
            s_demo.cur_dx_turns    = 0.0f;
            s_demo.cur_dy_turns    = 0.0f;
            s_demo.stop_dx_turns   = 0.0f;
            s_demo.stop_dy_turns   = 0.0f;
            s_demo.last_step_dt_ms = 0U;
            s_demo.ramp_elapsed_ms = 0U;
            s_demo.state           = DEMO_RAMP_IN;
            s_ui_dirty             = 1U;
            UI_UpdateDisplay();
            s_demo.last_step_tick  = HAL_GetTick();
        }
        return;
    }

    uint8_t is_poly = Demo_IsPolygonShape(s_demo.shape);
    uint8_t finish_after_step = 0U;
    float dx = 0.0f;
    float dy = 0.0f;

    if (s_demo.state == DEMO_RAMP_IN)
    {
        /* 圆形与八字形：边推进相位边按余弦包络旋出（与原圆形代码完全一致）；
         * 多边形：先从中心点平滑移至首顶点 V0，随后沿笔直边线循环绘制
         */
        if (is_poly == 0U)
        {
            uint32_t period_ms = Demo_GetShapePeriodMs(s_demo.shape);
            s_demo.theta_rad += (MATH_TWO_PI_F * (float)dt_ms) / (float)period_ms;
            if (s_demo.theta_rad >= MATH_TWO_PI_F) s_demo.theta_rad -= MATH_TWO_PI_F;
        }

        s_demo.ramp_elapsed_ms += dt_ms;
        if (s_demo.ramp_elapsed_ms >= CIRCLE_RAMP_IN_MS)
        {
            s_demo.env   = 1.0f;
            s_demo.state = DEMO_CRUISE;
            s_ui_dirty   = 1U;
        }
        else
        {
            float u = (float)s_demo.ramp_elapsed_ms / (float)CIRCLE_RAMP_IN_MS;
            s_demo.env = 0.5f * (1.0f - cosf(MATH_PI_F * u));
        }

        Demo_EvalShapeXY(s_demo.shape, s_demo.theta_rad, s_demo.env, &dx, &dy);
    }
    else if (s_demo.state == DEMO_CRUISE)
    {
        uint32_t period_ms = Demo_GetShapePeriodMs(s_demo.shape);
        s_demo.theta_rad += (MATH_TWO_PI_F * (float)dt_ms) / (float)period_ms;
        if (s_demo.theta_rad >= MATH_TWO_PI_F) s_demo.theta_rad -= MATH_TWO_PI_F;

        Demo_EvalShapeXY(s_demo.shape, s_demo.theta_rad, 1.0f, &dx, &dy);
    }
    else /* DEMO_RAMP_OUT：平滑减速复位回初始中心点 (0, 0) */
    {
        s_demo.ramp_elapsed_ms += dt_ms;
        if (s_demo.ramp_elapsed_ms >= CIRCLE_RAMP_OUT_MS)
        {
            s_demo.env        = 0.0f;
            dx                = 0.0f;
            dy                = 0.0f;
            finish_after_step = 1U;
        }
        else
        {
            float v = (float)s_demo.ramp_elapsed_ms / (float)CIRCLE_RAMP_OUT_MS;
            float decay = 0.5f * (1.0f + cosf(MATH_PI_F * v));

            if (s_demo.shape == DEMO_SHAPE_CIRCLE)
            {
                /* 圆形停止：完全保持原验证好的余弦螺旋收圆回中代码 */
                s_demo.theta_rad += (MATH_TWO_PI_F * (float)dt_ms) / (float)CIRCLE_PERIOD_MS;
                if (s_demo.theta_rad >= MATH_TWO_PI_F) s_demo.theta_rad -= MATH_TWO_PI_F;
                s_demo.env = s_demo.stop_start_env * decay;
                Demo_EvalShapeXY(DEMO_SHAPE_CIRCLE, s_demo.theta_rad, s_demo.env, &dx, &dy);
            }
            else
            {
                /* 其余图形停止：从按下停止瞬间的当前坐标沿余弦曲线平滑直返初始中心点 (0, 0) */
                s_demo.env = s_demo.stop_start_env * decay;
                dx = s_demo.stop_dx_turns * decay;
                dy = s_demo.stop_dy_turns * decay;
            }
        }
    }

    s_demo.prev_dx_turns   = s_demo.cur_dx_turns;
    s_demo.prev_dy_turns   = s_demo.cur_dy_turns;
    s_demo.cur_dx_turns    = dx;
    s_demo.cur_dy_turns    = dy;
    s_demo.last_step_dt_ms = dt_ms;

    float prev_x_mm = s_cur_x_mm;
    float prev_y_mm = s_cur_y_mm;
    s_cur_x_mm      = s_demo_origin_x_mm + dx * COREXY_BELT_MM_PER_REV;
    s_cur_y_mm      = s_demo_origin_y_mm - dy * COREXY_BELT_MM_PER_REV;

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_cur_x_mm > COREXY_MAX_X_MM)
    {
        s_cur_x_mm             = COREXY_MAX_X_MM;
        s_demo.last_step_dt_ms = 0U;
        CoreXY_NotifyCoordChanged();
        Emm42_EmergencyStopAll();
        UI_SetToast("到右上限!已急停");
        return;
    }
    if (s_cur_y_mm > COREXY_MAX_Y_MM)
    {
        s_cur_y_mm             = COREXY_MAX_Y_MM;
        s_demo.last_step_dt_ms = 0U;
        CoreXY_NotifyCoordChanged();
        Emm42_EmergencyStopAll();
        UI_SetToast("到下上限!已急停");
        return;
    }
#endif

    /* 全程统一采用磁编码器硬件绝对坐标 (0xFD, Mode=0x01) 流式插补，任何时刻急停均零丢步、零回中跳变 */
    float step_dx  = s_cur_x_mm - prev_x_mm;
    float step_dy  = s_cur_y_mm - prev_y_mm;
    float max_m_mm = fabsf(step_dx - step_dy);
    float m2_mm    = fabsf(step_dx + step_dy);
    if (m2_mm > max_m_mm)
    {
        max_m_mm = m2_mm;
    }

    float seg_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.06f) / (float)dt_ms;
    uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 0.99f);
    if (seg_rpm < 2U)
    {
        seg_rpm = 2U;
    }
    else if (seg_rpm > CIRCLE_MAX_RPM)
    {
        seg_rpm = CIRCLE_MAX_RPM;
    }
    s_rt_rpm = (finish_after_step != 0U) ? 0U : seg_rpm;

    (void)CoreXY_MoveToAbsCurrentMM(seg_rpm, 0U, finish_after_step);
    CoreXY_NotifyCoordChanged();

    if (finish_after_step != 0U)
    {
        s_demo.last_step_dt_ms = 0U;
        s_demo.state           = DEMO_IDLE;
        s_ui_dirty             = 1U;
        s_esp_telem_urgent     = 1U;
    }
}

/* ======================== OLED 四级菜单渲染 ======================== */

static uint8_t Homing_IsBusy(void)
{
    return ((s_homing_state != HOMING_IDLE) && (s_homing_state != HOMING_DONE)) ? 1U : 0U;
}

static void FormatCoordMmRow(char *buf, size_t buf_sz, char axis, float mm)
{
    int32_t mm10 = RoundToInt32(mm * 10.0f);
    char num_str[16];

    if (mm10 < 0)
    {
        int32_t a = -mm10;
        (void)snprintf(num_str, sizeof(num_str), "-%ld.%ld", (long)(a / 10), (long)(a % 10));
    }
    else
    {
        (void)snprintf(num_str, sizeof(num_str), "%ld.%ld", (long)(mm10 / 10), (long)(mm10 % 10));
    }

    (void)snprintf(buf, buf_sz, "%c:%8s mm", axis, num_str);
}

static const char *Home_GetItemLabel(uint8_t idx)
{
    switch (idx)
    {
    case 0U:
        return (s_x_homed_ok != 0U) ? "1.X左限位[已完]" : "1.X左限位校准";
    case 1U:
        return (s_y_homed_ok != 0U) ? "2.Y前限位[已完]" : "2.Y前限位校准";
    default:
        return ((s_x_homed_ok != 0U) && (s_y_homed_ok != 0U)) ? "3.XY连校 [已完]" : "3.XY双轴连校";
    }
}

static void UI_UpdateDisplay(void)
{
    uint32_t now = HAL_GetTick();

    /* 检查临时提示是否到期 */
    if ((s_ui_toast != NULL) && ((int32_t)(now - s_ui_toast_expire_ms) >= 0))
    {
        s_ui_toast = NULL;
        s_ui_dirty = 1U;
    }

    /* 检查 X / Y 限位开关状态变化触发界面实时刷新 */
    uint8_t cur_lim_x = s_limit_x_triggered;
    uint8_t cur_lim_y = s_limit_y_triggered;
    if ((cur_lim_x != s_last_ui_limit_x) || (cur_lim_y != s_last_ui_limit_y))
    {
        s_last_ui_limit_x = cur_lim_x;
        s_last_ui_limit_y = cur_lim_y;
        s_ui_dirty        = 1U;
    }

    /* 菜单 1 坐标页：长按移动期间按 60ms 节流刷新坐标；距离零点 <1.5mm 慢触瞬间暂缓刷 I2C，确保零延迟捕捉限位 */
    if ((s_cur_menu == UI_MENU_COORD) && (s_pos_ui_dirty != 0U))
    {
        uint8_t near_touch_guard = ((s_coord_hold_dir != COORD_HOLD_NONE) &&
                                    (((s_hold_ux < -0.05f) && (s_x_homed_ok != 0U) && (s_cur_x_mm < 1.5f) && (s_cur_x_mm > -1.0f)) ||
                                     ((s_hold_uy < -0.05f) && (s_y_homed_ok != 0U) && (s_cur_y_mm < 1.5f) && (s_cur_y_mm > -1.0f)))) ? 1U : 0U;
        if ((s_coord_hold_dir == COORD_HOLD_NONE) && (s_goto.active == 0U))
        {
            s_pos_ui_dirty = 0U;
            s_ui_dirty     = 1U;
        }
        else if ((near_touch_guard == 0U) && ((now - s_last_coord_ui_tick) >= COORD_UI_REFRESH_MS))
        {
            s_pos_ui_dirty = 0U;
            s_ui_dirty     = 1U;
        }
    }

    /* 正在 50Hz 流式画图期间若无状态变更，不刷 I2C，确保轨迹插补零抖动 */
    if (s_ui_dirty == 0U)
    {
        if ((s_demo.state == DEMO_IDLE) &&
            (s_goto.active == 0U) &&
            (Homing_IsBusy() == 0U) &&
            (s_coord_hold_dir == COORD_HOLD_NONE) &&
            (OLED_IsOnline() == 0U))
        {
            OLED_Refresh(); /* 若屏幕热插拔刚接上，后台自动探测恢复显示 */
        }
        return;
    }
    s_ui_dirty           = 0U;
    s_last_coord_ui_tick = now;

    uint8_t locked = ((s_all_enabled != 0U) ||
                      (s_motors[MOTOR_1].state.enabled != 0U) ||
                      (s_motors[MOTOR_2].state.enabled != 0U)) ? 1U : 0U;

    if (s_cur_menu == UI_MENU_COORD)
    {
        OLED_DrawRow(0U, (locked != 0U) ? "1/3坐标   [锁轴]" : "1/3坐标   [松轴]", 1U);

        char row1[32];
        char row2[32];
        FormatCoordMmRow(row1, sizeof(row1), 'X', s_cur_x_mm);
        FormatCoordMmRow(row2, sizeof(row2), 'Y', s_cur_y_mm);

        OLED_DrawRow(1U, row1, 0U);
        OLED_DrawRow(2U, row2, 0U);

        if (s_goto.active != 0U)
        {
            OLED_DrawRow(3U, "定位移动.. K4停", 0U);
        }
        else if (s_coord_hold_dir != COORD_HOLD_NONE)
        {
            CoordHoldDir_t disp_dir = (s_coord_hold_dir == COORD_HOLD_VEC)
                                          ? CoordHold_NearestOctant(s_hold_ux, s_hold_uy)
                                          : s_coord_hold_dir;
            if (disp_dir == COORD_HOLD_UP)         OLED_DrawRow(3U, "上移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_DOWN)  OLED_DrawRow(3U, "下移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_LEFT)  OLED_DrawRow(3U, "左移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_RIGHT) OLED_DrawRow(3U, "右移中.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_UL)    OLED_DrawRow(3U, "左上移.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_UR)    OLED_DrawRow(3U, "右上移.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_DL)    OLED_DrawRow(3U, "左下移.. 松手停", 0U);
            else if (disp_dir == COORD_HOLD_DR)    OLED_DrawRow(3U, "右下移.. 松手停", 0U);
            else                                   OLED_DrawRow(3U, "双轴移.. 松手停", 0U);
        }
        else if (s_ui_toast != NULL)
        {
            OLED_DrawRow(3U, s_ui_toast, 0U);
        }
        else
        {
            OLED_DrawRow(3U, (s_origin_valid != 0U) ? "长按移动[已回0]" : "长按移动[未回0]", 0U);
        }
    }
    else if (s_cur_menu == UI_MENU_HOME)
    {
        OLED_DrawRow(0U, (locked != 0U) ? "2/3校准   [锁轴]" : "2/3校准   [松轴]", 1U);

        /* 保持光标始终位于 2 行可见滚动窗口内 */
        if (s_home_cursor < s_home_top_idx)
        {
            s_home_top_idx = s_home_cursor;
        }
        else if (s_home_cursor > (uint8_t)(s_home_top_idx + 1U))
        {
            s_home_top_idx = (uint8_t)(s_home_cursor - 1U);
        }

        uint8_t idx_a = s_home_top_idx;
        uint8_t idx_b = (uint8_t)((s_home_top_idx + 1U) % HOME_ITEM_COUNT);

        char row1[32];
        char row2[32];
        (void)snprintf(row1, sizeof(row1), "%c%s",
                       (s_home_cursor == idx_a) ? '>' : ' ',
                       Home_GetItemLabel(idx_a));
        (void)snprintf(row2, sizeof(row2), "%c%s",
                       (s_home_cursor == idx_b) ? '>' : ' ',
                       Home_GetItemLabel(idx_b));

        OLED_DrawRow(1U, row1, 0U);
        OLED_DrawRow(2U, row2, 0U);

        if (s_homing_state == HOMING_BOOT_WAIT)
        {
            OLED_DrawRow(3U, "上电准备.. K4停", 0U);
        }
        else if (s_homing_state == HOMING_X_FAST)
        {
            OLED_DrawRow(3U, "左移找X.. K4中止", 0U);
        }
        else if ((s_homing_state == HOMING_X_BACKOFF_START) || (s_homing_state == HOMING_X_BACKOFF_WAIT))
        {
            OLED_DrawRow(3U, "右退释X.. K4中止", 0U);
        }
        else if ((s_homing_state == HOMING_X_SLOW) || (s_homing_state == HOMING_SETTLE_X_DONE))
        {
            OLED_DrawRow(3U, "慢触X零点 K4停", 0U);
        }
        else if ((s_homing_state == HOMING_Y_FAST) || (s_homing_state == HOMING_XY_WAIT_Y))
        {
            OLED_DrawRow(3U, "前移找Y.. K4中止", 0U);
        }
        else if ((s_homing_state == HOMING_Y_BACKOFF_START) || (s_homing_state == HOMING_Y_BACKOFF_WAIT))
        {
            OLED_DrawRow(3U, "下退释Y.. K4中止", 0U);
        }
        else if ((s_homing_state == HOMING_Y_SLOW) ||
                 (s_homing_state == HOMING_SETTLE_Y_DONE) ||
                 (s_homing_state == HOMING_SETTLE_XY_DONE))
        {
            OLED_DrawRow(3U, "慢触Y零点 K4停", 0U);
        }
        else if (s_ui_toast != NULL)
        {
            OLED_DrawRow(3U, s_ui_toast, 0U);
        }
        else if (s_homing_state == HOMING_DONE)
        {
            OLED_DrawRow(3U, s_home_done_msg, 0U);
        }
        else
        {
            char row3[32];
            (void)snprintf(row3, sizeof(row3), "X:%s Y:%s K4开始",
                           (cur_lim_x != 0U) ? "撞" : "正",
                           (cur_lim_y != 0U) ? "撞" : "正");
            OLED_DrawRow(3U, row3, 0U);
        }
    }
    else /* UI_MENU_DEMO：菜单 3 多图形轨迹演示 */
    {
        OLED_DrawRow(0U, (locked != 0U) ? "3/3演示   [锁轴]" : "3/3演示   [松轴]", 1U);

        /* 保持光标始终位于 2 行可见滚动窗口内 */
        if ((uint8_t)s_demo_cursor < s_demo_top_idx)
        {
            s_demo_top_idx = (uint8_t)s_demo_cursor;
        }
        else if ((uint8_t)s_demo_cursor > (uint8_t)(s_demo_top_idx + 1U))
        {
            s_demo_top_idx = (uint8_t)((uint8_t)s_demo_cursor - 1U);
        }

        uint8_t idx_a = s_demo_top_idx;
        uint8_t idx_b = (uint8_t)((s_demo_top_idx + 1U) % (uint8_t)DEMO_SHAPE_COUNT);

        char row1[32];
        char row2[32];
        (void)snprintf(row1, sizeof(row1), "%c%s",
                       ((uint8_t)s_demo_cursor == idx_a) ? '>' : ' ',
                       s_demo_item_names[idx_a]);
        (void)snprintf(row2, sizeof(row2), "%c%s",
                       ((uint8_t)s_demo_cursor == idx_b) ? '>' : ' ',
                       s_demo_item_names[idx_b]);

        OLED_DrawRow(1U, row1, 0U);
        OLED_DrawRow(2U, row2, 0U);

        if (s_ui_toast != NULL)
        {
            OLED_DrawRow(3U, s_ui_toast, 0U);
        }
        else if ((s_demo.state == DEMO_TO_CENTER) || (s_demo.state == DEMO_CENTER_SETTLE))
        {
            OLED_DrawRow(3U, "移至中心.. K4停", 0U);
        }
        else if (s_demo.state == DEMO_RAMP_OUT)
        {
            OLED_DrawRow(3U, "平滑复位原点中.", 0U);
        }
        else if (s_demo.state != DEMO_IDLE)
        {
            OLED_DrawRow(3U, "绘制中.. K4停止", 0U);
        }
        else if ((cur_lim_x != 0U) && (s_x_homed_ok == 0U))
        {
            OLED_DrawRow(3U, "X限位触发!先右退", 0U);
        }
        else if ((cur_lim_y != 0U) && (s_y_homed_ok == 0U))
        {
            OLED_DrawRow(3U, "Y限位触发!先下退", 0U);
        }
        else
        {
            OLED_DrawRow(3U, "K2/5选择 K4启停", 0U);
        }
    }

    OLED_Refresh();
}

/* ======================== 菜单 2~3 单按事件分发 ======================== */

static void Handle_Key2_UpOrFront(void)
{
    if (s_cur_menu == UI_MENU_HOME)
    {
        if (Homing_IsBusy() != 0U)
        {
            UI_SetToast("运行中!先按K4停");
            return;
        }
        if (s_homing_state == HOMING_DONE)
        {
            s_homing_state = HOMING_IDLE;
        }
        if (s_home_cursor == 0U)
        {
            s_home_cursor  = HOME_ITEM_COUNT - 1U;
            s_home_top_idx = HOME_ITEM_COUNT - 2U;
        }
        else
        {
            s_home_cursor--;
        }
        s_ui_dirty = 1U;
    }
    else if (s_cur_menu == UI_MENU_DEMO)
    {
        if (s_demo.state != DEMO_IDLE)
        {
            UI_SetToast("运行中!先按K4停");
            return;
        }
        if (s_demo_cursor == (DemoShape_t)0)
        {
            s_demo_cursor  = (DemoShape_t)((uint8_t)DEMO_SHAPE_COUNT - 1U);
            s_demo_top_idx = (uint8_t)DEMO_SHAPE_COUNT - 2U;
        }
        else
        {
            s_demo_cursor = (DemoShape_t)((uint8_t)s_demo_cursor - 1U);
        }
        s_ui_dirty = 1U;
    }
}

static void Handle_Key5_DownOrBack(void)
{
    if (s_cur_menu == UI_MENU_HOME)
    {
        if (Homing_IsBusy() != 0U)
        {
            UI_SetToast("运行中!先按K4停");
            return;
        }
        if (s_homing_state == HOMING_DONE)
        {
            s_homing_state = HOMING_IDLE;
        }
        uint8_t next = s_home_cursor + 1U;
        if (next >= HOME_ITEM_COUNT)
        {
            s_home_cursor  = 0U;
            s_home_top_idx = 0U;
        }
        else
        {
            s_home_cursor = next;
        }
        s_ui_dirty = 1U;
    }
    else if (s_cur_menu == UI_MENU_DEMO)
    {
        if (s_demo.state != DEMO_IDLE)
        {
            UI_SetToast("运行中!先按K4停");
            return;
        }
        uint8_t next = (uint8_t)s_demo_cursor + 1U;
        if (next >= (uint8_t)DEMO_SHAPE_COUNT)
        {
            s_demo_cursor  = (DemoShape_t)0;
            s_demo_top_idx = 0U;
        }
        else
        {
            s_demo_cursor = (DemoShape_t)next;
        }
        s_ui_dirty = 1U;
    }
}

static void Home_StartMode(uint8_t mode_idx)
{
    if (mode_idx >= HOME_ITEM_COUNT)
    {
        mode_idx = 2U;
    }

    s_goto.active          = 0U;
    s_demo.state           = DEMO_IDLE;
    s_coord_hold_dir       = COORD_HOLD_NONE;
    s_rem_hold_dir         = COORD_HOLD_NONE;
    s_is_boot_homing       = 0U;
    s_cur_menu             = UI_MENU_HOME;
    s_home_cursor          = mode_idx;
    s_home_top_idx         = (mode_idx > 1U) ? 1U : 0U;
    s_homing_backoff_tries = 0U;

    if ((s_motors[MOTOR_1].state.enabled == 0U) || (s_motors[MOTOR_2].state.enabled == 0U))
    {
        Emm42_SetAllEnable(1U);
        HAL_Delay(4U);
    }

    if ((mode_idx == 0U) || (mode_idx == 2U))
    {
        /* 1.X左限位校准 或 3.XY双轴连校：若已压住 X 开关则自动先右退释放再 8RPM 慢触精校 */
        s_homing_is_xy_seq = (mode_idx == 2U) ? 1U : 0U;
        s_ui_toast         = NULL;
        s_ui_dirty         = 1U;

        if (s_limit_x_triggered != 0U)
        {
            s_homing_state   = HOMING_X_BACKOFF_START;
            s_homing_wait_ms = HAL_GetTick() + 20U;
            UI_UpdateDisplay();
        }
        else
        {
            s_homing_state = HOMING_X_FAST;
            UI_UpdateDisplay();

            (void)Emm42_MotorSetVelocity(MOTOR_1, 0U, HOMING_RPM, HOMING_ACC);
            (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
            s_motors[MOTOR_1].state.running = 1U;
            s_motors[MOTOR_2].state.running = 1U;
        }
    }
    else /* mode_idx == 1U：2.Y前限位校准 */
    {
        s_homing_is_xy_seq = 0U;
        s_ui_toast         = NULL;
        s_ui_dirty         = 1U;

        if (s_limit_y_triggered != 0U)
        {
            s_homing_state   = HOMING_Y_BACKOFF_START;
            s_homing_wait_ms = HAL_GetTick() + 20U;
            UI_UpdateDisplay();
        }
        else
        {
            s_homing_state = HOMING_Y_FAST;
            UI_UpdateDisplay();

            (void)Emm42_MotorSetVelocity(MOTOR_1, 1U, HOMING_RPM, HOMING_ACC);
            (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
            s_motors[MOTOR_1].state.running = 1U;
            s_motors[MOTOR_2].state.running = 1U;
        }
    }
    s_esp_telem_urgent = 1U;
}

static void Handle_Key4_LeftOrConfirm(void)
{
    if (s_cur_menu == UI_MENU_HOME)
    {
        if (Homing_IsBusy() != 0U)
        {
            s_is_boot_homing = 0U;
            s_homing_state   = HOMING_IDLE;
            Emm42_EmergencyStopAll();
            s_reanchor_after_estop_ms = HAL_GetTick() + ESTOP_REANCHOR_DELAY_MS;
            s_ui_toast = NULL;
            s_ui_dirty = 1U;
            s_esp_telem_urgent = 1U;
            return;
        }

        Home_StartMode(s_home_cursor);
    }
    else if (s_cur_menu == UI_MENU_DEMO)
    {
        if ((s_demo.state != DEMO_IDLE) && (s_demo.state != DEMO_RAMP_OUT))
        {
            CoreXY_DemoStop();
        }
        else if (s_demo.state == DEMO_IDLE)
        {
            CoreXY_DemoStart(s_demo_cursor);
        }
    }
}

/* ======================== 对外控制接口实现 ======================== */

static void EspLink_ArmRxIT(void)
{
    if (huart2.RxState == HAL_UART_STATE_READY)
    {
        if (HAL_UART_Receive_IT(&huart2, &s_esp_rx_byte, 1U) == HAL_OK)
        {
            s_esp_rx_rearm = 0U;
        }
        else
        {
            s_esp_rx_rearm = 1U;
        }
    }
}

void Emm42_Init(void)
{
    memset(s_motors, 0, sizeof(s_motors));
    memset(&s_demo, 0, sizeof(s_demo));

    s_motors[MOTOR_1].huart      = &huart1;
    s_motors[MOTOR_1].dir_invert = MOTOR1_DIR_INVERT;

    s_motors[MOTOR_2].huart      = &huart3;
    s_motors[MOTOR_2].dir_invert = MOTOR2_DIR_INVERT;

    s_motors[MOTOR_3].huart      = &huart5;
    s_motors[MOTOR_3].sw_tx_port = M3_UART_TX_GPIO_Port;
    s_motors[MOTOR_3].sw_tx_pin  = M3_UART_TX_Pin;
    s_motors[MOTOR_3].dir_invert = MOTOR3_DIR_INVERT;

    for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
    {
        s_motors[i].state.addr             = MOTOR_DEFAULT_ADDR;
        s_motors[i].state.protocol         = EMM42_DEFAULT_PROTOCOL;
        s_motors[i].state.enabled          = 0U;
        s_motors[i].state.running          = 0U;
        s_motors[i].state.dir              = MOTOR_DEFAULT_DIR;
        s_motors[i].state.target_rpm       = MOTOR_DEFAULT_RPM;
        s_motors[i].state.microsteps       = (uint16_t)MOTOR_MICROSTEPS;
        s_motors[i].state.pulses_per_rev   = MOTOR_PULSES_PER_REV;
        s_motors[i].state.in_position_flag = 1U;
        s_motors[i].last_acc               = MOTOR_DEFAULT_ACC;

        Motor_ArmRxIT(&s_motors[i]);
    }

    EspLink_ArmRxIT();

    /* 上电 LED_G (PA15) 快闪 2 下自检 */
    for (uint8_t k = 0U; k < 4U; k++)
    {
        HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
        HAL_Delay(60U);
    }
    HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, GPIO_PIN_RESET);

    /* 初始化按键与双轴限位开关初始电平 */
    Key_InitState(&s_key1);
    Key_InitState(&s_key2);
    Key_InitState(&s_key3);
    Key_InitState(&s_key4);
    Key_InitState(&s_key5);
    Key_InitState(&s_key6);

    if (HAL_GPIO_ReadPin(LIMIT_X_GPIO_Port, LIMIT_X_Pin) == LIMIT_TRIG_LEVEL)
    {
        s_limit_x_cnt       = LIMIT_FILTER_MAX;
        s_limit_x_triggered = 1U;
    }
    else
    {
        s_limit_x_cnt       = 0U;
        s_limit_x_triggered = 0U;
    }

    if (HAL_GPIO_ReadPin(LIMIT_Y_GPIO_Port, LIMIT_Y_Pin) == LIMIT_TRIG_LEVEL)
    {
        s_limit_y_cnt       = LIMIT_FILTER_MAX;
        s_limit_y_triggered = 1U;
    }
    else
    {
        s_limit_y_cnt       = 0U;
        s_limit_y_triggered = 0U;
    }

    s_ev_key1 = 0U;
    s_ev_key2 = 0U;
    s_ev_key3 = 0U;
    s_ev_key4 = 0U;
    s_ev_key5 = 0U;
    s_ev_key6 = 0U;

    s_all_enabled         = 0U;
    s_user_touched_enable = 1U;
    s_last_guard_tick     = HAL_GetTick();

    (void)Emm42_MotorReadConfig(MOTOR_1);
    (void)Emm42_MotorReadConfig(MOTOR_2);
    (void)Emm42_MotorReadConfig(MOTOR_3);
    HAL_Delay(15U); /* 预读三路真实细分配置 */
    Motor_ProcessRx(MOTOR_1);
    Motor_ProcessRx(MOTOR_2);
    Motor_ProcessRx(MOTOR_3);

    /* 配置上电自动执行一次 XY 双轴精校（等待驱动器完全就绪后自动触发，期间随时可按 K4/K1 中止） */
    uint32_t boot_now      = HAL_GetTick();
    s_cur_menu             = UI_MENU_HOME;
    s_home_cursor          = 2U;
    s_home_top_idx         = 1U;
    s_is_boot_homing       = 1U;
    s_homing_is_xy_seq     = 1U;
    s_homing_backoff_tries = 0U;
    s_homing_state         = HOMING_BOOT_WAIT;
    s_homing_wait_ms       = boot_now + 600U;
    s_boot_force_start_ms  = boot_now + 1400U;
    s_boot_last_probe_ms   = boot_now;
    s_boot_online_mask     = 0U;

    /* 初始化 0.96寸 I2C OLED 并显示上电校准准备状态 */
    OLED_Init();
    s_ui_dirty = 1U;
    UI_UpdateDisplay();

    __HAL_TIM_CLEAR_FLAG(&htim6, TIM_FLAG_UPDATE);
    HAL_TIM_Base_Start_IT(&htim6);
}

static void CoreXY_FinishXYZeroOrigin(void)
{
    /* 双轴二段慢触精校停在左上角：将两电机磁编码器硬件零点与软件正交坐标同步锚定为 (0.0, 0.0)，完成后默认返回菜单1 */
    uint8_t was_boot = s_is_boot_homing;

    s_cur_x_mm = 0.0f;
    s_cur_y_mm = 0.0f;
    CoreXY_SyncZeroAnchorHere();
    HAL_Delay(4U);

    s_last_disp_x_mm10   = 0;
    s_last_disp_y_mm10   = 0;
    s_origin_valid       = 1U;
    s_is_boot_homing     = 0U;
    s_homing_state       = HOMING_IDLE;
    s_cur_menu           = UI_MENU_COORD;
    s_coord_wait_release = 1U;
    UI_SetToast((was_boot != 0U) ? "自动校准完!已置0" : "校准完成!已置00");
}

static void CoordHold_DirToUnitVec(CoordHoldDir_t dir, float *out_ux, float *out_uy)
{
    const float diag = 0.70710678f;
    switch (dir)
    {
    case COORD_HOLD_UP:
        *out_ux =  0.0f; *out_uy = -1.0f;
        break;
    case COORD_HOLD_DOWN:
        *out_ux =  0.0f; *out_uy =  1.0f;
        break;
    case COORD_HOLD_LEFT:
        *out_ux = -1.0f; *out_uy =  0.0f;
        break;
    case COORD_HOLD_RIGHT:
        *out_ux =  1.0f; *out_uy =  0.0f;
        break;
    case COORD_HOLD_UL:
        *out_ux = -diag; *out_uy = -diag;
        break;
    case COORD_HOLD_UR:
        *out_ux =  diag; *out_uy = -diag;
        break;
    case COORD_HOLD_DL:
        *out_ux = -diag; *out_uy =  diag;
        break;
    case COORD_HOLD_DR:
        *out_ux =  diag; *out_uy =  diag;
        break;
    case COORD_HOLD_VEC:
        *out_ux = s_rem_hold_ux;
        *out_uy = s_rem_hold_uy;
        break;
    default:
        *out_ux = 0.0f; *out_uy = 0.0f;
        break;
    }
}

static uint8_t CoordHold_StepOnce(uint32_t dt_ms)
{
    uint16_t base_rpm = (s_rem_hold_dir != COORD_HOLD_NONE) ? s_rem_hold_rpm : COORD_HOLD_RPM;
    if (base_rpm < 8U) base_rpm = 8U;
    if (base_rpm > CIRCLE_MAX_RPM) base_rpm = CIRCLE_MAX_RPM;
    uint16_t cur_rpm = base_rpm;

    /* 靠近已标定零点前 6.0mm 内自动线性平滑降速至与校准慢触完全一致的 8 RPM (5.33 mm/s)，支持单轴与任意斜向接近 */
    if ((s_hold_ux < -0.05f) && (s_x_homed_ok != 0U) && (s_cur_x_mm < COORD_SLOW_ZONE_MM))
    {
        uint16_t lim_rpm = cur_rpm;
        if (s_cur_x_mm <= 0.8f)
        {
            lim_rpm = HOMING_SLOW_RPM;
        }
        else if (base_rpm > HOMING_SLOW_RPM)
        {
            float ratio = (s_cur_x_mm - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm = (uint16_t)((float)HOMING_SLOW_RPM + ratio * (float)(base_rpm - HOMING_SLOW_RPM) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }
    if ((s_hold_uy < -0.05f) && (s_y_homed_ok != 0U) && (s_cur_y_mm < COORD_SLOW_ZONE_MM))
    {
        uint16_t lim_rpm = cur_rpm;
        if (s_cur_y_mm <= 0.8f)
        {
            lim_rpm = HOMING_SLOW_RPM;
        }
        else if (base_rpm > HOMING_SLOW_RPM)
        {
            float ratio = (s_cur_y_mm - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm = (uint16_t)((float)HOMING_SLOW_RPM + ratio * (float)(base_rpm - HOMING_SLOW_RPM) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if ((s_hold_ux > 0.05f) && ((COREXY_MAX_X_MM - s_cur_x_mm) < COORD_SLOW_ZONE_MM))
    {
        float rem = COREXY_MAX_X_MM - s_cur_x_mm;
        uint16_t lim_rpm = cur_rpm;
        if (rem <= 0.8f)
        {
            lim_rpm = 10U;
        }
        else if (base_rpm > 10U)
        {
            float ratio = (rem - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm = (uint16_t)(10.0f + ratio * (float)(base_rpm - 10U) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }
    if ((s_hold_uy > 0.05f) && ((COREXY_MAX_Y_MM - s_cur_y_mm) < COORD_SLOW_ZONE_MM))
    {
        float rem = COREXY_MAX_Y_MM - s_cur_y_mm;
        uint16_t lim_rpm = cur_rpm;
        if (rem <= 0.8f)
        {
            lim_rpm = 10U;
        }
        else if (base_rpm > 10U)
        {
            float ratio = (rem - 0.8f) / (COORD_SLOW_ZONE_MM - 0.8f);
            lim_rpm = (uint16_t)(10.0f + ratio * (float)(base_rpm - 10U) + 0.5f);
        }
        if (lim_rpm < cur_rpm) cur_rpm = lim_rpm;
    }
#endif
    s_rt_rpm = cur_rpm;

    float step_mm = ((float)cur_rpm * COREXY_BELT_MM_PER_REV * (float)dt_ms) / 60000.0f;
    float dx_mm   = step_mm * s_hold_ux;
    float dy_mm   = step_mm * s_hold_uy;

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    uint8_t clamp_x = 0U;
    uint8_t clamp_y = 0U;
    if (dx_mm > 0.0f)
    {
        float rem_x = COREXY_MAX_X_MM - s_cur_x_mm;
        if (rem_x <= 0.005f)
        {
            s_cur_x_mm = COREXY_MAX_X_MM;
            dx_mm      = 0.0f;
            clamp_x    = 1U;
        }
        else if (dx_mm > rem_x)
        {
            dx_mm = rem_x;
        }
    }
    if (dy_mm > 0.0f)
    {
        float rem_y = COREXY_MAX_Y_MM - s_cur_y_mm;
        if (rem_y != rem_y || rem_y <= 0.005f)
        {
            s_cur_y_mm = COREXY_MAX_Y_MM;
            dy_mm      = 0.0f;
            clamp_y    = 1U;
        }
        else if (dy_mm > rem_y)
        {
            dy_mm = rem_y;
        }
    }

    if ((fabsf(dx_mm) <= 0.0005f) && (fabsf(dy_mm) <= 0.0005f))
    {
        s_coord_hold_dir     = COORD_HOLD_NONE;
        s_rem_hold_dir       = COORD_HOLD_NONE;
        s_hold_ux            = 0.0f;
        s_hold_uy            = 0.0f;
        s_hold_last_dt_ms    = 0U;
        s_hold_last_dx_mm    = 0.0f;
        s_hold_last_dy_mm    = 0.0f;
        s_rt_rpm             = 0U;
        s_coord_wait_release = 1U;
        CoreXY_NotifyCoordChanged();
        if ((clamp_x != 0U) && (clamp_y != 0U))
        {
            UI_SetToast("已到右下上限!停");
        }
        else if (clamp_x != 0U)
        {
            UI_SetToast("已到右上限!停");
        }
        else if (clamp_y != 0U)
        {
            UI_SetToast("已到下上限!停");
        }
        return 0U;
    }
#endif

    float prev_x_mm = s_cur_x_mm;
    float prev_y_mm = s_cur_y_mm;

    s_cur_x_mm += dx_mm;
    s_cur_y_mm += dy_mm;

    /* 按 CoreXY 双轴合成行程 max(|dx-dy|, |dx+dy|) 计算主导电机转速，从动电机由 CoreXY_MoveToAbsCurrentMM 按脉冲增量比精确缩放，确保 360° 任意角度直线轨迹与恒定线速度 */
    float max_m_mm = fabsf(dx_mm - dy_mm);
    float m2_mm    = fabsf(dx_mm + dy_mm);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    float req_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
    uint16_t cmd_rpm = (uint16_t)(req_rpm_f + 2.0f);
    if (cmd_rpm < 8U)   cmd_rpm = 8U;
    if (cmd_rpm > 260U) cmd_rpm = 260U;

    if (CoreXY_MoveToAbsCurrentMM(cmd_rpm, 0U, 0U) == HAL_OK)
    {
        s_hold_sent_any_step = 1U;
        s_hold_last_dt_ms    = dt_ms;
        s_hold_last_dx_mm    = dx_mm;
        s_hold_last_dy_mm    = dy_mm;
        CoreXY_NotifyCoordChanged();
        return 1U;
    }

    s_cur_x_mm = prev_x_mm;
    s_cur_y_mm = prev_y_mm;
    return 0U;
}

static void CoordHold_Update(uint32_t now)
{
    uint8_t k_up    = (s_key2.stable_pressed != 0U) ? 1U : 0U;
    uint8_t k_down  = (s_key5.stable_pressed != 0U) ? 1U : 0U;
    uint8_t k_left  = (s_key4.stable_pressed != 0U) ? 1U : 0U;
    uint8_t k_right = (s_key6.stable_pressed != 0U) ? 1U : 0U;
    uint8_t k_count = (uint8_t)(k_up + k_down + k_left + k_right);

    /* 若正在执行上位机快捷定位 GOTO，按硬件 K4 可立即中止定位 */
    if (s_goto.active != 0U)
    {
        if (s_ev_key4 != 0U)
        {
            s_ev_key4            = 0U;
            s_goto.active        = 0U;
            s_coord_wait_release = 1U;
            s_ui_dirty           = 1U;
            s_esp_telem_urgent   = 1U;
        }
        s_ev_key2 = 0U;
        s_ev_key5 = 0U;
        s_ev_key6 = 0U;
        return;
    }

    /* 上位机远程按住看门狗超时自动松手防飞车 */
    if ((s_rem_hold_dir != COORD_HOLD_NONE) && ((int32_t)(now - s_rem_hold_expire_ms) >= 0))
    {
        s_rem_hold_dir = COORD_HOLD_NONE;
    }

    /* 菜单 1 使用长按电平驱动，清掉单按边沿标志 */
    if ((s_ev_key2 | s_ev_key4 | s_ev_key5 | s_ev_key6) != 0U)
    {
        s_user_touched_enable = 1U;
        s_ev_key2 = 0U;
        s_ev_key4 = 0U;
        s_ev_key5 = 0U;
        s_ev_key6 = 0U;
    }

    /* 解析期望方向（支持实体双键斜向组合，或上位机八向及手柄 360° 任意角度向量） */
    CoordHoldDir_t want     = COORD_HOLD_NONE;
    uint8_t        bad_keys = 0U;

    if (k_count > 0U)
    {
        if (((k_up != 0U) && (k_down != 0U)) || ((k_left != 0U) && (k_right != 0U)))
        {
            bad_keys = 1U;
        }
        else if ((k_up != 0U) && (k_left != 0U))
        {
            want = COORD_HOLD_UL;
        }
        else if ((k_up != 0U) && (k_right != 0U))
        {
            want = COORD_HOLD_UR;
        }
        else if ((k_down != 0U) && (k_left != 0U))
        {
            want = COORD_HOLD_DL;
        }
        else if ((k_down != 0U) && (k_right != 0U))
        {
            want = COORD_HOLD_DR;
        }
        else if (k_up != 0U)
        {
            want = COORD_HOLD_UP;
        }
        else if (k_down != 0U)
        {
            want = COORD_HOLD_DOWN;
        }
        else if (k_left != 0U)
        {
            want = COORD_HOLD_LEFT;
        }
        else if (k_right != 0U)
        {
            want = COORD_HOLD_RIGHT;
        }
    }
    else if (s_rem_hold_dir != COORD_HOLD_NONE)
    {
        want = s_rem_hold_dir;
    }

    float want_ux = 0.0f;
    float want_uy = 0.0f;
    CoordHold_DirToUnitVec(want, &want_ux, &want_uy);

    if (s_coord_hold_dir != COORD_HOLD_NONE)
    {
        /* 运动中硬限位极速保护：只要含 -X 或 -Y 分量且触碰对应限位，立即急停锁存真实坐标 */
        uint8_t hit_x = ((s_hold_ux < -0.05f) && (s_limit_x_triggered != 0U)) ? 1U : 0U;
        uint8_t hit_y = ((s_hold_uy < -0.05f) && (s_limit_y_triggered != 0U)) ? 1U : 0U;
        if ((hit_x != 0U) || (hit_y != 0U))
        {
            Emm42_EmergencyStopAll();
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
            s_coord_hold_dir          = COORD_HOLD_NONE;
            s_rem_hold_dir            = COORD_HOLD_NONE;
            s_hold_ux                 = 0.0f;
            s_hold_uy                 = 0.0f;
            s_coord_wait_release      = 1U;
            s_pos_ui_dirty            = 0U;
            s_esp_telem_urgent        = 1U;
            UI_SetToast("碰限位!已急停");
            return;
        }

        if (want == COORD_HOLD_NONE)
        {
            /* 若极短点按 (<10ms) 尚未发出首步，则补齐 1 个微步片方便用户 0.1mm 级微调 */
            if ((s_hold_sent_any_step == 0U) && (bad_keys == 0U))
            {
                (void)CoordHold_StepOnce(COORD_HOLD_DT_MS);
            }

            /* 松手停止推进目标：磁编码器硬件绝对闭环精确收敛至当前脉冲，多按百次亦零丢步 */
            s_coord_hold_dir  = COORD_HOLD_NONE;
            s_hold_ux         = 0.0f;
            s_hold_uy         = 0.0f;
            s_hold_last_dt_ms = 0U;
            s_hold_last_dx_mm = 0.0f;
            s_hold_last_dy_mm = 0.0f;
            s_rt_rpm          = 0U;
            if (bad_keys != 0U)
            {
                s_coord_wait_release = 1U;
            }
            s_pos_ui_dirty     = 0U;
            s_ui_dirty         = 1U;
            s_esp_telem_urgent = 1U;
            return;
        }

        /* 支持摇杆 360° 无极旋转或组合键在不回中的情况下直接丝滑切换方向 */
        if ((want != s_coord_hold_dir) ||
            (fabsf(want_ux - s_hold_ux) > 0.01f) ||
            (fabsf(want_uy - s_hold_uy) > 0.01f))
        {
            if ((want_ux < -0.05f) && (s_limit_x_triggered != 0U))
            {
                s_coord_hold_dir     = COORD_HOLD_NONE;
                s_rem_hold_dir       = COORD_HOLD_NONE;
                s_hold_ux            = 0.0f;
                s_hold_uy            = 0.0f;
                s_hold_last_dt_ms    = 0U;
                s_hold_last_dx_mm    = 0.0f;
                s_hold_last_dy_mm    = 0.0f;
                s_rt_rpm             = 0U;
                s_coord_wait_release = 1U;
                s_esp_telem_urgent   = 1U;
                UI_SetToast("左限位!禁继续左");
                return;
            }
            if ((want_uy < -0.05f) && (s_limit_y_triggered != 0U))
            {
                s_coord_hold_dir     = COORD_HOLD_NONE;
                s_rem_hold_dir       = COORD_HOLD_NONE;
                s_hold_ux            = 0.0f;
                s_hold_uy            = 0.0f;
                s_hold_last_dt_ms    = 0U;
                s_hold_last_dx_mm    = 0.0f;
                s_hold_last_dy_mm    = 0.0f;
                s_rt_rpm             = 0U;
                s_coord_wait_release = 1U;
                s_esp_telem_urgent   = 1U;
                UI_SetToast("前限位!禁继续上");
                return;
            }

            CoordHoldDir_t prev_oct = CoordHold_NearestOctant(s_hold_ux, s_hold_uy);
            CoordHoldDir_t new_oct  = CoordHold_NearestOctant(want_ux, want_uy);
            s_coord_hold_dir = want;
            s_hold_ux        = want_ux;
            s_hold_uy        = want_uy;
            if ((want != COORD_HOLD_VEC) || (new_oct != prev_oct))
            {
                s_ui_dirty         = 1U;
                s_esp_telem_urgent = 1U;
            }
        }

        uint32_t dt_ms = now - s_hold_last_step_tick;
        if (dt_ms < COORD_HOLD_DT_MS)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
        s_hold_last_step_tick = now;

        (void)CoordHold_StepOnce(dt_ms);
        return;
    }

    /* 当前未移动：检测按键或摇杆启动 */
    if ((want == COORD_HOLD_NONE) && (bad_keys == 0U))
    {
        s_coord_wait_release = 0U;
        return;
    }

    if ((s_coord_wait_release != 0U) || (bad_keys != 0U))
    {
        s_coord_wait_release = 1U;
        return;
    }

    if ((want_ux < -0.05f) && (s_limit_x_triggered != 0U))
    {
        s_rem_hold_dir       = COORD_HOLD_NONE;
        s_coord_wait_release = 1U;
        UI_SetToast("左限位!禁继续左");
        return;
    }
    if ((want_uy < -0.05f) && (s_limit_y_triggered != 0U))
    {
        s_rem_hold_dir       = COORD_HOLD_NONE;
        s_coord_wait_release = 1U;
        UI_SetToast("前限位!禁继续上");
        return;
    }

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    {
        uint8_t x_blocked  = ((want_ux > 0.05f) && (s_cur_x_mm >= (COREXY_MAX_X_MM - 0.005f))) ? 1U : 0U;
        uint8_t y_blocked  = ((want_uy > 0.05f) && (s_cur_y_mm >= (COREXY_MAX_Y_MM - 0.005f))) ? 1U : 0U;
        uint8_t x_can_move = ((fabsf(want_ux) > 0.05f) && (x_blocked == 0U)) ? 1U : 0U;
        uint8_t y_can_move = ((fabsf(want_uy) > 0.05f) && (y_blocked == 0U)) ? 1U : 0U;
        if ((x_can_move == 0U) && (y_can_move == 0U))
        {
            s_rem_hold_dir       = COORD_HOLD_NONE;
            s_coord_wait_release = 1U;
            if ((x_blocked != 0U) && (y_blocked != 0U))
            {
                UI_SetToast("已到右下上限!停");
            }
            else if (x_blocked != 0U)
            {
                UI_SetToast("已到右上限!停");
            }
            else
            {
                UI_SetToast("已到下上限!停");
            }
            return;
        }
    }
#endif

    s_user_touched_enable = 1U;
    CoreXY_EnsureEnabledAndAnchored();

    s_coord_hold_dir      = want;
    s_hold_ux             = want_ux;
    s_hold_uy             = want_uy;
    s_hold_sent_any_step  = 0U;
    s_hold_last_dt_ms     = 0U;
    s_hold_last_dx_mm     = 0.0f;
    s_hold_last_dy_mm     = 0.0f;
    s_hold_last_step_tick = HAL_GetTick();
    s_ui_toast            = NULL;
    s_ui_dirty            = 1U;
    s_esp_telem_urgent    = 1U;
}

/* ======================== 电机 3（Z 轴丝杆）100Hz 0xFD 绝对角度环控制 ======================== */

static void ZHold_EnsureEnabledAndAnchored(void)
{
    if (s_motors[MOTOR_3].state.enabled == 0U)
    {
        ZHold_SyncZeroAnchorHere();
        HAL_Delay(2U);
        uint8_t cmd[6] = {
            s_motors[MOTOR_3].state.addr,
            CMD_ENABLE_CTRL,
            0xABU,
            0x01U,
            0x00U,
            MOTOR_CHECKSUM_FIXED
        };
        s_motors[MOTOR_3].last_action = ACT_ENABLE;
        if (Motor_SendRaw(&s_motors[MOTOR_3], cmd, sizeof(cmd)) == HAL_OK)
        {
            s_motors[MOTOR_3].state.enabled = 1U;
        }
        HAL_Delay(3U);
    }
}

static uint8_t ZHold_StepOnce(uint32_t dt_ms)
{
    if (s_z_hold_dir == Z_HOLD_NONE)
    {
        return 0U;
    }

    uint16_t z_rpm = s_z_rem_rpm;
    if (z_rpm < 8U) z_rpm = 8U;
    if (z_rpm > Z_HOLD_MAX_RPM) z_rpm = Z_HOLD_MAX_RPM;

    float sign       = (s_z_hold_dir == Z_HOLD_UP) ? 1.0f : -1.0f;
    float d_turns    = sign * (((float)z_rpm * (float)dt_ms) / 60000.0f);
    float prev_turns = s_z_cur_turns;
    s_z_cur_turns   += d_turns;

    uint32_t ppr3 = (s_motors[MOTOR_3].state.pulses_per_rev > 0UL)
                        ? s_motors[MOTOR_3].state.pulses_per_rev
                        : MOTOR_PULSES_PER_REV;

    float rel_turns = s_z_cur_turns - s_z_anchor_turns;
    if (fabsf(rel_turns) > 50000.0f)
    {
        /* 极长连续单向旋转保护：超过 5万圈自动重锚定防 32 位脉冲溢出 */
        ZHold_SyncZeroAnchorHere();
        s_z_cur_turns = prev_turns + d_turns;
        rel_turns     = d_turns;
    }

    int32_t target_p3 = RoundToInt32(rel_turns * (float)ppr3);
    int32_t dp3       = target_p3 - s_z_last_cmd_abs_p;
    if (dp3 == 0)
    {
        return 1U;
    }

    uint8_t  dir3 = (target_p3 > 0) ? 1U : 0U;
    uint32_t mag3 = (target_p3 >= 0) ? (uint32_t)target_p3 : (uint32_t)(-target_p3);

    uint16_t cmd_rpm = (uint16_t)(((float)z_rpm * 1.12f) + 2.0f);
    if (cmd_rpm < 8U)   cmd_rpm = 8U;
    if (cmd_rpm > 350U) cmd_rpm = 350U;

    if (Emm42_MotorMovePulses(MOTOR_3, dir3, cmd_rpm, 0U, mag3, 1U) == HAL_OK)
    {
        s_z_last_cmd_abs_p = target_p3;
        s_z_sent_any_step  = 1U;
        s_z_last_dt_ms     = dt_ms;
        s_z_last_dturns    = d_turns;
        return 1U;
    }

    s_z_cur_turns = prev_turns;
    return 0U;
}

static void ZHold_Update(uint32_t now)
{
    if ((s_z_rem_dir != Z_HOLD_NONE) && ((int32_t)(now - s_z_rem_expire_ms) >= 0))
    {
        s_z_rem_dir = Z_HOLD_NONE;
    }

    ZHoldDir_t want = s_z_rem_dir;

    if (s_z_hold_dir != Z_HOLD_NONE)
    {
        if (want == Z_HOLD_NONE)
        {
            if (s_z_sent_any_step == 0U)
            {
                (void)ZHold_StepOnce(COORD_HOLD_DT_MS);
            }
            s_z_hold_dir       = Z_HOLD_NONE;
            s_z_last_dt_ms     = 0U;
            s_z_last_dturns    = 0.0f;
            s_esp_telem_urgent = 1U;
            return;
        }

        if (want != s_z_hold_dir)
        {
            s_z_hold_dir       = want;
            s_esp_telem_urgent = 1U;
        }

        uint32_t dt_ms = now - s_z_last_step_tick;
        if (dt_ms < COORD_HOLD_DT_MS)
        {
            return;
        }
        if (dt_ms > 35U)
        {
            dt_ms = COORD_HOLD_DT_MS;
        }
        s_z_last_step_tick = now;

        (void)ZHold_StepOnce(dt_ms);
        return;
    }

    if (want == Z_HOLD_NONE)
    {
        return;
    }

    s_user_touched_enable = 1U;
    ZHold_EnsureEnabledAndAnchored();

    s_z_hold_dir       = want;
    s_z_sent_any_step  = 0U;
    s_z_last_dt_ms     = 0U;
    s_z_last_dturns    = 0.0f;
    s_z_last_step_tick = HAL_GetTick();
    s_esp_telem_urgent = 1U;
}

/* ======================== 快捷定点移动 (GOTO) 与 ESP32-B 双向协议引擎 ======================== */

static uint8_t EspLink_CalcXor(const char *str, size_t len)
{
    uint8_t cs = 0U;
    for (size_t i = 0U; i < len; i++)
    {
        cs ^= (uint8_t)str[i];
    }
    return cs;
}

static void FormatFixed1(char *buf, size_t sz, float val)
{
    int32_t v10 = RoundToInt32(val * 10.0f);
    if (v10 < 0)
    {
        int32_t a = -v10;
        (void)snprintf(buf, sz, "-%ld.%ld", (long)(a / 10), (long)(a % 10));
    }
    else
    {
        (void)snprintf(buf, sz, "%ld.%ld", (long)(v10 / 10), (long)(v10 % 10));
    }
}

static float ParseFloatSimple(const char *s, const char **end_ptr)
{
    while ((*s == ' ') || (*s == '\t')) s++;
    float sign = 1.0f;
    if (*s == '-') { sign = -1.0f; s++; }
    else if (*s == '+') { s++; }

    int32_t int_part = 0;
    while ((*s >= '0') && (*s <= '9'))
    {
        int_part = int_part * 10 + (int32_t)(*s - '0');
        s++;
    }

    float frac_part = 0.0f;
    float div       = 10.0f;
    if (*s == '.')
    {
        s++;
        while ((*s >= '0') && (*s <= '9'))
        {
            frac_part += (float)(*s - '0') / div;
            div *= 10.0f;
            s++;
        }
    }

    if (end_ptr != NULL) *end_ptr = s;
    return sign * ((float)int_part + frac_part);
}

HAL_StatusTypeDef CoreXY_StartGotoMM(float target_x_mm, float target_y_mm, uint16_t max_rpm)
{
    if ((Homing_IsBusy() != 0U) || (s_demo.state != DEMO_IDLE))
    {
        UI_SetToast("运行中!先按K4停");
        return HAL_ERROR;
    }

    if (s_x_homed_ok != 0U && target_x_mm < 0.0f) target_x_mm = 0.0f;
    if (s_y_homed_ok != 0U && target_y_mm < 0.0f) target_y_mm = 0.0f;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (target_x_mm > COREXY_MAX_X_MM) target_x_mm = COREXY_MAX_X_MM;
    if (target_y_mm > COREXY_MAX_Y_MM) target_y_mm = COREXY_MAX_Y_MM;
#endif

    float dx = target_x_mm - s_cur_x_mm;
    float dy = target_y_mm - s_cur_y_mm;

    if ((dx < -0.05f) && (s_limit_x_triggered != 0U))
    {
        UI_SetToast("左限位!禁继续左");
        return HAL_ERROR;
    }
    if ((dy < -0.05f) && (s_limit_y_triggered != 0U))
    {
        UI_SetToast("前限位!禁继续上");
        return HAL_ERROR;
    }

    float dist_mm = sqrtf(dx * dx + dy * dy);
    if (dist_mm < 0.08f)
    {
        return HAL_OK;
    }

    if (max_rpm < 8U) max_rpm = 8U;
    if (max_rpm > CIRCLE_MAX_RPM) max_rpm = CIRCLE_MAX_RPM;

    s_user_touched_enable = 1U;
    if (s_coord_hold_dir != COORD_HOLD_NONE)
    {
        Emm42_EmergencyStopAll();
    }
    s_coord_hold_dir      = COORD_HOLD_NONE;
    s_rem_hold_dir        = COORD_HOLD_NONE;
    s_cur_menu            = UI_MENU_COORD;
    CoreXY_EnsureEnabledAndAnchored();

    /* 余弦 S 曲线峰值速度为平均速度的 pi/2 ≈ 1.57 倍，据此换算平滑总时长 */
    float avg_mms = (((float)max_rpm * COREXY_BELT_MM_PER_REV) / 60.0f) * 0.64f;
    if (avg_mms < 4.0f) avg_mms = 4.0f;
    uint32_t move_ms = (uint32_t)((dist_mm / avg_mms) * 1000.0f) + 180U;
    if (move_ms < 260U) move_ms = 260U;
    if (move_ms > 8000U) move_ms = 8000U;

    s_goto.start_x_mm      = s_cur_x_mm;
    s_goto.start_y_mm      = s_cur_y_mm;
    s_goto.step_prev_x_mm  = s_cur_x_mm;
    s_goto.step_prev_y_mm  = s_cur_y_mm;
    s_goto.target_x_mm     = target_x_mm;
    s_goto.target_y_mm     = target_y_mm;
    s_goto.move_ms         = move_ms;
    s_goto.max_rpm         = max_rpm;
    s_goto.elapsed_ms      = 0U;
    s_goto.last_step_dt_ms = 0U;
    s_goto.last_step_tick  = HAL_GetTick();
    s_goto.active          = 1U;
    s_ui_toast            = NULL;
    s_ui_dirty            = 1U;
    s_esp_telem_urgent    = 1U;
    return HAL_OK;
}

void CoreXY_StopGoto(void)
{
    if (s_goto.active != 0U)
    {
        s_goto.active      = 0U;
        s_rt_rpm           = 0U;
        s_ui_dirty         = 1U;
        s_esp_telem_urgent = 1U;
    }
}

uint8_t CoreXY_IsGotoActive(void)
{
    return s_goto.active;
}

static void Goto_Update(uint32_t now)
{
    if (s_goto.active == 0U)
    {
        return;
    }

    /* 单向硬限位保护：仅当向负方向(-X/-Y)运动触碰对应限位时停机；允许从 (0,0) 向正方向驶离 */
    float total_dx = s_goto.target_x_mm - s_goto.start_x_mm;
    float total_dy = s_goto.target_y_mm - s_goto.start_y_mm;
    uint8_t hit_x  = ((total_dx < -0.05f) && (s_limit_x_triggered != 0U)) ? 1U : 0U;
    uint8_t hit_y  = ((total_dy < -0.05f) && (s_limit_y_triggered != 0U)) ? 1U : 0U;

    if ((hit_x != 0U) || (hit_y != 0U))
    {
        Emm42_EmergencyStopAll();
        s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
        s_goto.active             = 0U;
        s_rt_rpm                  = 0U;
        s_esp_telem_urgent        = 1U;
        /* 若目标本就是回零点 (0,0) 且已在距零点 <1.8mm 处轻触微动开关，视为正常到零 */
        if ((s_goto.target_x_mm <= 0.2f) && (s_goto.target_y_mm <= 0.2f) &&
            (s_cur_x_mm < 1.8f) && (s_cur_y_mm < 1.8f))
        {
            s_ui_dirty = 1U;
        }
        else
        {
            UI_SetToast("碰限位!已急停");
        }
        return;
    }

    uint32_t dt_ms = now - s_goto.last_step_tick;
    if (dt_ms < CIRCLE_STEP_DT_MS)
    {
        return;
    }
    if (dt_ms > 80U)
    {
        dt_ms = CIRCLE_STEP_DT_MS;
    }
    s_goto.last_step_tick = now;
    s_goto.elapsed_ms    += dt_ms;

    float prev_x = s_cur_x_mm;
    float prev_y = s_cur_y_mm;

    if (s_goto.elapsed_ms >= s_goto.move_ms)
    {
        s_cur_x_mm             = s_goto.target_x_mm;
        s_cur_y_mm             = s_goto.target_y_mm;
        s_goto.last_step_dt_ms = 0U;
        (void)CoreXY_MoveToAbsCurrentMM(30U, 0U, 1U);
        CoreXY_NotifyCoordChanged();
        s_goto.active      = 0U;
        s_rt_rpm           = 0U;
        s_pos_ui_dirty     = 0U;
        s_ui_dirty         = 1U;
        s_esp_telem_urgent = 1U;
        return;
    }

    float u  = (float)s_goto.elapsed_ms / (float)s_goto.move_ms;
    float mu = 0.5f * (1.0f - cosf(MATH_PI_F * u));
    s_goto.step_prev_x_mm  = prev_x;
    s_goto.step_prev_y_mm  = prev_y;
    s_goto.last_step_dt_ms = dt_ms;
    s_cur_x_mm = s_goto.start_x_mm + total_dx * mu;
    s_cur_y_mm = s_goto.start_y_mm + total_dy * mu;

    float step_dx  = s_cur_x_mm - prev_x;
    float step_dy  = s_cur_y_mm - prev_y;
    float max_m_mm = fabsf(step_dx - step_dy);
    float m2_mm    = fabsf(step_dx + step_dy);
    if (m2_mm > max_m_mm) max_m_mm = m2_mm;

    float seg_rpm_f  = ((max_m_mm / COREXY_BELT_MM_PER_REV) * 60000.0f * 1.12f) / (float)dt_ms;
    uint16_t seg_rpm = (uint16_t)(seg_rpm_f + 2.0f);
    if (seg_rpm < 6U) seg_rpm = 6U;
    if (seg_rpm > CIRCLE_MAX_RPM) seg_rpm = CIRCLE_MAX_RPM;
    s_rt_rpm = seg_rpm;

    (void)CoreXY_MoveToAbsCurrentMM(seg_rpm, 0U, 0U);
    CoreXY_NotifyCoordChanged();
}

static void EspLink_HandleCommand(char *raw_line, uint32_t now)
{
    while ((*raw_line != '\0') && isspace((unsigned char)*raw_line)) raw_line++;
    size_t len = strlen(raw_line);
    while ((len > 0U) && isspace((unsigned char)raw_line[len - 1U])) raw_line[--len] = '\0';
    if (len == 0U) return;

    /* 若带 $...*CS 帧头与异或校验和则严格校验，同时兼容裸 CMD,... 串口调试 */
    char *body = raw_line;
    if (body[0] == '$')
    {
        body++;
        char *star = strrchr(body, '*');
        if (star != NULL)
        {
            *star = '\0';
            uint8_t calc_cs = EspLink_CalcXor(body, strlen(body));
            uint8_t recv_cs = (uint8_t)strtoul(star + 1, NULL, 16);
            if (calc_cs != recv_cs)
            {
                return;
            }
        }
    }

    if (strncmp(body, "CMD,", 4) == 0)
    {
        body += 4;
    }

    char upper[ESP_LINE_MAX_LEN];
    size_t blen = strlen(body);
    if (blen >= sizeof(upper)) blen = sizeof(upper) - 1U;
    for (size_t i = 0U; i < blen; i++)
    {
        upper[i] = (char)toupper((unsigned char)body[i]);
    }
    upper[blen] = '\0';

    s_user_touched_enable = 1U;
    s_esp_telem_urgent    = 1U;

    if (strcmp(upper, "ESTOP") == 0)
    {
        uint8_t was_homing = Homing_IsBusy();
        CoreXY_LatchAbortPosition(now);
        s_is_boot_homing = 0U;
        s_homing_state   = HOMING_IDLE;
        s_coord_hold_dir = COORD_HOLD_NONE;
        s_rem_hold_dir   = COORD_HOLD_NONE;
        s_z_hold_dir     = Z_HOLD_NONE;
        s_z_rem_dir      = Z_HOLD_NONE;
        s_rt_rpm         = 0U;
        Emm42_EmergencyStopAll();
        (void)Emm42_MotorEmergencyStop(MOTOR_3);
        /* 已校准状态下坚决保留电机硬件磁编码器的真实(0,0)原点，不调用清零指令，确保回零零误差！ */
        if ((was_homing != 0U) || ((s_x_homed_ok == 0U) && (s_y_homed_ok == 0U)))
        {
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
        }
        else
        {
            s_reanchor_after_estop_ms = 0U;
        }
        s_pos_ui_dirty = 0U;
        s_ui_dirty     = 1U;
        UI_SetToast("上位机急停!");
        return;
    }

    if (strncmp(upper, "EN=", 3) == 0)
    {
        const char *val = upper + 3;
        s_goto.active    = 0U;
        s_rem_hold_dir   = COORD_HOLD_NONE;
        s_z_rem_dir      = Z_HOLD_NONE;
        if (strcmp(val, "1") == 0 || strcmp(val, "ON") == 0)
        {
            Emm42_SetAllEnable(1U);
        }
        else if (strcmp(val, "0") == 0 || strcmp(val, "OFF") == 0)
        {
            Emm42_SetAllEnable(0U);
        }
        else
        {
            Emm42_ToggleAllEnable();
        }
        return;
    }

    if (strncmp(upper, "HOLD=", 5) == 0)
    {
        const char *p = upper + 5;
        if (strncmp(p, "STOP", 4) == 0 || *p == '0')
        {
            s_rem_hold_dir = COORD_HOLD_NONE;
            return;
        }

        if ((Homing_IsBusy() != 0U) || (s_demo.state != DEMO_IDLE) || (s_goto.active != 0U))
        {
            return;
        }

        CoordHoldDir_t d = COORD_HOLD_NONE;
        const char *rpm_sep = strchr(p, ',');
        float parsed_ux = s_rem_hold_ux;
        float parsed_uy = s_rem_hold_uy;

        if ((p[0] == 'V') && (p[1] == ','))
        {
            const char *next1 = NULL;
            float ux = ParseFloatSimple(p + 2, &next1);
            if ((next1 != NULL) && (*next1 == ','))
            {
                const char *next2 = NULL;
                float uy = ParseFloatSimple(next1 + 1, &next2);
                rpm_sep = ((next2 != NULL) && (*next2 == ',')) ? next2 : NULL;
                float len = sqrtf(ux * ux + uy * uy);
                if (len > 0.1f)
                {
                    parsed_ux = ux / len;
                    parsed_uy = uy / len;
                    d = COORD_HOLD_VEC;
                }
            }
        }
        else if ((strncmp(p, "UL", 2) == 0) || (strncmp(p, "LU", 2) == 0))
        {
            d = COORD_HOLD_UL;
        }
        else if ((strncmp(p, "UR", 2) == 0) || (strncmp(p, "RU", 2) == 0))
        {
            d = COORD_HOLD_UR;
        }
        else if ((strncmp(p, "DL", 2) == 0) || (strncmp(p, "LD", 2) == 0))
        {
            d = COORD_HOLD_DL;
        }
        else if ((strncmp(p, "DR", 2) == 0) || (strncmp(p, "RD", 2) == 0))
        {
            d = COORD_HOLD_DR;
        }
        else if (*p == 'U')
        {
            d = COORD_HOLD_UP;
        }
        else if (*p == 'D')
        {
            d = COORD_HOLD_DOWN;
        }
        else if (*p == 'L')
        {
            d = COORD_HOLD_LEFT;
        }
        else if (*p == 'R')
        {
            d = COORD_HOLD_RIGHT;
        }

        if (rpm_sep != NULL)
        {
            int rpm_in = atoi(rpm_sep + 1);
            if (rpm_in >= 8 && rpm_in <= (int)CIRCLE_MAX_RPM)
            {
                s_rem_hold_rpm = (uint16_t)rpm_in;
            }
        }

        if (d != COORD_HOLD_NONE)
        {
            /* 若远程方向或 360° 向量已变更，自动解除前一次软/硬限位互锁，允许摇杆直接朝安全方向驶离 */
            if ((d != s_rem_hold_dir) ||
                ((d == COORD_HOLD_VEC) &&
                 ((fabsf(parsed_ux - s_rem_hold_ux) > 0.08f) ||
                  (fabsf(parsed_uy - s_rem_hold_uy) > 0.08f))))
            {
                s_coord_wait_release = 0U;
            }
            if (d == COORD_HOLD_VEC)
            {
                s_rem_hold_ux = parsed_ux;
                s_rem_hold_uy = parsed_uy;
            }
            s_cur_menu           = UI_MENU_COORD;
            s_rem_hold_dir       = d;
            s_rem_hold_expire_ms = now + REM_HOLD_WATCHDOG_MS;
        }
        return;
    }

    if (strncmp(upper, "Z_HOLD=", 7) == 0)
    {
        const char *p = upper + 7;
        if ((strncmp(p, "STOP", 4) == 0) || (*p == '0'))
        {
            s_z_rem_dir = Z_HOLD_NONE;
            return;
        }

        ZHoldDir_t zd = Z_HOLD_NONE;
        if ((*p == 'U') || (*p == 'F'))
        {
            zd = Z_HOLD_UP;
        }
        else if ((*p == 'D') || (*p == 'R'))
        {
            zd = Z_HOLD_DOWN;
        }

        const char *rpm_sep = strchr(p, ',');
        if (rpm_sep != NULL)
        {
            int rpm_in = atoi(rpm_sep + 1);
            if ((rpm_in >= 8) && (rpm_in <= (int)Z_HOLD_MAX_RPM))
            {
                s_z_rem_rpm = (uint16_t)rpm_in;
            }
        }

        if (zd != Z_HOLD_NONE)
        {
            s_z_rem_dir       = zd;
            s_z_rem_expire_ms = now + REM_HOLD_WATCHDOG_MS;
        }
        return;
    }

    if (strcmp(upper, "Z_ZERO") == 0)
    {
        s_z_rem_dir   = Z_HOLD_NONE;
        s_z_hold_dir  = Z_HOLD_NONE;
        s_z_cur_turns = 0.0f;
        ZHold_SyncZeroAnchorHere();
        return;
    }

    if (strcmp(upper, "GOTO_STOP") == 0 || strcmp(upper, "STOP") == 0)
    {
        s_rem_hold_dir = COORD_HOLD_NONE;
        s_z_rem_dir    = Z_HOLD_NONE;
        CoreXY_StopGoto();
        if ((s_demo.state != DEMO_IDLE) && (s_demo.state != DEMO_RAMP_OUT))
        {
            CoreXY_DemoStop();
        }
        return;
    }
    if (strcmp(upper, "GOTO_ZERO") == 0)
    {
        (void)CoreXY_StartGotoMM(0.0f, 0.0f, 80U);
        return;
    }
    if (strcmp(upper, "GOTO_CENTER") == 0)
    {
        (void)CoreXY_StartGotoMM(0.5f * COREXY_MAX_X_MM, 0.5f * COREXY_MAX_Y_MM, 85U);
        return;
    }
    if (strcmp(upper, "GOTO_XMAX") == 0)
    {
        (void)CoreXY_StartGotoMM(COREXY_MAX_X_MM, s_cur_y_mm, 85U);
        return;
    }
    if (strcmp(upper, "GOTO_YMAX") == 0)
    {
        (void)CoreXY_StartGotoMM(s_cur_x_mm, COREXY_MAX_Y_MM, 85U);
        return;
    }
    if (strcmp(upper, "GOTO_MAX") == 0)
    {
        (void)CoreXY_StartGotoMM(COREXY_MAX_X_MM, COREXY_MAX_Y_MM, 85U);
        return;
    }

    if (strncmp(upper, "GOTO=", 5) == 0)
    {
        const char *p = upper + 5;
        const char *next = NULL;
        float tx = ParseFloatSimple(p, &next);
        if ((next != NULL) && (*next == ','))
        {
            const char *next2 = NULL;
            float ty = ParseFloatSimple(next + 1, &next2);
            uint16_t rpm = 80U;
            if ((next2 != NULL) && (*next2 == ','))
            {
                int r = atoi(next2 + 1);
                if (r >= 8 && r <= (int)CIRCLE_MAX_RPM) rpm = (uint16_t)r;
            }
            (void)CoreXY_StartGotoMM(tx, ty, rpm);
        }
        return;
    }

    if (strncmp(upper, "STEP=", 5) == 0)
    {
        const char *p = upper + 5;
        const char *next = NULL;
        float dx = ParseFloatSimple(p, &next);
        if ((next != NULL) && (*next == ','))
        {
            const char *next2 = NULL;
            float dy = ParseFloatSimple(next + 1, &next2);
            uint16_t rpm = 65U;
            if ((next2 != NULL) && (*next2 == ','))
            {
                int r = atoi(next2 + 1);
                if (r >= 8 && r <= (int)CIRCLE_MAX_RPM) rpm = (uint16_t)r;
            }
            (void)CoreXY_StartGotoMM(s_cur_x_mm + dx, s_cur_y_mm + dy, rpm);
        }
        return;
    }

    if (strncmp(upper, "HOME=", 5) == 0)
    {
        const char *val = upper + 5;
        if (strcmp(val, "STOP") == 0)
        {
            if (Homing_IsBusy() != 0U)
            {
                s_is_boot_homing          = 0U;
                s_homing_state            = HOMING_IDLE;
                Emm42_EmergencyStopAll();
                s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
                s_ui_dirty                = 1U;
            }
        }
        else if (strcmp(val, "X") == 0)
        {
            if (Homing_IsBusy() == 0U) Home_StartMode(0U);
        }
        else if (strcmp(val, "Y") == 0)
        {
            if (Homing_IsBusy() == 0U) Home_StartMode(1U);
        }
        else if (strcmp(val, "XY") == 0)
        {
            if (Homing_IsBusy() == 0U) Home_StartMode(2U);
        }
        return;
    }

    if (strncmp(upper, "DEMO=", 5) == 0)
    {
        const char *val = upper + 5;
        if (strncmp(val, "STOP", 4) == 0)
        {
            CoreXY_DemoStop();
        }
        else if (strncmp(val, "START", 5) == 0)
        {
            if ((Homing_IsBusy() == 0U) && (s_demo.state == DEMO_IDLE))
            {
                s_goto.active  = 0U;
                s_rem_hold_dir = COORD_HOLD_NONE;
                const char *comma = strchr(val, ',');
                if (comma != NULL)
                {
                    int idx = atoi(comma + 1);
                    if (idx >= 0 && idx < (int)DEMO_SHAPE_COUNT)
                    {
                        s_demo_cursor = (DemoShape_t)idx;
                    }
                }
                s_cur_menu = UI_MENU_DEMO;
                s_ui_dirty = 1U;
                CoreXY_DemoStart(s_demo_cursor);
            }
        }
        return;
    }

    if (strncmp(upper, "SHAPE=", 6) == 0)
    {
        if (s_demo.state == DEMO_IDLE)
        {
            int idx = atoi(upper + 6);
            if (idx >= 0 && idx < (int)DEMO_SHAPE_COUNT)
            {
                s_demo_cursor = (DemoShape_t)idx;
                s_ui_dirty    = 1U;
            }
        }
        return;
    }

    if (strncmp(upper, "MENU=", 5) == 0)
    {
        if ((s_demo.state == DEMO_IDLE) && (Homing_IsBusy() == 0U) &&
            (s_coord_hold_dir == COORD_HOLD_NONE) && (s_goto.active == 0U))
        {
            const char *val = upper + 5;
            if (strcmp(val, "NEXT") == 0)
            {
                s_cur_menu = (UiMenu_t)(((uint8_t)s_cur_menu + 1U) % (uint8_t)UI_MENU_COUNT);
            }
            else
            {
                int m = atoi(val);
                if (m >= 0 && m < (int)UI_MENU_COUNT)
                {
                    s_cur_menu = (UiMenu_t)m;
                }
            }
            s_coord_wait_release = 1U;
            s_ui_toast           = NULL;
            s_ui_dirty           = 1U;
        }
        return;
    }
}

static void EspLink_ProcessRx(uint32_t now)
{
    if ((s_esp_rx_rearm != 0U) || (huart2.RxState == HAL_UART_STATE_READY))
    {
        EspLink_ArmRxIT();
    }

    while (s_esp_rx_tail != s_esp_rx_head)
    {
        char c = (char)s_esp_rx_ring[s_esp_rx_tail];
        s_esp_rx_tail         = (uint16_t)((s_esp_rx_tail + 1U) % ESP_RX_RING_SIZE);
        s_esp_last_rx_byte_ms = now;

        if ((c == '\n') || (c == '\r'))
        {
            if (s_esp_line_len > 0U)
            {
                s_esp_line_buf[s_esp_line_len] = '\0';
                EspLink_HandleCommand(s_esp_line_buf, now);
                s_esp_line_len = 0U;
            }
        }
        else if (s_esp_line_len < (ESP_LINE_MAX_LEN - 1U))
        {
            s_esp_line_buf[s_esp_line_len++] = c;
        }
        else
        {
            s_esp_line_len = 0U;
        }
    }

    if ((s_esp_line_len > 0U) && ((now - s_esp_last_rx_byte_ms) >= 60U))
    {
        s_esp_line_buf[s_esp_line_len] = '\0';
        EspLink_HandleCommand(s_esp_line_buf, now);
        s_esp_line_len = 0U;
    }
}

static const char *EspLink_GetStateCode(void)
{
    if (s_homing_state == HOMING_BOOT_WAIT) return "HOME_BOOT";
    if ((s_homing_state == HOMING_X_FAST) ||
        (s_homing_state == HOMING_X_BACKOFF_START) ||
        (s_homing_state == HOMING_X_BACKOFF_WAIT) ||
        (s_homing_state == HOMING_X_SLOW) ||
        (s_homing_state == HOMING_SETTLE_X_DONE))
    {
        return (s_homing_is_xy_seq != 0U) ? "HOME_XY" : "HOME_X";
    }
    if ((s_homing_state == HOMING_XY_WAIT_Y) ||
        (s_homing_state == HOMING_Y_FAST) ||
        (s_homing_state == HOMING_Y_BACKOFF_START) ||
        (s_homing_state == HOMING_Y_BACKOFF_WAIT) ||
        (s_homing_state == HOMING_Y_SLOW) ||
        (s_homing_state == HOMING_SETTLE_Y_DONE) ||
        (s_homing_state == HOMING_SETTLE_XY_DONE))
    {
        return (s_homing_is_xy_seq != 0U) ? "HOME_XY" : "HOME_Y";
    }
    if ((s_demo.state == DEMO_TO_CENTER) || (s_demo.state == DEMO_CENTER_SETTLE)) return "DEMO_CENTER";
    if ((s_demo.state == DEMO_RAMP_IN)   || (s_demo.state == DEMO_CRUISE))        return "DEMO_RUN";
    if (s_demo.state == DEMO_RAMP_OUT)                                            return "DEMO_STOP";
    if (s_goto.active != 0U)                                                      return "GOTO";
    if (s_coord_hold_dir != COORD_HOLD_NONE)
    {
        CoordHoldDir_t oct = (s_coord_hold_dir == COORD_HOLD_VEC)
                                 ? CoordHold_NearestOctant(s_hold_ux, s_hold_uy)
                                 : s_coord_hold_dir;
        if (oct == COORD_HOLD_UP)    return "JOG_U";
        if (oct == COORD_HOLD_DOWN)  return "JOG_D";
        if (oct == COORD_HOLD_LEFT)  return "JOG_L";
        if (oct == COORD_HOLD_RIGHT) return "JOG_R";
        if (oct == COORD_HOLD_UL)    return "JOG_UL";
        if (oct == COORD_HOLD_UR)    return "JOG_UR";
        if (oct == COORD_HOLD_DL)    return "JOG_DL";
        if (oct == COORD_HOLD_DR)    return "JOG_DR";
        return "JOG";
    }
    return "IDLE";
}

static void EspLink_SendTelemetry(uint32_t now)
{
    uint8_t motion_busy = ((s_coord_hold_dir != COORD_HOLD_NONE) ||
                           (s_z_hold_dir != Z_HOLD_NONE) ||
                           (s_goto.active != 0U)) ? 1U : 0U;
    uint32_t base_int = (motion_busy != 0U) ? 55U : ESP_TELEM_INTERVAL_MS;
    uint32_t interval = (s_esp_telem_urgent != 0U) ? ESP_TELEM_URGENT_MIN_MS : base_int;
    if ((now - s_last_esp_telem_tick) < interval)
    {
        return;
    }
    if (huart2.gState != HAL_UART_STATE_READY)
    {
        return;
    }

    float live_x = s_cur_x_mm;
    float live_y = s_cur_y_mm;

    uint32_t v_dt = now - s_vel_sample_tick;
    if (v_dt >= 20U)
    {
        if (Homing_IsBusy() != 0U)
        {
            if (s_homing_state == HOMING_X_FAST)
            {
                s_rt_vx_mms  = -((float)HOMING_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = -s_rt_vx_mms;
                s_rt_rpm     = HOMING_RPM;
            }
            else if (s_homing_state == HOMING_X_SLOW)
            {
                s_rt_vx_mms  = -((float)HOMING_SLOW_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = -s_rt_vx_mms;
                s_rt_rpm     = HOMING_SLOW_RPM;
            }
            else if (s_homing_state == HOMING_Y_FAST)
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = -((float)HOMING_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_spd_mms = -s_rt_vy_mms;
                s_rt_rpm     = HOMING_RPM;
            }
            else if (s_homing_state == HOMING_Y_SLOW)
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = -((float)HOMING_SLOW_RPM * COREXY_BELT_MM_PER_REV) / 60.0f;
                s_rt_spd_mms = -s_rt_vy_mms;
                s_rt_rpm     = HOMING_SLOW_RPM;
            }
            else
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = 0.0f;
                s_rt_rpm     = 0U;
            }
        }
        else
        {
            s_rt_vx_mms  = ((live_x - s_vel_prev_x_mm) * 1000.0f) / (float)v_dt;
            s_rt_vy_mms  = ((live_y - s_vel_prev_y_mm) * 1000.0f) / (float)v_dt;
            s_rt_spd_mms = sqrtf(s_rt_vx_mms * s_rt_vx_mms + s_rt_vy_mms * s_rt_vy_mms);
            if (s_rt_spd_mms < 0.2f)
            {
                s_rt_vx_mms  = 0.0f;
                s_rt_vy_mms  = 0.0f;
                s_rt_spd_mms = 0.0f;
                s_rt_rpm     = 0U;
            }
            else if ((s_demo.state != DEMO_IDLE) && (s_rt_rpm == 0U))
            {
                s_rt_rpm = (uint16_t)((s_rt_spd_mms * 60.0f) / COREXY_BELT_MM_PER_REV + 0.5f);
            }
        }
        s_vel_prev_x_mm   = live_x;
        s_vel_prev_y_mm   = live_y;
        s_vel_sample_tick = now;
    }

    uint8_t locked = ((s_all_enabled != 0U) ||
                      (s_motors[MOTOR_1].state.enabled != 0U) ||
                      (s_motors[MOTOR_2].state.enabled != 0U)) ? 1U : 0U;

    uint8_t key_mask = (uint8_t)(((s_key1.stable_pressed != 0U) ? 0x01U : 0U) |
                                 ((s_key2.stable_pressed != 0U) ? 0x02U : 0U) |
                                 ((s_key3.stable_pressed != 0U) ? 0x04U : 0U) |
                                 ((s_key4.stable_pressed != 0U) ? 0x08U : 0U) |
                                 ((s_key5.stable_pressed != 0U) ? 0x10U : 0U) |
                                 ((s_key6.stable_pressed != 0U) ? 0x20U : 0U));

    char sx[16], sy[16], svx[16], svy[16], sspd[16], szt[16];
    FormatFixed1(sx,   sizeof(sx),   live_x);
    FormatFixed1(sy,   sizeof(sy),   live_y);
    FormatFixed1(svx,  sizeof(svx),  s_rt_vx_mms);
    FormatFixed1(svy,  sizeof(svy),  s_rt_vy_mms);
    FormatFixed1(sspd, sizeof(sspd), s_rt_spd_mms);
    FormatFixed1(szt,  sizeof(szt),  s_z_cur_turns);

    const char *zs_str = (s_z_hold_dir == Z_HOLD_UP) ? "UP" : ((s_z_hold_dir == Z_HOLD_DOWN) ? "DN" : "IDLE");

    char body[224];
    int blen = snprintf(
        body, sizeof(body),
        "CXY,X=%s,Y=%s,VX=%s,VY=%s,SPD=%s,RPM=%u,EN=%u,ORG=%u,XH=%u,YH=%u,LX=%u,LY=%u,MENU=%u,STATE=%s,SHAPE=%u,KEY=%02X,LASTK=%u,KSEQ=%lu,ZT=%s,ZS=%s",
        sx, sy, svx, svy, sspd,
        (unsigned)s_rt_rpm,
        (unsigned)locked,
        (unsigned)s_origin_valid,
        (unsigned)s_x_homed_ok,
        (unsigned)s_y_homed_ok,
        (unsigned)s_limit_x_triggered,
        (unsigned)s_limit_y_triggered,
        (unsigned)s_cur_menu,
        EspLink_GetStateCode(),
        (unsigned)s_demo_cursor,
        (unsigned)key_mask,
        (unsigned)s_last_hw_key,
        (unsigned long)s_hw_key_seq,
        szt,
        zs_str
    );

    if ((blen > 0) && ((size_t)blen < sizeof(body)))
    {
        uint8_t cs = EspLink_CalcXor(body, (size_t)blen);
        int flen = snprintf(s_esp_tx_buf, sizeof(s_esp_tx_buf), "$%s*%02X\r\n", body, (unsigned)cs);
        if ((flen > 0) && ((size_t)flen < sizeof(s_esp_tx_buf)))
        {
            if (HAL_UART_Transmit_IT(&huart2, (uint8_t *)s_esp_tx_buf, (uint16_t)flen) == HAL_OK)
            {
                s_last_esp_telem_tick = now;
                s_esp_telem_urgent    = 0U;
            }
        }
    }
}

void Emm42_Process(void)
{
    uint32_t now = HAL_GetTick();

    /* 1. 解析电机串口应答帧与 ESP32-B 反向控制指令 */
    Motor_ProcessRx(MOTOR_1);
    Motor_ProcessRx(MOTOR_2);
    Motor_ProcessRx(MOTOR_3);
    EspLink_ProcessRx(now);

    /* 1.5 急停停稳后：仅当尚未标定任何限位时重锚定；若已标定零点则保留电机硬件编码器真实(0,0)基准 */
    if ((s_reanchor_after_estop_ms != 0U) &&
        (Homing_IsBusy() == 0U) &&
        (s_demo.state == DEMO_IDLE) &&
        (s_goto.active == 0U) &&
        (s_coord_hold_dir == COORD_HOLD_NONE) &&
        ((int32_t)(now - s_reanchor_after_estop_ms) >= 0))
    {
        if ((s_x_homed_ok == 0U) && (s_y_homed_ok == 0U))
        {
            CoreXY_SyncZeroAnchorHere();
        }
        else
        {
            CoreXY_SyncCmdAbsPulsesToCurrent();
            s_reanchor_after_estop_ms = 0U;
        }
    }

    /* 2. 二段式高精度限位校准清零状态机（含上电自动校准一次 + 40RPM 快找 -> 退 3.2mm 释放 -> 8RPM 慢触精校） */
    if (s_homing_state == HOMING_BOOT_WAIT)
    {
        if ((now - s_boot_last_probe_ms) >= 200U)
        {
            s_boot_last_probe_ms = now;
            if (s_motors[MOTOR_1].state.cfg_valid == 0U) (void)Emm42_MotorReadConfig(MOTOR_1);
            if (s_motors[MOTOR_2].state.cfg_valid == 0U) (void)Emm42_MotorReadConfig(MOTOR_2);
        }

        uint8_t both_online = ((s_motors[MOTOR_1].state.online != 0U) &&
                               (s_motors[MOTOR_2].state.online != 0U)) ? 1U : 0U;

        if (((int32_t)(now - s_homing_wait_ms) >= 0) &&
            ((both_online != 0U) || ((int32_t)(now - s_boot_force_start_ms) >= 0)))
        {
            s_boot_online_mask = ((s_motors[MOTOR_1].state.online != 0U) ? 1U : 0U) |
                                 ((s_motors[MOTOR_2].state.online != 0U) ? 2U : 0U);
            s_boot_last_probe_ms = now;

            Emm42_SetAllEnable(1U);
            HAL_Delay(6U);

            s_homing_backoff_tries = 0U;
            s_homing_is_xy_seq     = 1U;

            if (s_limit_x_triggered != 0U)
            {
                s_homing_state   = HOMING_X_BACKOFF_START;
                s_homing_wait_ms = HAL_GetTick() + 20U;
                s_ui_dirty       = 1U;
            }
            else
            {
                s_homing_state = HOMING_X_FAST;
                s_ui_dirty     = 1U;
                UI_UpdateDisplay();
                (void)Emm42_MotorSetVelocity(MOTOR_1, 0U, HOMING_RPM, HOMING_ACC);
                (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
                s_motors[MOTOR_1].state.running = 1U;
                s_motors[MOTOR_2].state.running = 1U;
            }
        }
    }
    else if (s_homing_state == HOMING_X_FAST)
    {
        if (s_limit_x_triggered != 0U)
        {
            Emm42_EmergencyStopAll();
            s_homing_backoff_tries = 0U;
            s_homing_state         = HOMING_X_BACKOFF_START;
            s_homing_wait_ms       = now + HOMING_FAST_SETTLE_MS;
            s_ui_dirty             = 1U;
        }
        else if ((s_is_boot_homing != 0U) && (s_boot_online_mask != 3U))
        {
            /* 兼容先插 USB 给单片机供电、几秒后再开 24V 电机电源的场景：一旦双电机上电应答，自动补发锁轴与找零指令 */
            uint8_t cur_mask = ((s_motors[MOTOR_1].state.online != 0U) ? 1U : 0U) |
                               ((s_motors[MOTOR_2].state.online != 0U) ? 2U : 0U);
            if (cur_mask == 3U)
            {
                s_boot_online_mask              = 3U;
                HAL_Delay(40U);
                s_motors[MOTOR_1].state.enabled = 0U;
                s_motors[MOTOR_2].state.enabled = 0U;
                Emm42_SetAllEnable(1U);
                HAL_Delay(6U);
                (void)Emm42_MotorSetVelocity(MOTOR_1, 0U, HOMING_RPM, HOMING_ACC);
                (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
                s_motors[MOTOR_1].state.running = 1U;
                s_motors[MOTOR_2].state.running = 1U;
            }
            else if ((now - s_boot_last_probe_ms) >= 500U)
            {
                s_boot_last_probe_ms = now;
                if (s_motors[MOTOR_1].state.online == 0U) (void)Emm42_MotorReadConfig(MOTOR_1);
                if (s_motors[MOTOR_2].state.online == 0U) (void)Emm42_MotorReadConfig(MOTOR_2);
            }
        }
    }
    else if (s_homing_state == HOMING_X_BACKOFF_START)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            float backoff_deg = (HOMING_BACKOFF_MM / COREXY_BELT_MM_PER_REV) * 360.0f;
            s_homing_backoff_tries++;
            s_homing_state   = HOMING_X_BACKOFF_WAIT;
            s_homing_wait_ms = now + HOMING_BACKOFF_WAIT_MS;
            s_ui_dirty       = 1U;
            UI_UpdateDisplay();
            (void)Emm42_DualMoveAngleDeg(1U, backoff_deg, 1U, backoff_deg, HOMING_BACKOFF_RPM, HOMING_ACC);
        }
    }
    else if (s_homing_state == HOMING_X_BACKOFF_WAIT)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            if (s_limit_x_triggered == 0U)
            {
                s_homing_state = HOMING_X_SLOW;
                s_ui_dirty     = 1U;
                UI_UpdateDisplay();
                (void)Emm42_MotorSetVelocity(MOTOR_1, 0U, HOMING_SLOW_RPM, 0U);
                (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_SLOW_RPM, 0U);
                s_motors[MOTOR_1].state.running = 1U;
                s_motors[MOTOR_2].state.running = 1U;
            }
            else if (s_homing_backoff_tries < HOMING_BACKOFF_MAX_TRIES)
            {
                s_homing_state   = HOMING_X_BACKOFF_START;
                s_homing_wait_ms = now;
            }
            else
            {
                Emm42_EmergencyStopAll();
                s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
                s_is_boot_homing          = 0U;
                s_homing_state            = HOMING_IDLE;
                UI_SetToast("X未释放!查开关");
            }
        }
    }
    else if (s_homing_state == HOMING_X_SLOW)
    {
        if (s_limit_x_triggered != 0U)
        {
            Emm42_EmergencyStopAll();
            s_x_homed_ok = 1U;
            if (s_homing_is_xy_seq != 0U)
            {
                s_homing_state   = HOMING_XY_WAIT_Y;
                s_homing_wait_ms = now + HOMING_XY_SETTLE_MS;
            }
            else
            {
                s_homing_state   = HOMING_SETTLE_X_DONE;
                s_homing_wait_ms = now + HOMING_ZERO_SETTLE_MS;
            }
            s_ui_dirty = 1U;
        }
    }
    else if (s_homing_state == HOMING_XY_WAIT_Y)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            s_homing_backoff_tries = 0U;
            if (s_limit_y_triggered != 0U)
            {
                s_homing_state   = HOMING_Y_BACKOFF_START;
                s_homing_wait_ms = now + 20U;
                s_ui_dirty       = 1U;
            }
            else
            {
                s_homing_state = HOMING_Y_FAST;
                s_ui_dirty     = 1U;
                UI_UpdateDisplay();
                (void)Emm42_MotorSetVelocity(MOTOR_1, 1U, HOMING_RPM, HOMING_ACC);
                (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_RPM, HOMING_ACC);
                s_motors[MOTOR_1].state.running = 1U;
                s_motors[MOTOR_2].state.running = 1U;
            }
        }
    }
    else if (s_homing_state == HOMING_Y_FAST)
    {
        if (s_limit_y_triggered != 0U)
        {
            Emm42_EmergencyStopAll();
            s_homing_backoff_tries = 0U;
            s_homing_state         = HOMING_Y_BACKOFF_START;
            s_homing_wait_ms       = now + HOMING_FAST_SETTLE_MS;
            s_ui_dirty             = 1U;
        }
    }
    else if (s_homing_state == HOMING_Y_BACKOFF_START)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            float backoff_deg = (HOMING_BACKOFF_MM / COREXY_BELT_MM_PER_REV) * 360.0f;
            s_homing_backoff_tries++;
            s_homing_state   = HOMING_Y_BACKOFF_WAIT;
            s_homing_wait_ms = now + HOMING_BACKOFF_WAIT_MS;
            s_ui_dirty       = 1U;
            UI_UpdateDisplay();
            (void)Emm42_DualMoveAngleDeg(0U, backoff_deg, 1U, backoff_deg, HOMING_BACKOFF_RPM, HOMING_ACC);
        }
    }
    else if (s_homing_state == HOMING_Y_BACKOFF_WAIT)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            if (s_limit_y_triggered == 0U)
            {
                s_homing_state = HOMING_Y_SLOW;
                s_ui_dirty     = 1U;
                UI_UpdateDisplay();
                (void)Emm42_MotorSetVelocity(MOTOR_1, 1U, HOMING_SLOW_RPM, 0U);
                (void)Emm42_MotorSetVelocity(MOTOR_2, 0U, HOMING_SLOW_RPM, 0U);
                s_motors[MOTOR_1].state.running = 1U;
                s_motors[MOTOR_2].state.running = 1U;
            }
            else if (s_homing_backoff_tries < HOMING_BACKOFF_MAX_TRIES)
            {
                s_homing_state   = HOMING_Y_BACKOFF_START;
                s_homing_wait_ms = now;
            }
            else
            {
                Emm42_EmergencyStopAll();
                s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
                s_is_boot_homing          = 0U;
                s_homing_state            = HOMING_IDLE;
                UI_SetToast("Y未释放!查开关");
            }
        }
    }
    else if (s_homing_state == HOMING_Y_SLOW)
    {
        if (s_limit_y_triggered != 0U)
        {
            Emm42_EmergencyStopAll();
            s_y_homed_ok = 1U;
            if (s_homing_is_xy_seq != 0U)
            {
                s_homing_state   = HOMING_SETTLE_XY_DONE;
                s_homing_wait_ms = now + HOMING_ZERO_SETTLE_MS;
            }
            else
            {
                s_homing_state   = HOMING_SETTLE_Y_DONE;
                s_homing_wait_ms = now + HOMING_ZERO_SETTLE_MS;
            }
            s_ui_dirty = 1U;
        }
    }
    else if (s_homing_state == HOMING_SETTLE_XY_DONE)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            CoreXY_FinishXYZeroOrigin();
        }
    }
    else if (s_homing_state == HOMING_SETTLE_X_DONE)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            s_cur_x_mm = 0.0f;
            CoreXY_SyncZeroAnchorHere();
            CoreXY_NotifyCoordChanged();
            if (s_y_homed_ok != 0U)
            {
                s_origin_valid = 1U;
            }
            s_is_boot_homing     = 0U;
            s_homing_state       = HOMING_IDLE;
            s_cur_menu           = UI_MENU_COORD;
            s_coord_wait_release = 1U;
            UI_SetToast("X校准完!X已置0");
        }
    }
    else if (s_homing_state == HOMING_SETTLE_Y_DONE)
    {
        if ((int32_t)(now - s_homing_wait_ms) >= 0)
        {
            s_cur_y_mm = 0.0f;
            CoreXY_SyncZeroAnchorHere();
            CoreXY_NotifyCoordChanged();
            if (s_x_homed_ok != 0U)
            {
                s_origin_valid = 1U;
            }
            s_is_boot_homing     = 0U;
            s_homing_state       = HOMING_IDLE;
            s_cur_menu           = UI_MENU_COORD;
            s_coord_wait_release = 1U;
            UI_SetToast("Y校准完!Y已置0");
        }
    }

    if ((s_demo.state == DEMO_TO_CENTER) || (s_demo.state == DEMO_CENTER_SETTLE))
    {
        /* 从边缘向中心移动期间：仅当向负方向(-X/-Y)撞上硬限位时急停，允许从 (0,0) 向右下驶离限位 */
        uint8_t hit_x = ((s_limit_x_triggered != 0U) &&
                         ((s_demo.center_target_x_mm - s_demo.center_start_x_mm) < -0.5f)) ? 1U : 0U;
        uint8_t hit_y = ((s_limit_y_triggered != 0U) &&
                         ((s_demo.center_target_y_mm - s_demo.center_start_y_mm) < -0.5f)) ? 1U : 0U;
        if ((hit_x != 0U) || (hit_y != 0U))
        {
            Emm42_EmergencyStopAll();
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
            s_demo.state = DEMO_IDLE;
            UI_SetToast("碰限位!已急停");
        }
    }
    else if ((s_demo.state != DEMO_IDLE) && ((s_limit_x_triggered != 0U) || (s_limit_y_triggered != 0U)))
    {
        s_cur_x_mm = s_demo_origin_x_mm + s_demo.cur_dx_turns * COREXY_BELT_MM_PER_REV;
        s_cur_y_mm = s_demo_origin_y_mm - s_demo.cur_dy_turns * COREXY_BELT_MM_PER_REV;
        CoreXY_NotifyCoordChanged();
        Emm42_EmergencyStopAll();
        s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
        s_demo.state = DEMO_IDLE;
        UI_SetToast("碰限位!已急停");
    }

    if (s_neg_x_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_neg_x_jog_guard_until_ms) >= 0)
        {
            s_neg_x_jog_guard_until_ms = 0U;
        }
        else if (s_limit_x_triggered != 0U)
        {
            s_neg_x_jog_guard_until_ms = 0U;
            s_pos_y_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            if ((s_jog_expected_ms > 0U) && (s_jog_delta_mm > 0.0f))
            {
                uint32_t elapsed = now - s_jog_start_ms;
                if (elapsed < s_jog_expected_ms)
                {
                    s_cur_x_mm += s_jog_delta_mm * ((float)(s_jog_expected_ms - elapsed) / (float)s_jog_expected_ms);
                    CoreXY_NotifyCoordChanged();
                }
                s_jog_expected_ms = 0U;
            }
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
            UI_SetToast("碰限位!已急停");
        }
    }

    if (s_pos_y_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_pos_y_jog_guard_until_ms) >= 0)
        {
            s_pos_y_jog_guard_until_ms = 0U;
        }
        else if (s_limit_y_triggered != 0U)
        {
            s_pos_y_jog_guard_until_ms = 0U;
            s_neg_x_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            if ((s_jog_expected_ms > 0U) && (s_jog_delta_mm > 0.0f))
            {
                uint32_t elapsed = now - s_jog_start_ms;
                if (elapsed < s_jog_expected_ms)
                {
                    s_cur_y_mm += s_jog_delta_mm * ((float)(s_jog_expected_ms - elapsed) / (float)s_jog_expected_ms);
                    CoreXY_NotifyCoordChanged();
                }
                s_jog_expected_ms = 0U;
            }
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
            UI_SetToast("碰限位!已急停");
        }
    }

#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_pos_x_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_pos_x_jog_guard_until_ms) >= 0)
        {
            s_pos_x_jog_guard_until_ms = 0U;
        }
        else if (s_cur_x_mm > (COREXY_MAX_X_MM + 0.05f))
        {
            s_pos_x_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
            UI_SetToast("到右上限!已急停");
        }
    }

    if (s_neg_y_jog_guard_until_ms != 0U)
    {
        if ((int32_t)(now - s_neg_y_jog_guard_until_ms) >= 0)
        {
            s_neg_y_jog_guard_until_ms = 0U;
        }
        else if (s_cur_y_mm > (COREXY_MAX_Y_MM + 0.05f))
        {
            s_neg_y_jog_guard_until_ms = 0U;
            Emm42_EmergencyStopAll();
            s_reanchor_after_estop_ms = now + ESTOP_REANCHOR_DELAY_MS;
            UI_SetToast("到下上限!已急停");
        }
    }
#endif

    /* 3. 首次按键前每 500ms 维持一次失能松轴；若电机后上电尚未读到细分配置，空闲时每秒自动重试 0x42 */
    if ((s_user_touched_enable == 0U) && (s_all_enabled == 0U))
    {
        if ((now - s_last_guard_tick) >= BOOT_DISABLE_GUARD_MS)
        {
            s_last_guard_tick = now;
            Emm42_SetAllEnable(0U);
            HAL_Delay(2U);

            for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
            {
                if (s_motors[i].state.cfg_valid == 0U)
                {
                    (void)Emm42_MotorReadConfig((MotorId_t)i);
                }
            }
        }
    }
    else if ((s_demo.state == DEMO_IDLE) &&
             (s_goto.active == 0U) &&
             (Homing_IsBusy() == 0U) &&
             (s_coord_hold_dir == COORD_HOLD_NONE) &&
             (s_z_hold_dir == Z_HOLD_NONE) &&
             ((now - s_last_cfg_retry_tick) >= CFG_RETRY_INTERVAL_MS))
    {
        s_last_cfg_retry_tick = now;
        for (uint8_t i = 0U; i < (uint8_t)MOTOR_COUNT; i++)
        {
            if (s_motors[i].state.cfg_valid == 0U)
            {
                (void)Emm42_MotorReadConfig((MotorId_t)i);
            }
        }
    }

    /* 4. KEY1 (PA6)：全局双电机 使能锁轴 / 失能松轴（任何菜单运动途中按下均立即急停并松轴） */
    if (s_ev_key1 != 0U)
    {
        s_ev_key1                  = 0U;
        s_user_touched_enable      = 1U;
        CoreXY_LatchAbortPosition(now);
        s_demo.state               = DEMO_IDLE;
        s_goto.active              = 0U;
        s_rem_hold_dir             = COORD_HOLD_NONE;
        s_z_rem_dir                = Z_HOLD_NONE;
        s_z_hold_dir               = Z_HOLD_NONE;
        if (Homing_IsBusy() != 0U)
        {
            s_homing_state = HOMING_IDLE;
        }
        s_coord_hold_dir           = COORD_HOLD_NONE;
        s_coord_wait_release       = 1U;
        s_neg_x_jog_guard_until_ms = 0U;
        s_pos_y_jog_guard_until_ms = 0U;
        s_pos_x_jog_guard_until_ms = 0U;
        s_neg_y_jog_guard_until_ms = 0U;
        Emm42_ToggleAllEnable();
        s_ui_dirty         = 1U;
        s_esp_telem_urgent = 1U;
    }

    /* 5. KEY3 (PB1)：切换菜单（1/3 -> 2/3 -> 3/3 -> 1/3，运动未停止时禁止切页） */
    if (s_ev_key3 != 0U)
    {
        s_ev_key3             = 0U;
        s_user_touched_enable = 1U;
        if ((s_demo.state != DEMO_IDLE) || (s_goto.active != 0U) ||
            (Homing_IsBusy() != 0U) || (s_coord_hold_dir != COORD_HOLD_NONE))
        {
            UI_SetToast("先停止再切菜单!");
        }
        else
        {
            if (s_homing_state == HOMING_DONE)
            {
                s_homing_state = HOMING_IDLE;
            }
            s_cur_menu           = (UiMenu_t)(((uint8_t)s_cur_menu + 1U) % (uint8_t)UI_MENU_COUNT);
            s_coord_wait_release = 1U;
            s_ui_toast           = NULL;
            s_ui_dirty           = 1U;
            s_esp_telem_urgent   = 1U;
        }
    }

    /* 6. 菜单 1 (1/3坐标) 执行长按即动/松手即停；菜单 2/3 按单次按键事件分发 */
    if (s_cur_menu == UI_MENU_COORD)
    {
        CoordHold_Update(now);
    }
    else
    {
        if (s_ev_key2 != 0U)
        {
            s_ev_key2             = 0U;
            s_user_touched_enable = 1U;
            Handle_Key2_UpOrFront();
        }

        if (s_ev_key5 != 0U)
        {
            s_ev_key5             = 0U;
            s_user_touched_enable = 1U;
            Handle_Key5_DownOrBack();
        }

        if (s_ev_key4 != 0U)
        {
            s_ev_key4             = 0U;
            s_user_touched_enable = 1U;
            Handle_Key4_LeftOrConfirm();
        }

        if (s_ev_key6 != 0U)
        {
            s_ev_key6             = 0U;
            s_user_touched_enable = 1U;
        }
    }

    /* 7. 推进 Z 轴丝杆角度环、快捷定位 GOTO、菜单 3 50Hz 图形插补、OLED 刷新与 ESP32-B 非阻塞遥测上报 */
    ZHold_Update(now);
    Goto_Update(now);
    Demo_Update();
    UI_UpdateDisplay();
    EspLink_SendTelemetry(now);
}

/* ======================== 图形演示控制接口实现 ======================== */

void CoreXY_DemoStart(DemoShape_t shape)
{
    if (shape >= DEMO_SHAPE_COUNT)
    {
        shape = DEMO_SHAPE_CIRCLE;
    }

    /* 未校准轴若限位处于触发态（例如未接开关或压住限位），保持断线保护；已校准轴则允许自动移至正中间再画 */
    if ((s_limit_x_triggered != 0U) && (s_x_homed_ok == 0U))
    {
        UI_SetToast("X限位触发!先右退");
        return;
    }
    if ((s_limit_y_triggered != 0U) && (s_y_homed_ok == 0U))
    {
        UI_SetToast("Y限位触发!先下退");
        return;
    }

    CoreXY_EnsureEnabledAndAnchored();

    /* 计算当前图形所需的上下左右最大包络距离，若范围不够则自动平滑移至正中间 (140.0, 90.0) 再开始画 */
    float need_left = 0.0f, need_right = 0.0f, need_up = 0.0f, need_down = 0.0f;
    Demo_GetShapeBoundsMM(shape, &need_left, &need_right, &need_up, &need_down);

    uint8_t out_of_range = 0U;
    if (s_x_homed_ok != 0U)
    {
        if ((s_limit_x_triggered != 0U) || ((s_cur_x_mm - need_left) < 0.0f))
        {
            out_of_range = 1U;
        }
    }
    if (s_y_homed_ok != 0U)
    {
        if ((s_limit_y_triggered != 0U) || ((s_cur_y_mm - need_up) < 0.0f))
        {
            out_of_range = 1U;
        }
    }
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (((s_cur_x_mm + need_right) > COREXY_MAX_X_MM) ||
        ((s_cur_y_mm + need_down) > COREXY_MAX_Y_MM))
    {
        out_of_range = 1U;
    }
#endif

    if (out_of_range != 0U)
    {
        float tx = ((s_x_homed_ok != 0U) || ((s_cur_x_mm + need_right) > COREXY_MAX_X_MM))
                       ? (0.5f * COREXY_MAX_X_MM)
                       : s_cur_x_mm;
        float ty = ((s_y_homed_ok != 0U) || ((s_cur_y_mm + need_down) > COREXY_MAX_Y_MM))
                       ? (0.5f * COREXY_MAX_Y_MM)
                       : s_cur_y_mm;
        float dx_c    = tx - s_cur_x_mm;
        float dy_c    = ty - s_cur_y_mm;
        float dist_mm = sqrtf(dx_c * dx_c + dy_c * dy_c);

        if (dist_mm > 0.5f)
        {
            uint32_t move_ms = (uint32_t)((dist_mm / 50.0f) * 1000.0f) + 320U;
            if (move_ms < 450U)  move_ms = 450U;
            if (move_ms > 4000U) move_ms = 4000U;

            s_demo.shape              = shape;
            s_demo.center_start_x_mm  = s_cur_x_mm;
            s_demo.center_start_y_mm  = s_cur_y_mm;
            s_demo.step_prev_x_mm     = s_cur_x_mm;
            s_demo.step_prev_y_mm     = s_cur_y_mm;
            s_demo.center_target_x_mm = tx;
            s_demo.center_target_y_mm = ty;
            s_demo.center_move_ms     = move_ms;
            s_demo.last_step_dt_ms    = 0U;
            s_demo.ramp_elapsed_ms    = 0U;
            s_demo.state              = DEMO_TO_CENTER;
            s_ui_toast                = NULL;
            s_ui_dirty                = 1U;
            UI_UpdateDisplay();
            s_demo.last_step_tick     = HAL_GetTick();
            return;
        }
    }

    s_demo_origin_x_mm     = s_cur_x_mm;
    s_demo_origin_y_mm     = s_cur_y_mm;
    s_demo.shape           = shape;
    s_demo.theta_rad       = 0.0f;
    s_demo.env             = 0.0f;
    s_demo.stop_start_env  = 0.0f;
    s_demo.prev_dx_turns   = 0.0f;
    s_demo.prev_dy_turns   = 0.0f;
    s_demo.cur_dx_turns    = 0.0f;
    s_demo.cur_dy_turns    = 0.0f;
    s_demo.stop_dx_turns   = 0.0f;
    s_demo.stop_dy_turns   = 0.0f;
    s_demo.last_step_dt_ms = 0U;
    s_demo.ramp_elapsed_ms = 0U;
    s_demo.state           = DEMO_RAMP_IN;
    s_ui_toast                    = NULL;
    s_ui_dirty                    = 1U;

    /* 启动前先刷新一次 OLED 显示“绘制中.. K4停止”，随后流式运动期间零 I2C 占用 */
    UI_UpdateDisplay();
    s_demo.last_step_tick = HAL_GetTick();
}

void CoreXY_DemoStop(void)
{
    if ((s_demo.state == DEMO_TO_CENTER) || (s_demo.state == DEMO_CENTER_SETTLE))
    {
        s_demo.state = DEMO_IDLE;
        s_ui_toast   = NULL;
        s_ui_dirty   = 1U;
        UI_UpdateDisplay();
    }
    else if ((s_demo.state == DEMO_RAMP_IN) || (s_demo.state == DEMO_CRUISE))
    {
        s_demo.stop_start_env  = s_demo.env;
        s_demo.stop_dx_turns   = s_demo.cur_dx_turns;
        s_demo.stop_dy_turns   = s_demo.cur_dy_turns;
        s_demo.ramp_elapsed_ms = 0U;
        s_demo.state           = DEMO_RAMP_OUT;
        s_ui_toast             = NULL;
        s_ui_dirty             = 1U;
        UI_UpdateDisplay();
        s_demo.last_step_tick  = HAL_GetTick();
    }
}

void CoreXY_DemoToggle(DemoShape_t shape)
{
    if ((s_demo.state != DEMO_IDLE) && (s_demo.state != DEMO_RAMP_OUT))
    {
        CoreXY_DemoStop();
    }
    else if (s_demo.state == DEMO_IDLE)
    {
        CoreXY_DemoStart(shape);
    }
}

uint8_t CoreXY_IsDemoActive(void)
{
    return (s_demo.state != DEMO_IDLE) ? 1U : 0U;
}

void CoreXY_CircleStart(void)  { CoreXY_DemoStart(DEMO_SHAPE_CIRCLE); }
void CoreXY_CircleStop(void)   { CoreXY_DemoStop(); }
void CoreXY_CircleToggle(void) { CoreXY_DemoToggle(DEMO_SHAPE_CIRCLE); }
uint8_t CoreXY_IsCircleActive(void) { return CoreXY_IsDemoActive(); }

uint8_t CoreXY_IsLimitXTriggered(void)
{
    return s_limit_x_triggered;
}

uint8_t CoreXY_IsLimitYTriggered(void)
{
    return s_limit_y_triggered;
}

void CoreXY_GetCurrentPositionMM(float *out_x_mm, float *out_y_mm)
{
    if (out_x_mm != NULL) *out_x_mm = s_cur_x_mm;
    if (out_y_mm != NULL) *out_y_mm = s_cur_y_mm;
}

/* ======================== 底层双电机串口控制接口实现 ======================== */

HAL_StatusTypeDef Emm42_MotorEnable(MotorId_t id, uint8_t enable)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorCtx_t *ctx = &s_motors[id];

    if (enable != 0U)
    {
        if (ctx->state.enabled == 0U)
        {
            (void)Emm42_MotorClearPosition(id);
            HAL_Delay(3U);
        }
    }
    else
    {
        if (ctx->state.enabled != 0U)
        {
            (void)Emm42_MotorEmergencyStop(id);
            HAL_Delay(2U);
        }
    }

    uint8_t cmd[6] = {
        ctx->state.addr,
        CMD_ENABLE_CTRL,
        0xABU,
        (enable != 0U) ? 0x01U : 0x00U,
        0x00U,
        MOTOR_CHECKSUM_FIXED
    };

    ctx->last_action = (enable != 0U) ? ACT_ENABLE : ACT_DISABLE;
    HAL_StatusTypeDef ret = Motor_SendRaw(ctx, cmd, sizeof(cmd));
    if (ret == HAL_OK)
    {
        ctx->state.enabled = (enable != 0U) ? 1U : 0U;
        if (enable == 0U)
        {
            ctx->state.running = 0U;
        }
    }
    return ret;
}

HAL_StatusTypeDef Emm42_MotorMovePulses(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc,
                                        uint32_t pulses, uint8_t is_absolute)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    if ((pulses == 0U) && (is_absolute == 0U))
    {
        return HAL_OK;
    }

    MotorCtx_t *ctx = &s_motors[id];
    if (ctx->state.enabled == 0U)
    {
        (void)Emm42_MotorEnable(id, 1U);
        s_all_enabled = 1U;
        s_ui_dirty    = 1U;
        HAL_Delay(3U);
    }

    ctx->state.dir              = (dir != 0U) ? 1U : 0U;
    ctx->state.target_rpm       = rpm;
    ctx->state.in_position_flag = 0U;
    ctx->last_acc               = acc;
    ctx->last_pulses            = pulses;
    ctx->last_abs               = is_absolute;
    ctx->last_action            = ACT_POS;

    uint8_t hw_dir = Motor_MapHwDir(ctx, ctx->state.dir);
    HAL_StatusTypeDef ret;

    if (ctx->state.protocol == EMM42_PROTO_X42_V2)
    {
        uint32_t ppr     = (ctx->state.pulses_per_rev > 0UL) ? ctx->state.pulses_per_rev : MOTOR_PULSES_PER_REV;
        uint32_t deg_x10 = (uint32_t)(((uint64_t)pulses * 3600ULL) / ppr);
        uint16_t vel_x10 = (rpm > 6500U) ? 65000U : (uint16_t)(rpm * 10U);
        uint8_t cmd[12] = {
            ctx->state.addr,
            CMD_POS_BYPASS_V2,
            hw_dir,
            (uint8_t)(vel_x10 >> 8),
            (uint8_t)(vel_x10 & 0xFFU),
            (uint8_t)(deg_x10 >> 24),
            (uint8_t)(deg_x10 >> 16),
            (uint8_t)(deg_x10 >> 8),
            (uint8_t)(deg_x10 & 0xFFU),
            (is_absolute != 0U) ? 0x01U : 0x00U,
            0x00U,
            MOTOR_CHECKSUM_FIXED
        };
        ret = Motor_SendRaw(ctx, cmd, sizeof(cmd));
    }
    else
    {
        uint8_t cmd[13] = {
            ctx->state.addr,
            CMD_POS_CTRL,
            hw_dir,
            (uint8_t)(rpm >> 8),
            (uint8_t)(rpm & 0xFFU),
            acc,
            (uint8_t)(pulses >> 24),
            (uint8_t)(pulses >> 16),
            (uint8_t)(pulses >> 8),
            (uint8_t)(pulses & 0xFFU),
            (is_absolute != 0U) ? 0x01U : 0x00U,
            0x00U,
            MOTOR_CHECKSUM_FIXED
        };
        ret = Motor_SendRaw(ctx, cmd, sizeof(cmd));
    }

    return ret;
}

HAL_StatusTypeDef Emm42_MotorMoveAngleDeg(MotorId_t id, uint8_t dir, float angle_deg,
                                          uint16_t rpm, uint8_t acc, uint8_t is_absolute)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint32_t pulses = Motor_AngleToPulses(&s_motors[id], angle_deg);
    return Emm42_MotorMovePulses(id, dir, rpm, acc, pulses, is_absolute);
}

HAL_StatusTypeDef Emm42_DualMoveAngleDeg(uint8_t dir1, float angle1_deg,
                                         uint8_t dir2, float angle2_deg,
                                         uint16_t rpm, uint8_t acc)
{
    uint8_t need_en1 = (angle1_deg > 0.0f) && (s_motors[MOTOR_1].state.enabled == 0U);
    uint8_t need_en2 = (angle2_deg > 0.0f) && (s_motors[MOTOR_2].state.enabled == 0U);

    if ((need_en1 != 0U) || (need_en2 != 0U))
    {
        Emm42_SetAllEnable(1U);
        HAL_Delay(3U);
    }

    HAL_StatusTypeDef r1 = HAL_OK;
    HAL_StatusTypeDef r2 = HAL_OK;

    if (angle1_deg > 0.0f)
    {
        r1 = Emm42_MotorMoveAngleDeg(MOTOR_1, dir1, angle1_deg, rpm, acc, 0U);
    }
    if (angle2_deg > 0.0f)
    {
        r2 = Emm42_MotorMoveAngleDeg(MOTOR_2, dir2, angle2_deg, rpm, acc, 0U);
    }

    return ((r1 == HAL_OK) && (r2 == HAL_OK)) ? HAL_OK : HAL_ERROR;
}

HAL_StatusTypeDef CoreXY_MoveLeftTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    if (s_limit_x_triggered != 0U) return HAL_ERROR; /* 左限位触发时仅禁止继续往左(-X) */

    CoreXY_EnsureEnabledAndAnchored();
    float prev_x_mm   = s_cur_x_mm;
    float delta_mm    = turns * COREXY_BELT_MM_PER_REV;
    s_cur_x_mm       -= delta_mm;
    s_jog_start_ms    = HAL_GetTick();
    s_jog_expected_ms = (uint32_t)((turns * 60000.0f) / (float)MOTOR_DEFAULT_RPM) + 120U;
    s_jog_delta_mm    = delta_mm;

    HAL_StatusTypeDef ret = CoreXY_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        CoreXY_NotifyCoordChanged();
    }
    else
    {
        s_cur_x_mm        = prev_x_mm;
        s_jog_expected_ms = 0U;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveRightTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    /* 往右(+X)是远离左限位的脱困方向，绝不因左/前限位触发而拦截！ */
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_cur_x_mm >= (COREXY_MAX_X_MM - 0.01f))
    {
        return HAL_ERROR;
    }
#endif
    CoreXY_EnsureEnabledAndAnchored();
    float prev_x_mm = s_cur_x_mm;
    s_cur_x_mm     += turns * COREXY_BELT_MM_PER_REV;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_cur_x_mm > COREXY_MAX_X_MM)
    {
        s_cur_x_mm = COREXY_MAX_X_MM;
    }
#endif

    HAL_StatusTypeDef ret = CoreXY_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        CoreXY_NotifyCoordChanged();
    }
    else
    {
        s_cur_x_mm = prev_x_mm;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveBackTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    /* 往下/后(+Y)是远离前限位的脱困方向，绝不因前/左限位触发而拦截！ */
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_cur_y_mm >= (COREXY_MAX_Y_MM - 0.01f))
    {
        return HAL_ERROR;
    }
#endif
    CoreXY_EnsureEnabledAndAnchored();
    float prev_y_mm = s_cur_y_mm;
    s_cur_y_mm     += turns * COREXY_BELT_MM_PER_REV;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_cur_y_mm > COREXY_MAX_Y_MM)
    {
        s_cur_y_mm = COREXY_MAX_Y_MM;
    }
#endif

    HAL_StatusTypeDef ret = CoreXY_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        CoreXY_NotifyCoordChanged();
    }
    else
    {
        s_cur_y_mm = prev_y_mm;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveFrontTurns(float turns)
{
    if (turns <= 0.0f) return HAL_OK;
    if (s_limit_y_triggered != 0U) return HAL_ERROR; /* 前限位触发时仅禁止继续往前 */

    CoreXY_EnsureEnabledAndAnchored();
    float prev_y_mm   = s_cur_y_mm;
    float delta_mm    = turns * COREXY_BELT_MM_PER_REV;
    s_cur_y_mm       -= delta_mm;
    s_jog_start_ms    = HAL_GetTick();
    s_jog_expected_ms = (uint32_t)((turns * 60000.0f) / (float)MOTOR_DEFAULT_RPM) + 120U;
    s_jog_delta_mm    = delta_mm;

    HAL_StatusTypeDef ret = CoreXY_MoveToAbsCurrentMM(MOTOR_DEFAULT_RPM, MOTOR_DEFAULT_ACC, 0U);
    if (ret == HAL_OK)
    {
        CoreXY_NotifyCoordChanged();
    }
    else
    {
        s_cur_y_mm        = prev_y_mm;
        s_jog_expected_ms = 0U;
    }
    return ret;
}

HAL_StatusTypeDef CoreXY_MoveDeltaXY_MM(float dx_mm, float dy_mm, uint16_t rpm, uint8_t acc)
{
    if ((dx_mm < -0.01f) && (s_limit_x_triggered != 0U))
    {
        return HAL_ERROR;
    }
    if ((dy_mm > 0.01f) && (s_limit_y_triggered != 0U))
    {
        return HAL_ERROR;
    }
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if ((dx_mm > 0.01f) && (s_cur_x_mm >= COREXY_MAX_X_MM))
    {
        return HAL_ERROR;
    }
    if ((dy_mm < -0.01f) && (s_cur_y_mm >= COREXY_MAX_Y_MM))
    {
        return HAL_ERROR;
    }
#endif

    CoreXY_EnsureEnabledAndAnchored();
    float prev_x_mm = s_cur_x_mm;
    float prev_y_mm = s_cur_y_mm;
    s_cur_x_mm += dx_mm;
    s_cur_y_mm -= dy_mm;
#if (COREXY_SOFT_LIMIT_ENABLE != 0U)
    if (s_cur_x_mm > COREXY_MAX_X_MM)
    {
        s_cur_x_mm = COREXY_MAX_X_MM;
    }
    if (s_cur_y_mm > COREXY_MAX_Y_MM)
    {
        s_cur_y_mm = COREXY_MAX_Y_MM;
    }
#endif

    HAL_StatusTypeDef ret = CoreXY_MoveToAbsCurrentMM(rpm, acc, 0U);
    if (ret == HAL_OK)
    {
        CoreXY_NotifyCoordChanged();
        return HAL_OK;
    }

    s_cur_x_mm = prev_x_mm;
    s_cur_y_mm = prev_y_mm;
    return HAL_ERROR;
}

HAL_StatusTypeDef Emm42_MotorSetVelocity(MotorId_t id, uint8_t dir, uint16_t rpm, uint8_t acc)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorCtx_t *ctx = &s_motors[id];
    ctx->state.dir        = (dir != 0U) ? 1U : 0U;
    ctx->state.target_rpm = rpm;
    ctx->last_acc         = acc;

    if (rpm == 0U)
    {
        return Emm42_MotorStop(id);
    }

    ctx->last_action = ACT_VEL;
    uint8_t hw_dir = Motor_MapHwDir(ctx, ctx->state.dir);

    if (ctx->state.protocol == EMM42_PROTO_X42_V2)
    {
        uint16_t v_ramp = MOTOR_DEFAULT_VRAMP;
        uint8_t cmd[9] = {
            ctx->state.addr,
            CMD_VEL_CTRL,
            hw_dir,
            (uint8_t)(v_ramp >> 8),
            (uint8_t)(v_ramp & 0xFFU),
            (uint8_t)(rpm >> 8),
            (uint8_t)(rpm & 0xFFU),
            0x00U,
            MOTOR_CHECKSUM_FIXED
        };
        return Motor_SendRaw(ctx, cmd, sizeof(cmd));
    }
    else
    {
        uint8_t cmd[8] = {
            ctx->state.addr,
            CMD_VEL_CTRL,
            hw_dir,
            (uint8_t)(rpm >> 8),
            (uint8_t)(rpm & 0xFFU),
            acc,
            0x00U,
            MOTOR_CHECKSUM_FIXED
        };
        return Motor_SendRaw(ctx, cmd, sizeof(cmd));
    }
}

HAL_StatusTypeDef Emm42_MotorStart(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorCtx_t *ctx = &s_motors[id];
    if (ctx->state.enabled == 0U)
    {
        (void)Emm42_MotorEnable(id, 1U);
        s_all_enabled = 1U;
        s_ui_dirty    = 1U;
        HAL_Delay(3U);
    }

    uint16_t rpm = (ctx->state.target_rpm > 0U) ? ctx->state.target_rpm : MOTOR_DEFAULT_RPM;
    HAL_StatusTypeDef ret = Emm42_MotorSetVelocity(id, ctx->state.dir, rpm, ctx->last_acc);
    if (ret == HAL_OK)
    {
        ctx->state.running = 1U;
    }
    return ret;
}

HAL_StatusTypeDef Emm42_MotorStop(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorCtx_t *ctx = &s_motors[id];
    ctx->last_action = ACT_STOP;
    uint8_t hw_dir = Motor_MapHwDir(ctx, ctx->state.dir);

    HAL_StatusTypeDef ret;
    if (ctx->state.protocol == EMM42_PROTO_X42_V2)
    {
        uint16_t v_ramp = MOTOR_DEFAULT_VRAMP;
        uint8_t vel_zero[9] = {
            ctx->state.addr, CMD_VEL_CTRL, hw_dir,
            (uint8_t)(v_ramp >> 8), (uint8_t)(v_ramp & 0xFFU),
            0x00U, 0x00U, 0x00U, MOTOR_CHECKSUM_FIXED
        };
        ret = Motor_SendRaw(ctx, vel_zero, sizeof(vel_zero));
    }
    else
    {
        uint8_t dec = (ctx->last_acc > 0U) ? ctx->last_acc : MOTOR_DEFAULT_DEC;
        uint8_t cmd[8] = {
            ctx->state.addr,
            CMD_VEL_CTRL,
            hw_dir,
            0x00U,
            0x00U,
            dec,
            0x00U,
            MOTOR_CHECKSUM_FIXED
        };
        ret = Motor_SendRaw(ctx, cmd, sizeof(cmd));
    }

    ctx->state.running = 0U;
    return ret;
}

HAL_StatusTypeDef Emm42_MotorEmergencyStop(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    MotorCtx_t *ctx = &s_motors[id];
    ctx->last_action = ACT_STOP;

    uint8_t cmd[5] = {
        ctx->state.addr,
        CMD_STOP_NOW,
        0x98U,
        0x00U,
        MOTOR_CHECKSUM_FIXED
    };
    HAL_StatusTypeDef ret = Motor_SendRaw(ctx, cmd, sizeof(cmd));
    ctx->state.running = 0U;
    return ret;
}

HAL_StatusTypeDef Emm42_MotorToggleRun(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    if (s_motors[id].state.running != 0U)
    {
        return Emm42_MotorStop(id);
    }
    else
    {
        return Emm42_MotorStart(id);
    }
}

HAL_StatusTypeDef Emm42_MotorReadStatusFlags(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint8_t cmd[3] = { s_motors[id].state.addr, CMD_READ_FLAGS, MOTOR_CHECKSUM_FIXED };
    return Motor_SendRaw(&s_motors[id], cmd, sizeof(cmd));
}

HAL_StatusTypeDef Emm42_MotorReadPosition(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint8_t cmd[3] = { s_motors[id].state.addr, CMD_READ_POS, MOTOR_CHECKSUM_FIXED };
    return Motor_SendRaw(&s_motors[id], cmd, sizeof(cmd));
}

HAL_StatusTypeDef Emm42_MotorReadConfig(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint8_t cmd[4] = { s_motors[id].state.addr, CMD_READ_CONFIG, 0x6CU, MOTOR_CHECKSUM_FIXED };
    return Motor_SendRaw(&s_motors[id], cmd, sizeof(cmd));
}

HAL_StatusTypeDef Emm42_MotorClearPosition(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint8_t cmd[4] = { s_motors[id].state.addr, CMD_CLEAR_POS, 0x6DU, MOTOR_CHECKSUM_FIXED };
    return Motor_SendRaw(&s_motors[id], cmd, sizeof(cmd));
}

HAL_StatusTypeDef Emm42_MotorClearStall(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return HAL_ERROR;
    }

    uint8_t cmd[4] = { s_motors[id].state.addr, CMD_CLEAR_STALL, 0x52U, MOTOR_CHECKSUM_FIXED };
    return Motor_SendRaw(&s_motors[id], cmd, sizeof(cmd));
}

void Emm42_MotorSetTargetRPM(MotorId_t id, uint16_t rpm)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.target_rpm = rpm;
        if (s_motors[id].state.running != 0U)
        {
            (void)Emm42_MotorSetVelocity(id, s_motors[id].state.dir, rpm, s_motors[id].last_acc);
        }
    }
}

void Emm42_MotorSetDirection(MotorId_t id, uint8_t dir)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.dir = (dir != 0U) ? 1U : 0U;
        if (s_motors[id].state.running != 0U)
        {
            (void)Emm42_MotorSetVelocity(id, s_motors[id].state.dir,
                                         s_motors[id].state.target_rpm, s_motors[id].last_acc);
        }
    }
}

void Emm42_MotorSetProtocol(MotorId_t id, Emm42_Protocol_t proto)
{
    if (id < MOTOR_COUNT)
    {
        s_motors[id].state.protocol = proto;
    }
}

const MotorState_t *Emm42_GetMotorState(MotorId_t id)
{
    if (id >= MOTOR_COUNT)
    {
        return NULL;
    }
    return &s_motors[id].state;
}

void Emm42_SetAllEnable(uint8_t enable)
{
    uint8_t en = (enable != 0U) ? 1U : 0U;

    if (en != 0U)
    {
        uint8_t clr1 = (s_motors[MOTOR_1].state.enabled == 0U);
        uint8_t clr2 = (s_motors[MOTOR_2].state.enabled == 0U);
        uint8_t clr3 = (s_motors[MOTOR_3].state.enabled == 0U);
        if ((clr1 != 0U) || (clr2 != 0U))
        {
            CoreXY_SyncZeroAnchorHere();
            HAL_Delay(3U);
        }
        if (clr3 != 0U)
        {
            ZHold_SyncZeroAnchorHere();
            HAL_Delay(2U);
        }

        uint8_t cmd1[6] = { s_motors[MOTOR_1].state.addr, CMD_ENABLE_CTRL, 0xABU, 0x01U, 0x00U, MOTOR_CHECKSUM_FIXED };
        uint8_t cmd2[6] = { s_motors[MOTOR_2].state.addr, CMD_ENABLE_CTRL, 0xABU, 0x01U, 0x00U, MOTOR_CHECKSUM_FIXED };
        uint8_t cmd3[6] = { s_motors[MOTOR_3].state.addr, CMD_ENABLE_CTRL, 0xABU, 0x01U, 0x00U, MOTOR_CHECKSUM_FIXED };
        s_motors[MOTOR_1].last_action = ACT_ENABLE;
        s_motors[MOTOR_2].last_action = ACT_ENABLE;
        s_motors[MOTOR_3].last_action = ACT_ENABLE;
        if (Motor_SendRaw(&s_motors[MOTOR_1], cmd1, sizeof(cmd1)) == HAL_OK) s_motors[MOTOR_1].state.enabled = 1U;
        if (Motor_SendRaw(&s_motors[MOTOR_2], cmd2, sizeof(cmd2)) == HAL_OK) s_motors[MOTOR_2].state.enabled = 1U;
        if (Motor_SendRaw(&s_motors[MOTOR_3], cmd3, sizeof(cmd3)) == HAL_OK) s_motors[MOTOR_3].state.enabled = 1U;
    }
    else
    {
        CoreXY_LatchAbortPosition(HAL_GetTick());
        s_demo.state              = DEMO_IDLE;
        s_goto.active             = 0U;
        s_coord_hold_dir          = COORD_HOLD_NONE;
        s_rem_hold_dir            = COORD_HOLD_NONE;
        s_z_hold_dir              = Z_HOLD_NONE;
        s_z_rem_dir               = Z_HOLD_NONE;
        s_rt_rpm                  = 0U;
        s_reanchor_after_estop_ms = 0U;
        s_is_boot_homing          = 0U;
        if (Homing_IsBusy() != 0U)
        {
            s_homing_state = HOMING_IDLE;
        }

        if ((s_motors[MOTOR_1].state.enabled != 0U) ||
            (s_motors[MOTOR_2].state.enabled != 0U) ||
            (s_motors[MOTOR_3].state.enabled != 0U))
        {
            (void)Emm42_MotorEmergencyStop(MOTOR_1);
            (void)Emm42_MotorEmergencyStop(MOTOR_2);
            (void)Emm42_MotorEmergencyStop(MOTOR_3);
            HAL_Delay(2U);
        }

        uint8_t cmd1[6] = { s_motors[MOTOR_1].state.addr, CMD_ENABLE_CTRL, 0xABU, 0x00U, 0x00U, MOTOR_CHECKSUM_FIXED };
        uint8_t cmd2[6] = { s_motors[MOTOR_2].state.addr, CMD_ENABLE_CTRL, 0xABU, 0x00U, 0x00U, MOTOR_CHECKSUM_FIXED };
        uint8_t cmd3[6] = { s_motors[MOTOR_3].state.addr, CMD_ENABLE_CTRL, 0xABU, 0x00U, 0x00U, MOTOR_CHECKSUM_FIXED };
        s_motors[MOTOR_1].last_action = ACT_DISABLE;
        s_motors[MOTOR_2].last_action = ACT_DISABLE;
        s_motors[MOTOR_3].last_action = ACT_DISABLE;
        if (Motor_SendRaw(&s_motors[MOTOR_1], cmd1, sizeof(cmd1)) == HAL_OK)
        {
            s_motors[MOTOR_1].state.enabled = 0U;
            s_motors[MOTOR_1].state.running = 0U;
        }
        if (Motor_SendRaw(&s_motors[MOTOR_2], cmd2, sizeof(cmd2)) == HAL_OK)
        {
            s_motors[MOTOR_2].state.enabled = 0U;
            s_motors[MOTOR_2].state.running = 0U;
        }
        if (Motor_SendRaw(&s_motors[MOTOR_3], cmd3, sizeof(cmd3)) == HAL_OK)
        {
            s_motors[MOTOR_3].state.enabled = 0U;
            s_motors[MOTOR_3].state.running = 0U;
        }
    }

    s_all_enabled = en;
    s_ui_dirty    = 1U;
}

void Emm42_ToggleAllEnable(void)
{
    if ((s_all_enabled != 0U) ||
        (s_motors[MOTOR_1].state.enabled != 0U) ||
        (s_motors[MOTOR_2].state.enabled != 0U))
    {
        Emm42_SetAllEnable(0U);
    }
    else
    {
        Emm42_SetAllEnable(1U);
    }
}

void Emm42_StopAll(void)
{
    CoreXY_LatchAbortPosition(HAL_GetTick());
    s_demo.state  = DEMO_IDLE;
    s_goto.active = 0U;
    s_rt_rpm      = 0U;
    (void)Emm42_MotorStop(MOTOR_1);
    (void)Emm42_MotorStop(MOTOR_2);
    s_ui_dirty = 1U;
}

void Emm42_EmergencyStopAll(void)
{
    uint8_t stop_m3 = ((s_z_hold_dir != Z_HOLD_NONE) || (s_motors[MOTOR_3].state.running != 0U)) ? 1U : 0U;
    CoreXY_LatchAbortPosition(HAL_GetTick());
    s_demo.state  = DEMO_IDLE;
    s_goto.active = 0U;
    s_rt_rpm      = 0U;
    (void)Emm42_MotorEmergencyStop(MOTOR_1);
    (void)Emm42_MotorEmergencyStop(MOTOR_2);
    if (stop_m3 != 0U)
    {
        s_z_hold_dir = Z_HOLD_NONE;
        s_z_rem_dir  = Z_HOLD_NONE;
        (void)Emm42_MotorEmergencyStop(MOTOR_3);
    }
    s_ui_dirty = 1U;
}

uint8_t Emm42_IsAllEnabled(void)
{
    return s_all_enabled;
}

/* ======================== HAL 中断回调函数 ======================== */

void HAL_UART_RxCpltCallback(UART_HandleTypeDef *huart)
{
    if (huart == &huart2)
    {
        uint16_t next_head = (uint16_t)((s_esp_rx_head + 1U) % ESP_RX_RING_SIZE);
        if (next_head != s_esp_rx_tail)
        {
            s_esp_rx_ring[s_esp_rx_head] = s_esp_rx_byte;
            s_esp_rx_head                = next_head;
        }
        if (HAL_UART_Receive_IT(&huart2, &s_esp_rx_byte, 1U) != HAL_OK)
        {
            s_esp_rx_rearm = 1U;
        }
        return;
    }

    MotorCtx_t *ctx = Motor_GetCtxFromUart(huart);
    if (ctx != NULL)
    {
        uint8_t next_head = (uint8_t)((ctx->rx_head + 1U) % RX_RING_SIZE);
        if (next_head != ctx->rx_tail)
        {
            ctx->rx_ring[ctx->rx_head] = ctx->rx_byte;
            ctx->rx_head = next_head;
        }

        if (HAL_UART_Receive_IT(ctx->huart, &ctx->rx_byte, 1U) != HAL_OK)
        {
            ctx->rx_rearm_needed = 1U;
        }
    }
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *huart)
{
    if (huart == &huart2)
    {
        __HAL_UART_CLEAR_OREFLAG(huart);
        if (HAL_UART_Receive_IT(&huart2, &s_esp_rx_byte, 1U) != HAL_OK)
        {
            s_esp_rx_rearm = 1U;
        }
        return;
    }

    MotorCtx_t *ctx = Motor_GetCtxFromUart(huart);
    if (ctx != NULL)
    {
        __HAL_UART_CLEAR_OREFLAG(huart);
        if (HAL_UART_Receive_IT(ctx->huart, &ctx->rx_byte, 1U) != HAL_OK)
        {
            ctx->rx_rearm_needed = 1U;
        }
    }
}

/**
  * @brief 基本定时器 TIM6 1ms 周期中断回调（扫描 X/Y 双限位开关 + 6 个按键）
  */
void HAL_TIM_PeriodElapsedCallback(TIM_HandleTypeDef *htim)
{
    if (htim->Instance == TIM6)
    {
        /* 1. 左限位开关 PC4 3ms 快速滤波：高电平(上拉) = 撞到或未接开关；低电平(GND) = 正常 */
        if (HAL_GPIO_ReadPin(LIMIT_X_GPIO_Port, LIMIT_X_Pin) == LIMIT_TRIG_LEVEL)
        {
            if (s_limit_x_cnt < LIMIT_FILTER_MAX)
            {
                s_limit_x_cnt++;
            }
            if (s_limit_x_cnt >= LIMIT_FILTER_MAX)
            {
                s_limit_x_triggered = 1U;
            }
        }
        else
        {
            if (s_limit_x_cnt > 0U)
            {
                s_limit_x_cnt--;
            }
            if (s_limit_x_cnt == 0U)
            {
                s_limit_x_triggered = 0U;
            }
        }

        /* 2. 前限位开关 PE2 3ms 快速滤波：高电平(上拉) = 撞到或未接开关；低电平(GND) = 正常 */
        if (HAL_GPIO_ReadPin(LIMIT_Y_GPIO_Port, LIMIT_Y_Pin) == LIMIT_TRIG_LEVEL)
        {
            if (s_limit_y_cnt < LIMIT_FILTER_MAX)
            {
                s_limit_y_cnt++;
            }
            if (s_limit_y_cnt >= LIMIT_FILTER_MAX)
            {
                s_limit_y_triggered = 1U;
            }
        }
        else
        {
            if (s_limit_y_cnt > 0U)
            {
                s_limit_y_cnt--;
            }
            if (s_limit_y_cnt == 0U)
            {
                s_limit_y_triggered = 0U;
            }
        }

        /* 3. 六个按键 12ms 饱和积分消抖 + 翻转 LED_G + 实时标记硬件操作反馈至上位机 */
        if (Key_Scan1ms(&s_key1) != 0U)
        {
            HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
            g_key_press_cnt[0]++;
            s_ev_key1          = 1U;
            s_last_hw_key      = 1U;
            s_hw_key_seq++;
            s_esp_telem_urgent = 1U;
        }

        if (Key_Scan1ms(&s_key2) != 0U)
        {
            HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
            g_key_press_cnt[1]++;
            s_ev_key2          = 1U;
            s_last_hw_key      = 2U;
            s_hw_key_seq++;
            s_esp_telem_urgent = 1U;
        }

        if (Key_Scan1ms(&s_key3) != 0U)
        {
            HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
            g_key_press_cnt[2]++;
            s_ev_key3          = 1U;
            s_last_hw_key      = 3U;
            s_hw_key_seq++;
            s_esp_telem_urgent = 1U;
        }

        if (Key_Scan1ms(&s_key4) != 0U)
        {
            HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
            g_key_press_cnt[3]++;
            s_ev_key4          = 1U;
            s_last_hw_key      = 4U;
            s_hw_key_seq++;
            s_esp_telem_urgent = 1U;
        }

        if (Key_Scan1ms(&s_key5) != 0U)
        {
            HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
            g_key_press_cnt[4]++;
            s_ev_key5          = 1U;
            s_last_hw_key      = 5U;
            s_hw_key_seq++;
            s_esp_telem_urgent = 1U;
        }

        if (Key_Scan1ms(&s_key6) != 0U)
        {
            HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
            g_key_press_cnt[5]++;
            s_ev_key6          = 1U;
            s_last_hw_key      = 6U;
            s_hw_key_seq++;
            s_esp_telem_urgent = 1U;
        }
    }
}
