#include "bsp_reserved_io.h"
#include "tim.h"

static uint8_t s_ready;

void BspReservedIO_AllOff(void)
{
    if (htim2.Instance == TIM2) {
        __HAL_TIM_SET_COMPARE(&htim2, TIM_CHANNEL_4, 0U);
        __HAL_TIM_SET_COMPARE(&htim2, TIM_CHANNEL_1, 0U);
    }
}

HAL_StatusTypeDef BspReservedIO_Init(void)
{
    if (s_ready) return HAL_OK;
    if (htim2.Instance != TIM2) return HAL_ERROR;

    BspReservedIO_AllOff();
    HAL_StatusTypeDef status = HAL_TIM_PWM_Start(&htim2, TIM_CHANNEL_4);
    if (status != HAL_OK) return status;
    status = HAL_TIM_PWM_Start(&htim2, TIM_CHANNEL_1);
    if (status != HAL_OK) {
        (void)HAL_TIM_PWM_Stop(&htim2, TIM_CHANNEL_4);
        return status;
    }
    s_ready = 1U;
    return HAL_OK;
}

GPIO_PinState BspReservedIO_ReadXLimitLevel(void)
{
    return HAL_GPIO_ReadPin(X_LIMIT_GPIO_Port, X_LIMIT_Pin);
}

GPIO_PinState BspReservedIO_ReadYLimitLevel(void)
{
    return HAL_GPIO_ReadPin(Y_LIMIT_GPIO_Port, Y_LIMIT_Pin);
}

static HAL_StatusTypeDef SetDuty(uint32_t channel, uint16_t permille)
{
    if (!s_ready || permille > BSP_RESERVED_DUTY_MAX) return HAL_ERROR;
    /* ARR=8399 gives 8400 timer ticks per period. ARR+1 is deliberately
     * allowed at 100% duty; ARR would leave a one-tick low pulse. */
    uint64_t period = (uint64_t)__HAL_TIM_GET_AUTORELOAD(&htim2) + 1U;
    uint32_t compare = (uint32_t)((period * permille) / BSP_RESERVED_DUTY_MAX);
    __HAL_TIM_SET_COMPARE(&htim2, channel, compare);
    return HAL_OK;
}

HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille)
{
    return SetDuty(TIM_CHANNEL_4, permille);
}

HAL_StatusTypeDef BspReservedIO_SetFanDuty(uint16_t permille)
{
    return SetDuty(TIM_CHANNEL_1, permille);
}
