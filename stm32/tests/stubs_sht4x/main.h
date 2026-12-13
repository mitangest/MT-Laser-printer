#ifndef STUBS_SHT4X_MAIN_H
#define STUBS_SHT4X_MAIN_H

#include <stddef.h>
#include <stdint.h>

typedef enum { HAL_OK = 0, HAL_ERROR = 1, HAL_BUSY = 2, HAL_TIMEOUT = 3 } HAL_StatusTypeDef;
typedef enum { GPIO_PIN_RESET = 0, GPIO_PIN_SET = 1 } GPIO_PinState;

typedef struct { uint32_t dummy; } GPIO_TypeDef;

typedef struct {
    uint32_t Pin;
    uint32_t Mode;
    uint32_t Pull;
    uint32_t Speed;
} GPIO_InitTypeDef;

extern GPIO_TypeDef test_gpiob;
#define GPIOB                  (&test_gpiob)
#define GPIO_PIN_8             (1U << 8)
#define GPIO_PIN_9             (1U << 9)
#define GPIO_MODE_OUTPUT_OD    0x11U
#define GPIO_PULLUP            0x01U
#define GPIO_SPEED_FREQ_MEDIUM 0x01U

#define __HAL_RCC_GPIOB_CLK_ENABLE() do { } while (0)

void HAL_GPIO_Init(GPIO_TypeDef *port, GPIO_InitTypeDef *init);
void HAL_GPIO_WritePin(GPIO_TypeDef *port, uint16_t pin, GPIO_PinState state);
GPIO_PinState HAL_GPIO_ReadPin(GPIO_TypeDef *port, uint16_t pin);
uint32_t HAL_GetTick(void);

#endif /* STUBS_SHT4X_MAIN_H */
