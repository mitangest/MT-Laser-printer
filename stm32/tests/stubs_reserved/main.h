#ifndef TEST_RESERVED_MAIN_H
#define TEST_RESERVED_MAIN_H
#include "../stubs/main.h"
typedef enum { GPIO_PIN_RESET, GPIO_PIN_SET } GPIO_PinState;
typedef struct { uint16_t input; } GPIO_TypeDef;
extern GPIO_TypeDef test_gpiob;
#define X_LIMIT_GPIO_Port (&test_gpiob)
#define Y_LIMIT_GPIO_Port (&test_gpiob)
#define X_LIMIT_Pin (1U << 1)
#define Y_LIMIT_Pin (1U << 0)
GPIO_PinState HAL_GPIO_ReadPin(GPIO_TypeDef *port, uint16_t pin);
#endif
