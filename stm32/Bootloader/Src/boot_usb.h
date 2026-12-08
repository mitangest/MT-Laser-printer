/**
  ******************************************************************************
  * @file    boot_usb.h
  * @brief   Bootloader 专用 USB_OTG_FS CDC (VID=0x0483, PID=0x5741) 驱动接口
  ******************************************************************************
  */

#ifndef __BOOT_USB_H
#define __BOOT_USB_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* 启动 Bootloader USB CDC 设备（拉低 PA12 40ms 后枚举为 MT-Laser-Printer Bootloader） */
void    BootUsb_Init(void);

/* 停止并反初始化 USB_OTG_FS，且拉低 PA12 40ms 强制主机立即感知断开 */
void    BootUsb_DeInit(void);

/* USB 是否已激活且主机已打开端口（或已下发数据） */
uint8_t BootUsb_IsActive(void);
uint8_t BootUsb_IsHostReady(void);

/* 从无锁接收环形缓冲读取 1 字节（有数据返回 1） */
uint8_t BootUsb_ReadByte(uint8_t *out_byte);

/* 同步发送数据帧（短超时防挂死，适合 OTA ACK/NACK/READY 短帧） */
void    BootUsb_Send(const uint8_t *buf, uint16_t len);

/* OTG_FS 中断入口（由 boot_it.c 调用） */
void    BootUsb_IRQHandler(void);
uint8_t BootUsb_ConsumeResetEvent(void);

#ifdef __cplusplus
}
#endif

#endif /* __BOOT_USB_H */
