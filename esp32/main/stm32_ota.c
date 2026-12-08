#include "stm32_ota.h"

#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "app_config.h"
#include "esp_log.h"
#include "esp_partition.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "stm32_uart.h"

static const char *TAG = "stm32_ota";

#define FLASH_SECTOR_SIZE   4096U
#define PAGE_BUF_CAPACITY   (APP_OTA_BLE_WINDOW_SIZE + 544U)

typedef enum {
    OTA_WORK_START_ERASE = 1,
    OTA_WORK_FLUSH_PAGE,
    OTA_WORK_COMMIT,
    OTA_WORK_RESCUE,
} ota_work_type_t;

typedef struct {
    ota_work_type_t type;
    uint32_t param1;
    uint32_t param2;
} ota_work_item_t;

typedef struct {
    bool initialized;
    const esp_partition_t *part;
    stm32_ota_notify_cb_t on_notify;
    stm32_ota_activity_cb_t on_activity;
    void *user_ctx;

    SemaphoreHandle_t mutex;
    QueueHandle_t work_q;
    TaskHandle_t task_handle;

    stm32_ota_state_t state;
    volatile bool cancel_req;

    /* BLE 暂存会话参数 */
    uint32_t total_size;
    uint32_t expected_crc32;
    uint32_t fw_version;
    uint32_t target_uart_baud;
    uint16_t ble_mtu;
    uint32_t rx_offset;
    int64_t  last_nack_ms;

    /* 4 KB RAM 聚页窗口缓冲：BLE 突发期间零 Flash 写入，满窗口由后台任务落盘后回 RX_ACK */
    uint8_t  page_buf[PAGE_BUF_CAPACITY];
    uint32_t page_base_offset;
    uint32_t page_used;
    bool     page_flushing;

    /* 本地串口 OTA 工作缓冲区（仅在后台任务单线程访问） */
    uint16_t next_ota_seq;
    uint8_t  tx_frame[OTA_MAX_FRAME_LEN];
    uint8_t  tx_payload[OTA_MAX_PAYLOAD_LEN];
} stm32_ota_ctx_t;

static stm32_ota_ctx_t s_ota;

static int64_t now_ms(void)
{
    return esp_timer_get_time() / 1000LL;
}

static uint32_t read_u32_le(const uint8_t *p)
{
    return ((uint32_t)p[0]) |
           ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) |
           ((uint32_t)p[3] << 24);
}

static void write_u32_le(uint8_t *dst, uint32_t v)
{
    dst[0] = (uint8_t)(v & 0xFFU);
    dst[1] = (uint8_t)((v >> 8) & 0xFFU);
    dst[2] = (uint8_t)((v >> 16) & 0xFFU);
    dst[3] = (uint8_t)((v >> 24) & 0xFFU);
}

static void notify_ble(const char *fmt, ...)
{
    if (s_ota.on_notify == NULL) {
        return;
    }
    char buf[196];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    s_ota.on_notify(buf, s_ota.user_ctx);
}

static void set_state_locked(stm32_ota_state_t new_state)
{
    bool prev_active = (s_ota.state != STM32_OTA_STATE_IDLE);
    bool next_active = (new_state != STM32_OTA_STATE_IDLE);
    s_ota.state = new_state;
    if (prev_active != next_active && s_ota.on_activity != NULL) {
        s_ota.on_activity(next_active, s_ota.user_ctx);
    }
}

static void set_state(stm32_ota_state_t new_state)
{
    xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
    set_state_locked(new_state);
    xSemaphoreGive(s_ota.mutex);
}

static uint16_t alloc_ota_seq(void)
{
    s_ota.next_ota_seq++;
    if (s_ota.next_ota_seq == 0) {
        s_ota.next_ota_seq = 1U;
    }
    return s_ota.next_ota_seq;
}

/* ==================== STM32 Bootloader OTA v1 事务原语 ==================== */

typedef enum {
    TXN_ACK = 0,
    TXN_NACK,
    TXN_TIMEOUT,
} ota_txn_status_t;

static ota_txn_status_t ota_transact(uint8_t cmd, const void *payload, uint16_t len,
                                     uint32_t timeout_ms, ota_frame_t *out_ack,
                                     ota_nack_payload_t *out_nack)
{
    uint16_t seq = alloc_ota_seq();
    size_t flen = ota_pack_frame(s_ota.tx_frame, cmd, seq, payload, len);
    if (flen == 0U) {
        return TXN_TIMEOUT;
    }

    stm32_uart_flush_ota_rx_queue();
    if (stm32_uart_write_binary(s_ota.tx_frame, flen) != ESP_OK) {
        return TXN_TIMEOUT;
    }

    int64_t deadline = now_ms() + (int64_t)timeout_ms;
    ota_frame_t rx;
    while (1) {
        int64_t rem = deadline - now_ms();
        if (rem <= 0) {
            return TXN_TIMEOUT;
        }
        uint32_t slice = (rem > 100LL) ? 100U : (uint32_t)rem;
        if (!stm32_uart_recv_ota_frame(&rx, slice)) {
            if (s_ota.cancel_req) {
                return TXN_TIMEOUT;
            }
            continue;
        }
        if (rx.cmd == OTA_EVT_READY) {
            continue;
        }
        if (rx.seq != seq) {
            continue;
        }
        if (rx.cmd == OTA_RSP_ACK && rx.len >= sizeof(ota_ack_hdr_t)) {
            ota_ack_hdr_t hdr;
            memcpy(&hdr, rx.payload, sizeof(hdr));
            if (hdr.orig_cmd == cmd && hdr.status == OTA_OK) {
                if (out_ack != NULL) {
                    *out_ack = rx;
                }
                return TXN_ACK;
            }
        } else if (rx.cmd == OTA_RSP_NACK && rx.len >= sizeof(ota_nack_payload_t)) {
            ota_nack_payload_t nack;
            memcpy(&nack, rx.payload, sizeof(nack));
            if (nack.orig_cmd == cmd) {
                if (out_nack != NULL) {
                    *out_nack = nack;
                }
                return TXN_NACK;
            }
        }
    }
}

static bool ota_do_hello(uint32_t max_retries, ota_info_payload_t *out_info,
                         ota_err_t *out_err, uint32_t *out_detail)
{
    ota_err_t last_err = OTA_OK;
    uint32_t last_detail = 0;
    for (uint32_t attempt = 0; attempt <= max_retries; attempt++) {
        ota_frame_t ack;
        ota_nack_payload_t nack;
        ota_txn_status_t st = ota_transact(OTA_CMD_HELLO, NULL, 0, OTA_HELLO_TIMEOUT_MS, &ack, &nack);
        if (st == TXN_ACK && ack.len >= sizeof(ota_ack_hdr_t) + sizeof(ota_info_payload_t)) {
            if (out_info != NULL) {
                memcpy(out_info, ack.payload + sizeof(ota_ack_hdr_t), sizeof(ota_info_payload_t));
            }
            if (out_err) *out_err = OTA_OK;
            if (out_detail) *out_detail = 0;
            return true;
        }
        if (st == TXN_NACK) {
            last_err = (ota_err_t)nack.err_code;
            last_detail = nack.detail;
            if (last_err != OTA_ERR_CRC) {
                break;
            }
        }
        if (s_ota.cancel_req) {
            break;
        }
    }
    if (out_err) *out_err = last_err;
    if (out_detail) *out_detail = last_detail;
    return false;
}

/** 协商临时提速波特率（如 460800），若握手失败自动等待 STM32 3.5s 回退至 115200 恢复 */
static bool ota_switch_baudrate(uint32_t target_baud, ota_info_payload_t *io_info)
{
    ota_set_baud_req_t req = { .baudrate = target_baud };
    bool acked = false;
    for (uint32_t i = 0; i <= OTA_SET_BAUD_MAX_RETRIES; i++) {
        ota_nack_payload_t nack;
        ota_txn_status_t st = ota_transact(OTA_CMD_SET_BAUD, &req, sizeof(req),
                                           OTA_SET_BAUD_TIMEOUT_MS, NULL, &nack);
        if (st == TXN_ACK) {
            acked = true;
            break;
        }
        if (st == TXN_NACK && nack.err_code != OTA_ERR_CRC) {
            return false;
        }
    }
    if (!acked) {
        return false;
    }

    vTaskDelay(pdMS_TO_TICKS(20));
    if (stm32_uart_set_baudrate(target_baud) != ESP_OK) {
        return false;
    }
    stm32_uart_flush_input();
    stm32_uart_flush_ota_rx_queue();

    ota_info_payload_t new_info;
    if (ota_do_hello(2, &new_info, NULL, NULL)) {
        if (io_info != NULL) {
            *io_info = new_info;
        }
        ESP_LOGI(TAG, "STM32 Bootloader 已切至 %lu bps 提速通道", (unsigned long)target_baud);
        return true;
    }

    /* 提速握手失败：切回 115200 并等待 STM32 3.5 s 超时自动回退至 115200 */
    ESP_LOGW(TAG, "%lu bps 握手失败，回退 115200 bps 等待 STM32 自动恢复...", (unsigned long)target_baud);
    (void)stm32_uart_set_baudrate(STM32_UART_DEFAULT_BAUDRATE);
    stm32_uart_flush_input();
    stm32_uart_flush_ota_rx_queue();

    int64_t deadline = now_ms() + 4500LL;
    while (now_ms() < deadline && !s_ota.cancel_req) {
        if (ota_do_hello(0, &new_info, NULL, NULL)) {
            if (io_info != NULL) {
                *io_info = new_info;
            }
            return true;
        }
        vTaskDelay(pdMS_TO_TICKS(200));
    }
    return false;
}

/* ==================== 本地验证 + UART2 6 阶段烧录主流程 ==================== */

static void run_verify_and_flash_stm32(void)
{
    xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
    uint32_t total_size = s_ota.total_size;
    uint32_t expected_crc = s_ota.expected_crc32;
    uint32_t fw_version = s_ota.fw_version;
    uint32_t target_baud = s_ota.target_uart_baud;
    uint32_t rx_offset = s_ota.rx_offset;
    set_state_locked(STM32_OTA_STATE_VERIFYING);
    s_ota.cancel_req = false;
    xSemaphoreGive(s_ota.mutex);

    if (rx_offset != total_size) {
        notify_ble("ERR,VERIFY,INCOMPLETE,RX=%lu/%lu",
                   (unsigned long)rx_offset, (unsigned long)total_size);
        set_state(STM32_OTA_STATE_IDLE);
        return;
    }

    /* 1. 回读暂存区前 8 字节校验 ARM Cortex-M4 向量表（MSP + Reset_Handler） */
    uint8_t hdr[8];
    if (esp_partition_read(s_ota.part, 0, hdr, sizeof(hdr)) != ESP_OK) {
        notify_ble("ERR,VERIFY,FLASH_READ,读取暂存头失败");
        set_state(STM32_OTA_STATE_IDLE);
        return;
    }
    uint32_t msp = 0, rst = 0;
    char err_msg[128] = {0};
    if (!ota_validate_stm32_image_header(hdr, sizeof(hdr), total_size, &msp, &rst, err_msg, sizeof(err_msg))) {
        ESP_LOGE(TAG, "暂存固件向量表校验失败: %s", err_msg);
        notify_ble("ERR,VERIFY,BAD_VECTOR,%s", err_msg);
        set_state(STM32_OTA_STATE_IDLE);
        return;
    }

    /* 2. 逐块回读暂存分区计算整包 IEEE CRC32 */
    uint32_t crc = 0xFFFFFFFFUL;
    uint8_t vbuf[512];
    for (uint32_t off = 0; off < total_size; ) {
        uint32_t n = total_size - off;
        if (n > sizeof(vbuf)) {
            n = sizeof(vbuf);
        }
        if (esp_partition_read(s_ota.part, off, vbuf, n) != ESP_OK) {
            notify_ble("ERR,VERIFY,FLASH_READ,校验读分区失败");
            set_state(STM32_OTA_STATE_IDLE);
            return;
        }
        crc = ota_crc32_update(crc, vbuf, n);
        off += n;
        if ((off & 0x3FFFU) == 0U) {
            vTaskDelay(1);
        }
    }
    crc ^= 0xFFFFFFFFUL;

    if (crc != expected_crc) {
        ESP_LOGE(TAG, "暂存固件 CRC32 不匹配: calc=0x%08lX expected=0x%08lX",
                 (unsigned long)crc, (unsigned long)expected_crc);
        notify_ble("ERR,VERIFY,CRC_MISMATCH,CALC=0x%08lX EXP=0x%08lX",
                   (unsigned long)crc, (unsigned long)expected_crc);
        set_state(STM32_OTA_STATE_IDLE);
        return;
    }

    ESP_LOGI(TAG, "暂存固件校验通过! size=%lu B, MSP=0x%08lX, RST=0x%08lX, CRC32=0x%08lX",
             (unsigned long)total_size, (unsigned long)msp, (unsigned long)rst, (unsigned long)crc);
    notify_ble("OK,STAGED,CRC=0x%08lX,MSP=0x%08lX,RST=0x%08lX",
               (unsigned long)crc, (unsigned long)msp, (unsigned long)rst);

    /* 3. 开始本地串口驱动 STM32 Bootloader OTA v1（此后即使 BLE 断开也独立安全烧完） */
    set_state(STM32_OTA_STATE_FLASHING);
    stm32_link_mode_t start_mode = stm32_uart_get_mode();
    bool entered_via_cmd = false;
    bool ok_done = false;

    /* 阶段 1：进入 Bootloader（若已在救砖态则跳过 OTA_ENTER） */
    if (start_mode == STM32_MODE_TEXT) {
        notify_ble("PROG,ENTER,0,0/%lu,Sending OTA_ENTER", (unsigned long)total_size);
        stm32_cmd_reply_t rep;
        esp_err_t e = stm32_uart_send_cmd_sync(9U, "OTA_ENTER", 2000U, &rep);
        if (e != ESP_OK) {
            notify_ble("ERR,ENTER,CMD_FAIL,%s",
                       (e == ESP_ERR_TIMEOUT) ? "OTA_ENTER timeout" : rep.reason);
            goto cleanup_fail;
        }
        entered_via_cmd = true;
        vTaskDelay(pdMS_TO_TICKS(30));
    } else {
        notify_ble("PROG,ENTER,0,0/%lu,Already in Bootloader", (unsigned long)total_size);
    }

    stm32_uart_set_mode(STM32_MODE_OTA);
    stm32_uart_flush_input();
    stm32_uart_flush_ota_rx_queue();

    /* 阶段 2：等待 OTA_EVT_READY / HELLO 握手 */
    notify_ble("PROG,HANDSHAKE,0,0/%lu,Waiting Bootloader HELLO", (unsigned long)total_size);
    ota_info_payload_t bl_info;
    memset(&bl_info, 0, sizeof(bl_info));
    bool hello_ok = false;
    {
        int64_t deadline = now_ms() + OTA_WAIT_READY_TIMEOUT_MS;
        int64_t next_probe = now_ms() + 120LL;
        uint32_t tries = 0;
        ota_frame_t rx;
        while (now_ms() < deadline && !s_ota.cancel_req) {
            if (stm32_uart_recv_ota_frame(&rx, 50U)) {
                if (rx.cmd == OTA_EVT_READY && rx.len >= sizeof(ota_info_payload_t)) {
                    memcpy(&bl_info, rx.payload, sizeof(bl_info));
                    break;
                }
            }
            if (now_ms() >= next_probe && tries < OTA_HELLO_MAX_RETRIES) {
                tries++;
                if (ota_do_hello(0, &bl_info, NULL, NULL)) {
                    hello_ok = true;
                    break;
                }
                next_probe = now_ms() + 200LL;
            }
        }
    }
    if (!hello_ok) {
        ota_err_t bl_err = OTA_OK;
        uint32_t bl_detail = 0;
        if (!ota_do_hello(OTA_HELLO_MAX_RETRIES, &bl_info, &bl_err, &bl_detail)) {
            notify_ble("ERR,HANDSHAKE,%s,detail=0x%08lX", ota_err_to_str(bl_err), (unsigned long)bl_detail);
            goto cleanup_fail;
        }
    }

    if (total_size > bl_info.app_max_size) {
        notify_ble("ERR,HANDSHAKE,SIZE_RANGE,%lu>%lu",
                   (unsigned long)total_size, (unsigned long)bl_info.app_max_size);
        goto cleanup_fail;
    }

    /* 阶段 3：可选切至 460800 提速 */
    if (target_baud != STM32_UART_DEFAULT_BAUDRATE && target_baud != stm32_uart_get_baudrate()) {
        notify_ble("PROG,BAUD,0,0/%lu,Switching UART2 to %lu",
                   (unsigned long)total_size, (unsigned long)target_baud);
        (void)ota_switch_baudrate(target_baud, &bl_info);
    }

    uint16_t chunk_size = OTA_MAX_CHUNK_SIZE;
    if (bl_info.max_chunk_size >= OTA_MIN_CHUNK_SIZE && chunk_size > bl_info.max_chunk_size) {
        chunk_size = (uint16_t)(bl_info.max_chunk_size & ~3U);
    }

    /* 阶段 4：OTA_CMD_BEGIN（擦除 Flash，超时 >= 15 s） */
    notify_ble("PROG,ERASE,0,0/%lu,Erasing STM32 Flash", (unsigned long)total_size);
    {
        ota_begin_req_t breq = {
            .total_size = total_size,
            .image_crc32 = crc,
            .fw_version = fw_version,
            .chunk_size = chunk_size,
            .flags = 0,
        };
        bool begin_ok = false;
        ota_frame_t back;
        ota_nack_payload_t bnack;
        memset(&bnack, 0, sizeof(bnack));

        for (uint32_t i = 0; i <= OTA_BEGIN_MAX_RETRIES; i++) {
            ota_txn_status_t st = ota_transact(OTA_CMD_BEGIN, &breq, sizeof(breq),
                                               OTA_BEGIN_TIMEOUT_MS, &back, &bnack);
            if (st == TXN_ACK) {
                begin_ok = true;
                break;
            }
            if (st == TXN_NACK && bnack.err_code != OTA_ERR_CRC) {
                break;
            }
            if (s_ota.cancel_req) {
                break;
            }
        }
        if (!begin_ok) {
            notify_ble("ERR,ERASE,%s,detail=0x%08lX",
                       ota_err_to_str(bnack.err_code), (unsigned long)bnack.detail);
            goto cleanup_fail;
        }
        if (back.len >= sizeof(ota_ack_hdr_t) + sizeof(ota_begin_ack_t)) {
            ota_begin_ack_t ba;
            memcpy(&ba, back.payload + sizeof(ota_ack_hdr_t), sizeof(ba));
            if (ba.chunk_size >= OTA_MIN_CHUNK_SIZE && ba.chunk_size <= OTA_MAX_CHUNK_SIZE &&
                (ba.chunk_size % 4U) == 0U) {
                chunk_size = ba.chunk_size;
            }
            ESP_LOGI(TAG, "STM32 Flash 擦除完成: %lu B, chunk=%u B",
                     (unsigned long)ba.erased_bytes, (unsigned)chunk_size);
        }
    }

    /* 阶段 5：OTA_CMD_DATA Stop-and-Wait 分片写入（<=512B 4字节对齐 + BAD_OFFSET 重同步 + 每 5% 报进度） */
    {
        uint32_t offset = 0;
        uint32_t jumps = 0;
        uint32_t last_pct = 999U;

        while (offset < total_size) {
            if (s_ota.cancel_req) {
                (void)ota_transact(OTA_CMD_ABORT, NULL, 0, OTA_HELLO_TIMEOUT_MS, NULL, NULL);
                notify_ble("ERR,DATA,ABORTED,User aborted OTA");
                goto cleanup_fail;
            }

            uint32_t piece = total_size - offset;
            if (piece > chunk_size) {
                piece = chunk_size;
            }
            write_u32_le(s_ota.tx_payload, offset);
            if (esp_partition_read(s_ota.part, offset, s_ota.tx_payload + 4U, piece) != ESP_OK) {
                notify_ble("ERR,DATA,FLASH_READ,offset=%lu", (unsigned long)offset);
                goto cleanup_fail;
            }

            bool chunk_done = false;
            bool jumped = false;
            ota_nack_payload_t dnack;
            memset(&dnack, 0, sizeof(dnack));

            for (uint32_t r = 0; r <= OTA_DATA_MAX_RETRIES; r++) {
                ota_frame_t dack;
                ota_txn_status_t st = ota_transact(OTA_CMD_DATA, s_ota.tx_payload,
                                                   (uint16_t)(4U + piece), OTA_DATA_TIMEOUT_MS,
                                                   &dack, &dnack);
                if (st == TXN_ACK) {
                    uint32_t next_off = offset + piece;
                    if (dack.len >= sizeof(ota_ack_hdr_t) + sizeof(ota_data_ack_t)) {
                        ota_data_ack_t da;
                        memcpy(&da, dack.payload + sizeof(ota_ack_hdr_t), sizeof(da));
                        next_off = da.next_offset;
                    }
                    offset = next_off;
                    chunk_done = true;
                    break;
                }
                if (st == TXN_NACK) {
                    if (dnack.err_code == OTA_ERR_BAD_OFFSET &&
                        dnack.detail <= total_size &&
                        ((dnack.detail % 4U) == 0U || dnack.detail == total_size) &&
                        jumps < OTA_DATA_MAX_OFFSET_JUMPS) {
                        ESP_LOGW(TAG, "收到 BAD_OFFSET，偏移 %lu -> %lu",
                                 (unsigned long)offset, (unsigned long)dnack.detail);
                        offset = dnack.detail;
                        jumps++;
                        jumped = true;
                        break;
                    }
                    if (dnack.err_code != OTA_ERR_CRC) {
                        notify_ble("ERR,DATA,%s,offset=%lu detail=0x%08lX",
                                   ota_err_to_str(dnack.err_code),
                                   (unsigned long)offset, (unsigned long)dnack.detail);
                        goto cleanup_fail;
                    }
                }
            }

            if (jumped) {
                continue;
            }
            if (!chunk_done) {
                notify_ble("ERR,DATA,TIMEOUT,offset=%lu", (unsigned long)offset);
                goto cleanup_fail;
            }

            uint32_t pct = (uint32_t)(((uint64_t)offset * 100ULL) / total_size);
            if (last_pct == 999U || pct >= 100U || (pct >= last_pct + 5U)) {
                last_pct = pct;
                notify_ble("PROG,DATA,%lu,%lu/%lu,Flashing",
                           (unsigned long)pct, (unsigned long)offset, (unsigned long)total_size);
            }
        }
    }

    /* 阶段 6：OTA_CMD_VERIFY（校验失败严禁发 REBOOT） */
    notify_ble("PROG,VERIFY,100,%lu/%lu,Verifying STM32 Flash CRC32", (unsigned long)total_size);
    {
        bool v_ok = false;
        ota_frame_t vack;
        ota_nack_payload_t vnack;
        memset(&vnack, 0, sizeof(vnack));

        for (uint32_t i = 0; i <= OTA_VERIFY_MAX_RETRIES; i++) {
            ota_txn_status_t st = ota_transact(OTA_CMD_VERIFY, NULL, 0,
                                               OTA_VERIFY_TIMEOUT_MS, &vack, &vnack);
            if (st == TXN_ACK) {
                v_ok = true;
                break;
            }
            if (st == TXN_NACK && vnack.err_code != OTA_ERR_CRC) {
                break;
            }
        }
        if (!v_ok) {
            notify_ble("ERR,VERIFY,%s,detail=0x%08lX",
                       ota_err_to_str(vnack.err_code), (unsigned long)vnack.detail);
            goto cleanup_fail;
        }
        if (vack.len >= sizeof(ota_ack_hdr_t) + sizeof(ota_verify_ack_t)) {
            ota_verify_ack_t va;
            memcpy(&va, vack.payload + sizeof(ota_ack_hdr_t), sizeof(va));
            if (va.calc_crc32 != crc || va.total_size != total_size) {
                notify_ble("ERR,VERIFY,MISMATCH,CALC=0x%08lX EXP=0x%08lX",
                           (unsigned long)va.calc_crc32, (unsigned long)crc);
                goto cleanup_fail;
            }
        }
    }

    /* 阶段 7：OTA_CMD_REBOOT + 恢复 115200 8N1 等待 $EVT,BOOT,APP_READY */
    notify_ble("PROG,REBOOT,100,%lu/%lu,Rebooting STM32", (unsigned long)total_size);
    stm32_uart_arm_boot_wait();
    {
        bool rb_ok = false;
        ota_nack_payload_t rnack;
        memset(&rnack, 0, sizeof(rnack));
        for (uint32_t i = 0; i <= OTA_REBOOT_MAX_RETRIES; i++) {
            ota_txn_status_t st = ota_transact(OTA_CMD_REBOOT, NULL, 0,
                                               OTA_REBOOT_TIMEOUT_MS, NULL, &rnack);
            if (st == TXN_ACK) {
                rb_ok = true;
                break;
            }
            if (st == TXN_NACK && rnack.err_code != OTA_ERR_CRC) {
                break;
            }
        }
        if (!rb_ok) {
            notify_ble("ERR,REBOOT,%s,detail=0x%08lX",
                       ota_err_to_str(rnack.err_code), (unsigned long)rnack.detail);
            goto cleanup_fail;
        }
    }

    (void)stm32_uart_set_baudrate(STM32_UART_DEFAULT_BAUDRATE);
    stm32_uart_flush_input();
    stm32_uart_set_mode(STM32_MODE_TEXT);

    notify_ble("PROG,WAIT_BOOT,100,%lu/%lu,Waiting APP_READY", (unsigned long)total_size);
    char boot_detail[160] = {0};
    if (stm32_uart_wait_boot_evt(OTA_BOOT_APP_TIMEOUT_MS, boot_detail, sizeof(boot_detail))) {
        ESP_LOGI(TAG, "STM32 OTA 闭环完成! 新 App 上线: %s", boot_detail);
        notify_ble("DONE,CRC=0x%08lX,BOOT=%s", (unsigned long)crc, boot_detail);
    } else {
        ESP_LOGW(TAG, "STM32 已完成校验并重启，但未在 5s 内捕获 $EVT,BOOT");
        notify_ble("DONE,CRC=0x%08lX,BOOT=TIMEOUT_CHECK_VER", (unsigned long)crc);
    }
    ok_done = true;

cleanup_fail:
    if (!ok_done) {
        if (stm32_uart_get_baudrate() != STM32_UART_DEFAULT_BAUDRATE) {
            (void)stm32_uart_set_baudrate(STM32_UART_DEFAULT_BAUDRATE);
        }
        stm32_uart_set_mode((entered_via_cmd || start_mode == STM32_MODE_BOOTLOADER_RESCUE)
                            ? STM32_MODE_BOOTLOADER_RESCUE
                            : STM32_MODE_TEXT);
    }
    set_state(STM32_OTA_STATE_IDLE);
}

/** 救砖模式：在 STM32 上电 250 ms 窗口内以 115200 每 30 ms 连续发 HELLO 截停 Bootloader */
static void run_rescue_sync(uint32_t duration_ms)
{
    if (duration_ms < 500U || duration_ms > 30000U) {
        duration_ms = OTA_RESCUE_DEFAULT_DURATION_MS;
    }
    set_state(STM32_OTA_STATE_RESCUING);
    s_ota.cancel_req = false;

    (void)stm32_uart_set_baudrate(STM32_UART_DEFAULT_BAUDRATE);
    stm32_uart_set_mode(STM32_MODE_OTA);
    stm32_uart_flush_input();
    stm32_uart_flush_ota_rx_queue();

    notify_ble("PROG,RESCUE,0,0/0,Sending HELLO every 30ms (%lums)", (unsigned long)duration_ms);
    int64_t deadline = now_ms() + (int64_t)duration_ms;
    bool synced = false;
    ota_info_payload_t info;
    memset(&info, 0, sizeof(info));

    while (now_ms() < deadline && !s_ota.cancel_req) {
        uint16_t seq = alloc_ota_seq();
        size_t flen = ota_pack_frame(s_ota.tx_frame, OTA_CMD_HELLO, seq, NULL, 0);
        (void)stm32_uart_write_binary(s_ota.tx_frame, flen);

        ota_frame_t rx;
        if (stm32_uart_recv_ota_frame(&rx, OTA_RESCUE_POLL_PERIOD_MS)) {
            if (rx.cmd == OTA_RSP_ACK &&
                rx.len >= sizeof(ota_ack_hdr_t) + sizeof(ota_info_payload_t)) {
                ota_ack_hdr_t hdr;
                memcpy(&hdr, rx.payload, sizeof(hdr));
                if (hdr.orig_cmd == OTA_CMD_HELLO && hdr.status == OTA_OK) {
                    memcpy(&info, rx.payload + sizeof(ota_ack_hdr_t), sizeof(info));
                    synced = true;
                    break;
                }
            }
        }
    }

    if (synced) {
        stm32_uart_set_mode(STM32_MODE_BOOTLOADER_RESCUE);
        ESP_LOGW(TAG, "救砖截停成功! bl_ver=0x%08lX app_valid=%u max_chunk=%u",
                 (unsigned long)info.bl_version, (unsigned)info.app_valid,
                 (unsigned)info.max_chunk_size);
        notify_ble("EVT,RESCUE_OK,BL_VER=0x%08lX,APP_VALID=%u,MAX_CHUNK=%u",
                   (unsigned long)info.bl_version, (unsigned)info.app_valid,
                   (unsigned)info.max_chunk_size);
    } else {
        stm32_uart_set_mode(STM32_MODE_TEXT);
        notify_ble("ERR,RESCUE,%s,No Bootloader response",
                   s_ota.cancel_req ? "ABORTED" : "TIMEOUT");
    }
    set_state(STM32_OTA_STATE_IDLE);
}

/* ==================== 后台 OTA 工作任务（绝不阻塞 NimBLE 主机任务） ==================== */

static void stm32_ota_worker_task(void *arg)
{
    (void)arg;
    ota_work_item_t item;

    while (1) {
        if (xQueueReceive(s_ota.work_q, &item, portMAX_DELAY) != pdTRUE) {
            continue;
        }

        switch (item.type) {
        case OTA_WORK_START_ERASE: {
            xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
            uint32_t total = s_ota.total_size;
            uint16_t mtu = s_ota.ble_mtu;
            xSemaphoreGive(s_ota.mutex);

            uint32_t erase_size = (total + FLASH_SECTOR_SIZE - 1U) & ~(FLASH_SECTOR_SIZE - 1U);
            ESP_LOGI(TAG, "正在擦除 ESP32 stm32_ota 暂存分区: %lu B (固件 %lu B)...",
                     (unsigned long)erase_size, (unsigned long)total);

            esp_err_t err = ESP_OK;
            for (uint32_t off = 0; off < erase_size; off += FLASH_SECTOR_SIZE) {
                if (s_ota.cancel_req) {
                    err = ESP_ERR_INVALID_STATE;
                    break;
                }
                err = esp_partition_erase_range(s_ota.part, off, FLASH_SECTOR_SIZE);
                if (err != ESP_OK) {
                    break;
                }
                /* 逐扇区让出 CPU，防止长擦除触发 BLE Supervision Timeout */
                vTaskDelay(1);
            }

            if (err != ESP_OK) {
                if (!s_ota.cancel_req) {
                    notify_ble("ERR,START,FLASH_ERASE,%s", esp_err_to_name(err));
                }
                set_state(STM32_OTA_STATE_IDLE);
                break;
            }

            xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
            s_ota.rx_offset = 0;
            s_ota.page_base_offset = 0;
            s_ota.page_used = 0;
            s_ota.page_flushing = false;
            set_state_locked(STM32_OTA_STATE_RECEIVING);
            xSemaphoreGive(s_ota.mutex);

            /* 推荐每片数据载荷：MTU - 3(ATT) - 4(OFFSET)，4 字节对齐且 <= 480 B */
            uint32_t max_chunk = (mtu > 11U) ? ((uint32_t)(mtu - 7U) & ~3U) : 16U;
            if (max_chunk > 480U) {
                max_chunk = 480U;
            }
            if (max_chunk < 16U) {
                max_chunk = 16U;
            }
            notify_ble("OK,START,MAX_CHUNK=%lu,WINDOW=%u",
                       (unsigned long)max_chunk, (unsigned)APP_OTA_BLE_WINDOW_SIZE);
            break;
        }

        case OTA_WORK_FLUSH_PAGE: {
            uint32_t base_off = item.param1;
            uint32_t len = item.param2;

            esp_err_t err = esp_partition_write(s_ota.part, base_off, s_ota.page_buf, len);
            xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
            if (err == ESP_OK) {
                s_ota.page_base_offset = base_off + len;
                s_ota.page_used = 0;
                s_ota.page_flushing = false;
                uint32_t cur_off = s_ota.rx_offset;
                uint32_t total = s_ota.total_size;
                xSemaphoreGive(s_ota.mutex);
                notify_ble("RX_ACK,%lu,%lu", (unsigned long)cur_off, (unsigned long)total);
            } else {
                s_ota.page_flushing = false;
                set_state_locked(STM32_OTA_STATE_IDLE);
                xSemaphoreGive(s_ota.mutex);
                notify_ble("ERR,DATA,FLASH_WRITE,%s", esp_err_to_name(err));
            }
            break;
        }

        case OTA_WORK_COMMIT:
            run_verify_and_flash_stm32();
            break;

        case OTA_WORK_RESCUE:
            run_rescue_sync(item.param1);
            break;

        default:
            break;
        }
    }
}

/* ==================== 对外公开接口 ==================== */

esp_err_t stm32_ota_init(const stm32_ota_config_t *cfg)
{
    if (s_ota.initialized) {
        return ESP_OK;
    }
    memset(&s_ota, 0, sizeof(s_ota));
    if (cfg != NULL) {
        s_ota.on_notify = cfg->on_notify;
        s_ota.on_activity = cfg->on_activity;
        s_ota.user_ctx = cfg->user_ctx;
    }

    s_ota.part = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, 0x40, APP_STM32_OTA_PART_LABEL);
    if (s_ota.part == NULL) {
        ESP_LOGE(TAG, "未找到 Flash 暂存分区 '%s'，请检查 partitions.csv", APP_STM32_OTA_PART_LABEL);
        return ESP_ERR_NOT_FOUND;
    }

    s_ota.mutex = xSemaphoreCreateMutex();
    s_ota.work_q = xQueueCreate(8, sizeof(ota_work_item_t));
    if (!s_ota.mutex || !s_ota.work_q) {
        return ESP_ERR_NO_MEM;
    }

    if (xTaskCreate(stm32_ota_worker_task, "stm32_ota", STM32_OTA_TASK_STACK_SIZE, NULL,
                    STM32_OTA_TASK_PRIORITY, &s_ota.task_handle) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }

    s_ota.initialized = true;
    ESP_LOGI(TAG, "STM32 OTA 暂存引擎已就绪: 分区 '%s' (offset=0x%06" PRIx32 ", size=%" PRIu32 " B)",
             s_ota.part->label, s_ota.part->address, s_ota.part->size);
    return ESP_OK;
}

void stm32_ota_handle_ctrl_cmd(const char *cmd_str, uint16_t ble_mtu)
{
    if (!s_ota.initialized || cmd_str == NULL) {
        return;
    }

    /* 拷贝并去掉末尾空白与 \r\n */
    char buf[128];
    snprintf(buf, sizeof(buf), "%s", cmd_str);
    size_t len = strlen(buf);
    while (len > 0 && (buf[len - 1U] == '\r' || buf[len - 1U] == '\n' || buf[len - 1U] == ' ')) {
        buf[--len] = '\0';
    }
    if (len == 0U) {
        return;
    }

    ESP_LOGI(TAG, "收到 BLE OTA_CTRL: %s", buf);

    if (strcmp(buf, "QUERY") == 0) {
        xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
        stm32_ota_state_t st = s_ota.state;
        uint32_t rx = s_ota.rx_offset;
        uint32_t tot = s_ota.total_size;
        xSemaphoreGive(s_ota.mutex);
        notify_ble("STATUS,%s,RX=%lu/%lu,STM32=%s,RESCUE=%u,MTU=%u",
                   stm32_ota_state_to_str(st), (unsigned long)rx, (unsigned long)tot,
                   stm32_uart_get_status_str(12000U),
                   stm32_uart_is_rescue_mode() ? 1U : 0U,
                   (unsigned)ble_mtu);
        return;
    }

    if (strcmp(buf, "ABORT") == 0) {
        xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
        s_ota.cancel_req = true;
        if (s_ota.state == STM32_OTA_STATE_RECEIVING || s_ota.state == STM32_OTA_STATE_IDLE) {
            s_ota.rx_offset = 0;
            s_ota.page_used = 0;
            s_ota.page_flushing = false;
            set_state_locked(STM32_OTA_STATE_IDLE);
        }
        xSemaphoreGive(s_ota.mutex);
        notify_ble("OK,ABORT");
        return;
    }

    if (strncmp(buf, "START,", 6) == 0) {
        /* 格式：START,<total_size>,<crc32_hex>[,<fw_ver_hex>[,<uart_baud>]] */
        char *p1 = buf + 6;
        char *c1 = strchr(p1, ',');
        if (c1 == NULL) {
            notify_ble("ERR,START,BAD_ARG,Usage: START,<size>,<crc32_hex>[,<ver_hex>[,<baud>]]");
            return;
        }
        *c1 = '\0';
        char *p2 = c1 + 1;
        char *c2 = strchr(p2, ',');
        char *p3 = NULL;
        char *p4 = NULL;
        if (c2 != NULL) {
            *c2 = '\0';
            p3 = c2 + 1;
            char *c3 = strchr(p3, ',');
            if (c3 != NULL) {
                *c3 = '\0';
                p4 = c3 + 1;
            }
        }

        uint32_t total_size = (uint32_t)strtoul(p1, NULL, 10);
        uint32_t crc32 = (uint32_t)strtoul(p2, NULL, 16);
        uint32_t fw_ver = (p3 && *p3) ? (uint32_t)strtoul(p3, NULL, 16) : 0x00020100UL;
        uint32_t baud = (p4 && *p4) ? (uint32_t)strtoul(p4, NULL, 10) : STM32_UART_OTA_DEFAULT_BAUDRATE;

        if (total_size < OTA_APP_MIN_SIZE || total_size > OTA_APP_MAX_SIZE || total_size > s_ota.part->size) {
            notify_ble("ERR,START,SIZE_RANGE,size=%lu must be [%u..%u]",
                       (unsigned long)total_size, (unsigned)OTA_APP_MIN_SIZE, (unsigned)OTA_APP_MAX_SIZE);
            return;
        }
        if (!ota_is_valid_baudrate(baud)) {
            notify_ble("ERR,START,BAD_BAUD,baud=%lu", (unsigned long)baud);
            return;
        }

        xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
        if (s_ota.state == STM32_OTA_STATE_ERASING_STAGE ||
            s_ota.state == STM32_OTA_STATE_VERIFYING ||
            s_ota.state == STM32_OTA_STATE_FLASHING ||
            s_ota.state == STM32_OTA_STATE_RESCUING) {
            stm32_ota_state_t cur = s_ota.state;
            xSemaphoreGive(s_ota.mutex);
            notify_ble("ERR,START,BUSY,state=%s", stm32_ota_state_to_str(cur));
            return;
        }
        s_ota.cancel_req = false;
        s_ota.total_size = total_size;
        s_ota.expected_crc32 = crc32;
        s_ota.fw_version = fw_ver;
        s_ota.target_uart_baud = baud;
        s_ota.ble_mtu = (ble_mtu >= 23U) ? ble_mtu : 23U;
        s_ota.rx_offset = 0;
        s_ota.page_base_offset = 0;
        s_ota.page_used = 0;
        s_ota.page_flushing = false;
        set_state_locked(STM32_OTA_STATE_ERASING_STAGE);
        xSemaphoreGive(s_ota.mutex);

        ota_work_item_t wi = { .type = OTA_WORK_START_ERASE };
        (void)xQueueSend(s_ota.work_q, &wi, 0);
        return;
    }

    if (strcmp(buf, "COMMIT") == 0) {
        xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
        if (s_ota.state != STM32_OTA_STATE_RECEIVING) {
            stm32_ota_state_t cur = s_ota.state;
            xSemaphoreGive(s_ota.mutex);
            notify_ble("ERR,COMMIT,BAD_STATE,state=%s", stm32_ota_state_to_str(cur));
            return;
        }
        if (s_ota.rx_offset != s_ota.total_size) {
            uint32_t rx = s_ota.rx_offset;
            uint32_t tot = s_ota.total_size;
            xSemaphoreGive(s_ota.mutex);
            notify_ble("ERR,COMMIT,INCOMPLETE,RX=%lu/%lu", (unsigned long)rx, (unsigned long)tot);
            return;
        }
        xSemaphoreGive(s_ota.mutex);

        ota_work_item_t wi = { .type = OTA_WORK_COMMIT };
        (void)xQueueSend(s_ota.work_q, &wi, 0);
        return;
    }

    if (strcmp(buf, "RESCUE") == 0 || strncmp(buf, "RESCUE,", 7) == 0) {
        uint32_t dur = OTA_RESCUE_DEFAULT_DURATION_MS;
        if (strncmp(buf, "RESCUE,", 7) == 0 && buf[7] != '\0') {
            dur = (uint32_t)strtoul(buf + 7, NULL, 10);
        }
        xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
        if (s_ota.state != STM32_OTA_STATE_IDLE) {
            stm32_ota_state_t cur = s_ota.state;
            xSemaphoreGive(s_ota.mutex);
            notify_ble("ERR,RESCUE,BUSY,state=%s", stm32_ota_state_to_str(cur));
            return;
        }
        s_ota.cancel_req = false;
        set_state_locked(STM32_OTA_STATE_RESCUING);
        xSemaphoreGive(s_ota.mutex);

        ota_work_item_t wi = { .type = OTA_WORK_RESCUE, .param1 = dur };
        (void)xQueueSend(s_ota.work_q, &wi, 0);
        return;
    }

    notify_ble("ERR,CTRL,UNKNOWN_CMD,%s", buf);
}

void stm32_ota_handle_data_chunk(const uint8_t *data, size_t len)
{
    if (!s_ota.initialized || data == NULL || len <= 4U) {
        return;
    }

    uint32_t offset = read_u32_le(data);
    const uint8_t *payload = data + 4U;
    uint32_t plen = (uint32_t)(len - 4U);

    xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
    if (s_ota.state != STM32_OTA_STATE_RECEIVING) {
        xSemaphoreGive(s_ota.mutex);
        return;
    }

    /* 若正在落盘上一窗口，告知对端稍后从 rx_offset 重试 */
    if (s_ota.page_flushing) {
        int64_t ts = now_ms();
        uint32_t exp = s_ota.rx_offset;
        bool send_nack = (ts - s_ota.last_nack_ms >= 50LL);
        if (send_nack) {
            s_ota.last_nack_ms = ts;
        }
        xSemaphoreGive(s_ota.mutex);
        if (send_nack) {
            notify_ble("RX_NACK,%lu", (unsigned long)exp);
        }
        return;
    }

    /* 重复旧偏移包：幂等忽略 */
    if (offset < s_ota.rx_offset) {
        xSemaphoreGive(s_ota.mutex);
        return;
    }

    /* 偏移不连续（无线丢包）：通知 RDK 回退到 rx_offset 续发（50 ms 节流防刷屏） */
    if (offset > s_ota.rx_offset) {
        int64_t ts = now_ms();
        uint32_t exp = s_ota.rx_offset;
        bool send_nack = (ts - s_ota.last_nack_ms >= 50LL);
        if (send_nack) {
            s_ota.last_nack_ms = ts;
        }
        xSemaphoreGive(s_ota.mutex);
        if (send_nack) {
            notify_ble("RX_NACK,%lu", (unsigned long)exp);
        }
        return;
    }

    if (s_ota.rx_offset + plen > s_ota.total_size || s_ota.page_used + plen > PAGE_BUF_CAPACITY) {
        set_state_locked(STM32_OTA_STATE_IDLE);
        xSemaphoreGive(s_ota.mutex);
        notify_ble("ERR,DATA,OVERFLOW,offset=%lu len=%lu", (unsigned long)offset, (unsigned long)plen);
        return;
    }

    memcpy(&s_ota.page_buf[s_ota.page_used], payload, plen);
    s_ota.page_used += plen;
    s_ota.rx_offset += plen;

    bool need_flush = (s_ota.page_used >= APP_OTA_BLE_WINDOW_SIZE) ||
                      (s_ota.rx_offset == s_ota.total_size);
    uint32_t flush_base = s_ota.page_base_offset;
    uint32_t flush_len = s_ota.page_used;
    if (need_flush) {
        s_ota.page_flushing = true;
    }
    xSemaphoreGive(s_ota.mutex);

    if (need_flush) {
        ota_work_item_t wi = {
            .type = OTA_WORK_FLUSH_PAGE,
            .param1 = flush_base,
            .param2 = flush_len,
        };
        (void)xQueueSend(s_ota.work_q, &wi, 0);
    }
}

void stm32_ota_on_ble_disconnect(void)
{
    if (!s_ota.initialized) {
        return;
    }
    xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
    if (s_ota.state == STM32_OTA_STATE_RECEIVING || s_ota.state == STM32_OTA_STATE_ERASING_STAGE) {
        ESP_LOGW(TAG, "BLE 断开，已中止未完成的固件暂存传输 (RX=%lu/%lu)",
                 (unsigned long)s_ota.rx_offset, (unsigned long)s_ota.total_size);
        s_ota.cancel_req = true;
        s_ota.rx_offset = 0;
        s_ota.page_used = 0;
        s_ota.page_flushing = false;
        set_state_locked(STM32_OTA_STATE_IDLE);
    } else if (s_ota.state == STM32_OTA_STATE_FLASHING) {
        ESP_LOGW(TAG, "BLE 断开，但本地串口正在烧录 STM32，将继续安全完成以防变砖！");
    }
    xSemaphoreGive(s_ota.mutex);
}

void stm32_ota_on_bl_ready(const ota_info_payload_t *info, bool rescue_needed)
{
    if (!s_ota.initialized || info == NULL) {
        return;
    }
    notify_ble("EVT,BL_READY,RESCUE=%u,BL_VER=0x%08lX,REASON=%s,APP_VALID=%u,BAUD=%lu",
               rescue_needed ? 1U : 0U,
               (unsigned long)info->bl_version,
               ota_boot_reason_to_str(info->enter_reason),
               (unsigned)info->app_valid,
               (unsigned long)info->cur_baudrate);
}

bool stm32_ota_is_active(void)
{
    if (!s_ota.initialized) {
        return false;
    }
    xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
    bool act = (s_ota.state != STM32_OTA_STATE_IDLE);
    xSemaphoreGive(s_ota.mutex);
    return act;
}

stm32_ota_state_t stm32_ota_get_state(void)
{
    if (!s_ota.initialized) {
        return STM32_OTA_STATE_IDLE;
    }
    xSemaphoreTake(s_ota.mutex, portMAX_DELAY);
    stm32_ota_state_t st = s_ota.state;
    xSemaphoreGive(s_ota.mutex);
    return st;
}

const char *stm32_ota_state_to_str(stm32_ota_state_t st)
{
    switch (st) {
    case STM32_OTA_STATE_IDLE:          return "IDLE";
    case STM32_OTA_STATE_ERASING_STAGE: return "ERASING_STAGE";
    case STM32_OTA_STATE_RECEIVING:     return "RECEIVING";
    case STM32_OTA_STATE_VERIFYING:     return "VERIFYING";
    case STM32_OTA_STATE_FLASHING:      return "FLASHING";
    case STM32_OTA_STATE_RESCUING:      return "RESCUING";
    default:                            return "UNKNOWN";
    }
}
