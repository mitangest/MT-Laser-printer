/**
  ******************************************************************************
  * @file    bsp_uart_bus.c
  * @brief   4 路全双工硬件串口 DMA+IDLE 接收与队列式链式 DMA 发送总线实现
  ******************************************************************************
  */

#include "bsp_uart_bus.h"
#include "app_config.h"
#include "usart.h"
#include <string.h>

/* ======================== 各通道静态 DMA 与软件环形缓冲区 ======================== */

static uint8_t s_m1_rx_dma[MOTOR_UART_RX_DMA_SIZE];
static uint8_t s_m1_tx_ring[MOTOR_UART_TX_RING_SIZE];
static uint8_t s_m1_tx_dma[MOTOR_UART_TX_DMA_SIZE];

static uint8_t s_m2_rx_dma[MOTOR_UART_RX_DMA_SIZE];
static uint8_t s_m2_tx_ring[MOTOR_UART_TX_RING_SIZE];
static uint8_t s_m2_tx_dma[MOTOR_UART_TX_DMA_SIZE];

static uint8_t s_m3_rx_dma[MOTOR_UART_RX_DMA_SIZE];
static uint8_t s_m3_tx_ring[MOTOR_UART_TX_RING_SIZE];
static uint8_t s_m3_tx_dma[MOTOR_UART_TX_DMA_SIZE];

static uint8_t s_esp_rx_dma[ESP_UART_RX_DMA_SIZE];
static uint8_t s_esp_tx_ring[ESP_UART_TX_RING_SIZE];
static uint8_t s_esp_tx_dma[ESP_UART_TX_DMA_SIZE];

typedef struct
{
    UART_HandleTypeDef *huart;

    /* RX: 硬件 Circular DMA 缓冲区 + 软件消费指针 */
    uint8_t            *rx_dma_buf;
    uint16_t            rx_dma_size;
    volatile uint16_t   rx_tail;
    volatile uint8_t    rx_rearm_needed;

    /* TX: 软件发送环形队列 + 线性 DMA 工作缓冲 */
    uint8_t            *tx_ring_buf;
    uint16_t            tx_ring_size;
    volatile uint16_t   tx_head;
    volatile uint16_t   tx_tail;
    uint8_t            *tx_dma_buf;
    uint16_t            tx_dma_size;
    volatile uint8_t    tx_busy;

    BspUartDiag_t       diag;
} BspUartCtx_t;

static BspUartCtx_t s_uarts[BSP_UART_COUNT];

/* ======================== 内部辅助函数 ======================== */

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

static uint16_t TxRingUsed(const BspUartCtx_t *ctx)
{
    uint16_t head = ctx->tx_head;
    uint16_t tail = ctx->tx_tail;
    return (head >= tail) ? (uint16_t)(head - tail) : (uint16_t)(ctx->tx_ring_size - tail + head);
}

static uint16_t TxRingFree(const BspUartCtx_t *ctx)
{
    /* 保留 1 字节空槽区分满/空状态 */
    return (uint16_t)(ctx->tx_ring_size - 1U - TxRingUsed(ctx));
}

static void StartRxDma(BspUartCtx_t *ctx)
{
    if ((ctx == NULL) || (ctx->huart == NULL) || (ctx->huart->hdmarx == NULL))
    {
        return;
    }

    /* 清理可能遗留的线路错误标志 */
    __HAL_UART_CLEAR_OREFLAG(ctx->huart);
    __HAL_UART_CLEAR_IDLEFLAG(ctx->huart);

    ctx->rx_tail = 0U;
    if (HAL_UARTEx_ReceiveToIdle_DMA(ctx->huart, ctx->rx_dma_buf, ctx->rx_dma_size) == HAL_OK)
    {
        ctx->rx_rearm_needed = 0U;
    }
    else
    {
        ctx->rx_rearm_needed = 1U;
    }
}

/* 从 tx_ring 取出连续数据块启动下一轮硬件 TX DMA（极短临界区 < 0.5us，绝不关中断等发送） */
static void KickTxDma(BspUartCtx_t *ctx)
{
    if ((ctx == NULL) || (ctx->huart == NULL))
    {
        return;
    }

    uint16_t chunk = 0U;
    uint32_t primask = __get_PRIMASK();
    __disable_irq();

    if ((ctx->tx_busy == 0U) && (ctx->tx_tail != ctx->tx_head) &&
        (ctx->huart->gState == HAL_UART_STATE_READY))
    {
        uint16_t tail = ctx->tx_tail;
        uint16_t head = ctx->tx_head;
        uint16_t size = ctx->tx_ring_size;
        uint16_t max_chunk = ctx->tx_dma_size;

        while ((tail != head) && (chunk < max_chunk))
        {
            ctx->tx_dma_buf[chunk++] = ctx->tx_ring_buf[tail];
            tail++;
            if (tail >= size)
            {
                tail = 0U;
            }
        }

        if (chunk > 0U)
        {
            ctx->tx_tail = tail;
            ctx->tx_busy = 1U;
        }
    }

    if (primask == 0U)
    {
        __enable_irq();
    }

    if (chunk > 0U)
    {
        if (HAL_UART_Transmit_DMA(ctx->huart, ctx->tx_dma_buf, chunk) == HAL_OK)
        {
            ctx->diag.tx_bytes += chunk;
        }
        else
        {
            ctx->tx_busy = 0U;
            ctx->diag.dma_err_cnt++;
        }
    }
}

static uint8_t EnqueueTxBytes(BspUartCtx_t *ctx, const uint8_t *buf, uint16_t len)
{
    uint32_t primask = __get_PRIMASK();
    __disable_irq();

    if (TxRingFree(ctx) < len)
    {
        if (primask == 0U)
        {
            __enable_irq();
        }
        return 0U;
    }

    uint16_t head = ctx->tx_head;
    uint16_t size = ctx->tx_ring_size;
    for (uint16_t i = 0U; i < len; i++)
    {
        ctx->tx_ring_buf[head] = buf[i];
        head++;
        if (head >= size)
        {
            head = 0U;
        }
    }
    ctx->tx_head = head;

    if (primask == 0U)
    {
        __enable_irq();
    }
    return 1U;
}

/* ======================== 对外总线接口实现 ======================== */

void BspUart_Init(void)
{
    memset(s_uarts, 0, sizeof(s_uarts));

    /* M1 (CoreXY A): USART1 */
    s_uarts[BSP_UART_M1].huart        = &huart1;
    s_uarts[BSP_UART_M1].rx_dma_buf   = s_m1_rx_dma;
    s_uarts[BSP_UART_M1].rx_dma_size  = (uint16_t)sizeof(s_m1_rx_dma);
    s_uarts[BSP_UART_M1].tx_ring_buf  = s_m1_tx_ring;
    s_uarts[BSP_UART_M1].tx_ring_size = (uint16_t)sizeof(s_m1_tx_ring);
    s_uarts[BSP_UART_M1].tx_dma_buf   = s_m1_tx_dma;
    s_uarts[BSP_UART_M1].tx_dma_size  = (uint16_t)sizeof(s_m1_tx_dma);

    /* M2 (CoreXY B): USART3 */
    s_uarts[BSP_UART_M2].huart        = &huart3;
    s_uarts[BSP_UART_M2].rx_dma_buf   = s_m2_rx_dma;
    s_uarts[BSP_UART_M2].rx_dma_size  = (uint16_t)sizeof(s_m2_rx_dma);
    s_uarts[BSP_UART_M2].tx_ring_buf  = s_m2_tx_ring;
    s_uarts[BSP_UART_M2].tx_ring_size = (uint16_t)sizeof(s_m2_tx_ring);
    s_uarts[BSP_UART_M2].tx_dma_buf   = s_m2_tx_dma;
    s_uarts[BSP_UART_M2].tx_dma_size  = (uint16_t)sizeof(s_m2_tx_dma);

    /* M3 (Z轴丝杆): USART6 (PC6=TX, PC7=RX) */
    s_uarts[BSP_UART_M3].huart        = &huart6;
    s_uarts[BSP_UART_M3].rx_dma_buf   = s_m3_rx_dma;
    s_uarts[BSP_UART_M3].rx_dma_size  = (uint16_t)sizeof(s_m3_rx_dma);
    s_uarts[BSP_UART_M3].tx_ring_buf  = s_m3_tx_ring;
    s_uarts[BSP_UART_M3].tx_ring_size = (uint16_t)sizeof(s_m3_tx_ring);
    s_uarts[BSP_UART_M3].tx_dma_buf   = s_m3_tx_dma;
    s_uarts[BSP_UART_M3].tx_dma_size  = (uint16_t)sizeof(s_m3_tx_dma);

    /* ESP32-B 无线双向: USART2 */
    s_uarts[BSP_UART_ESP].huart        = &huart2;
    s_uarts[BSP_UART_ESP].rx_dma_buf   = s_esp_rx_dma;
    s_uarts[BSP_UART_ESP].rx_dma_size  = (uint16_t)sizeof(s_esp_rx_dma);
    s_uarts[BSP_UART_ESP].tx_ring_buf  = s_esp_tx_ring;
    s_uarts[BSP_UART_ESP].tx_ring_size = (uint16_t)sizeof(s_esp_tx_ring);
    s_uarts[BSP_UART_ESP].tx_dma_buf   = s_esp_tx_dma;
    s_uarts[BSP_UART_ESP].tx_dma_size  = (uint16_t)sizeof(s_esp_tx_dma);

    for (uint8_t i = 0U; i < (uint8_t)BSP_UART_COUNT; i++)
    {
        StartRxDma(&s_uarts[i]);
    }
}

HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if ((ch >= BSP_UART_COUNT) || (buf == NULL) || (len == 0U))
    {
        return HAL_ERROR;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    if ((ctx->huart == NULL) || (len >= ctx->tx_ring_size))
    {
        return HAL_ERROR;
    }

    /* 常规情况下立即入队并触发 TX DMA 并行发射（零阻塞）；仅当背靠背突发装满队列时短等空位 */
    uint32_t start_ms = HAL_GetTick();
    while (EnqueueTxBytes(ctx, buf, len) == 0U)
    {
        KickTxDma(ctx);
        if ((HAL_GetTick() - start_ms) >= MOTOR_UART_TX_TIMEOUT_MS)
        {
            ctx->diag.tx_drop_cnt++;
            return HAL_TIMEOUT;
        }
    }

    KickTxDma(ctx);
    return HAL_OK;
}

HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len)
{
    if ((ch >= BSP_UART_COUNT) || (buf == NULL) || (len == 0U))
    {
        return HAL_ERROR;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    if ((ctx->huart == NULL) || (len >= ctx->tx_ring_size))
    {
        return HAL_ERROR;
    }

    if (EnqueueTxBytes(ctx, buf, len) == 0U)
    {
        ctx->diag.tx_drop_cnt++;
        return HAL_BUSY;
    }

    KickTxDma(ctx);
    return HAL_OK;
}

HAL_StatusTypeDef BspUart_FlushTx(BspUartCh_t ch, uint32_t timeout_ms)
{
    if (ch >= BSP_UART_COUNT)
    {
        return HAL_ERROR;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    uint32_t start_ms = HAL_GetTick();

    while ((ctx->tx_busy != 0U) || (ctx->tx_head != ctx->tx_tail))
    {
        KickTxDma(ctx);
        if ((HAL_GetTick() - start_ms) >= timeout_ms)
        {
            return HAL_TIMEOUT;
        }
    }
    return HAL_OK;
}

uint8_t BspUart_IsTxReady(BspUartCh_t ch)
{
    if ((ch >= BSP_UART_COUNT) || (s_uarts[ch].huart == NULL))
    {
        return 0U;
    }
    const BspUartCtx_t *ctx = &s_uarts[ch];
    return ((ctx->tx_busy == 0U) &&
            (ctx->tx_head == ctx->tx_tail) &&
            (ctx->huart->gState == HAL_UART_STATE_READY)) ? 1U : 0U;
}

void BspUart_EnsureRxArmed(BspUartCh_t ch)
{
    if (ch >= BSP_UART_COUNT)
    {
        return;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    if (ctx->huart == NULL)
    {
        return;
    }

    /* 仅在主循环上下文重装异常中止的 RX DMA，100% 避免中断与主循环抢 huart->Lock */
    if ((ctx->rx_rearm_needed != 0U) || (ctx->huart->RxState == HAL_UART_STATE_READY))
    {
        if (ctx->huart->RxState != HAL_UART_STATE_READY)
        {
            (void)HAL_UART_AbortReceive(ctx->huart);
        }
        ctx->diag.rearm_cnt++;
        StartRxDma(ctx);
    }

    /* 兜底续踢待发 TX 队列 */
    if ((ctx->tx_busy == 0U) && (ctx->tx_tail != ctx->tx_head))
    {
        KickTxDma(ctx);
    }
}

uint8_t BspUart_ReadByte(BspUartCh_t ch, uint8_t *out_byte)
{
    if ((ch >= BSP_UART_COUNT) || (out_byte == NULL))
    {
        return 0U;
    }

    BspUartCtx_t *ctx = &s_uarts[ch];
    if ((ctx->huart == NULL) || (ctx->huart->hdmarx == NULL))
    {
        return 0U;
    }

    /* 直接追踪 Circular DMA 硬件剩余计数值 NDTR，实时计算最新写入偏移 hw_head */
    uint16_t rem     = (uint16_t)__HAL_DMA_GET_COUNTER(ctx->huart->hdmarx);
    uint16_t hw_head = (uint16_t)((ctx->rx_dma_size - rem) % ctx->rx_dma_size);

    if (ctx->rx_tail == hw_head)
    {
        return 0U;
    }

    *out_byte = ctx->rx_dma_buf[ctx->rx_tail];
    uint16_t next_tail = (uint16_t)(ctx->rx_tail + 1U);
    if (next_tail >= ctx->rx_dma_size)
    {
        next_tail = 0U;
    }
    ctx->rx_tail = next_tail;
    ctx->diag.rx_bytes++;
    return 1U;
}

const BspUartDiag_t *BspUart_GetDiag(BspUartCh_t ch)
{
    if (ch >= BSP_UART_COUNT)
    {
        return NULL;
    }
    return &s_uarts[ch].diag;
}

/* ======================== HAL UART DMA 中断回调 ======================== */

void HAL_UARTEx_RxEventCallback(UART_HandleTypeDef *huart, uint16_t Size)
{
    (void)Size;
    BspUartCtx_t *ctx = FindCtxByHandle(huart);
    if (ctx == NULL)
    {
        return;
    }

    /* Circular DMA 模式下硬件永不停止搬运，无需重装；此处仅记录 IDLE 事件供观测 */
    if (HAL_UARTEx_GetRxEventType(huart) == HAL_UART_RXEVENT_IDLE)
    {
        ctx->diag.rx_idle_cnt++;
    }
}

void HAL_UART_TxCpltCallback(UART_HandleTypeDef *huart)
{
    BspUartCtx_t *ctx = FindCtxByHandle(huart);
    if (ctx == NULL)
    {
        return;
    }

    ctx->tx_busy = 0U;
    ctx->diag.tx_dma_cplt_cnt++;

    /* 若发送期间队列又入队新指令，立即链式续发下一批 DMA */
    KickTxDma(ctx);
}

void HAL_UART_ErrorCallback(UART_HandleTypeDef *huart)
{
    BspUartCtx_t *ctx = FindCtxByHandle(huart);
    if (ctx == NULL)
    {
        return;
    }

    uint32_t err = HAL_UART_GetError(huart);
    if ((err & HAL_UART_ERROR_ORE) != 0UL) ctx->diag.ore_cnt++;
    if ((err & HAL_UART_ERROR_FE)  != 0UL) ctx->diag.fe_cnt++;
    if ((err & HAL_UART_ERROR_NE)  != 0UL) ctx->diag.ne_cnt++;
    if ((err & HAL_UART_ERROR_PE)  != 0UL) ctx->diag.pe_cnt++;
    if ((err & HAL_UART_ERROR_DMA) != 0UL) ctx->diag.dma_err_cnt++;

    /* STM32F4 读 SR 后读 DR 一次清除 ORE/FE/NE/PE 全部硬件错误标志 */
    __HAL_UART_CLEAR_OREFLAG(huart);

    /* 若 RX DMA 被错误处理中止，交由主循环 BspUart_EnsureRxArmed 安全重装，杜绝锁冲突 */
    if (huart->RxState == HAL_UART_STATE_READY)
    {
        ctx->rx_rearm_needed = 1U;
    }

    /* 若 TX 侧因 DMA 错误卡住，复位 tx_busy 允许主循环恢复 */
    if (huart->gState == HAL_UART_STATE_READY)
    {
        ctx->tx_busy = 0U;
    }
}
