/**
  ******************************************************************************
  * @file    bsp_buzzer.c
  * @brief   PB11 (TIM2_CH4) 无源蜂鸣器底层 PWM 驱动实现
  ******************************************************************************
  */
#include "bsp_buzzer.h"
#include "tim.h"

static volatile uint8_t  s_ready   = 0U;
static volatile uint8_t  s_active  = 0U;
static volatile uint16_t s_freq_hz = 0U;

void BspBuzzer_Off(void)
{
    if (htim2.Instance == TIM2)
    {
        __HAL_TIM_SET_COMPARE(&htim2, TIM_CHANNEL_4, 0U);
    }
    s_active  = 0U;
    s_freq_hz = 0U;
}

HAL_StatusTypeDef BspBuzzer_Init(void)
{
    if (s_ready != 0U)
    {
        return HAL_OK;
    }
    if (htim2.Instance != TIM2)
    {
        return HAL_ERROR;
    }

    BspBuzzer_Off();
    HAL_StatusTypeDef st = HAL_TIM_PWM_Start(&htim2, TIM_CHANNEL_4);
    if (st != HAL_OK)
    {
        return st;
    }
    s_ready = 1U;
    return HAL_OK;
}

uint8_t BspBuzzer_IsReady(void)
{
    return s_ready;
}

HAL_StatusTypeDef BspBuzzer_SetTone(uint16_t freq_hz, uint16_t duty_permille)
{
    if (s_ready == 0U)
    {
        return HAL_ERROR;
    }
    if ((freq_hz == 0U) || (duty_permille == 0U))
    {
        BspBuzzer_Off();
        return HAL_OK;
    }
    if ((freq_hz < BSP_BUZZER_MIN_FREQ_HZ) ||
        (freq_hz > BSP_BUZZER_MAX_FREQ_HZ) ||
        (duty_permille > BSP_BUZZER_DUTY_MAX))
    {
        return HAL_ERROR;
    }

    uint32_t period_ticks = (BSP_BUZZER_TIMER_CLK_HZ + ((uint32_t)freq_hz / 2UL)) / (uint32_t)freq_hz;
    if (period_ticks < 2UL)
    {
        period_ticks = 2UL;
    }
    uint32_t arr = period_ticks - 1UL;
    uint32_t ccr = (period_ticks * (uint32_t)duty_permille) / (uint32_t)BSP_BUZZER_DUTY_MAX;
    if (ccr == 0UL)
    {
        ccr = 1UL;
    }
    else if (ccr > arr)
    {
        ccr = arr;
    }

    __HAL_TIM_SET_AUTORELOAD(&htim2, arr);
    __HAL_TIM_SET_COMPARE(&htim2, TIM_CHANNEL_4, ccr);
    __HAL_TIM_SET_COUNTER(&htim2, 0U);
    (void)HAL_TIM_GenerateEvent(&htim2, TIM_EVENTSOURCE_UPDATE);

    s_active  = 1U;
    s_freq_hz = freq_hz;
    return HAL_OK;
}

HAL_StatusTypeDef BspBuzzer_On(uint16_t freq_hz)
{
    return BspBuzzer_SetTone(freq_hz, BSP_BUZZER_DEFAULT_DUTY);
}

uint8_t BspBuzzer_IsActive(void)
{
    return s_active;
}

uint16_t BspBuzzer_GetFreqHz(void)
{
    return s_freq_hz;
}

void BspBuzzer_BeepBlocking(uint16_t freq_hz, uint32_t duration_ms)
{
    if (duration_ms == 0U)
    {
        return;
    }
    if (BspBuzzer_On(freq_hz) == HAL_OK)
    {
        HAL_Delay(duration_ms);
        BspBuzzer_Off();
    }
}
