/**
  ******************************************************************************
  * @file    app_main.c
  * @brief   应用顶层装配、模块依赖注入与 FreeRTOS 多任务体实现
  ******************************************************************************
  */

#include "app_main.h"
#include "FreeRTOS.h"
#include "app_buzzer.h"
#include "app_config.h"
#include "app_nvm.h"
#include "app_os.h"
#include "app_rgb.h"
#include "bsp_buzzer.h"
#include "bsp_led.h"
#include "bsp_reserved_io.h"
#include "bsp_sht4x.h"
#include "bsp_uart_bus.h"
#include "bsp_ws2812.h"
#include "emm42_motor.h"
#include "host_link.h"
#include "motion_manager.h"
#include "task.h"
#include "telemetry.h"
#include <string.h>

static volatile uint8_t s_usb_ready = 0U;

static void App_ForceLaserOff(void)
{
    (void)BspReservedIO_SetLaserDuty(0U);
}

static void App_SetLaserDuty(uint16_t permille)
{
    (void)BspReservedIO_SetLaserDuty(permille);
}

static void App_SetFanEnable(uint8_t enabled)
{
    (void)BspReservedIO_SetFanEnable(enabled);
}

static void App_OnMotionEvent(const char *event_code, const char *detail)
{
    HostLink_SendEvent(event_code, detail);
    if (event_code == NULL)
    {
        return;
    }

    if (strcmp(event_code, "PRINT_DONE") == 0)
    {
        /* 仅当未开启整任务 JOB=START 会话时，单阶段完成直接短鸣；多阶段任务由 JOB=END 统一鸣叫一次 */
        if (HostLink_IsJobSessionActive() == 0U)
        {
            AppBuzzer_NotifyPrintDone();
        }
    }
    else if (strcmp(event_code, "HOME_DONE") == 0)
    {
        /* 手动/开机校准完成短鸣 0.5 s；打印任务前自动回零期间不重复鸣叫 */
        if (HostLink_IsJobSessionActive() == 0U)
        {
            AppBuzzer_NotifyCalibDone();
        }
    }
    else if ((strcmp(event_code, "Z_HOME_DONE") == 0) &&
             (Motion_GetMode() != MOTION_MODE_HOMING))
    {
        /* 单独 Z 轴校准完成时短鸣 0.5 s；一键 XYZ 校准或任务会话内不重复提示 */
        if (HostLink_IsJobSessionActive() == 0U)
        {
            AppBuzzer_NotifyCalibDone();
        }
    }
    else if ((strcmp(event_code, "HOME_FAIL") == 0) ||
             (strcmp(event_code, "HOME_ABORT") == 0) ||
             (strcmp(event_code, "Z_HOME_FAIL") == 0) ||
             (strcmp(event_code, "Z_HOME_ABORT") == 0) ||
             (strcmp(event_code, "PRINT_FAULT") == 0))
    {
        if (strcmp(event_code, "PRINT_FAULT") == 0)
        {
            HostLink_ClearJobSession();
        }
        AppBuzzer_NotifyStop();
    }
}

/* ======================== 顶层初始化 ======================== */

void App_Init(void)
{
    /* 1. 板级硬件与串口 DMA 总线初始化（安全默认：激光 0%、蜂鸣器静音、风扇低电平关、LED 灭、WS2812B 灭） */
    if (BspReservedIO_Init() != HAL_OK) Error_Handler();
    if (BspBuzzer_Init() != HAL_OK) Error_Handler();
    AppBuzzer_Init();
    BspLed_Init();
    if (BspWs2812_Init() != HAL_OK) Error_Handler();
    AppRgb_Init();
    BspSht4x_Init();
    BspUart_Init();
    Emm42Motor_InitAll();

    /* 2. 初始化 USB 主机通信协议与遥测模块 */
    HostLink_Init();
    Telemetry_Init();

    /* 3. 初始化统一运动状态机仲裁器并注入事件/遥测/激光/排烟钩子 */
    MotionHooks_t motion_hooks = {
        .notify_event  = App_OnMotionEvent,
        .notify_urgent = Telemetry_RequestUrgent,
        .laser_off     = App_ForceLaserOff,
        .set_laser     = App_SetLaserDuty,
        .set_fan       = App_SetFanEnable
    };
    Motion_Init(&motion_hooks);

    /* 3.5 从内部 Flash Sector 7 恢复掉电保存的 Z/XY 电流与回零阈值 */
    {
        ZCurrentConfig_t      z_nvm;
        XYOvercurrentConfig_t xy_nvm;
        if (AppNvm_LoadThresholds(&z_nvm, &xy_nvm) != 0U)
        {
            (void)Motion_SetZConfig(&z_nvm);
            (void)Motion_SetXYOvercurrentConfig(&xy_nvm);
        }
    }

    /* 4. 预读三路电机真实细分配置及 XY 双电机位置环 PID */
    (void)Emm42Motor_ReadConfig(MOTOR_1);
    (void)Emm42Motor_ReadConfig(MOTOR_2);
    (void)Emm42Motor_ReadConfig(MOTOR_3);
    HAL_Delay(15U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());
    (void)Emm42Motor_ReadPid(MOTOR_1);
    (void)Emm42Motor_ReadPid(MOTOR_2);
    HAL_Delay(15U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());
    (void)Emm42Motor_ReadVersion(MOTOR_1);
    (void)Emm42Motor_ReadVersion(MOTOR_2);
    HAL_Delay(15U);
    Emm42Motor_ProcessAllRx(HAL_GetTick());

    s_usb_ready = 0U;
}

void App_RtosInit(void)
{
    AppOs_Init();
}

/* ======================== FreeRTOS 四大业务任务 ======================== */

void App_TaskComm(void)
{
    /* StartDefaultTask 已完成 MX_USB_DEVICE_Init()，此处宣告 App 就绪、放行其余任务并短鸣 0.5 s 提示开机完成 */
    HostLink_SendEvent("BOOT", "APP_READY,VER=" APP_FW_VERSION_STR);
    s_usb_ready = 1U;
    AppBuzzer_NotifyBootReady();

    TickType_t last_wake = xTaskGetTickCount();
    for (;;)
    {
        uint32_t now = HAL_GetTick();

        AppOs_LockMotion();
        Emm42Motor_ProcessAllRx(now);
        AppOs_UnlockMotion();

        HostLink_ProcessRx(now);

        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(1U));
    }
}

void App_TaskMotion(void)
{
    while (s_usb_ready == 0U)
    {
        vTaskDelay(pdMS_TO_TICKS(1U));
    }

    TickType_t last_wake    = xTaskGetTickCount();
    uint32_t   last_ctrl_ms = HAL_GetTick();
    uint32_t   last_ka_ms   = last_ctrl_ms;

    for (;;)
    {
        uint32_t now = HAL_GetTick();

        /* 1 ms 高频安全守护：急停后编码器重锚定 */
        Motion_SafetyTick(now);

        /* 10 ms 固定相位运动控制节拍：定步累加防 TIM6/SysTick 1 ms 拍频累积漂移，大滞后时重同步 */
        uint32_t ctrl_elapsed = (uint32_t)(now - last_ctrl_ms);
        if (ctrl_elapsed >= COORD_HOLD_DT_MS)
        {
            if (ctrl_elapsed >= 30U)
            {
                last_ctrl_ms = now;
            }
            else
            {
                last_ctrl_ms += COORD_HOLD_DT_MS;
            }
            Motion_ControlTick(now);
        }

        /* 500 ms 保活维护：未就绪电机 0x42 真实细分重试 */
        if ((uint32_t)(now - last_ka_ms) >= 500U)
        {
            last_ka_ms = now;
            Motion_KeepAliveTick(now);
        }

        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(1U));
    }
}

void App_TaskTelemetry(void)
{
    while (s_usb_ready == 0U)
    {
        vTaskDelay(pdMS_TO_TICKS(5U));
    }

    TickType_t last_wake = xTaskGetTickCount();
    for (;;)
    {
        Telemetry_Tick(HAL_GetTick());
        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(25U));
    }
}

void App_TaskLed(void)
{
    /* PB10 运行状态灯保持 0.5 Hz（1000 ms 翻转），PB4 64 颗 WS2812B 按 25 ms 刷新灯效与安全覆盖 */
    BspLed_Set(1U);
    uint32_t   last_led_ms = HAL_GetTick();
    TickType_t last_wake   = xTaskGetTickCount();
    for (;;)
    {
        uint32_t now = HAL_GetTick();
        if ((uint32_t)(now - last_led_ms) >= APP_LED_HALF_PERIOD_MS)
        {
            last_led_ms = now;
            BspLed_Toggle();
        }

        BspSht4x_Poll(now);
        {
            BspSht4xReading_t sht;
            BspSht4x_GetReading(&sht);
            Motion_UpdateTemperature(sht.temp_deci_c, sht.valid, now);
        }

        MotionSnapshot_t snap;
        Motion_GetSnapshot(&snap);
        uint8_t motion_active = ((snap.hold_dir != COORD_HOLD_NONE) ||
                                 (snap.z_active != 0U) ||
                                 (snap.goto_active != 0U) ||
                                 (snap.homing_active != 0U) ||
                                 (snap.mode == MOTION_MODE_PRINT)) ? 1U : 0U;

        if (snap.over_temp != 0U)
        {
            AppRgb_SetEstopActive(1U);
        }
        AppRgbHint_t hint = APP_RGB_HINT_NONE;
        if ((snap.print_state == (uint8_t)PRINT_STATE_PAUSED) ||
            (snap.print_state == (uint8_t)PRINT_STATE_PAUSING))
        {
            hint = APP_RGB_HINT_PRINT_PAUSED;
        }
        else if ((snap.print_state == (uint8_t)PRINT_STATE_BUFFERING) ||
                 (snap.print_state == (uint8_t)PRINT_STATE_RUNNING))
        {
            hint = APP_RGB_HINT_PRINT_ACTIVE;
        }
        else if (snap.aim_active != 0U)
        {
            hint = APP_RGB_HINT_AIM;
        }
        else if ((snap.print_state == (uint8_t)PRINT_STATE_COMPLETED) &&
                 (HostLink_IsJobSessionActive() == 0U))
        {
            hint = APP_RGB_HINT_PRINT_DONE;
        }
        AppRgb_SetSystemHint(hint);
        AppRgb_Tick(now, HostLink_IsSessionReady(), motion_active, BspReservedIO_GetLaserDuty());

        AppBuzzer_Tick(now);

        vTaskDelayUntil(&last_wake, pdMS_TO_TICKS(25U));
    }
}

void App_Loop(void)
{
    /* FreeRTOS 接管调度，osKernelStart() 不会返回此函数 */
}
