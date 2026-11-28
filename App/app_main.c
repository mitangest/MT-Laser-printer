/**
  ******************************************************************************
  * @file    app_main.c
  * @brief   应用顶层装配、模块依赖注入与 6 路周期任务注册
  ******************************************************************************
  */

#include "app_main.h"
#include "app_config.h"
#include "bsp_input.h"
#include "bsp_led.h"
#include "bsp_oled_ssd1306.h"
#include "bsp_uart_bus.h"
#include "emm42_ctrl.h"
#include "emm42_motor.h"
#include "esp_link.h"
#include "motion_manager.h"
#include "oled_menu.h"
#include "scheduler.h"
#include "telemetry.h"

/* ======================== TIM6 按键 ISR 即时回调 ======================== */

static void OnHardwareKeyPressed(uint8_t key_num_1based)
{
    (void)key_num_1based;
    BspLed_Toggle();
    Telemetry_RequestUrgent();
}

/* ======================== 6 个分层调度任务体 ======================== */

/* 任务 1 (0ms 实时轮询)：排空三路电机应答帧 + ESP32-B 反向控制指令 */
static void Task_CommRxPoll(uint32_t now)
{
    Emm42Motor_ProcessAllRx(now);
    EspLink_ProcessRx(now);
}

/* 任务 2 (1ms 高频安全)：回零限位响应、长按/演示/点动防撞急停、急停重锚定 */
static void Task_MotionSafety(uint32_t now)
{
    Motion_SafetyTick(now);
}

/* 任务 3 (10ms 运动控制)：菜单1长按/360°摇杆、Z轴100Hz角度环、GOTO与图形插补 */
static void Task_MotionControl(uint32_t now)
{
    Motion_ControlTick(now);
}

/* 任务 4 (500ms 保活维护)：上电松轴守护 + 未就绪电机 0x42 真实细分重试 */
static void Task_KeepAlive(uint32_t now)
{
    Motion_KeepAliveTick(now);
}

/* 任务 5 (25ms 节流遥测)：ESP32-B 实时坐标/速度/按键异步非阻塞上报 */
static void Task_Telemetry(uint32_t now)
{
    Telemetry_Tick(now);
}

/* 任务 6 (10ms 人机交互)：6 路按键路由、三级菜单渲染与 OLED 单页步进非阻塞刷新 */
static void Task_UiMenu(uint32_t now)
{
    OledMenu_Tick(now);
}

/* ======================== 顶层初始化与主循环 ======================== */

void App_Init(void)
{
    /* 1. 板级硬件与串口总线初始化 */
    BspLed_Init();
    BspUart_Init();
    Emm42Motor_InitAll();
    BspLed_BootSelfTest();

    /* 2. 按键、限位初值与 ISR 通知钩子 */
    BspInput_Init();
    BspInput_SetKeyNotifyCallback(OnHardwareKeyPressed);

    /* 3. 初始化 UI、遥测与 ESP 协议（互相仅通过函数指针表通信，无循环依赖） */
    OledMenu_Init(Telemetry_RequestUrgent);

    TelemetryUiHooks_t telem_hooks = {
        .get_cur_menu    = OledMenu_GetCurMenu,
        .get_demo_cursor = OledMenu_GetDemoCursor
    };
    Telemetry_Init(&telem_hooks);

    EspLinkUiHooks_t esp_hooks = {
        .get_demo_cursor = OledMenu_GetDemoCursor,
        .set_demo_cursor = OledMenu_SetDemoCursor,
        .switch_menu     = OledMenu_SwitchFromRemote
    };
    EspLink_Init(&esp_hooks);

    /* 4. 初始化统一运动状态机仲裁器并注入 UI/遥测事件钩子 */
    MotionHooks_t motion_hooks = {
        .set_toast     = OledMenu_SetToast,
        .request_menu  = OledMenu_RequestMenu,
        .mark_ui_dirty = OledMenu_MarkDirty,
        .notify_urgent = Telemetry_RequestUrgent
    };
    Motion_Init(&motion_hooks);

    /* 5. 预读三路电机真实细分配置 */
    (void)Emm42Motor_ReadConfig(MOTOR_1);
    (void)Emm42Motor_ReadConfig(MOTOR_2);
    (void)Emm42Motor_ReadConfig(MOTOR_3);
    HAL_Delay(15U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    /* 6. 启动上电自动 XY 双轴精校并初始化 OLED 立即刷新首帧 */
    Motion_StartBootHoming(HAL_GetTick());
    OLED_Init();
    OledMenu_MarkDirty(2U);

    /* 7. 初始化调度器并按分层频率注册 6 项协作式任务 */
    Scheduler_Init();
    (void)Scheduler_Register("rx_poll",   Task_CommRxPoll,    0U);
    (void)Scheduler_Register("safety",    Task_MotionSafety,  1U);
    (void)Scheduler_Register("motion",    Task_MotionControl, 10U);
    (void)Scheduler_Register("keepalive", Task_KeepAlive,     500U);
    (void)Scheduler_Register("telemetry", Task_Telemetry,     25U);
    (void)Scheduler_Register("ui_menu",   Task_UiMenu,        10U);

    /* 8. 启动 TIM6 1ms 按键消抖与限位滤波中断 */
    BspInput_StartTimer();
}

void App_Loop(void)
{
    Scheduler_RunOnce();
}

/* ======================== 兼容旧版 main.c 入口 ======================== */

void Emm42_Init(void)
{
    App_Init();
}

void Emm42_Process(void)
{
    App_Loop();
}
