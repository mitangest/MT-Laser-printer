/**
  ******************************************************************************
  * @file    bsp_led.c
  * @brief   板载运行状态指示灯 LED_G (PB10，高电平亮) 驱动实现
  ******************************************************************************
  */

#include "bsp_led.h"
#include "main.h"

void BspLed_Init(void)
{
    HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, GPIO_PIN_RESET);
}

void BspLed_Set(uint8_t on)
{
    HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, (on != 0U) ? GPIO_PIN_SET : GPIO_PIN_RESET);
}

void BspLed_Toggle(void)
{
    HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
}

void BspLed_BootSelfTest(void)
{
    /* 上电快闪 2 下作为硬件自检提示 */
    for (uint8_t k = 0U; k < 4U; k++)
    {
        HAL_GPIO_TogglePin(LED_G_GPIO_Port, LED_G_Pin);
        HAL_Delay(60U);
    }
    HAL_GPIO_WritePin(LED_G_GPIO_Port, LED_G_Pin, GPIO_PIN_RESET);
}
