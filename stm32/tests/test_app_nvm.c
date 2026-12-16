/* STM32 Sector 7 追加式掉电持久化 (app_nvm) 宿主机测试：磨损均衡、去重、断电半写恢复与满槽滚擦 */
#define APP_NVM_HOST_TEST 1
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include "app_config.h"
#include "app_nvm.h"
#include "crc_util.h"

/* 用 8 槽 (512 字节) 模拟 NOR Flash 扇区，便于完整覆盖写满与滚动擦除 */
static uint8_t  sim_flash[8U * APP_NVM_SLOT_SIZE];
static unsigned erase_cnt;
static unsigned word_writes;

static uint8_t sim_erase(void)
{
    memset(sim_flash, 0xFF, sizeof(sim_flash));
    erase_cnt++;
    return 1U;
}

static uint8_t sim_prog_word(uint32_t offset, uint32_t word)
{
    assert((offset + 4U) <= sizeof(sim_flash) && ((offset & 3U) == 0U));
    uint32_t cur = 0UL;
    memcpy(&cur, sim_flash + offset, 4U);
    if ((cur & word) != word)
    {
        return 0U; /* NOR Flash 禁止将 0 写回 1 */
    }
    uint32_t next = cur & word;
    memcpy(sim_flash + offset, &next, 4U);
    word_writes++;
    return 1U;
}

static void make_default_cfg(ZCurrentConfig_t *z, XYOvercurrentConfig_t *xy)
{
    z->home_rpm         = Z_HOME_DEFAULT_RPM;
    z->home_sl_rpm      = Z_HOME_DEFAULT_SL_RPM;
    z->home_sl_ma       = Z_HOME_DEFAULT_SL_MA;
    z->home_sl_ms       = Z_HOME_DEFAULT_SL_MS;
    z->home_timeout_ms  = Z_HOME_DEFAULT_TIMEOUT_MS;
    z->home_backoff_mm  = Z_HOME_DEFAULT_BACKOFF_MM;
    z->probe_rpm        = Z_PROBE_DEFAULT_RPM;
    z->probe_ma         = Z_PROBE_DEFAULT_MA;
    z->probe_ms         = Z_PROBE_DEFAULT_MS;
    z->probe_max_mm     = Z_PROBE_DEFAULT_MAX_MM;
    z->probe_retract_mm = Z_PROBE_DEFAULT_RETRACT_MM;
    xy->oc_ma           = XY_OC_DEFAULT_MA;
    xy->oc_ms           = XY_OC_DEFAULT_MS;
    xy->skew_e5         = XY_SKEW_DEFAULT_E5;
    xy->shaper_hz_x10   = XY_SHAPER_HZ_DEFAULT_X10;
    xy->raster_lag_x10  = XY_RASTER_LAG_DEFAULT_X10;
    xy->raster_bl_um    = XY_RASTER_BL_DEFAULT_UM;
}

int main(void)
{
    memset(sim_flash, 0xFF, sizeof(sim_flash));
    AppNvmHostBackend_t backend = {
        .buf          = sim_flash,
        .size         = (uint32_t)sizeof(sim_flash),
        .erase_sector = sim_erase,
        .program_word = sim_prog_word
    };
    AppNvm_SetHostBackend(&backend);

    ZCurrentConfig_t z_in, z_out;
    XYOvercurrentConfig_t xy_in, xy_out;
    make_default_cfg(&z_in, &xy_in);

    /* 1. 全空 Flash 首次加载返回 0 */
    assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 0U);
    assert(AppNvm_HasValidRecord() == 0U && AppNvm_GetSeq() == 0UL);

    /* 2. 首次保存写槽 0，不触发扇区擦除，掉电重启后可完整恢复（含个位数电流与时间） */
    z_in.home_sl_ma = 347U;
    z_in.home_sl_ms = 7U;
    z_in.probe_ma   = 223U;
    z_in.probe_ms   = 1U;
    z_in.probe_retract_mm = 3.5f;
    xy_in.oc_ma     = 955U;
    xy_in.oc_ms     = 63U;
    xy_in.skew_e5   = 2800; /* +0.0280 */
    xy_in.shaper_hz_x10 = 145U; /* 14.5 Hz */
    xy_in.raster_lag_x10 = 75U; /* 7.5 ms */
    xy_in.raster_bl_um = 280U;  /* 0.28 mm */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 1U);
    assert(erase_cnt == 0U && word_writes == 16U && AppNvm_GetSeq() == 1UL);

    memset(&z_out, 0, sizeof(z_out));
    memset(&xy_out, 0, sizeof(xy_out));
    assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 1U);
    assert(z_out.home_sl_ma == 347U && z_out.home_sl_ms == 7U);
    assert(z_out.probe_ma == 223U && z_out.probe_ms == 1U);
    assert(fabsf(z_out.probe_retract_mm - 3.5f) < 0.01f);
    assert(xy_out.oc_ma == 955U && xy_out.oc_ms == 63U && xy_out.skew_e5 == 2800 &&
           xy_out.shaper_hz_x10 == 145U && xy_out.raster_lag_x10 == 75U && xy_out.raster_bl_um == 280U);

    /* 3. 相同参数重复保存：零 Flash 写入、零磨损 */
    unsigned w_before = word_writes;
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 1U);
    assert(word_writes == w_before && erase_cnt == 0U && AppNvm_GetSeq() == 1UL);

    /* 4. 越界参数拒绝保存（电流 50..1000 mA，时间 1..200 ms） */
    z_in.home_sl_ma = 1001U; /* 超出 50..1000 */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    z_in.home_sl_ma = 347U;
    xy_in.oc_ma = 49U; /* 低于 50 */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.oc_ma = 955U;
    xy_in.oc_ms = 201U; /* 超出 1..200 */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.oc_ms = 0U; /* 低于 1 */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.oc_ms = 63U;
    xy_in.skew_e5 = 10001; /* 超出 ±0.1000 */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.skew_e5 = -10001;
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.skew_e5 = 2800;
    xy_in.shaper_hz_x10 = 49U; /* 低于 5.0 Hz */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.shaper_hz_x10 = 301U; /* 高于 30.0 Hz */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.shaper_hz_x10 = 145U;
    xy_in.raster_lag_x10 = 251U; /* 高于 25.0 ms */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.raster_lag_x10 = 75U;
    xy_in.raster_bl_um = 3001U; /* 高于 3.00 mm */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 0U);
    xy_in.raster_bl_um = 280U;
    xy_in.raster_lag_x10 = 0U; /* 显式 0.0 ms 合法，绝不能与旧槽 0 混淆 */
    xy_in.skew_e5 = -1500; /* 负向斜切补偿合法 */
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 1U);
    assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 1U && xy_out.skew_e5 == -1500 &&
           xy_out.shaper_hz_x10 == 145U && xy_out.raster_lag_x10 == 0U);
    xy_in.raster_lag_x10 = 75U;
    xy_in.skew_e5 = 2800;

    /* 5. 模拟写入槽 2 时中途断电（只写前 12 字节）：重启自动回退到槽 1 完整记录，下次保存跳过脏槽写槽 3 */
    memset(sim_flash + (2U * APP_NVM_SLOT_SIZE), 0x00, 12U);
    assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 1U);
    assert(AppNvm_GetSeq() == 2UL && z_out.home_sl_ma == 347U && xy_out.oc_ma == 955U && xy_out.skew_e5 == -1500);
    xy_in.oc_ma = 888U;
    assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 1U);
    assert(erase_cnt == 0U && AppNvm_GetSeq() == 3UL);
    assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 1U && xy_out.oc_ma == 888U && xy_out.skew_e5 == 2800);

    /* 6. 继续追加写满全部 8 槽后，下一次保存自动触发 1 次整扇区滚动擦除并写入槽 0 */
    for (int i = 0; i < 6; i++)
    {
        xy_in.oc_ma = (uint16_t)(500U + (uint16_t)(i * 75));
        assert(AppNvm_SaveThresholds(&z_in, &xy_in) == 1U);
    }
    assert(erase_cnt == 1U);
    assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 1U);
    assert(xy_out.oc_ma == 875U && xy_out.skew_e5 == 2800 && xy_out.shaper_hz_x10 == 145U &&
           xy_out.raster_lag_x10 == 75U && xy_out.raster_bl_um == 280U && AppNvm_GetSeq() == 9UL);

    /* 7. 向后兼容测试：模拟旧固件写入的 Sector 7 槽（xy_shaper_hz_x10==0、xy_raster_lag_x10_p1==0 且 xy_raster_bl_um==0 且 CRC32 合法），
     * 读取应自动回退 10.0 Hz (100)、2.0 ms (20) 与 0.00 mm (0) */
    {
        NvmThresholdRecord_t legacy;
        memcpy(&legacy, sim_flash, sizeof(legacy));
        legacy.seq = 10UL;
        legacy.xy_shaper_hz_x10 = 0U;
        legacy.xy_raster_lag_x10_p1 = 0U;
        legacy.xy_raster_bl_um = 0U;
        legacy.crc32 = Crc32_Calc((const uint8_t *)&legacy, sizeof(legacy) - sizeof(legacy.crc32));
        memcpy(sim_flash + APP_NVM_SLOT_SIZE, &legacy, sizeof(legacy));

        memset(&xy_out, 0, sizeof(xy_out));
        assert(AppNvm_LoadThresholds(&z_out, &xy_out) == 1U);
        assert(AppNvm_GetSeq() == 10UL && xy_out.shaper_hz_x10 == XY_SHAPER_HZ_DEFAULT_X10 &&
               xy_out.raster_lag_x10 == XY_RASTER_LAG_DEFAULT_X10 && xy_out.raster_bl_um == 0U);
    }

    puts("app_nvm: Sector 7 append-only CRC32 storage, dedup, torn-write recovery, SHZ/RLAG legacy compat & rollover erase passed");
    return 0;
}
