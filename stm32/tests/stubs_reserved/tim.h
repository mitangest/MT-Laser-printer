#ifndef TEST_RESERVED_TIM_H
#define TEST_RESERVED_TIM_H
#include "main.h"
typedef struct { uint32_t ARR, CCR4, CNT, EGR; } TIM_TypeDef;
typedef struct TIM_HandleTypeDef { TIM_TypeDef *Instance; } TIM_HandleTypeDef;
extern TIM_TypeDef test_tim2;
extern TIM_HandleTypeDef htim2;
extern TIM_TypeDef test_tim5;
extern TIM_HandleTypeDef htim5;
#define TIM2 (&test_tim2)
#define TIM5 (&test_tim5)
#define TIM_CHANNEL_4 12U
#define TIM_EVENTSOURCE_UPDATE 0x0001U
#define __HAL_TIM_GET_AUTORELOAD(handle) ((handle)->Instance->ARR)
#define __HAL_TIM_SET_AUTORELOAD(handle, value) do { (handle)->Instance->ARR = (value); } while (0)
#define __HAL_TIM_SET_COUNTER(handle, value) do { (handle)->Instance->CNT = (value); } while (0)
#define __HAL_TIM_SET_COMPARE(handle, channel, value) do { \
    if ((channel) == TIM_CHANNEL_4) (handle)->Instance->CCR4 = (value); \
} while (0)
HAL_StatusTypeDef HAL_TIM_PWM_Start(TIM_HandleTypeDef *timer, uint32_t channel);
HAL_StatusTypeDef HAL_TIM_PWM_Stop(TIM_HandleTypeDef *timer, uint32_t channel);
HAL_StatusTypeDef HAL_TIM_GenerateEvent(TIM_HandleTypeDef *timer, uint32_t event_source);
#endif
