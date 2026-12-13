#ifndef TEST_RESERVED_MAIN_H
#define TEST_RESERVED_MAIN_H
#include "../stubs/main.h"
typedef enum { GPIO_PIN_RESET, GPIO_PIN_SET } GPIO_PinState;
typedef struct { uint16_t input; uint16_t output; } GPIO_TypeDef;
extern GPIO_TypeDef test_gpioa;
extern GPIO_TypeDef test_gpiob;
#define X_LIMIT_GPIO_Port (&test_gpiob)
#define Y_LIMIT_GPIO_Port (&test_gpiob)
#define X_LIMIT_Pin (1U << 1)
#define Y_LIMIT_Pin (1U << 0)
#define FAN_GPIO_Port (&test_gpioa)
#define FAN_Pin (1U << 15)
#define LED_G_GPIO_Port (&test_gpiob)
#define LED_G_Pin (1U << 10)
GPIO_PinState HAL_GPIO_ReadPin(GPIO_TypeDef *port, uint16_t pin);
void HAL_GPIO_WritePin(GPIO_TypeDef *port, uint16_t pin, GPIO_PinState state);
void HAL_GPIO_TogglePin(GPIO_TypeDef *port, uint16_t pin);
#endif
