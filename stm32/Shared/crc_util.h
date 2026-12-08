/**
  ******************************************************************************
  * @file    crc_util.h
  * @brief   Bootloader 与 App 共享 CRC16-CCITT(FALSE) 与 IEEE CRC32 工具
  ******************************************************************************
  */

#ifndef __CRC_UTIL_H
#define __CRC_UTIL_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stddef.h>
#include <stdint.h>

/**
  * @brief  计算标准 CRC16-CCITT (FALSE)
  *         Poly=0x1021, Init=0xFFFF, RefIn=false, RefOut=false, XorOut=0x0000
  *         测试向量: "123456789" -> 0x29B1
  */
uint16_t Crc16_Ccitt(const uint8_t *data, size_t len);
/* Continue CRC over discontiguous buffers; initial state is 0xFFFF. */
uint16_t Crc16_CcittUpdate(uint16_t crc, const uint8_t *data, size_t len);

/**
  * @brief  标准 IEEE 802.3 CRC32 (流式与一次性接口)
  *         Poly=0xEDB88320 (reflected), Init=0xFFFFFFFF, XorOut=0xFFFFFFFF
  *         测试向量: "123456789" -> 0xCBF43926
  */
uint32_t Crc32_Init(void);
uint32_t Crc32_Update(uint32_t crc, const uint8_t *data, size_t len);
uint32_t Crc32_Final(uint32_t crc);
uint32_t Crc32_Calc(const uint8_t *data, size_t len);

#ifdef __cplusplus
}
#endif

#endif /* __CRC_UTIL_H */
