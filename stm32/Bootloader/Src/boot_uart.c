/**
  ******************************************************************************
  * @file    boot_uart.c
  * @brief   Bootloader 专用 USART2 (PD5/PD6) 寄存器级 RXNE 环形缓冲与稳健发送实现
  ******************************************************************************
  */

#include "boot_uart.h"
#include "stm32f4xx_hal.h"

#define BOOT_UART_RX_RING_SIZE  2048U

static UART_HandleTypeDef s_huart2;
static uint8_t            s_rx_ring[BOOT_UART_RX_RING_SIZE];
static volatile uint16_t  s_rx_head = 0U;
static volatile uint16_t  s_rx_tail = 0U;
static uint32_t           s_baud    = 115200UL;

static void ConfigureUart(uint32_t baudrate)
{
    s_baud    = baudrate;
    s_rx_head = 0U;
    s_rx_tail = 0U;

    HAL_NVIC_DisableIRQ(USART2_IRQn);

    s_huart2.Instance          = USART2;
    s_huart2.Init.BaudRate     = baudrate;
    s_huart2.Init.WordLength   = UART_WORDLENGTH_8B;
    s_huart2.Init.StopBits     = UART_STOPBITS_1;
    s_huart2.Init.Parity       = UART_PARITY_NONE;
    s_huart2.Init.Mode         = UART_MODE_TX_RX;
    s_huart2.Init.HwFlowCtl    = UART_HWCONTROL_NONE;
    s_huart2.Init.OverSampling = UART_OVERSAMPLING_16;
    (void)HAL_UART_Init(&s_huart2);

    /* 清除残留错误与 RXNE 标志，开启 RXNE 中断 */
    (void)USART2->SR;
    (void)USART2->DR;
    USART2->CR1 |= USART_CR1_RXNEIE;

    HAL_NVIC_SetPriority(USART2_IRQn, 2, 0);
    HAL_NVIC_ClearPendingIRQ(USART2_IRQn);
    HAL_NVIC_EnableIRQ(USART2_IRQn);
}

void BootUart_Init(uint32_t baudrate)
{
    __HAL_RCC_GPIOD_CLK_ENABLE();
    __HAL_RCC_USART2_CLK_ENABLE();

    GPIO_InitTypeDef gpio = {0};
    gpio.Pin       = GPIO_PIN_5 | GPIO_PIN_6;
    gpio.Mode      = GPIO_MODE_AF_PP;
    gpio.Pull      = GPIO_PULLUP;
    gpio.Speed     = GPIO_SPEED_FREQ_VERY_HIGH;
    gpio.Alternate = GPIO_AF7_USART2;
    HAL_GPIO_Init(GPIOD, &gpio);

    ConfigureUart((baudrate != 0UL) ? baudrate : 115200UL);
}

void BootUart_SetBaudrate(uint32_t baudrate)
{
    if (baudrate == 0UL)
    {
        return;
    }
    ConfigureUart(baudrate);
}

uint32_t BootUart_GetBaudrate(void)
{
    return s_baud;
}

void BootUart_DeInit(void)
{
    HAL_NVIC_DisableIRQ(USART2_IRQn);
    USART2->CR1 &= ~USART_CR1_RXNEIE;
    (void)HAL_UART_DeInit(&s_huart2);
    HAL_GPIO_DeInit(GPIOD, GPIO_PIN_5 | GPIO_PIN_6);
    __HAL_RCC_USART2_CLK_DISABLE();
}

uint8_t BootUart_ReadByte(uint8_t *out_byte)
{
    if ((out_byte == NULL) || (s_rx_tail == s_rx_head))
    {
        return 0U;
    }

    *out_byte = s_rx_ring[s_rx_tail];
    uint16_t next = (uint16_t)(s_rx_tail + 1U);
    if (next >= BOOT_UART_RX_RING_SIZE)
    {
        next = 0U;
    }
    s_rx_tail = next;
    return 1U;
}

void BootUart_Send(const uint8_t *buf, uint16_t len)
{
    if ((buf == NULL) || (len == 0U))
    {
        return;
    }

    for (uint16_t i = 0U; i < len; i++)
    {
        uint32_t start = HAL_GetTick();
        while ((USART2->SR & USART_SR_TXE) == 0UL)
        {
            if ((HAL_GetTick() - start) >= 50UL)
            {
                return;
            }
        }
        USART2->DR = buf[i];
    }

    /* 等待最后一个停止位完全发送完毕 */
    uint32_t tc_start = HAL_GetTick();
    while ((USART2->SR & USART_SR_TC) == 0UL)
    {
        if ((HAL_GetTick() - tc_start) >= 50UL)
        {
            break;
        }
    }
}

void BootUart_IRQHandler(void)
{
    uint32_t sr = USART2->SR;

    /* 若发生 ORE/NE/FE/PE 或收到字节，读 DR 同时清除硬件错误标志 */
    if ((sr & (USART_SR_RXNE | USART_SR_ORE | USART_SR_FE | USART_SR_NE | USART_SR_PE)) != 0UL)
    {
        uint8_t b = (uint8_t)(USART2->DR & 0xFFU);
        if ((sr & USART_SR_RXNE) != 0UL)
        {
            uint16_t next = (uint16_t)(s_rx_head + 1U);
            if (next >= BOOT_UART_RX_RING_SIZE)
            {
                next = 0U;
            }
            if (next != s_rx_tail)
            {
                s_rx_ring[s_rx_head] = b;
                s_rx_head            = next;
            }
        }
    }
}
