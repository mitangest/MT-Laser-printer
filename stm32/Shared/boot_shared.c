/**
  ******************************************************************************
  * @file    boot_shared.c
  * @brief   Bootloader 与 App 共享 RAM 信箱、元数据与向量表校验实现
  ******************************************************************************
  */

#include "boot_shared.h"
#include "crc_util.h"
#include <string.h>

#define STM32F407_SRAM_START    0x20000000UL
#define STM32F407_SRAM_END      0x20020000UL

void BootMailbox_WriteRequest(BootReason_t reason, uint32_t req_baud)
{
    volatile BootMailbox_t *mb = (volatile BootMailbox_t *)BOOT_MAILBOX_ADDR;
    BootMailbox_t tmp;
    memset(&tmp, 0, sizeof(tmp));

    tmp.magic    = BOOT_MAILBOX_MAGIC;
    tmp.reason   = (uint32_t)reason;
    tmp.req_baud = (req_baud != 0UL) ? req_baud : 115200UL;
    tmp.crc32    = Crc32_Calc((const uint8_t *)&tmp, sizeof(tmp) - sizeof(tmp.crc32));

    const uint32_t *src = (const uint32_t *)&tmp;
    volatile uint32_t *dst = (volatile uint32_t *)mb;
    for (uint32_t i = 0U; i < (sizeof(BootMailbox_t) / 4U); i++)
    {
        dst[i] = src[i];
    }
}

uint8_t BootMailbox_ConsumeRequest(uint32_t *out_reason, uint32_t *out_baud)
{
    volatile BootMailbox_t *mb = (volatile BootMailbox_t *)BOOT_MAILBOX_ADDR;
    BootMailbox_t tmp;

    const volatile uint32_t *src = (const volatile uint32_t *)mb;
    uint32_t *dst = (uint32_t *)&tmp;
    for (uint32_t i = 0U; i < (sizeof(BootMailbox_t) / 4U); i++)
    {
        dst[i] = src[i];
    }

    uint8_t valid = 0U;
    if (tmp.magic == BOOT_MAILBOX_MAGIC)
    {
        uint32_t calc = Crc32_Calc((const uint8_t *)&tmp, sizeof(tmp) - sizeof(tmp.crc32));
        if (calc == tmp.crc32)
        {
            valid = 1U;
            if (out_reason != NULL) *out_reason = tmp.reason;
            if (out_baud   != NULL) *out_baud   = tmp.req_baud;
        }
    }

    /* 无论是否有效均立即清空信箱，避免死循环停留在 Bootloader */
    volatile uint32_t *clr = (volatile uint32_t *)mb;
    for (uint32_t i = 0U; i < (sizeof(BootMailbox_t) / 4U); i++)
    {
        clr[i] = 0UL;
    }

    return valid;
}

uint8_t BootMeta_IsStructValid(const AppMeta_t *meta)
{
    if (meta == NULL)
    {
        return 0U;
    }
    if ((meta->magic != APP_META_MAGIC) || (meta->meta_ver != APP_META_VERSION))
    {
        return 0U;
    }
    uint32_t calc = Crc32_Calc((const uint8_t *)meta, sizeof(AppMeta_t) - sizeof(meta->meta_crc32));
    return (calc == meta->meta_crc32) ? 1U : 0U;
}

uint8_t BootApp_IsVectorTableValid(uint32_t app_base)
{
    const volatile uint32_t *vec = (const volatile uint32_t *)app_base;
    uint32_t msp   = vec[0];
    uint32_t reset = vec[1];

    /* 初始主栈顶必须位于 128 KB 主 SRAM 范围内且 8 字节对齐 */
    if ((msp < (STM32F407_SRAM_START + 0x400UL)) || (msp > STM32F407_SRAM_END) || ((msp & 0x07UL) != 0UL))
    {
        return 0U;
    }

    /* Reset_Handler 必须位于 App Flash 区间且为 Thumb 奇数地址 */
    if ((reset < APP_FLASH_BASE) || (reset >= APP_FLASH_END) || ((reset & 0x01UL) == 0UL))
    {
        return 0U;
    }

    return 1U;
}
