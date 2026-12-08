/**
  ******************************************************************************
  * @file    boot_uart.h
  * @brief   Bootloader 专用 USART2 (PD5/PD6) 轻量中断接收与阻塞发送驱动
  ******************************************************************************
  */

#ifndef __BOOT_UART_H
#define __BOOT_UART_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* 初始化 USART2 (PD5=TX, PD6=RX, AF7, 8N1) 及 RXNE 环形缓冲中断 */
void BootUart_Init(uint32_t baudrate);

/* 动态切换 USART2 波特率并清空接收缓冲 */
void BootUart_SetBaudrate(uint32_t baudrate);

/* 获取当前波特率 */
uint32_t BootUart_GetBaudrate(void);

/* 跳转 App 前彻底关闭并反初始化 USART2 */
void BootUart_DeInit(void);

/* 从环形缓冲读取 1 字节（有数据返回 1，无数据返回 0） */
uint8_t BootUart_ReadByte(uint8_t *out_byte);

/* 同步发送字节数组并等待移位寄存器 TC 彻底发完 */
void BootUart_Send(const uint8_t *buf, uint16_t len);

/* USART2 中断处理入口（由 boot_it.c 调用） */
void BootUart_IRQHandler(void);

#ifdef __cplusplus
}
#endif

#endif /* __BOOT_UART_H */
