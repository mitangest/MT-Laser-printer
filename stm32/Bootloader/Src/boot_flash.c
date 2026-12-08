/**
  ******************************************************************************
  * @file    boot_flash.c
  * @brief   STM32F407VGT6 Bootloader Flash 擦写、断电防砖 Meta 与全镜像校验实现
  ******************************************************************************
  */

#include "boot_flash.h"
#include "crc_util.h"
#include "stm32f4xx_hal.h"
#include <string.h>

typedef struct
{
    uint32_t sector_id;
    uint32_t base_addr;
    uint32_t size;
} FlashSectorInfo_t;

/* App 槽对应的物理扇区表：Sector 4 (64KB) + Sector 5..11 (7 x 128KB) = 960KB */
static const FlashSectorInfo_t s_app_sectors[] = {
    { FLASH_SECTOR_4,  0x08010000UL,  64UL * 1024UL },
    { FLASH_SECTOR_5,  0x08020000UL, 128UL * 1024UL },
    { FLASH_SECTOR_6,  0x08040000UL, 128UL * 1024UL },
    { FLASH_SECTOR_7,  0x08060000UL, 128UL * 1024UL },
    { FLASH_SECTOR_8,  0x08080000UL, 128UL * 1024UL },
    { FLASH_SECTOR_9,  0x080A0000UL, 128UL * 1024UL },
    { FLASH_SECTOR_10, 0x080C0000UL, 128UL * 1024UL },
    { FLASH_SECTOR_11, 0x080E0000UL, 128UL * 1024UL }
};

static void FlashCache_Pause(void)
{
    __HAL_FLASH_DATA_CACHE_DISABLE();
    __HAL_FLASH_INSTRUCTION_CACHE_DISABLE();
}

static void FlashCache_Resume(void)
{
    __HAL_FLASH_DATA_CACHE_RESET();
    __HAL_FLASH_INSTRUCTION_CACHE_RESET();
    __HAL_FLASH_DATA_CACHE_ENABLE();
    __HAL_FLASH_INSTRUCTION_CACHE_ENABLE();
}

static uint8_t EraseSingleSector(uint32_t sector_id)
{
    /* 硬防线：严禁擦除 Sector 0..2 Bootloader 区域 */
    if (sector_id < FLASH_SECTOR_3)
    {
        return 0U;
    }

    FLASH_EraseInitTypeDef erase = {0};
    uint32_t sector_err = 0UL;

    erase.TypeErase    = FLASH_TYPEERASE_SECTORS;
    erase.VoltageRange = FLASH_VOLTAGE_RANGE_3; /* 2.7V ~ 3.6V, 32-bit 并行擦除 */
    erase.Sector       = sector_id;
    erase.NbSectors    = 1UL;

    __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_EOP | FLASH_FLAG_OPERR | FLASH_FLAG_WRPERR |
                           FLASH_FLAG_PGAERR | FLASH_FLAG_PGPERR | FLASH_FLAG_PGSERR);

    if (HAL_FLASHEx_Erase(&erase, &sector_err) != HAL_OK)
    {
        return 0U;
    }
    return (sector_err == 0xFFFFFFFFUL) ? 1U : 0U;
}

uint8_t BootFlash_WriteMeta(const AppMeta_t *meta)
{
    if (meta == NULL)
    {
        return 0U;
    }

    AppMeta_t copy = *meta;
    copy.meta_crc32 = Crc32_Calc((const uint8_t *)&copy, sizeof(AppMeta_t) - sizeof(copy.meta_crc32));

    uint8_t ok = 0U;
    FlashCache_Pause();
    if (HAL_FLASH_Unlock() == HAL_OK)
    {
        if (EraseSingleSector(FLASH_SECTOR_3) != 0U)
        {
            const uint32_t *words = (const uint32_t *)&copy;
            ok = 1U;
            for (uint32_t i = 0U; i < (sizeof(AppMeta_t) / 4U); i++)
            {
                uint32_t addr = META_FLASH_BASE + (i * 4UL);
                if (HAL_FLASH_Program(FLASH_TYPEPROGRAM_WORD, addr, words[i]) != HAL_OK)
                {
                    ok = 0U;
                    break;
                }
            }
        }
        (void)HAL_FLASH_Lock();
    }
    FlashCache_Resume();

    if (ok != 0U)
    {
        if (memcmp((const void *)META_FLASH_BASE, &copy, sizeof(AppMeta_t)) != 0)
        {
            ok = 0U;
        }
    }
    return ok;
}

uint8_t BootFlash_EraseAppForSize(uint32_t total_size, uint32_t *out_erased_bytes)
{
    if ((total_size < APP_MIN_IMAGE_SIZE) || (total_size > APP_MAX_IMAGE_SIZE))
    {
        return 0U;
    }

    /* 1. 先将 Sector 3 元数据标记为 IN_PROGRESS，防止擦写中断电重启误当出厂裸烧跳入残缺 App */
    AppMeta_t pending;
    memset(&pending, 0, sizeof(pending));
    pending.magic    = APP_META_MAGIC;
    pending.meta_ver = APP_META_VERSION;
    pending.state    = APP_META_STATE_IN_PROGRESS;
    pending.app_size = total_size;
    if (BootFlash_WriteMeta(&pending) == 0U)
    {
        return 0U;
    }

    /* 2. 按需仅擦除覆盖 [APP_FLASH_BASE, APP_FLASH_BASE + total_size) 的物理扇区 */
    uint32_t target_end   = APP_FLASH_BASE + total_size;
    uint32_t erased_bytes = 0UL;
    uint8_t  ok           = 0U;

    FlashCache_Pause();
    if (HAL_FLASH_Unlock() == HAL_OK)
    {
        ok = 1U;
        const uint32_t sec_cnt = (uint32_t)(sizeof(s_app_sectors) / sizeof(s_app_sectors[0]));
        for (uint32_t i = 0U; i < sec_cnt; i++)
        {
            if (s_app_sectors[i].base_addr >= target_end)
            {
                break;
            }
            if (EraseSingleSector(s_app_sectors[i].sector_id) == 0U)
            {
                ok = 0U;
                break;
            }
            erased_bytes += s_app_sectors[i].size;
        }
        (void)HAL_FLASH_Lock();
    }
    FlashCache_Resume();

    if ((ok != 0U) && (out_erased_bytes != NULL))
    {
        *out_erased_bytes = erased_bytes;
    }
    return ok;
}

uint8_t BootFlash_WriteChunk(uint32_t offset, const uint8_t *data, uint16_t len)
{
    if ((data == NULL) || (len == 0U) || ((offset & 0x03UL) != 0UL))
    {
        return 0U;
    }
    if ((offset > APP_FLASH_SIZE) || ((uint32_t)len > (APP_FLASH_SIZE - offset)))
    {
        return 0U;
    }

    uint32_t base_addr = APP_FLASH_BASE + offset;

    /* 幂等重传检查：若目标 Flash 已经等于待写内容，直接视为成功 */
    if (memcmp((const void *)base_addr, data, len) == 0)
    {
        return 1U;
    }

    uint8_t ok = 0U;
    FlashCache_Pause();
    if (HAL_FLASH_Unlock() == HAL_OK)
    {
        __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_EOP | FLASH_FLAG_OPERR | FLASH_FLAG_WRPERR |
                               FLASH_FLAG_PGAERR | FLASH_FLAG_PGPERR | FLASH_FLAG_PGSERR);
        ok = 1U;
        for (uint16_t pos = 0U; pos < len; pos = (uint16_t)(pos + 4U))
        {
            uint32_t word = 0xFFFFFFFFUL;
            uint16_t rem  = (uint16_t)(len - pos);
            uint16_t cpy  = (rem >= 4U) ? 4U : rem;
            memcpy(&word, &data[pos], cpy);

            if (HAL_FLASH_Program(FLASH_TYPEPROGRAM_WORD, base_addr + pos, word) != HAL_OK)
            {
                ok = 0U;
                break;
            }
        }
        (void)HAL_FLASH_Lock();
    }
    FlashCache_Resume();

    if (ok != 0U)
    {
        if (memcmp((const void *)base_addr, data, len) != 0)
        {
            ok = 0U;
        }
    }
    return ok;
}

uint32_t BootFlash_CalcAppCrc32(uint32_t total_size)
{
    if ((total_size == 0UL) || (total_size > APP_FLASH_SIZE))
    {
        return 0UL;
    }
    return Crc32_Calc((const uint8_t *)APP_FLASH_BASE, total_size);
}

uint8_t BootFlash_ValidateApp(uint32_t *out_fw_ver, uint8_t *out_has_meta)
{
    if (out_fw_ver != NULL)   *out_fw_ver   = 0UL;
    if (out_has_meta != NULL) *out_has_meta = 0U;

    /* 1. 向量表合法性必检 */
    if (BootApp_IsVectorTableValid(APP_FLASH_BASE) == 0U)
    {
        return 0U;
    }

    const AppMeta_t *meta = (const AppMeta_t *)META_FLASH_BASE;

    /* 2. 检查是否为空 Meta（全 0xFF：出厂 SWD 直接合并烧录 Boot+App 尚未经过 OTA） */
    const uint8_t *raw = (const uint8_t *)META_FLASH_BASE;
    uint8_t all_ff = 1U;
    for (uint32_t i = 0U; i < sizeof(AppMeta_t); i++)
    {
        if (raw[i] != 0xFFU)
        {
            all_ff = 0U;
            break;
        }
    }
    if (all_ff != 0U)
    {
        return 1U;
    }

    /* 3. 非空 Meta 必须结构完整、状态为 VALID、大小合法且全镜像 CRC32 匹配 */
    if (BootMeta_IsStructValid(meta) == 0U)
    {
        return 0U;
    }
    if (meta->state != APP_META_STATE_VALID)
    {
        return 0U;
    }
    if ((meta->app_size < APP_MIN_IMAGE_SIZE) || (meta->app_size > APP_MAX_IMAGE_SIZE))
    {
        return 0U;
    }

    uint32_t calc_crc = BootFlash_CalcAppCrc32(meta->app_size);
    if (calc_crc != meta->app_crc32)
    {
        return 0U;
    }

    if (out_fw_ver != NULL)   *out_fw_ver   = meta->fw_version;
    if (out_has_meta != NULL) *out_has_meta = 1U;
    return 1U;
}
