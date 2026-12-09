#include <assert.h>
#include <stdio.h>
#include "../BSP/bsp_reserved_io.c"

GPIO_TypeDef test_gpiob;
TIM_TypeDef test_tim2;
TIM_HandleTypeDef htim2;
static unsigned starts, stops;
static int fail_at;
static uint32_t enabled;

GPIO_PinState HAL_GPIO_ReadPin(GPIO_TypeDef *port, uint16_t pin)
{
    return (port->input & pin) ? GPIO_PIN_SET : GPIO_PIN_RESET;
}
HAL_StatusTypeDef HAL_TIM_PWM_Start(TIM_HandleTypeDef *timer, uint32_t channel)
{
    assert(timer == &htim2);
    assert(test_tim2.CCR1 == 0 && test_tim2.CCR4 == 0);
    starts++;
    if ((int)starts == fail_at) return HAL_ERROR;
    enabled |= 1U << channel;
    return HAL_OK;
}
HAL_StatusTypeDef HAL_TIM_PWM_Stop(TIM_HandleTypeDef *timer, uint32_t channel)
{
    assert(timer == &htim2);
    stops++;
    enabled &= ~(1U << channel);
    return HAL_OK;
}

int main(void)
{
    assert(BspReservedIO_Init() == HAL_ERROR);
    assert(BspReservedIO_SetLaserDuty(100) == HAL_ERROR);
    assert(BspReservedIO_SetFanDuty(100) == HAL_ERROR);
    htim2.Instance = TIM2;
    test_tim2.ARR = 8399;
    test_tim2.CCR1 = 400;
    test_tim2.CCR4 = 800;
    fail_at = 1;
    assert(BspReservedIO_Init() == HAL_ERROR && !s_ready && !enabled);
    starts = 0; fail_at = 2;
    assert(BspReservedIO_Init() == HAL_ERROR && stops == 1 && !enabled);
    starts = 0; fail_at = 0;
    assert(BspReservedIO_Init() == HAL_OK && s_ready);
    assert(enabled == ((1U << TIM_CHANNEL_1) | (1U << TIM_CHANNEL_4)));
    assert(test_tim2.CCR1 == 0 && test_tim2.CCR4 == 0);
    assert(BspReservedIO_SetLaserDuty(500) == HAL_OK && test_tim2.CCR4 == 4200);
    assert(test_tim2.CCR1 == 0); /* Channel independence. */
    assert(BspReservedIO_SetFanDuty(1000) == HAL_OK && test_tim2.CCR1 == 8400);
    assert(BspReservedIO_SetFanDuty(1001) == HAL_ERROR && test_tim2.CCR1 == 8400);
    assert(BspReservedIO_SetLaserDuty(65535) == HAL_ERROR && test_tim2.CCR4 == 4200);
    assert(BspReservedIO_Init() == HAL_OK && starts == 2 && test_tim2.CCR4 == 4200);
    assert(BspReservedIO_SetLaserDuty(1) == HAL_OK && test_tim2.CCR4 == 8);
    BspReservedIO_AllOff();
    assert(test_tim2.CCR1 == 0 && test_tim2.CCR4 == 0);
    test_gpiob.input = X_LIMIT_Pin;
    assert(BspReservedIO_ReadXLimitLevel() == GPIO_PIN_SET);
    assert(BspReservedIO_ReadYLimitLevel() == GPIO_PIN_RESET);
    test_gpiob.input = Y_LIMIT_Pin;
    assert(BspReservedIO_ReadXLimitLevel() == GPIO_PIN_RESET);
    assert(BspReservedIO_ReadYLimitLevel() == GPIO_PIN_SET);
    puts("reserved_io: default off, init rollback, duty bounds, PWM channel mapping and raw limits passed");
    return 0;
}
