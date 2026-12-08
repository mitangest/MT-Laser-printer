/**
  ******************************************************************************
  * @file    usb_phy_util.h
  * @brief   STM32F407 USB_OTG_FS PHY 强制软断连工具（兼容板载 R6=1.5kΩ 外置上拉）
  ******************************************************************************
  */

#ifndef __USB_PHY_UTIL_H
#define __USB_PHY_UTIL_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* 将 PA12 (USB_DP) 推挽拉低 low_ms 毫秒后再释放，迫使 Linux/Windows 主机立即识别断开并干净重枚举 */
void UsbPhy_ForceDisconnectPulse(uint32_t low_ms);

#ifdef __cplusplus
}
#endif

#endif /* __USB_PHY_UTIL_H */
