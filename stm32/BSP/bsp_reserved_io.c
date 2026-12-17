#include "bsp_reserved_io.h"
#include "tim.h"

static volatile uint8_t s_ready;
static volatile uint8_t s_fan_enabled;
static volatile uint16_t s_laser_permille;

void BspReservedIO_AllOff(void)
{
    if (htim5.Instance == TIM5) {
        __HAL_TIM_SET_COMPARE(&htim5, TIM_CHANNEL_4, 0U);
    }
    HAL_GPIO_WritePin(FAN_GPIO_Port, FAN_Pin, GPIO_PIN_RESET);
    s_laser_permille = 0U;
    s_fan_enabled = 0U;
}

HAL_StatusTypeDef BspReservedIO_Init(void)
{
    if (s_ready) return HAL_OK;
    if (htim5.Instance != TIM5) return HAL_ERROR;

    BspReservedIO_AllOff();
    HAL_StatusTypeDef status = HAL_TIM_PWM_Start(&htim5, TIM_CHANNEL_4);
    if (status != HAL_OK) return status;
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

uint8_t BspReservedIO_IsXLimitTriggered(void)
{
    return (BspReservedIO_ReadXLimitLevel() == GPIO_PIN_RESET) ? 1U : 0U;
}

uint8_t BspReservedIO_IsYLimitTriggered(void)
{
    return (BspReservedIO_ReadYLimitLevel() == GPIO_PIN_RESET) ? 1U : 0U;
}

HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille)
{
    if (!s_ready || permille > BSP_RESERVED_DUTY_MAX) return HAL_ERROR;
    /* ARR=8399 对应 8400 计数/周期，32 位无锁运算保证 TIM6 1 kHz ISR 内直接安全写入 TIM5->CCR4 */
    uint32_t period = (uint32_t)__HAL_TIM_GET_AUTORELOAD(&htim5) + 1UL;
    uint32_t compare = (period * (uint32_t)permille) / (uint32_t)BSP_RESERVED_DUTY_MAX;
    __HAL_TIM_SET_COMPARE(&htim5, TIM_CHANNEL_4, compare);
    s_laser_permille = permille;
    return HAL_OK;
}

uint16_t BspReservedIO_GetLaserDuty(void)
{
    return s_laser_permille;
}

HAL_StatusTypeDef BspReservedIO_SetFanEnable(uint8_t enable)
{
    if (!s_ready) return HAL_ERROR;
    uint8_t on = (enable != 0U) ? 1U : 0U;
    HAL_GPIO_WritePin(FAN_GPIO_Port, FAN_Pin, (on != 0U) ? GPIO_PIN_SET : GPIO_PIN_RESET);
    s_fan_enabled = on;
    return HAL_OK;
}

uint8_t BspReservedIO_GetFanEnable(void)
{
    return s_fan_enabled;
}
