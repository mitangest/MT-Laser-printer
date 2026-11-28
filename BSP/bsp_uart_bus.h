/**
  ******************************************************************************
  * @file    bsp_uart_bus.h
  * @brief   四路串口总线统一抽象（M1 USART1 / M2 USART3 / M3 DWT软TX+UART5 / ESP USART2）
  ******************************************************************************
  */

#ifndef __BSP_UART_BUS_H
#define __BSP_UART_BUS_H

#ifdef __cplusplus
extern "C" {
#endif

#include "main.h"
#include <stdint.h>

typedef enum
{
    BSP_UART_M1  = 0,   /* USART1: PB6(TX), PB7(RX) */
    BSP_UART_M2  = 1,   /* USART3: PB10(TX), PB11(RX) */
    BSP_UART_M3  = 2,   /* PD1(DWT软TX), PD2(UART5_RX) */
    BSP_UART_ESP = 3,   /* USART2: PD5(TX), PD6(RX) */
    BSP_UART_COUNT = 4
} BspUartCh_t;

/* 初始化四路串口接收中断与环形缓冲 */
void BspUart_Init(void);

/* 同步无锁发送（M1/M2 使用寄存器直发不触碰 HAL Lock；M3 使用 DWT 晶振级精准软发送） */
HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len);

/* 非阻塞中断发送（用于 ESP32-B 遥测上报，调用方需保证 buf 在发送期间有效） */
HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len);

/* 查询异步发送通道是否空闲 */
uint8_t BspUart_IsTxReady(BspUartCh_t ch);

/* 检查并在需要时重装单字节中断接收 */
void BspUart_EnsureRxArmed(BspUartCh_t ch);

/* 从指定通道环形缓冲读取 1 字节，有数据返回 1，否则返回 0 */
uint8_t BspUart_ReadByte(BspUartCh_t ch, uint8_t *out_byte);

#ifdef __cplusplus
}
#endif

#endif /* __BSP_UART_BUS_H */
