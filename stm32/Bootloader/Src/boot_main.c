/**
  ******************************************************************************
  * @file    boot_main.c
  * @brief   MT Laser printer Bootloader 主引导程序 (STM32F407VET6 @ 0x08000000, 48KB)
  *
  * 进入 Bootloader 条件：
  *   1. App 收到 OTA_ENTER 写入 RAM Mailbox (0x2001FFC0) 后软复位
  *   2. App 向量表非法或 Sector 3 元数据/全镜像 CRC32 校验不通过
  *   3. 上电 2500 ms USB 握手窗口内收到有效升级帧
  * 否则自动清理外设时钟并无缝跳转至 App (0x08010000)。
  ******************************************************************************
  */

#include "boot_flash.h"
#include "boot_ota.h"
#include "boot_shared.h"
#include "boot_usb.h"
#include "main.h"

#define BOOT_HANDSHAKE_WINDOW_MS    2500UL
#define BOOT_READY_BEACON_MS        1000UL
#define BOOT_LED_BLINK_MS           100UL   /* Bootloader 状态灯快闪：每 100ms 翻转（5 Hz） */

static uint32_t s_last_led_ms = 0UL;

void Error_Handler(void)
{
    __disable_irq();
    for (;;) { } /* USB requires a functioning HSE / PLL; recover through SWD. */
}

static void BootClock_Config(void)
{
    RCC_OscInitTypeDef osc = {0};
    RCC_ClkInitTypeDef clk = {0};

    __HAL_RCC_PWR_CLK_ENABLE();
    __HAL_PWR_VOLTAGESCALING_CONFIG(PWR_REGULATOR_VOLTAGE_SCALE1);

    /* 外部 8MHz HSE -> SYSCLK 168MHz / USB 48MHz；时钟失败停留故障入口 */
    osc.OscillatorType = RCC_OSCILLATORTYPE_HSE;
    osc.HSEState       = RCC_HSE_ON;
    osc.PLL.PLLState   = RCC_PLL_ON;
    osc.PLL.PLLSource  = RCC_PLLSOURCE_HSE;
    osc.PLL.PLLM       = 4;
    osc.PLL.PLLN       = 168;
    osc.PLL.PLLP       = RCC_PLLP_DIV2;
    osc.PLL.PLLQ       = 7;
    if (HAL_RCC_OscConfig(&osc) != HAL_OK)
    {
        Error_Handler();
    }

    clk.ClockType      = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                         RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
    clk.SYSCLKSource   = RCC_SYSCLKSOURCE_PLLCLK;
    clk.AHBCLKDivider  = RCC_SYSCLK_DIV1;
    clk.APB1CLKDivider = RCC_HCLK_DIV4;
    clk.APB2CLKDivider = RCC_HCLK_DIV2;
    if (HAL_RCC_ClockConfig(&clk, FLASH_LATENCY_5) != HAL_OK) Error_Handler();
}

/* PA3 (激光 PWM)、PA15 (排烟风扇高电平启动) 与 PB11 (无源蜂鸣器) 在 Bootloader 期间持续保持低电平关闭。 */
static void BootReservedOutputs_Init(void)
{
    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_GPIOB_CLK_ENABLE();
    HAL_GPIO_WritePin(GPIOA, LASER_PWM_Pin | FAN_Pin, GPIO_PIN_RESET);
    HAL_GPIO_WritePin(BUZZER_PWM_GPIO_Port, BUZZER_PWM_Pin, GPIO_PIN_RESET);
    GPIO_InitTypeDef gpio = {0};
    gpio.Pin = LASER_PWM_Pin | FAN_Pin;
    gpio.Mode = GPIO_MODE_OUTPUT_PP;
    gpio.Pull = GPIO_NOPULL;
    gpio.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOA, &gpio);

    gpio.Pin = BUZZER_PWM_Pin;
    gpio.Mode = GPIO_MODE_OUTPUT_PP;
    gpio.Pull = GPIO_PULLDOWN;
    gpio.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(BUZZER_PWM_GPIO_Port, &gpio);
}

/* 运行状态指示灯 LED_G (PB10，高电平亮)：Bootloader 模式下以 5 Hz 快闪提示。 */
static void BootLed_Init(void)
{
    __HAL_RCC_GPIOB_CLK_ENABLE();
    HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, GPIO_PIN_SET);
    GPIO_InitTypeDef gpio = {0};
    gpio.Pin = LED_G_Pin;
    gpio.Mode = GPIO_MODE_OUTPUT_PP;
    gpio.Pull = GPIO_NOPULL;
    gpio.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(LED_G_GPIO_Port, &gpio);
    s_last_led_ms = HAL_GetTick();
}

static void BootLed_Poll(uint32_t now)
{
    if ((uint32_t)(now - s_last_led_ms) >= BOOT_LED_BLINK_MS)
    {
        s_last_led_ms = now;
        HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
    }
}

__attribute__((naked, noreturn)) static void Boot_EnterApp(uint32_t msp, uint32_t entry)
{
    /* No C stack access after replacing MSP: r0/r1 are the AAPCS arguments. */
    __asm volatile ("msr msp, r0\n"
                    "dsb\n"
                    "isb\n"
                    "bx r1\n");
}

static void Boot_JumpToApp(void)
{
    uint32_t app_msp   = *(const volatile uint32_t *)APP_FLASH_BASE;
    uint32_t app_entry = *(const volatile uint32_t *)(APP_FLASH_BASE + 4UL);

    HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, GPIO_PIN_RESET);
    BootUsb_DeInit(); /* 软断连脉冲依赖 SysTick 延时 */

    /* 1. 先在开中断状态下将时钟退回 HSI，保证 HAL_RCC_DeInit() 内部超时检测依赖的 HAL_GetTick() 正常 */
    (void)HAL_RCC_DeInit();

    /* 2. 关闭全局中断后彻底关闭 SysTick 并清除 SysTick/PendSV 挂起位（HAL_RCC_DeInit() 会重新开启 SysTick） */
    __disable_irq();
    SysTick->CTRL = 0UL;
    SysTick->LOAD = 0UL;
    SysTick->VAL  = 0UL;
    SCB->ICSR     = SCB_ICSR_PENDSTCLR_Msk | SCB_ICSR_PENDSVCLR_Msk;

    /* 3. 清除全部 NVIC 使能位与挂起标志 */
    for (uint32_t i = 0U; i < 8U; i++)
    {
        NVIC->ICER[i] = 0xFFFFFFFFUL;
        NVIC->ICPR[i] = 0xFFFFFFFFUL;
    }

    /* 4. 重定位向量表、重置主栈指针并跳转 App Reset_Handler */
    SCB->VTOR = APP_FLASH_BASE;
    __DSB();
    __ISB();
    Boot_EnterApp(app_msp, app_entry);
}

int main(void)
{
    SCB->VTOR = BOOT_FLASH_BASE;
    __DSB();
    __ISB();

    HAL_Init();
    BootReservedOutputs_Init();
    BootLed_Init();
    BootClock_Config();

    uint32_t mb_reason = (uint32_t)BOOT_REASON_NONE;
    uint8_t  has_mb    = BootMailbox_ConsumeRequest(&mb_reason, NULL);

    uint32_t app_fw_ver = 0UL;
    uint8_t  has_meta   = 0U;
    uint8_t  app_valid  = BootFlash_ValidateApp(&app_fw_ver, &has_meta);

    uint8_t      stay_in_boot = 0U;
    BootReason_t reason       = BOOT_REASON_NONE;

    if (has_mb != 0U)
    {
        stay_in_boot = 1U;
        reason       = (BootReason_t)mb_reason;
    }
    else if (app_valid == 0U)
    {
        stay_in_boot = 1U;
        reason       = BOOT_REASON_APP_INVALID;
    }

    BootUsb_Init();

    /* 若 App 有效且无强进条件，提供 2500 ms USB 枚举与 HELLO 截停窗口 */
    if (stay_in_boot == 0U)
    {
        BootOta_Init(BOOT_REASON_HOST_SYNC, app_valid, app_fw_ver);
        uint32_t win_start = HAL_GetTick();
        while ((HAL_GetTick() - win_start) < BOOT_HANDSHAKE_WINDOW_MS)
        {
            uint32_t now = HAL_GetTick();
            BootLed_Poll(now);
            BootOta_Poll(now);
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
        BootOta_Init(reason, app_valid, app_fw_ver);
        BootOta_SendReadyEvent();
    }

    /* 停留在 Bootloader 等待并执行 USB CDC 二进制 OTA 升级 */
    uint32_t last_beacon_ms = HAL_GetTick();

    for (;;)
    {
        uint32_t now = HAL_GetTick();
        BootLed_Poll(now);
        BootOta_Poll(now);

        if (BootOta_IsRebootRequested() != 0U)
        {
            HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, GPIO_PIN_RESET);
            HAL_Delay(30U);
            BootUsb_DeInit();
            NVIC_SystemReset();
        }

        /* 尚未握手前每秒广播一次 OTA_EVT_READY 供 USB 主机自动同步 */
        if ((BootOta_IsHostConnected() == 0U) && ((now - last_beacon_ms) >= BOOT_READY_BEACON_MS))
        {
            last_beacon_ms = now;
            BootOta_SendReadyEvent();
        }

    }
}
