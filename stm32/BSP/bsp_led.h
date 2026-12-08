/**
  ******************************************************************************
  * @file    bsp_led.h
  * @brief   板载状态指示灯 LED_G (PA15) 硬件抽象接口
  ******************************************************************************
  */

#ifndef __BSP_LED_H
#define __BSP_LED_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

void BspLed_Init(void);
void BspLed_Set(uint8_t on);
void BspLed_Toggle(void);
void BspLed_BootSelfTest(void);

#ifdef __cplusplus
}
#endif

#endif /* __BSP_LED_H */
