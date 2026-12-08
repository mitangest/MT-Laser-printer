/**
  ******************************************************************************
  * @file    boot_main.c
  * @brief   MT Laser printer Bootloader 主引导程序 (STM32F407VET6 @ 0x08000000, 48KB)
  *
  * 进入 Bootloader 条件：
  *   1. App 收到 OTA_ENTER 写入 RAM Mailbox (0x2001FFC0) 后软复位
  *   2. App 向量表非法或 Sector 3 元数据/全镜像 CRC32 校验不通过
  *   3. 上电 250 ms 静默握手窗口内收到 ESP32 下发的二进制 OTA_CMD_HELLO 帧
  * 否则自动清理外设时钟并无缝跳转至 App (0x08010000)。
  ******************************************************************************
  */

#include "boot_flash.h"
#include "boot_ota.h"
#include "boot_shared.h"
#include "boot_uart.h"
#include "stm32f4xx_hal.h"

#define BOOT_HANDSHAKE_WINDOW_MS    250UL
#define BOOT_READY_BEACON_MS        1000UL

/* Bootloader 自身仅使用状态灯 LED_G (PA15) */
#define BOOT_LED_PORT               GPIOA
#define BOOT_LED_PIN                GPIO_PIN_15

static void BootClock_Config(void)
{
    RCC_OscInitTypeDef osc = {0};
    RCC_ClkInitTypeDef clk = {0};

    __HAL_RCC_PWR_CLK_ENABLE();
    __HAL_PWR_VOLTAGESCALING_CONFIG(PWR_REGULATOR_VOLTAGE_SCALE1);

    /* 优先使用外部 8MHz HSE -> PLL 168MHz；若 HSE 故障降级保留 16MHz HSI 防止变砖 */
    osc.OscillatorType = RCC_OSCILLATORTYPE_HSE;
    osc.HSEState       = RCC_HSE_ON;
    osc.PLL.PLLState   = RCC_PLL_ON;
    osc.PLL.PLLSource  = RCC_PLLSOURCE_HSE;
    osc.PLL.PLLM       = 4;
    osc.PLL.PLLN       = 168;
    osc.PLL.PLLP       = RCC_PLLP_DIV2;
    osc.PLL.PLLQ       = 4;
    if (HAL_RCC_OscConfig(&osc) != HAL_OK)
    {
        return;
    }

    clk.ClockType      = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                         RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
    clk.SYSCLKSource   = RCC_SYSCLKSOURCE_PLLCLK;
    clk.AHBCLKDivider  = RCC_SYSCLK_DIV1;
    clk.APB1CLKDivider = RCC_HCLK_DIV4;
    clk.APB2CLKDivider = RCC_HCLK_DIV2;
    (void)HAL_RCC_ClockConfig(&clk, FLASH_LATENCY_5);
}

static void BootGpio_Init(void)
{
    __HAL_RCC_GPIOA_CLK_ENABLE();

    GPIO_InitTypeDef gpio = {0};
    gpio.Pin   = BOOT_LED_PIN;
    gpio.Mode  = GPIO_MODE_OUTPUT_PP;
    gpio.Pull  = GPIO_NOPULL;
    gpio.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(BOOT_LED_PORT, &gpio);
    HAL_GPIO_WritePin(BOOT_LED_PORT, BOOT_LED_PIN, GPIO_PIN_RESET);
}

static void Boot_JumpToApp(void)
{
    typedef void (*AppEntryFn_t)(void);

    uint32_t app_msp   = *(const volatile uint32_t *)APP_FLASH_BASE;
    uint32_t app_entry = *(const volatile uint32_t *)(APP_FLASH_BASE + 4UL);

    __disable_irq();

    /* 1. 关闭并反初始化 Bootloader 使用的全部外设与 SysTick */
    BootUart_DeInit();
    HAL_GPIO_DeInit(BOOT_LED_PORT, BOOT_LED_PIN);

    SysTick->CTRL = 0UL;
    SysTick->LOAD = 0UL;
    SysTick->VAL  = 0UL;

    /* 2. 清除全部 NVIC 使能位与挂起标志 */
    for (uint32_t i = 0U; i < 8U; i++)
    {
        NVIC->ICER[i] = 0xFFFFFFFFUL;
        NVIC->ICPR[i] = 0xFFFFFFFFUL;
    }

    /* 3. 时钟退回 HSI，避免 App 的 SystemClock_Config() 在已切 PLL 状态下报 HAL_ERROR */
    (void)HAL_RCC_DeInit();

    /* 4. 重定位向量表、重置主栈指针并跳转 App Reset_Handler */
    SCB->VTOR = APP_FLASH_BASE;
    __DSB();
    __ISB();
    __set_MSP(app_msp);

    AppEntryFn_t entry = (AppEntryFn_t)app_entry;
    entry();

    for (;;)
    {
    }
}

int main(void)
{
    SCB->VTOR = BOOT_FLASH_BASE;
    __DSB();
    __ISB();

    HAL_Init();
    BootClock_Config();
    BootGpio_Init();

    uint32_t mb_reason = (uint32_t)BOOT_REASON_NONE;
    uint32_t mb_baud   = 115200UL;
    uint8_t  has_mb    = BootMailbox_ConsumeRequest(&mb_reason, &mb_baud);

    uint32_t app_fw_ver = 0UL;
    uint8_t  has_meta   = 0U;
    uint8_t  app_valid  = BootFlash_ValidateApp(&app_fw_ver, &has_meta);

    uint8_t      stay_in_boot = 0U;
    BootReason_t reason       = BOOT_REASON_NONE;
    uint32_t     init_baud    = 115200UL;

    if (has_mb != 0U)
    {
        stay_in_boot = 1U;
        reason       = (BootReason_t)mb_reason;
        init_baud    = mb_baud;
    }
    else if (app_valid == 0U)
    {
        stay_in_boot = 1U;
        reason       = BOOT_REASON_APP_INVALID;
    }

    BootUart_Init(init_baud);

    /* 若 App 有效且无强进条件，提供 250 ms 静默截停窗口（允许 ESP32 在复位瞬间发 HELLO 截停） */
    if (stay_in_boot == 0U)
    {
        BootOta_Init(BOOT_REASON_HOST_SYNC, app_valid, app_fw_ver, 0U);
        uint32_t win_start = HAL_GetTick();
        while ((HAL_GetTick() - win_start) < BOOT_HANDSHAKE_WINDOW_MS)
        {
            BootOta_Poll(HAL_GetTick());
            if (BootOta_IsHostConnected() != 0U)
            {
                stay_in_boot = 1U;
                reason       = BOOT_REASON_HOST_SYNC;
                break;
            }
        }

        if (stay_in_boot == 0U)
        {
            Boot_JumpToApp();
        }
    }
    else
    {
        BootOta_Init(reason, app_valid, app_fw_ver, 1U);
        BootOta_SendReadyEvent();
    }

    /* 停留在 Bootloader 等待并执行 ESP32 二进制 OTA 升级 */
    uint32_t last_beacon_ms = HAL_GetTick();
    uint32_t last_led_ms    = last_beacon_ms;

    for (;;)
    {
        uint32_t now = HAL_GetTick();
        BootOta_Poll(now);

        if (BootOta_IsRebootRequested() != 0U)
        {
            HAL_Delay(15U);
            NVIC_SystemReset();
        }

        /* 尚未握手前每秒广播一次 OTA_EVT_READY 供 ESP32 自动同步 */
        if ((BootOta_IsHostConnected() == 0U) && ((now - last_beacon_ms) >= BOOT_READY_BEACON_MS))
        {
            last_beacon_ms = now;
            BootOta_SendReadyEvent();
        }

        /* LED_G 状态指示：待机 5 Hz 闪烁，接收写片时 12.5 Hz 快闪 */
        uint32_t led_period = (BootOta_IsReceiving() != 0U) ? 40UL : 100UL;
        if ((now - last_led_ms) >= led_period)
        {
            last_led_ms = now;
            HAL_GPIO_TogglePin(BOOT_LED_PORT, BOOT_LED_PIN);
        }
    }
}
