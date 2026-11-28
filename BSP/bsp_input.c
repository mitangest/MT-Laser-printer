/**
  ******************************************************************************
  * @file    bsp_input.c
  * @brief   6 路按键 12ms 积分消抖与 X/Y 限位 2ms 快速滤波（TIM6 1ms ISR）
  ******************************************************************************
  */

#include "bsp_input.h"
#include "app_config.h"
#include "bsp_led.h"
#include "tim.h"

typedef struct
{
    GPIO_TypeDef    *port;
    uint16_t         pin;
    volatile uint8_t stable_pressed;
    volatile uint8_t integrator;
    volatile uint8_t edge_event;
} KeyFilter_t;

volatile uint32_t g_key_press_cnt[BSP_KEY_COUNT] = { 0U, 0U, 0U, 0U, 0U, 0U };

static KeyFilter_t s_keys[BSP_KEY_COUNT] = {
    { KEY1_GPIO_Port, KEY1_Pin, 0U, 0U, 0U },
    { KEY2_GPIO_Port, KEY2_Pin, 0U, 0U, 0U },
    { KEY3_GPIO_Port, KEY3_Pin, 0U, 0U, 0U },
    { KEY4_GPIO_Port, KEY4_Pin, 0U, 0U, 0U },
    { KEY5_GPIO_Port, KEY5_Pin, 0U, 0U, 0U },
    { KEY6_GPIO_Port, KEY6_Pin, 0U, 0U, 0U }
};

static volatile uint8_t  s_limit_x_cnt       = 0U;
static volatile uint8_t  s_limit_x_triggered = 1U;
static volatile uint8_t  s_limit_y_cnt       = 0U;
static volatile uint8_t  s_limit_y_triggered = 1U;

static volatile uint8_t  s_last_hw_key       = 0U;
static volatile uint32_t s_hw_key_seq        = 0U;
static BspKeyNotifyCb_t  s_key_notify_cb     = NULL;

static void Key_InitOne(KeyFilter_t *key)
{
    key->edge_event = 0U;
    if (HAL_GPIO_ReadPin(key->port, key->pin) == KEY_PRESSED_LEVEL)
    {
        key->stable_pressed = 1U;
        key->integrator     = KEY_INTEGRATOR_MAX;
    }
    else
    {
        key->stable_pressed = 0U;
        key->integrator     = 0U;
    }
}

static uint8_t Key_Scan1ms(KeyFilter_t *key)
{
    if (HAL_GPIO_ReadPin(key->port, key->pin) == KEY_PRESSED_LEVEL)
    {
        if (key->integrator < KEY_INTEGRATOR_MAX)
        {
            key->integrator++;
        }
    }
    else
    {
        if (key->integrator > 0U)
        {
            key->integrator--;
        }
    }

    if ((key->integrator >= KEY_INTEGRATOR_MAX) && (key->stable_pressed == 0U))
    {
        key->stable_pressed = 1U;
        return 1U;
    }
    else if ((key->integrator == 0U) && (key->stable_pressed != 0U))
    {
        key->stable_pressed = 0U;
    }

    return 0U;
}

static void Limit_Scan1ms(GPIO_TypeDef *port, uint16_t pin,
                          volatile uint8_t *cnt, volatile uint8_t *triggered)
{
    if (HAL_GPIO_ReadPin(port, pin) == LIMIT_TRIG_LEVEL)
    {
        if (*cnt < LIMIT_FILTER_MAX)
        {
            (*cnt)++;
        }
        if (*cnt >= LIMIT_FILTER_MAX)
        {
            *triggered = 1U;
        }
    }
    else
    {
        if (*cnt > 0U)
        {
            (*cnt)--;
        }
        if (*cnt == 0U)
        {
            *triggered = 0U;
        }
    }
}

void BspInput_Init(void)
{
    for (uint8_t i = 0U; i < (uint8_t)BSP_KEY_COUNT; i++)
    {
        Key_InitOne(&s_keys[i]);
    }

    if (HAL_GPIO_ReadPin(LIMIT_X_GPIO_Port, LIMIT_X_Pin) == LIMIT_TRIG_LEVEL)
    {
        s_limit_x_cnt       = LIMIT_FILTER_MAX;
        s_limit_x_triggered = 1U;
    }
    else
    {
        s_limit_x_cnt       = 0U;
        s_limit_x_triggered = 0U;
    }

    if (HAL_GPIO_ReadPin(LIMIT_Y_GPIO_Port, LIMIT_Y_Pin) == LIMIT_TRIG_LEVEL)
    {
        s_limit_y_cnt       = LIMIT_FILTER_MAX;
        s_limit_y_triggered = 1U;
    }
    else
    {
        s_limit_y_cnt       = 0U;
        s_limit_y_triggered = 0U;
    }
}

void BspInput_StartTimer(void)
{
    __HAL_TIM_CLEAR_FLAG(&htim6, TIM_FLAG_UPDATE);
    HAL_TIM_Base_Start_IT(&htim6);
}

void BspInput_SetKeyNotifyCallback(BspKeyNotifyCb_t cb)
{
    s_key_notify_cb = cb;
}

uint8_t BspInput_IsKeyPressed(BspKeyId_t key)
{
    if (key >= BSP_KEY_COUNT)
    {
        return 0U;
    }
    return s_keys[key].stable_pressed;
}

uint8_t BspInput_ConsumeKeyEvent(BspKeyId_t key)
{
    if (key >= BSP_KEY_COUNT)
    {
        return 0U;
    }
    if (s_keys[key].edge_event != 0U)
    {
        s_keys[key].edge_event = 0U;
        return 1U;
    }
    return 0U;
}

uint8_t BspInput_GetKeyMask(void)
{
    uint8_t mask = 0U;
    for (uint8_t i = 0U; i < (uint8_t)BSP_KEY_COUNT; i++)
    {
        if (s_keys[i].stable_pressed != 0U)
        {
            mask |= (uint8_t)(1U << i);
        }
    }
    return mask;
}

uint8_t BspInput_GetLastKeyNum(void)
{
    return s_last_hw_key;
}

uint32_t BspInput_GetKeySeq(void)
{
    return s_hw_key_seq;
}

uint8_t BspInput_IsLimitXTriggered(void)
{
    return s_limit_x_triggered;
}

uint8_t BspInput_IsLimitYTriggered(void)
{
    return s_limit_y_triggered;
}

/* ======================== TIM6 1ms 硬件周期中断 ======================== */

void HAL_TIM_PeriodElapsedCallback(TIM_HandleTypeDef *htim)
{
    if (htim->Instance != TIM6)
    {
        return;
    }

    /* 1. X / Y 限位开关 2ms 极速滤波 */
    Limit_Scan1ms(LIMIT_X_GPIO_Port, LIMIT_X_Pin, &s_limit_x_cnt, &s_limit_x_triggered);
    Limit_Scan1ms(LIMIT_Y_GPIO_Port, LIMIT_Y_Pin, &s_limit_y_cnt, &s_limit_y_triggered);

    /* 2. 6 路按键 12ms 饱和积分消抖 */
    for (uint8_t i = 0U; i < (uint8_t)BSP_KEY_COUNT; i++)
    {
        if (Key_Scan1ms(&s_keys[i]) != 0U)
        {
            BspLed_Toggle();
            g_key_press_cnt[i]++;
            s_keys[i].edge_event = 1U;
            s_last_hw_key        = (uint8_t)(i + 1U);
            s_hw_key_seq++;
            if (s_key_notify_cb != NULL)
            {
                s_key_notify_cb((uint8_t)(i + 1U));
            }
        }
    }
}
