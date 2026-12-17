/**
  ******************************************************************************
  * @file    bsp_buzzer.h
  * @brief   PB11 (TIM2_CH4, AF1) 无源蜂鸣器底层 PWM 驱动接口
  *
  * 硬件约束（STM32F407VET6 LQFP100）：
  *   - 引脚：PB11（脚 48，GPIO_AF1_TIM2，推挽 + 内部下拉）
  *   - 定时器：TIM2（APB1 定时器时钟 84 MHz，PSC=83 -> 1 MHz 计数时钟，开启 ARR 预装载）
  *   - 通道：TIM_CHANNEL_4，PWM1 高有效，初始 CCR4=0（静音），发声默认 50% 占空比
  ******************************************************************************
  */
#ifndef BSP_BUZZER_H
#define BSP_BUZZER_H

#include "main.h"
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define BSP_BUZZER_TIMER_CLK_HZ     1000000UL   /* TIM2 预分频后计数频率：84 MHz / (83 + 1) = 1 MHz */
#define BSP_BUZZER_MIN_FREQ_HZ      100U        /* 允许发声最低频率 (Hz) */
#define BSP_BUZZER_MAX_FREQ_HZ      10000U      /* 允许发声最高频率 (Hz) */
#define BSP_BUZZER_DEFAULT_FREQ_HZ  2700U       /* 常见无源蜂鸣器谐振频点 (Hz) */
#define BSP_BUZZER_DEFAULT_DUTY     500U        /* 默认 50.0% 占空比（千分比，声压最大） */
#define BSP_BUZZER_DUTY_MAX         1000U

/* 初始化 PB11 (TIM2_CH4) 无源蜂鸣器（须在 MX_TIM2_Init 之后调用；启动 PWM 并置 0% 静音） */
HAL_StatusTypeDef BspBuzzer_Init(void);
uint8_t           BspBuzzer_IsReady(void);

/* 基础变频发声接口：freq_hz=0 或 duty_permille=0 时静音；超范围返回 HAL_ERROR 并保持原状态 */
HAL_StatusTypeDef BspBuzzer_SetTone(uint16_t freq_hz, uint16_t duty_permille);
HAL_StatusTypeDef BspBuzzer_On(uint16_t freq_hz);
void              BspBuzzer_Off(void);

/* 当前硬件发声状态查询 */
uint8_t           BspBuzzer_IsActive(void);
uint16_t          BspBuzzer_GetFreqHz(void);

/* 阻塞短鸣（用于 OTA_ENTER 冻结 RTOS 调度器后、复位进入 Bootloader 前的提示音） */
void              BspBuzzer_BeepBlocking(uint16_t freq_hz, uint32_t duration_ms);

#ifdef __cplusplus
}
#endif

#endif /* BSP_BUZZER_H */
