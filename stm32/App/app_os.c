/**
  ******************************************************************************
  * @file    app_os.c
  * @brief   FreeRTOS 递归互斥量管理与 OTA 复位前任务冻结实现
  ******************************************************************************
  */

#include "app_os.h"

#if defined(APP_USE_FREERTOS)

#include "FreeRTOS.h"
#include "bsp_buzzer.h"
#include "bsp_reserved_io.h"
#include "bsp_ws2812.h"
#include "main.h"
#include "semphr.h"
#include "task.h"

static SemaphoreHandle_t s_motion_mtx = NULL;
static SemaphoreHandle_t s_host_tx_mtx = NULL;
static SemaphoreHandle_t s_telem_mtx = NULL;

static void LockRecursive(SemaphoreHandle_t mtx)
{
    if ((mtx != NULL) && (xTaskGetSchedulerState() == taskSCHEDULER_RUNNING))
    {
        (void)xSemaphoreTakeRecursive(mtx, portMAX_DELAY);
    }
}

static void UnlockRecursive(SemaphoreHandle_t mtx)
{
    if ((mtx != NULL) && (xTaskGetSchedulerState() == taskSCHEDULER_RUNNING))
    {
        (void)xSemaphoreGiveRecursive(mtx);
    }
}

void AppOs_Init(void)
{
    if (s_motion_mtx == NULL)
    {
        s_motion_mtx = xSemaphoreCreateRecursiveMutex();
    }
    if (s_host_tx_mtx == NULL)
    {
        s_host_tx_mtx = xSemaphoreCreateRecursiveMutex();
    }
    if (s_telem_mtx == NULL)
    {
        s_telem_mtx = xSemaphoreCreateRecursiveMutex();
    }

    if ((s_motion_mtx == NULL) || (s_host_tx_mtx == NULL) || (s_telem_mtx == NULL))
    {
        Error_Handler();
    }
}

void AppOs_LockMotion(void)
{
    LockRecursive(s_motion_mtx);
}

void AppOs_UnlockMotion(void)
{
    UnlockRecursive(s_motion_mtx);
}

void AppOs_LockHostTx(void)
{
    LockRecursive(s_host_tx_mtx);
}

void AppOs_UnlockHostTx(void)
{
    UnlockRecursive(s_host_tx_mtx);
}

void AppOs_LockTelemetry(void)
{
    LockRecursive(s_telem_mtx);
}

void AppOs_UnlockTelemetry(void)
{
    UnlockRecursive(s_telem_mtx);
}

void AppOs_EnterOtaResetLockdown(void)
{
    /* 按严格锁序等其他任务退出各自临界区，再关闭预留输出并挂起调度器 */
    LockRecursive(s_telem_mtx);
    LockRecursive(s_motion_mtx);
    LockRecursive(s_host_tx_mtx);

    BspReservedIO_AllOff();
    BspBuzzer_Off();

    /* 进 Bootloader 前关闭 64 颗 WS2812B 并等待该帧 DMA (2.2 ms) 发完，避免复位时灯带定格 */
    if (BspWs2812_IsReady() != 0U)
    {
        (void)BspWs2812_SetAll(0U, 0U, 0U);
        BspWs2812_SetBrightness(0U);
        if (BspWs2812_ShowBlocking(5U) == HAL_OK)
        {
            uint32_t wait_start = HAL_GetTick();
            while ((BspWs2812_IsBusy() != 0U) && ((uint32_t)(HAL_GetTick() - wait_start) < 5U))
            {
            }
        }
    }

    if (xTaskGetSchedulerState() == taskSCHEDULER_RUNNING)
    {
        vTaskSuspendAll();
    }
}

#endif /* APP_USE_FREERTOS */
