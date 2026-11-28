/**
  ******************************************************************************
  * @file    bsp_uart_bus.c
  * @brief   四路串口底层总线实现与 HAL UART 中断分发
  ******************************************************************************
  */

#include "bsp_uart_bus.h"
#include "app_config.h"
#include "usart.h"
#include <string.h>

#define BSP_UART_MAX_RING_SIZE      ESP_RX_RING_SIZE

typedef struct
{
    UART_HandleTypeDef *huart;
    GPIO_TypeDef       *sw_tx_port;
    uint16_t            sw_tx_pin;
    uint16_t            ring_size;
    uint8_t             rx_byte;
    volatile uint8_t    rx_ring[BSP_UART_MAX_RING_SIZE];
    volatile uint16_t   rx_head;
    volatile uint16_t   rx_tail;
    volatile uint8_t    rx_rearm_needed;
} BspUartCtx_t;

static BspUartCtx_t s_uarts[BSP_UART_COUNT];

static BspUartCtx_t *FindCtxByHandle(const UART_HandleTypeDef *huart)
{
    for (uint8_t i = 0U; i < (uint8_t)BSP_UART_COUNT; i++)
    {
        if (s_uarts[i].huart == huart)
        {
            return &s_uarts[i];
        }
    }
    return NULL;
}

static void ArmRxIT(BspUartCtx_t *ctx)
{
    if ((ctx == NULL) || (ctx->huart == NULL))
    {
        return;
    }

    if (ctx->huart->RxState == HAL_UART_STATE_READY)
    {
        if (HAL_UART_Receive_IT(ctx->huart, &ctx->rx_byte, 1U) == HAL_OK)
        {
            ctx->rx_rearm_needed = 0U;
        }
        else
        {
            ctx->rx_rearm_needed = 1U;
        }
    }
}

static void SendSoftTxDwt(GPIO_TypeDef *port, uint16_t pin, const uint8_t *buf, uint16_t len)
{
    const uint32_t bit_cycles = (SystemCoreClock + (STM32_M3_BAUD / 2UL)) / STM32_M3_BAUD;
    const uint32_t set_mask   = (uint32_t)pin;
    const uint32_t rst_mask   = (uint32_t)pin << 16U;

    for (uint16_t i = 0U; i < len; i++)
    {
        uint8_t  b       = buf[i];
        uint32_t primask = __get_PRIMASK();
        __disable_irq();

        uint32_t t0 = DWT->CYCCNT;
        /* 起始位 (0) */
        port->BSRR = rst_mask;
        t0 += bit_cycles;
        while ((int32_t)(DWT->CYCCNT - t0) < 0) {}

        /* 8 位数据 (LSB 先发) */
        for (uint8_t bit = 0U; bit < 8U; bit++)
        {
            port->BSRR = ((b & 0x01U) != 0U) ? set_mask : rst_mask;
            b >>= 1U;
            t0 += bit_cycles;
            while ((int32_t)(DWT->CYCCNT - t0) < 0) {}
        }

        /* 停止位 (1)：拉高瞬间立即放开中断窗口，确保每字节间隙及时响应 USART2/TIM6 */
        port->BSRR = set_mask;
        if (primask == 0U)
        {
            __enable_irq();
        }

        t0 += bit_cycles + (bit_cycles >> 2U);
        while ((int32_t)(DWT->CYCCNT - t0) < 0) {}
    }
}

void BspUart_Init(void)
{
    memset(s_uarts, 0, sizeof(s_uarts));

    s_uarts[BSP_UART_M1].huart      = &huart1;
    s_uarts[BSP_UART_M1].ring_size  = RX_RING_SIZE;

    s_uarts[BSP_UART_M2].huart      = &huart3;
    s_uarts[BSP_UART_M2].ring_size  = RX_RING_SIZE;

    s_uarts[BSP_UART_M3].huart      = &huart5;
    s_uarts[BSP_UART_M3].sw_tx_port = M3_UART_TX_GPIO_Port;
    s_uarts[BSP_UART_M3].sw_tx_pin  = M3_UART_TX_Pin;
    s_uarts[BSP_UART_M3].ring_size  = RX_RING_SIZE;

    s_uarts[BSP_UART_ESP].huart     = &huart2;
    s_uarts[BSP_UART_ESP].ring_size = ESP_RX_RING_SIZE;

    for (uint8_t i = 0U; i < (uint8_t)BSP_UART_COUNT; i++)
    {
        ArmRxIT(&s_uarts[i]);
    }
}

HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if ((ch >= BSP_UART_COUNT) || (buf == NULL) || (len == 0U))
    {
        return HAL_ERROR;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];

    if (ctx->sw_tx_port != NULL)
    {
        SendSoftTxDwt(ctx->sw_tx_port, ctx->sw_tx_pin, buf, len);
        BspUart_EnsureRxArmed(ch);
        return HAL_OK;
    }

    if ((ctx->huart == NULL) || (ctx->huart->Instance == NULL))
    {
        return HAL_ERROR;
    }

    /* 寄存器级无锁串口直发：不触碰 huart->Lock，彻底杜绝发送期间阻塞 HAL_UART_Receive_IT 导致丢字节 */
    USART_TypeDef *uart = ctx->huart->Instance;
    uint32_t start_ms   = HAL_GetTick();

    for (uint16_t i = 0U; i < len; i++)
    {
        while ((uart->SR & USART_SR_TXE) == 0U)
        {
            if ((HAL_GetTick() - start_ms) >= MOTOR_UART_TX_TIMEOUT_MS)
            {
                return HAL_TIMEOUT;
            }
        }
        uart->DR = (uint16_t)buf[i];
    }

    while ((uart->SR & USART_SR_TC) == 0U)
    {
        if ((HAL_GetTick() - start_ms) >= MOTOR_UART_TX_TIMEOUT_MS)
        {
            return HAL_TIMEOUT;
        }
    }

    BspUart_EnsureRxArmed(ch);
    return HAL_OK;
}

HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if ((ch >= BSP_UART_COUNT) || (buf == NULL) || (len == 0U))
    {
        return HAL_ERROR;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    if ((ctx->huart == NULL) || (ctx->huart->gState != HAL_UART_STATE_READY))
    {
        return HAL_BUSY;
    }

    return HAL_UART_Transmit_IT(ctx->huart, (uint8_t *)buf, len);
}

uint8_t BspUart_IsTxReady(BspUartCh_t ch)
{
    if ((ch >= BSP_UART_COUNT) || (s_uarts[ch].huart == NULL))
    {
        return 0U;
    }
    return (s_uarts[ch].huart->gState == HAL_UART_STATE_READY) ? 1U : 0U;
}

void BspUart_EnsureRxArmed(BspUartCh_t ch)
{
    if (ch >= BSP_UART_COUNT)
    {
        return;
    }
    BspUartCtx_t *ctx = &s_uarts[ch];
    if ((ctx->huart != NULL) &&
        ((ctx->rx_rearm_needed != 0U) || (ctx->huart->RxState == HAL_UART_STATE_READY)))
    {
        ArmRxIT(ctx);
    }
}

uint8_t BspUart_ReadByte(BspUartCh_t ch, uint8_t *out_byte)
{
    if ((ch >= BSP_UART_COUNT) || (out_byte == NULL))
    {
        return 0U;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    if (ctx->rx_tail == ctx->rx_head)
    {
        return 0U;
    }

    *out_byte    = ctx->rx_ring[ctx->rx_tail];
    ctx->rx_tail = (uint16_t)((ctx->rx_tail + 1U) % ctx->ring_size);
    return 1U;
}

/* ======================== HAL UART 中断回调分发 ======================== */

void HAL_UART_RxCpltCallback(UART_HandleTypeDef *huart)
{
    BspUartCtx_t *ctx = FindCtxByHandle(huart);
    if (ctx == NULL)
    {
        return;
    }

    uint16_t next_head = (uint16_t)((ctx->rx_head + 1U) % ctx->ring_size);
    if (next_head != ctx->rx_tail)
    {
        ctx->rx_ring[ctx->rx_head] = ctx->rx_byte;
        ctx->rx_head               = next_head;
    }

    if (HAL_UART_Receive_IT(ctx->huart, &ctx->rx_byte, 1U) != HAL_OK)
    {
        ctx->rx_rearm_needed = 1U;
    }
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *huart)
{
    BspUartCtx_t *ctx = FindCtxByHandle(huart);
    if (ctx == NULL)
    {
        return;
    }

    __HAL_UART_CLEAR_OREFLAG(huart);
    if (HAL_UART_Receive_IT(ctx->huart, &ctx->rx_byte, 1U) != HAL_OK)
    {
        ctx->rx_rearm_needed = 1U;
    }
}
