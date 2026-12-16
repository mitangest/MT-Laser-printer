/**
  ******************************************************************************
  * @file    app_nvm.c
  * @brief   STM32F407VE Sector 7 (128 KB) 追加式磨损均衡阈值持久化实现
  ******************************************************************************
  */

#include "app_nvm.h"
#include "app_config.h"
#include "crc_util.h"
#include "main.h"
#include <math.h>
#include <string.h>

static uint8_t  s_nvm_valid = 0U;
static uint32_t s_nvm_seq   = 0UL;

#ifdef APP_NVM_HOST_TEST
static AppNvmHostBackend_t s_host_backend;

void AppNvm_SetHostBackend(const AppNvmHostBackend_t *backend)
{
    memset(&s_host_backend, 0, sizeof(s_host_backend));
    if (backend != NULL)
    {
        s_host_backend = *backend;
    }
    s_nvm_valid = 0U;
    s_nvm_seq   = 0UL;
}

static uint32_t GetSlotCount(void)
{
    return (s_host_backend.buf != NULL) ? (s_host_backend.size / APP_NVM_SLOT_SIZE) : 0UL;
}

static const uint8_t *GetSlotPtr(uint32_t slot)
{
    return (s_host_backend.buf != NULL) ? (s_host_backend.buf + (slot * APP_NVM_SLOT_SIZE)) : NULL;
}

static uint8_t Backend_EraseSector(void)
{
    if (s_host_backend.erase_sector != NULL)
    {
        return s_host_backend.erase_sector();
    }
    if (s_host_backend.buf == NULL)
    {
        return 0U;
    }
    memset(s_host_backend.buf, 0xFF, s_host_backend.size);
    return 1U;
}

static uint8_t Backend_WriteRecord(uint32_t slot, const NvmThresholdRecord_t *rec)
{
    if (s_host_backend.buf == NULL)
    {
        return 0U;
    }
    uint32_t base = slot * APP_NVM_SLOT_SIZE;
    const uint32_t *words = (const uint32_t *)rec;
    for (uint32_t i = 0U; i < (APP_NVM_SLOT_SIZE / 4U); i++)
    {
        uint32_t off = base + (i * 4UL);
        if (s_host_backend.program_word != NULL)
        {
            if (s_host_backend.program_word(off, words[i]) == 0U)
            {
                return 0U;
            }
        }
        else
        {
            /* 模拟 NOR Flash 特性：只能将 1 写为 0 */
            uint32_t cur = 0UL;
            memcpy(&cur, s_host_backend.buf + off, 4U);
            if ((cur & words[i]) != words[i])
            {
                return 0U;
            }
            uint32_t next = cur & words[i];
            memcpy(s_host_backend.buf + off, &next, 4U);
        }
    }
    return (memcmp(s_host_backend.buf + base, rec, sizeof(*rec)) == 0) ? 1U : 0U;
}
#else
static uint32_t GetSlotCount(void)
{
    return APP_NVM_SLOT_COUNT;
}

static const uint8_t *GetSlotPtr(uint32_t slot)
{
    return (const uint8_t *)(APP_NVM_FLASH_BASE + (slot * APP_NVM_SLOT_SIZE));
}

static uint8_t Backend_EraseSector(void)
{
    FLASH_EraseInitTypeDef erase = {0};
    uint32_t sector_err = 0UL;
    uint8_t ok = 0U;

    erase.TypeErase    = FLASH_TYPEERASE_SECTORS;
    erase.VoltageRange = FLASH_VOLTAGE_RANGE_3;
    erase.Sector       = FLASH_SECTOR_7;
    erase.NbSectors    = 1UL;

    __HAL_FLASH_DATA_CACHE_DISABLE();
    if (HAL_FLASH_Unlock() == HAL_OK)
    {
        __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_EOP | FLASH_FLAG_OPERR | FLASH_FLAG_WRPERR |
                               FLASH_FLAG_PGAERR | FLASH_FLAG_PGPERR | FLASH_FLAG_PGSERR);
        if ((HAL_FLASHEx_Erase(&erase, &sector_err) == HAL_OK) && (sector_err == 0xFFFFFFFFUL))
        {
            ok = 1U;
        }
        (void)HAL_FLASH_Lock();
    }
    __HAL_FLASH_DATA_CACHE_RESET();
    __HAL_FLASH_DATA_CACHE_ENABLE();
    return ok;
}

static uint8_t Backend_WriteRecord(uint32_t slot, const NvmThresholdRecord_t *rec)
{
    uint32_t addr = APP_NVM_FLASH_BASE + (slot * APP_NVM_SLOT_SIZE);
    const uint32_t *words = (const uint32_t *)rec;
    uint8_t ok = 0U;

    __HAL_FLASH_DATA_CACHE_DISABLE();
    if (HAL_FLASH_Unlock() == HAL_OK)
    {
        __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_EOP | FLASH_FLAG_OPERR | FLASH_FLAG_WRPERR |
                               FLASH_FLAG_PGAERR | FLASH_FLAG_PGPERR | FLASH_FLAG_PGSERR);
        ok = 1U;
        for (uint32_t i = 0U; i < (APP_NVM_SLOT_SIZE / 4U); i++)
        {
            if (HAL_FLASH_Program(FLASH_TYPEPROGRAM_WORD, addr + (i * 4UL), words[i]) != HAL_OK)
            {
                ok = 0U;
                break;
            }
        }
        (void)HAL_FLASH_Lock();
    }
    __HAL_FLASH_DATA_CACHE_RESET();
    __HAL_FLASH_DATA_CACHE_ENABLE();

    if (ok != 0U)
    {
        if (memcmp((const void *)addr, rec, sizeof(*rec)) != 0)
        {
            ok = 0U;
        }
    }
    return ok;
}
#endif

static uint16_t MmToDeciMm(float mm)
{
    if (!isfinite(mm) || (mm <= 0.0f))
    {
        return 0U;
    }
    float scaled = (mm * 10.0f) + 0.5f;
    if (scaled >= 65535.0f)
    {
        return 65535U;
    }
    return (uint16_t)scaled;
}

static uint8_t IsSlotErased(const uint8_t *ptr)
{
    if (ptr == NULL) return 0U;
    for (uint32_t i = 0U; i < APP_NVM_SLOT_SIZE; i++)
    {
        if (ptr[i] != 0xFFU)
        {
            return 0U;
        }
    }
    return 1U;
}

static uint8_t IsRecordValid(const NvmThresholdRecord_t *rec)
{
    if (rec == NULL) return 0U;
    if ((rec->magic != APP_NVM_MAGIC) || (rec->version != APP_NVM_VERSION) || (rec->seq == 0UL))
    {
        return 0U;
    }
    uint32_t calc = Crc32_Calc((const uint8_t *)rec, sizeof(*rec) - sizeof(rec->crc32));
    if (calc != rec->crc32)
    {
        return 0U;
    }
    /* 同时检查各阈值落在安全范围，防止异常值被恢复 */
    if ((rec->z_home_rpm < Z_HOME_MIN_RPM) || (rec->z_home_rpm > Z_HOME_MAX_RPM)) return 0U;
    if ((rec->z_home_sl_rpm < Z_HOME_MIN_SL_RPM) || (rec->z_home_sl_rpm > Z_HOME_MAX_SL_RPM)) return 0U;
    if ((rec->z_home_sl_ma < Z_HOME_MIN_SL_MA) || (rec->z_home_sl_ma > Z_HOME_MAX_SL_MA)) return 0U;
    if ((rec->z_home_sl_ms < Z_HOME_MIN_SL_MS) || (rec->z_home_sl_ms > Z_HOME_MAX_SL_MS)) return 0U;
    if ((rec->z_home_timeout_ms < 2000UL) || (rec->z_home_timeout_ms > 60000UL)) return 0U;
    if (rec->z_home_backoff_dmm > (uint16_t)(Z_HOME_MAX_BACKOFF_MM * 10.0f + 0.5f)) return 0U;

    if ((rec->z_probe_rpm < Z_PROBE_MIN_RPM) || (rec->z_probe_rpm > Z_PROBE_MAX_RPM)) return 0U;
    if ((rec->z_probe_ma < Z_PROBE_MIN_MA) || (rec->z_probe_ma > Z_PROBE_MAX_MA)) return 0U;
    if ((rec->z_probe_ms < Z_PROBE_MIN_MS) || (rec->z_probe_ms > Z_PROBE_MAX_MS)) return 0U;
    if ((rec->z_probe_max_dmm < (uint16_t)(Z_PROBE_MIN_MAX_MM * 10.0f + 0.5f)) ||
        (rec->z_probe_max_dmm > (uint16_t)(Z_PROBE_MAX_MAX_MM * 10.0f + 0.5f))) return 0U;
    if (rec->z_probe_retract_dmm > (uint16_t)(Z_PROBE_MAX_RETRACT_MM * 10.0f + 0.5f)) return 0U;

    if ((rec->xy_oc_ma < XY_OC_MIN_MA) || (rec->xy_oc_ma > XY_OC_MAX_MA)) return 0U;
    if ((rec->xy_oc_ms < XY_OC_MIN_MS) || (rec->xy_oc_ms > XY_OC_MAX_MS)) return 0U;
    if ((rec->xy_skew_e5 < XY_SKEW_MIN_E5) || (rec->xy_skew_e5 > XY_SKEW_MAX_E5)) return 0U;
    /* 旧版 Flash 记录该预留槽为 0，读取时允许并在 Load 阶段自动回退 10.0 Hz */
    if ((rec->xy_shaper_hz_x10 != 0U) &&
        ((rec->xy_shaper_hz_x10 < XY_SHAPER_HZ_MIN_X10) || (rec->xy_shaper_hz_x10 > XY_SHAPER_HZ_MAX_X10)))
    {
        return 0U;
    }
    /* 旧版 Flash 记录该预留槽为 0，读取时允许并回退 2.0 ms；新槽为 lag_x10 + 1 (1..251) */
    if (rec->xy_raster_lag_x10_p1 > (XY_RASTER_LAG_MAX_X10 + 1U))
    {
        return 0U;
    }
    if (rec->xy_raster_bl_um > XY_RASTER_BL_MAX_UM)
    {
        return 0U;
    }

    return 1U;
}

static void PackRecord(NvmThresholdRecord_t *out, uint32_t seq,
                       const ZCurrentConfig_t *z_cfg, const XYOvercurrentConfig_t *xy_cfg)
{
    memset(out, 0, sizeof(*out));
    out->magic               = APP_NVM_MAGIC;
    out->version             = APP_NVM_VERSION;
    out->seq                 = seq;
    out->z_home_rpm          = z_cfg->home_rpm;
    out->z_home_sl_rpm       = z_cfg->home_sl_rpm;
    out->z_home_sl_ma        = z_cfg->home_sl_ma;
    out->z_home_sl_ms        = z_cfg->home_sl_ms;
    out->z_home_timeout_ms   = z_cfg->home_timeout_ms;
    out->z_home_backoff_dmm  = MmToDeciMm(z_cfg->home_backoff_mm);
    out->z_probe_rpm         = z_cfg->probe_rpm;
    out->z_probe_ma          = z_cfg->probe_ma;
    out->z_probe_ms          = z_cfg->probe_ms;
    out->z_probe_max_dmm     = MmToDeciMm(z_cfg->probe_max_mm);
    out->z_probe_retract_dmm = MmToDeciMm(z_cfg->probe_retract_mm);
    out->xy_oc_ma            = xy_cfg->oc_ma;
    out->xy_oc_ms            = xy_cfg->oc_ms;
    out->xy_skew_e5            = xy_cfg->skew_e5;
    out->xy_shaper_hz_x10      = xy_cfg->shaper_hz_x10;
    out->xy_raster_lag_x10_p1  = (uint16_t)(xy_cfg->raster_lag_x10 + 1U);
    out->xy_raster_bl_um       = xy_cfg->raster_bl_um;
    out->crc32                 = Crc32_Calc((const uint8_t *)out, sizeof(*out) - sizeof(out->crc32));
}

static uint16_t EffectiveShaperHzX10(uint16_t raw)
{
    return ((raw >= XY_SHAPER_HZ_MIN_X10) && (raw <= XY_SHAPER_HZ_MAX_X10))
               ? raw
               : XY_SHAPER_HZ_DEFAULT_X10;
}

static uint16_t EffectiveRasterLagX10(uint16_t raw_p1)
{
    if ((raw_p1 == 0U) || (raw_p1 > (XY_RASTER_LAG_MAX_X10 + 1U)))
    {
        return XY_RASTER_LAG_DEFAULT_X10;
    }
    return (uint16_t)(raw_p1 - 1U);
}

static uint8_t IsSamePayload(const NvmThresholdRecord_t *a, const NvmThresholdRecord_t *b)
{
    return ((a->z_home_rpm          == b->z_home_rpm) &&
            (a->z_home_sl_rpm       == b->z_home_sl_rpm) &&
            (a->z_home_sl_ma        == b->z_home_sl_ma) &&
            (a->z_home_sl_ms        == b->z_home_sl_ms) &&
            (a->z_home_timeout_ms   == b->z_home_timeout_ms) &&
            (a->z_home_backoff_dmm  == b->z_home_backoff_dmm) &&
            (a->z_probe_rpm         == b->z_probe_rpm) &&
            (a->z_probe_ma          == b->z_probe_ma) &&
            (a->z_probe_ms          == b->z_probe_ms) &&
            (a->z_probe_max_dmm     == b->z_probe_max_dmm) &&
            (a->z_probe_retract_dmm == b->z_probe_retract_dmm) &&
            (a->xy_oc_ma            == b->xy_oc_ma) &&
            (a->xy_oc_ms            == b->xy_oc_ms) &&
            (a->xy_skew_e5          == b->xy_skew_e5) &&
            (EffectiveShaperHzX10(a->xy_shaper_hz_x10) == EffectiveShaperHzX10(b->xy_shaper_hz_x10)) &&
            (EffectiveRasterLagX10(a->xy_raster_lag_x10_p1) == EffectiveRasterLagX10(b->xy_raster_lag_x10_p1)) &&
            (a->xy_raster_bl_um == b->xy_raster_bl_um)) ? 1U : 0U;
}

static uint8_t ScanLatest(NvmThresholdRecord_t *out_rec, uint32_t *out_next_free_slot)
{
    uint32_t count = GetSlotCount();
    uint8_t found = 0U;
    uint32_t best_seq = 0UL;
    uint32_t next_free = count;
    NvmThresholdRecord_t best = {0};

    for (uint32_t i = 0U; i < count; i++)
    {
        const uint8_t *raw = GetSlotPtr(i);
        if (IsSlotErased(raw) != 0U)
        {
            if (next_free == count)
            {
                next_free = i;
            }
            continue;
        }
        /* 若已跳过非空槽，说明后面存在历史脏槽，确保写入位严格位于所有非空槽之后 */
        next_free = count;

        NvmThresholdRecord_t cur;
        memcpy(&cur, raw, sizeof(cur));
        if ((IsRecordValid(&cur) != 0U) && ((found == 0U) || (cur.seq >= best_seq)))
        {
            best     = cur;
            best_seq = cur.seq;
            found    = 1U;
        }
    }

    if (out_next_free_slot != NULL)
    {
        *out_next_free_slot = next_free;
    }
    if ((found != 0U) && (out_rec != NULL))
    {
        *out_rec = best;
    }
    return found;
}

uint8_t AppNvm_LoadThresholds(ZCurrentConfig_t *out_z, XYOvercurrentConfig_t *out_xy)
{
    NvmThresholdRecord_t rec;
    if (ScanLatest(&rec, NULL) == 0U)
    {
        s_nvm_valid = 0U;
        s_nvm_seq   = 0UL;
        return 0U;
    }

    s_nvm_valid = 1U;
    s_nvm_seq   = rec.seq;

    if (out_z != NULL)
    {
        out_z->home_rpm         = rec.z_home_rpm;
        out_z->home_sl_rpm      = rec.z_home_sl_rpm;
        out_z->home_sl_ma       = rec.z_home_sl_ma;
        out_z->home_sl_ms       = rec.z_home_sl_ms;
        out_z->home_timeout_ms  = rec.z_home_timeout_ms;
        out_z->home_backoff_mm  = (float)rec.z_home_backoff_dmm / 10.0f;
        out_z->probe_rpm        = rec.z_probe_rpm;
        out_z->probe_ma         = rec.z_probe_ma;
        out_z->probe_ms         = rec.z_probe_ms;
        out_z->probe_max_mm     = (float)rec.z_probe_max_dmm / 10.0f;
        out_z->probe_retract_mm = (float)rec.z_probe_retract_dmm / 10.0f;
    }
    if (out_xy != NULL)
    {
        out_xy->oc_ma          = rec.xy_oc_ma;
        out_xy->oc_ms          = rec.xy_oc_ms;
        out_xy->skew_e5        = rec.xy_skew_e5;
        out_xy->shaper_hz_x10  = EffectiveShaperHzX10(rec.xy_shaper_hz_x10);
        out_xy->raster_lag_x10 = EffectiveRasterLagX10(rec.xy_raster_lag_x10_p1);
        out_xy->raster_bl_um   = (rec.xy_raster_bl_um <= XY_RASTER_BL_MAX_UM) ? rec.xy_raster_bl_um : 0U;
    }
    return 1U;
}

uint8_t AppNvm_SaveThresholds(const ZCurrentConfig_t *z_cfg, const XYOvercurrentConfig_t *xy_cfg)
{
    if ((z_cfg == NULL) || (xy_cfg == NULL))
    {
        return 0U;
    }
    if ((xy_cfg->shaper_hz_x10 < XY_SHAPER_HZ_MIN_X10) ||
        (xy_cfg->shaper_hz_x10 > XY_SHAPER_HZ_MAX_X10) ||
        (xy_cfg->raster_lag_x10 > XY_RASTER_LAG_MAX_X10) ||
        (xy_cfg->raster_bl_um > XY_RASTER_BL_MAX_UM))
    {
        return 0U;
    }

    uint32_t next_slot = 0UL;
    NvmThresholdRecord_t latest;
    uint8_t has_latest = ScanLatest(&latest, &next_slot);

    uint32_t next_seq = (has_latest != 0U) ? (latest.seq + 1UL) : 1UL;
    if (next_seq == 0UL)
    {
        next_seq = 1UL;
    }

    NvmThresholdRecord_t candidate;
    PackRecord(&candidate, next_seq, z_cfg, xy_cfg);
    if (IsRecordValid(&candidate) == 0U)
    {
        return 0U;
    }

    /* 参数无变化时跳过 Flash 编程，零磨损 */
    if ((has_latest != 0U) && (IsSamePayload(&latest, &candidate) != 0U))
    {
        s_nvm_valid = 1U;
        s_nvm_seq   = latest.seq;
        return 1U;
    }

    uint32_t count = GetSlotCount();
    if (count == 0UL)
    {
        return 0U;
    }

    if (next_slot >= count)
    {
        if (Backend_EraseSector() == 0U)
        {
            return 0U;
        }
        next_slot = 0UL;
    }

    if (Backend_WriteRecord(next_slot, &candidate) == 0U)
    {
        return 0U;
    }

    s_nvm_valid = 1U;
    s_nvm_seq   = next_seq;
    return 1U;
}

uint8_t AppNvm_HasValidRecord(void)
{
    return s_nvm_valid;
}

uint32_t AppNvm_GetSeq(void)
{
    return s_nvm_seq;
}
