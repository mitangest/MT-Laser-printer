#ifndef TEST_RESERVED_TIM_H
#define TEST_RESERVED_TIM_H
#include "main.h"
typedef struct { uint32_t ARR, CCR1, CCR4; } TIM_TypeDef;
typedef struct { TIM_TypeDef *Instance; } TIM_HandleTypeDef;
extern TIM_TypeDef test_tim2;
extern TIM_HandleTypeDef htim2;
#define TIM2 (&test_tim2)
#define TIM_CHANNEL_1 0U
#define TIM_CHANNEL_4 12U
#define __HAL_TIM_GET_AUTORELOAD(handle) ((handle)->Instance->ARR)
#define __HAL_TIM_SET_COMPARE(handle, channel, value) do { \
    if ((channel) == TIM_CHANNEL_4) (handle)->Instance->CCR4 = (value); \
    else (handle)->Instance->CCR1 = (value); \
} while (0)
HAL_StatusTypeDef HAL_TIM_PWM_Start(TIM_HandleTypeDef *timer, uint32_t channel);
HAL_StatusTypeDef HAL_TIM_PWM_Stop(TIM_HandleTypeDef *timer, uint32_t channel);
#endif
