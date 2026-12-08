/**
  ******************************************************************************
  * @file    bsp_usb_cdc.h
  * @brief   App 侧 USB_OTG_FS CDC 虚拟串口环形缓冲收发、防堵死与断连守护接口
  ******************************************************************************
  */

#ifndef __BSP_USB_CDC_H
#define __BSP_USB_CDC_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

typedef struct
{
    uint32_t rx_bytes;
    uint32_t rx_drop_bytes;
    uint32_t tx_bytes;
    uint32_t tx_drop_frames;
    uint32_t tx_stall_cnt;
    uint32_t disconnect_cnt;
} BspUsbCdcDiag_t;

void    BspUsbCdc_Init(void);
uint8_t BspUsbCdc_IsConfigured(void);
uint8_t BspUsbCdc_IsHostReady(void);
uint8_t BspUsbCdc_IsTxReady(void);

/* 消费一次 USB 连接(DTR 上升) / 断开(DTR 降落或拔线) 边沿事件 */
uint8_t BspUsbCdc_ConsumeConnectEvent(void);
uint8_t BspUsbCdc_ConsumeDisconnectEvent(void);
uint8_t BspUsbCdc_ConsumeRxFault(void);

/* 周期维护：检查枚举掉线、TX 堵死超时并尝试推进待发送数据 */
void    BspUsbCdc_Poll(uint32_t now);

/* 从无锁接收环形缓冲读取 1 字节（有数据返回 1） */
uint8_t BspUsbCdc_ReadByte(uint8_t *out_byte);

/* 整帧非阻塞入队并立即尝试触发 USB IN 发送（成功返回 1，未连接/队列满/堵死返回 0） */
uint8_t BspUsbCdc_SendAsync(const uint8_t *data, uint16_t len);

/* 在超时内等待已入队 USB 数据发送完成（用于 OTA_ENTER 跳转前冲刷 ACK/EVT） */
uint8_t BspUsbCdc_FlushTx(uint32_t timeout_ms);

/* 安全停止并反初始化 USB_OTG_FS，且拉低 PA12 强制主机立刻感知断开 */
void    BspUsbCdc_DeInitForReset(uint32_t disconnect_ms);

/* 以下 4 个回调仅供 USB_DEVICE/App/usbd_cdc_if.c 的 USER CODE 段调用 */
void    BspUsbCdc_OnInitIsr(void);
void    BspUsbCdc_OnDeInitIsr(void);
void    BspUsbCdc_OnControlIsr(uint8_t cmd, uint8_t *pbuf, uint16_t length);
void    BspUsbCdc_OnRxIsr(const uint8_t *buf, uint32_t len);
void    BspUsbCdc_OnTxCpltIsr(void);

const BspUsbCdcDiag_t *BspUsbCdc_GetDiag(void);

#ifdef __cplusplus
}
#endif

#endif /* __BSP_USB_CDC_H */
