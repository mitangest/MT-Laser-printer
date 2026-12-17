#include <assert.h>
#include <stdio.h>
#include "../BSP/bsp_led.c"
#include "../BSP/bsp_reserved_io.c"

GPIO_TypeDef test_gpioa;
GPIO_TypeDef test_gpiob;
TIM_TypeDef test_tim2;
TIM_HandleTypeDef htim2;
TIM_TypeDef test_tim5;
TIM_HandleTypeDef htim5;
static unsigned starts, stops;
static int fail_at;
static uint32_t enabled;

uint32_t HAL_GetTick(void) { return 0U; }
void HAL_Delay(uint32_t ms) { (void)ms; }

GPIO_PinState HAL_GPIO_ReadPin(GPIO_TypeDef *port, uint16_t pin)
{
    return (port->input & pin) ? GPIO_PIN_SET : GPIO_PIN_RESET;
}
void HAL_GPIO_WritePin(GPIO_TypeDef *port, uint16_t pin, GPIO_PinState state)
{
    if (state == GPIO_PIN_SET) port->output |= pin;
    else port->output &= (uint16_t)(~pin);
}
void HAL_GPIO_TogglePin(GPIO_TypeDef *port, uint16_t pin)
{
    port->output ^= pin;
}
HAL_StatusTypeDef HAL_TIM_PWM_Start(TIM_HandleTypeDef *timer, uint32_t channel)
{
    assert(timer == &htim5);
    assert(channel == TIM_CHANNEL_4);
    assert(test_tim5.CCR4 == 0);
    assert((test_gpioa.output & FAN_Pin) == 0);
    starts++;
    if ((int)starts == fail_at) return HAL_ERROR;
    enabled |= 1U << channel;
    return HAL_OK;
}
HAL_StatusTypeDef HAL_TIM_PWM_Stop(TIM_HandleTypeDef *timer, uint32_t channel)
{
    assert(timer == &htim5);
    stops++;
    enabled &= ~(1U << channel);
    return HAL_OK;
}
HAL_StatusTypeDef HAL_TIM_GenerateEvent(TIM_HandleTypeDef *timer, uint32_t event_source)
{
    timer->Instance->EGR |= event_source;
    return HAL_OK;
}

int main(void)
{
    /* LED_G (PB10): active-high polarity verification */
    BspLed_Init();
    assert((test_gpiob.output & LED_G_Pin) == 0);
    BspLed_Set(1U);
    assert((test_gpiob.output & LED_G_Pin) == LED_G_Pin);
    BspLed_Set(0U);
    assert((test_gpiob.output & LED_G_Pin) == 0);
    BspLed_Toggle();
    assert((test_gpiob.output & LED_G_Pin) == LED_G_Pin);
    BspLed_Toggle();
    assert((test_gpiob.output & LED_G_Pin) == 0);

    /* Reserved IO: laser PWM (PA3/TIM5_CH4) + fan active-high GPIO (PA15) */
    test_gpioa.output = FAN_Pin;
    assert(BspReservedIO_Init() == HAL_ERROR);
    assert(BspReservedIO_SetLaserDuty(100) == HAL_ERROR);
    assert(BspReservedIO_SetFanEnable(1) == HAL_ERROR);
    htim5.Instance = TIM5;
    test_tim5.ARR = 8399;
    test_tim5.CCR4 = 800;
    fail_at = 1;
    assert(BspReservedIO_Init() == HAL_ERROR && !s_ready && !enabled);
    assert(test_tim5.CCR4 == 0 && (test_gpioa.output & FAN_Pin) == 0);
    starts = 0; fail_at = 0;
    test_tim5.CCR4 = 800;
    test_gpioa.output = FAN_Pin;
    assert(BspReservedIO_Init() == HAL_OK && s_ready);
    assert(enabled == (1U << TIM_CHANNEL_4));
    assert(test_tim5.CCR4 == 0 && (test_gpioa.output & FAN_Pin) == 0 && BspReservedIO_GetFanEnable() == 0);
    assert(BspReservedIO_SetLaserDuty(500) == HAL_OK && test_tim5.CCR4 == 4200 && BspReservedIO_GetLaserDuty() == 500);
    assert((test_gpioa.output & FAN_Pin) == 0);
    assert(BspReservedIO_SetFanEnable(1) == HAL_OK && (test_gpioa.output & FAN_Pin) == FAN_Pin && BspReservedIO_GetFanEnable() == 1);
    assert(test_tim5.CCR4 == 4200 && BspReservedIO_GetLaserDuty() == 500); /* Channel independence. */
    assert(BspReservedIO_SetFanEnable(0) == HAL_OK && (test_gpioa.output & FAN_Pin) == 0 && BspReservedIO_GetFanEnable() == 0);
    assert(BspReservedIO_SetFanEnable(2) == HAL_OK && (test_gpioa.output & FAN_Pin) == FAN_Pin && BspReservedIO_GetFanEnable() == 1);
    assert(BspReservedIO_SetLaserDuty(1000) == HAL_OK && test_tim5.CCR4 == 8400 && BspReservedIO_GetLaserDuty() == 1000);
    assert(BspReservedIO_SetLaserDuty(1001) == HAL_ERROR && test_tim5.CCR4 == 8400 && BspReservedIO_GetLaserDuty() == 1000);
    assert(BspReservedIO_SetLaserDuty(65535) == HAL_ERROR && test_tim5.CCR4 == 8400 && BspReservedIO_GetLaserDuty() == 1000);
    assert(BspReservedIO_Init() == HAL_OK && starts == 1 && test_tim5.CCR4 == 8400 && BspReservedIO_GetFanEnable() == 1);
    assert(BspReservedIO_SetLaserDuty(1) == HAL_OK && test_tim5.CCR4 == 8 && BspReservedIO_GetLaserDuty() == 1);
    BspReservedIO_AllOff();
    assert(test_tim5.CCR4 == 0 && BspReservedIO_GetLaserDuty() == 0 && (test_gpioa.output & FAN_Pin) == 0 && BspReservedIO_GetFanEnable() == 0);
    test_gpiob.input = X_LIMIT_Pin;
    assert(BspReservedIO_ReadXLimitLevel() == GPIO_PIN_SET);
    assert(BspReservedIO_ReadYLimitLevel() == GPIO_PIN_RESET);
    test_gpiob.input = Y_LIMIT_Pin;
    assert(BspReservedIO_ReadXLimitLevel() == GPIO_PIN_RESET);
    assert(BspReservedIO_ReadYLimitLevel() == GPIO_PIN_SET);
    /* 常开限位接 GND：高电平未触发，低电平触发 */
    test_gpiob.input = X_LIMIT_Pin | Y_LIMIT_Pin;
    assert(BspReservedIO_IsXLimitTriggered() == 0U && BspReservedIO_IsYLimitTriggered() == 0U);
    test_gpiob.input = Y_LIMIT_Pin; /* PB1 拉低 */
    assert(BspReservedIO_IsXLimitTriggered() == 1U && BspReservedIO_IsYLimitTriggered() == 0U);
    test_gpiob.input = X_LIMIT_Pin; /* PB0 拉低 */
    assert(BspReservedIO_IsXLimitTriggered() == 0U && BspReservedIO_IsYLimitTriggered() == 1U);

    puts("reserved_io + led: PB10 high-active LED, default off, laser PWM bounds, PA15 high-active FAN and NO active-low limits passed");
    return 0;
}
