#ifndef STUBS_WS2812_MAIN_H
#define STUBS_WS2812_MAIN_H

#include <stddef.h>
#include <stdint.h>

typedef enum { HAL_OK = 0, HAL_ERROR = 1, HAL_BUSY = 2, HAL_TIMEOUT = 3 } HAL_StatusTypeDef;
typedef enum { GPIO_PIN_RESET = 0, GPIO_PIN_SET = 1 } GPIO_PinState;

typedef struct { uint32_t dummy; } GPIO_TypeDef;
typedef struct { uint32_t dummy; } DMA_Stream_TypeDef;
typedef struct {
    volatile uint32_t CNT;
    volatile uint32_t CCR1;
    volatile uint32_t EGR;
    volatile uint32_t SR;
} TIM_TypeDef;

typedef struct {
    uint32_t Pin;
    uint32_t Mode;
    uint32_t Pull;
    uint32_t Speed;
    uint32_t Alternate;
} GPIO_InitTypeDef;

typedef struct {
    uint32_t Channel;
    uint32_t Direction;
    uint32_t PeriphInc;
    uint32_t MemInc;
    uint32_t PeriphDataAlignment;
    uint32_t MemDataAlignment;
    uint32_t Mode;
    uint32_t Priority;
    uint32_t FIFOMode;
} DMA_InitTypeDef;

typedef struct {
    DMA_Stream_TypeDef *Instance;
    DMA_InitTypeDef     Init;
    void               *Parent;
} DMA_HandleTypeDef;

typedef struct {
    uint32_t Prescaler;
    uint32_t CounterMode;
    uint32_t Period;
    uint32_t ClockDivision;
    uint32_t AutoReloadPreload;
} TIM_Base_InitTypeDef;

typedef struct {
    uint32_t ClockSource;
} TIM_ClockConfigTypeDef;

typedef struct {
    uint32_t OCMode;
    uint32_t Pulse;
    uint32_t OCPolarity;
    uint32_t OCFastMode;
} TIM_OC_InitTypeDef;

typedef struct {
    TIM_TypeDef          *Instance;
    TIM_Base_InitTypeDef  Init;
    DMA_HandleTypeDef    *hdma[7];
} TIM_HandleTypeDef;

extern GPIO_TypeDef       test_gpiob;
extern TIM_TypeDef        test_tim3;
extern DMA_Stream_TypeDef test_dma1_stream4;

#define GPIOB                          (&test_gpiob)
#define TIM3                           (&test_tim3)
#define DMA1_Stream4                   (&test_dma1_stream4)

#define GPIO_PIN_4                     (1U << 4)
#define GPIO_MODE_AF_PP                0x02U
#define GPIO_PULLDOWN                  0x02U
#define GPIO_SPEED_FREQ_VERY_HIGH      0x03U
#define GPIO_AF2_TIM3                  0x02U

#define DMA_CHANNEL_5                  5U
#define DMA_MEMORY_TO_PERIPH           1U
#define DMA_PINC_DISABLE               0U
#define DMA_MINC_ENABLE                1U
#define DMA_PDATAALIGN_HALFWORD        1U
#define DMA_MDATAALIGN_HALFWORD        1U
#define DMA_NORMAL                     0U
#define DMA_PRIORITY_HIGH              2U
#define DMA_FIFOMODE_DISABLE           0U

#define TIM_COUNTERMODE_UP             0U
#define TIM_CLOCKDIVISION_DIV1         0U
#define TIM_AUTORELOAD_PRELOAD_ENABLE  1U
#define TIM_CLOCKSOURCE_INTERNAL       0U
#define TIM_OCMODE_PWM1                1U
#define TIM_OCPOLARITY_HIGH            0U
#define TIM_OCFAST_DISABLE             0U
#define TIM_CHANNEL_1                  0U
#define TIM_DMA_ID_CC1                 1U
#define TIM_EGR_UG                     1U
#define TIM_FLAG_UPDATE                1U
#define TIM_FLAG_CC1                   2U

#define DMA1_Stream4_IRQn              15

#define __HAL_RCC_GPIOB_CLK_ENABLE()   do { } while (0)
#define __HAL_RCC_TIM3_CLK_ENABLE()    do { } while (0)
#define __HAL_RCC_DMA1_CLK_ENABLE()    do { } while (0)

#define __HAL_LINKDMA(htim, field, hdma_var) \
    do { (htim)->field = &(hdma_var); (hdma_var).Parent = (htim); } while (0)

#define __HAL_TIM_SET_COUNTER(htim, val)        ((htim)->Instance->CNT = (val))
#define __HAL_TIM_SET_COMPARE(htim, ch, val)    do { (void)(ch); (htim)->Instance->CCR1 = (val); } while (0)
#define __HAL_TIM_CLEAR_FLAG(htim, flag)        ((htim)->Instance->SR &= ~(flag))

void HAL_GPIO_Init(GPIO_TypeDef *port, GPIO_InitTypeDef *init);
HAL_StatusTypeDef HAL_DMA_Init(DMA_HandleTypeDef *hdma);
void HAL_DMA_IRQHandler(DMA_HandleTypeDef *hdma);
HAL_StatusTypeDef HAL_TIM_Base_Init(TIM_HandleTypeDef *htim);
HAL_StatusTypeDef HAL_TIM_ConfigClockSource(TIM_HandleTypeDef *htim, TIM_ClockConfigTypeDef *cfg);
HAL_StatusTypeDef HAL_TIM_PWM_Init(TIM_HandleTypeDef *htim);
HAL_StatusTypeDef HAL_TIM_PWM_ConfigChannel(TIM_HandleTypeDef *htim, TIM_OC_InitTypeDef *cfg, uint32_t channel);
HAL_StatusTypeDef HAL_TIM_PWM_Start_DMA(TIM_HandleTypeDef *htim, uint32_t channel, const uint32_t *pData, uint16_t length);
HAL_StatusTypeDef HAL_TIM_PWM_Stop_DMA(TIM_HandleTypeDef *htim, uint32_t channel);
void HAL_NVIC_SetPriority(int irqn, uint32_t preempt, uint32_t sub);
void HAL_NVIC_EnableIRQ(int irqn);
uint32_t HAL_GetTick(void);

#endif /* STUBS_WS2812_MAIN_H */
