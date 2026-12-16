/**
  ******************************************************************************
  * @file    app_nvm.h
  * @brief   STM32F407VE 内部 Flash Sector 7 (0x08060000, 128 KB) 追加式掉电参数持久化
  *
  * 设计要点：
  *   - 位于 512 KB Flash 最后一个物理扇区（Sector 7），App 镜像链接限制在 Sector 4..6 (320 KB)，
  *     Bootloader 按需擦除 App 镜像覆盖扇区，因此用户阈值同时跨掉电与 USB OTA 升级永久保留。
  *   - 采用 64 字节固定记录 + IEEE CRC32 + 2048 槽追加写（磨损均衡），单次保存仅编程 16 字
  *     (~0.5 ms)，无需擦除扇区，不会阻塞 FreeRTOS 或 USB 心跳；写满 2048 槽后再整扇区滚动擦除。
  ******************************************************************************
  */

#ifndef __APP_NVM_H
#define __APP_NVM_H

#ifdef __cplusplus
extern "C" {
#endif

#include "app_types.h"
#include <stdint.h>

#define APP_NVM_FLASH_BASE      0x08060000UL
#define APP_NVM_FLASH_SIZE      0x00020000UL    /* 128 KB (Sector 7) */
#define APP_NVM_SLOT_SIZE       64UL
#define APP_NVM_SLOT_COUNT      (APP_NVM_FLASH_SIZE / APP_NVM_SLOT_SIZE) /* 2048 槽 */

#define APP_NVM_MAGIC           0x4D544346UL    /* "MTCF" */
#define APP_NVM_VERSION         1U

typedef struct __attribute__((packed))
{
    uint32_t magic;
    uint16_t version;
    uint16_t reserved0;
    uint32_t seq;
    /* Z 轴向上碰撞回零 (0x9A) */
    uint16_t z_home_rpm;
    uint16_t z_home_sl_rpm;
    uint16_t z_home_sl_ma;
    uint16_t z_home_sl_ms;
    uint32_t z_home_timeout_ms;
    uint16_t z_home_backoff_dmm;    /* 0.1 mm */
    /* Z 轴向下测料板高度 (0x27) */
    uint16_t z_probe_rpm;
    uint16_t z_probe_ma;
    uint16_t z_probe_ms;
    uint16_t z_probe_max_dmm;       /* 0.1 mm */
    uint16_t z_probe_retract_dmm;   /* 0.1 mm */
    /* XY 轴双电机过流防撞保护 (0x27)、正交斜切与输入整形共振频率 (向后兼容旧版全零预留槽) */
    uint16_t xy_oc_ma;
    uint16_t xy_oc_ms;
    int16_t  xy_skew_e5;            /* XY 正交斜切补偿 (1e-5，范围 [-10000, +10000]，旧槽为 0 自动兼容) */
    uint16_t xy_shaper_hz_x10;      /* ZV/EI 输入整形共振频率 (0.1 Hz，50..300；旧槽为 0 回退 100 即 10.0 Hz) */
    uint16_t xy_raster_lag_x10_p1;  /* 光栅扫描相位延迟+1 (0=旧槽回退 2.0 ms；1..251 对应 0.0..25.0 ms) */
    uint16_t xy_raster_bl_um;       /* 机械双向回差补偿 (µm，0..3000 即 0.00..3.00 mm；旧槽为 0 自动兼容) */
    uint16_t reserved[6];
    uint32_t crc32;                 /* 前 60 字节 IEEE CRC32 */
} NvmThresholdRecord_t;

_Static_assert(sizeof(NvmThresholdRecord_t) == APP_NVM_SLOT_SIZE, "NvmThresholdRecord_t must be 64 bytes");

/* 从 Flash 加载最近一条校验通过的阈值记录；有效返回 1，否则返回 0（调用方保留默认值） */
uint8_t AppNvm_LoadThresholds(ZCurrentConfig_t *out_z, XYOvercurrentConfig_t *out_xy);

/* 将阈值追加写入 Flash；若与最新记录完全相同则直接返回 1（免磨损）。成功返回 1，失败返回 0 */
uint8_t AppNvm_SaveThresholds(const ZCurrentConfig_t *z_cfg, const XYOvercurrentConfig_t *xy_cfg);

/* 查询当前 NVM 状态（已加载序号与有效标志） */
uint8_t  AppNvm_HasValidRecord(void);
uint32_t AppNvm_GetSeq(void);

#ifdef APP_NVM_HOST_TEST
/* 宿主机测试注入模拟 Flash 存储接口 */
typedef struct
{
    uint8_t *buf;
    uint32_t size;
    uint8_t (*erase_sector)(void);
    uint8_t (*program_word)(uint32_t offset, uint32_t word);
} AppNvmHostBackend_t;

void AppNvm_SetHostBackend(const AppNvmHostBackend_t *backend);
#endif

#ifdef __cplusplus
}
#endif

#endif /* __APP_NVM_H */
