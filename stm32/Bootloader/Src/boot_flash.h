/**
  ******************************************************************************
  * @file    boot_flash.h
  * @brief   STM32F407VGT6 Bootloader Flash 按需擦除、Word 编程与镜像校验接口
  ******************************************************************************
  */

#ifndef __BOOT_FLASH_H
#define __BOOT_FLASH_H

#ifdef __cplusplus
extern "C" {
#endif

#include "boot_shared.h"
#include <stdint.h>

/* 擦除 Sector 3 元数据并写入指定 AppMeta_t（写入后自动回读校验） */
uint8_t BootFlash_WriteMeta(const AppMeta_t *meta);

/* 将 Sector 3 标记为 OTA 进行中，并按 total_size 仅擦除必需的 App 扇区 (Sector 4..11) */
uint8_t BootFlash_EraseAppForSize(uint32_t total_size, uint32_t *out_erased_bytes);

/* 向 App 偏移 offset 写入 len 字节（支持幂等重试与回读校验，末片自动 0xFF 补齐字边界） */
uint8_t BootFlash_WriteChunk(uint32_t offset, const uint8_t *data, uint16_t len);

/* 计算 App 区 [APP_FLASH_BASE, APP_FLASH_BASE + total_size) 全镜像 IEEE CRC32 */
uint32_t BootFlash_CalcAppCrc32(uint32_t total_size);

/* 校验当前 Flash 中是否存在可安全启动的 App（兼顾 OTA Meta 校验与出厂 SWD 裸烧） */
uint8_t BootFlash_ValidateApp(uint32_t *out_fw_ver, uint8_t *out_has_meta);

#ifdef __cplusplus
}
#endif

#endif /* __BOOT_FLASH_H */
