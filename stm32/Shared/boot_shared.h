/**
  ******************************************************************************
  * @file    boot_shared.h
  * @brief   STM32F407VET6 (512KB Flash) Bootloader 与 App 共享分区、RAM 信箱与元数据定义
  ******************************************************************************
  */

#ifndef __BOOT_SHARED_H
#define __BOOT_SHARED_H

#ifdef __cplusplus
extern "C" {
#endif

#include <stdint.h>

/* ======================== 1. Flash 物理扇区分区表 (512 KB) ========================
 * Sector 0..2 (3 x 16KB = 48KB) : 0x0800_0000 .. 0x0800_BFFF -> Bootloader
 * Sector 3    (1 x 16KB = 16KB) : 0x0800_C000 .. 0x0800_FFFF -> OTA 元数据 (AppMeta_t)
 * Sector 4    (64KB)            : 0x0801_0000 .. 0x0801_FFFF -> App 主固件起始
 * Sector 5..7 (3 x 128KB)       : 0x0802_0000 .. 0x0807_FFFF -> App 主固件延续 (总计 448KB)
 */
#define BOOT_FLASH_BASE             0x08000000UL
#define BOOT_FLASH_SIZE             0x0000C000UL    /* 48 KB */

#define META_FLASH_BASE             0x0800C000UL
#define META_FLASH_SIZE             0x00004000UL    /* 16 KB (Sector 3) */

#define APP_FLASH_BASE              0x08010000UL
#define APP_FLASH_SIZE              0x00070000UL    /* 448 KB (Sector 4..7) */
#define APP_FLASH_END               (APP_FLASH_BASE + APP_FLASH_SIZE)

#define APP_MIN_IMAGE_SIZE          512UL
#define APP_MAX_IMAGE_SIZE          APP_FLASH_SIZE

_Static_assert(APP_FLASH_END == 0x08080000UL, "App must end at the STM32F407VE 512KB Flash boundary");

/* ======================== 2. 跨软复位 RAM 信箱 (64 B NOINIT) ========================
 * 位于 128 KB SRAM 最顶端 (0x2001_FFC0 .. 0x2001_FFFF)；
 * Bootloader 与 App 链接脚本均将 RAM 结束与 _estack 设在 0x2001_FFC0，确保不被清零或压栈覆盖。
 */
#define BOOT_MAILBOX_ADDR           0x2001FFC0UL
#define BOOT_MAILBOX_SIZE           64UL
#define BOOT_MAILBOX_MAGIC          0x4D544F54UL    /* "MTOT" 请求进入 Bootloader */

typedef enum
{
    BOOT_REASON_NONE        = 0U,
    BOOT_REASON_APP_CMD     = 1U, /* App 收到 OTA_ENTER 指令主动软复位 */
    BOOT_REASON_RESERVED    = 2U, /* 预留编号（无实体按键） */
    BOOT_REASON_APP_INVALID = 3U, /* App 向量表非法或 Meta/CRC32 校验失败 */
    BOOT_REASON_HOST_SYNC   = 4U  /* 上电握手窗口内收到 ESP32 HELLO 截停 */
} BootReason_t;

typedef struct __attribute__((packed))
{
    uint32_t magic;
    uint32_t reason;
    uint32_t req_baud;
    uint32_t reserved[12];
    uint32_t crc32; /* 前 60 字节的 IEEE CRC32 */
} BootMailbox_t;

/* ======================== 3. Flash Sector 3 元数据 (64 B) ======================== */

#define APP_META_MAGIC              0x4D544150UL    /* "MTAP" */
#define APP_META_VERSION            1UL
#define APP_META_STATE_IN_PROGRESS  0x55AA55AAUL    /* OTA 擦写进行中（断电重启必留 Bootloader） */
#define APP_META_STATE_VALID        0xA5A55A5AUL    /* OTA 写入并全镜像 CRC32 校验通过 */

typedef struct __attribute__((packed))
{
    uint32_t magic;
    uint32_t meta_ver;
    uint32_t state;
    uint32_t app_size;
    uint32_t app_crc32;
    uint32_t fw_version;    /* 0x00MMNNPP */
    uint32_t reserved[9];
    uint32_t meta_crc32;    /* 前 60 字节的 IEEE CRC32 */
} AppMeta_t;

/* 静态编译期尺寸断言 */
_Static_assert(sizeof(BootMailbox_t) == 64U, "BootMailbox_t must be 64 bytes");
_Static_assert(sizeof(AppMeta_t)     == 64U, "AppMeta_t must be 64 bytes");

/* ======================== 4. 共享辅助接口 ======================== */

/* App 侧调用：写入跨复位信箱，请求重启后停留在 Bootloader */
void BootMailbox_WriteRequest(BootReason_t reason, uint32_t req_baud);

/* Bootloader 侧调用：检测并一次性消费跨复位信箱（有效返回 1 并输出字段，随后清零信箱） */
uint8_t BootMailbox_ConsumeRequest(uint32_t *out_reason, uint32_t *out_baud);

/* 校验 AppMeta_t 结构体魔数与 meta_crc32 是否有效 */
uint8_t BootMeta_IsStructValid(const AppMeta_t *meta);

/* 校验 App 向量表地址（MSP 与 Reset_Handler）是否落在合法 RAM / App Flash 范围 */
uint8_t BootApp_IsVectorTableValid(uint32_t app_base);

#ifdef __cplusplus
}
#endif

#endif /* __BOOT_SHARED_H */
