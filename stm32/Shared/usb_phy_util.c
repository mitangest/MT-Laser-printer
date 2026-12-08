/**
  ******************************************************************************
  * @file    usb_phy_util.c
  * @brief   STM32F407 USB_OTG_FS PHY 强制软断连实现（兼容板载外置 R6=1.5kΩ 上拉）
  ******************************************************************************
  */

#include "usb_phy_util.h"
#include "stm32f4xx_hal.h"

void UsbPhy_ForceDisconnectPulse(uint32_t low_ms)
{
    __HAL_RCC_GPIOA_CLK_ENABLE();

    GPIO_InitTypeDef gpio = {0};
    gpio.Pin   = GPIO_PIN_12;
    gpio.Mode  = GPIO_MODE_OUTPUT_PP;
    gpio.Pull  = GPIO_NOPULL;
    gpio.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOA, &gpio);

    /* 拉低 PA12 (D+)：即使板载 R6(1.5kΩ->3V3) 已焊接，也仅灌入 2.2mA 电流且可可靠拉低总线 */
    HAL_GPIO_WritePin(GPIOA, GPIO_PIN_12, GPIO_PIN_RESET);
    if (low_ms > 0U)
    {
        HAL_Delay(low_ms);
    }

    HAL_GPIO_DeInit(GPIOA, GPIO_PIN_12);
}
