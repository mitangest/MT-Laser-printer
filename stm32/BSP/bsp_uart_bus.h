/**
  ******************************************************************************
  * @file    bsp_uart_bus.h
  * @brief   3 路全双工硬件串口 DMA 总线抽象
  *          - M1 (USART6, PC6/PC7):  RX=DMA2_S2_C5(Circ), TX=DMA2_S7_C5(Norm)
  *          - M2 (USART3, PC10/PC11):RX=DMA1_S1_C4(Circ), TX=DMA1_S3_C4(Norm)
  *          - M3 (UART5,  PC12/PD2): RX=DMA1_S0_C4(Circ), TX=DMA1_S7_C4(Norm)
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
    BSP_UART_M1  = 0,   /* USART6: PC6(TX), PC7(RX)   */
    BSP_UART_M2  = 1,   /* USART3: PC10(TX), PC11(RX) */
    BSP_UART_M3  = 2,   /* UART5 : PC12(TX), PD2(RX)  */
    BSP_UART_COUNT = 3
} BspUartCh_t;

typedef struct
{
    uint32_t tx_bytes;
    uint32_t rx_bytes;
    uint32_t rx_idle_cnt;
    uint32_t tx_dma_cplt_cnt;
    uint32_t tx_drop_cnt;
    uint32_t ore_cnt;
    uint32_t fe_cnt;
    uint32_t ne_cnt;
    uint32_t pe_cnt;
    uint32_t dma_err_cnt;
    uint32_t rearm_cnt;
} BspUartDiag_t;

/* 初始化 3 路串口 Circular RX DMA 与队列式 TX DMA 上下文 */
void BspUart_Init(void);

/* 电机命令发送：入队并立即启动硬件 TX DMA（零阻塞并行发射，仅当队列满时短等待腾空） */
HAL_StatusTypeDef BspUart_SendBlocking(BspUartCh_t ch, const uint8_t *buf, uint16_t len);

/* 紧急插队发送（专供急停命令）：清空发送队列中尚未发出的普通帧并最高优先触发 DMA */
HAL_StatusTypeDef BspUart_SendUrgent(BspUartCh_t ch, const uint8_t *buf, uint16_t len);

/* 非阻塞 DMA 发送（用于串口异步发送，队列空间不足立即返回 HAL_BUSY） */
HAL_StatusTypeDef BspUart_SendAsyncIT(BspUartCh_t ch, const uint8_t *buf, uint16_t len);

/* 仅将数据帧装入发送环形队列而不立即触发 DMA（配合 BspUart_KickDualTx 实现双路亚微秒同步发射） */
HAL_StatusTypeDef BspUart_EnqueueOnly(BspUartCh_t ch, const uint8_t *buf, uint16_t len);

/* 在极短关中断临界区内同时启动两路独立硬件串口 TX DMA，将 CoreXY 双轴启动相位差压至 < 2 us */
void BspUart_KickDualTx(BspUartCh_t ch1, BspUartCh_t ch2);

/* 等待指定通道 TX DMA 队列全部发送完成 */
HAL_StatusTypeDef BspUart_FlushTx(BspUartCh_t ch, uint32_t timeout_ms);

/* 查询指定通道 TX 是否空闲（无在途 DMA 且发送队列为空） */
uint8_t BspUart_IsTxReady(BspUartCh_t ch);

/* 主循环维护：若发生串口硬件错误导致 RX DMA 中止，在主循环安全重装；同时续踢 TX 队列 */
void BspUart_EnsureRxArmed(BspUartCh_t ch);

/* 零拷贝直读 Circular RX DMA 缓冲 1 字节，有数据返回 1，否则返回 0 */
uint8_t BspUart_ReadByte(BspUartCh_t ch, uint8_t *out_byte);

/* 查询指定通道串口健康与错误诊断计数 */
const BspUartDiag_t *BspUart_GetDiag(BspUartCh_t ch);

#ifdef __cplusplus
}
#endif

#endif /* __BSP_UART_BUS_H */
