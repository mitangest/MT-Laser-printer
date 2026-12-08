#include "stm32_uart.h"

#include <stdio.h>
#include <string.h>

#include "app_config.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

static const char *TAG = "stm32_uart";

#define OTA_RX_QUEUE_DEPTH  8U

typedef struct {
    bool initialized;
    uart_port_t uart_num;
    uint32_t cur_baudrate;
    stm32_link_mode_t mode;

    stm32_uart_text_cb_t on_text_frame;
    stm32_uart_bl_ready_cb_t on_bl_ready;
    void *user_ctx;

    SemaphoreHandle_t tx_mutex;
    SemaphoreHandle_t cmd_mutex;
    SemaphoreHandle_t state_mutex;
    SemaphoreHandle_t cmd_reply_sem;
    SemaphoreHandle_t boot_evt_sem;
    QueueHandle_t ota_rx_queue;
    TaskHandle_t rx_task_handle;

    uint32_t next_text_seq;
    bool pending_active;
    uint32_t pending_seq;
    stm32_cmd_reply_t pending_reply;

    bool waiting_boot_evt;
    char last_boot_detail[160];

    int64_t last_rx_ms;
    ota_info_payload_t last_bl_info;
    bool bl_info_valid;
    bool rescue_needed;
} stm32_uart_ctx_t;

static stm32_uart_ctx_t s_ctx;

static int64_t now_ms(void)
{
    return esp_timer_get_time() / 1000LL;
}

static uint32_t alloc_text_seq(void)
{
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    s_ctx.next_text_seq++;
    if (s_ctx.next_text_seq == 0 || s_ctx.next_text_seq > 65535U) {
        s_ctx.next_text_seq = 1U;
    }
    uint32_t seq = s_ctx.next_text_seq;
    xSemaphoreGive(s_ctx.state_mutex);
    return seq;
}

static esp_err_t uart_write_locked(const void *data, size_t len, TickType_t lock_wait)
{
    if (data == NULL || len == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (xSemaphoreTake(s_ctx.tx_mutex, lock_wait) == pdTRUE) {
        int written = uart_write_bytes(s_ctx.uart_num, data, len);
        xSemaphoreGive(s_ctx.tx_mutex);
        return (written == (int)len) ? ESP_OK : ESP_FAIL;
    }
    /* 急停等极端抢占场景：即便持锁超时也直接写入硬件 TX FIFO */
    int written = uart_write_bytes(s_ctx.uart_num, data, len);
    return (written == (int)len) ? ESP_OK : ESP_FAIL;
}

/** 处理一条已通过 XOR 校验的完整文本帧，并回调给 BLE 网关 */
static void dispatch_text_frame(const char *raw_line_crlf, size_t raw_len, const stm32_text_msg_t *msg)
{
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    s_ctx.last_rx_ms = now_ms();
    if (msg->type == STM32_MSG_TEL && s_ctx.mode == STM32_MODE_BOOTLOADER_RESCUE) {
        s_ctx.mode = STM32_MODE_TEXT;
        s_ctx.rescue_needed = false;
    }
    xSemaphoreGive(s_ctx.state_mutex);

    if (msg->type == STM32_MSG_ACK) {
        xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
        if (s_ctx.pending_active && msg->data.ack.seq == s_ctx.pending_seq) {
            memset(&s_ctx.pending_reply, 0, sizeof(s_ctx.pending_reply));
            s_ctx.pending_reply.is_ack = true;
            s_ctx.pending_reply.seq = msg->data.ack.seq;
            snprintf(s_ctx.pending_reply.cmd, sizeof(s_ctx.pending_reply.cmd), "%s", msg->data.ack.cmd);
            snprintf(s_ctx.pending_reply.extra, sizeof(s_ctx.pending_reply.extra), "%s", msg->data.ack.extra);
            s_ctx.pending_active = false;
            xSemaphoreGive(s_ctx.cmd_reply_sem);
        }
        xSemaphoreGive(s_ctx.state_mutex);
    } else if (msg->type == STM32_MSG_NAK) {
        ESP_LOGW(TAG, "STM32 $NAK: seq=%lu cmd=%s err=%d(%s) reason=%s",
                 (unsigned long)msg->data.nak.seq, msg->data.nak.cmd,
                 (int)msg->data.nak.err_code, proto_nak_err_to_str(msg->data.nak.err_code),
                 msg->data.nak.reason);
        xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
        if (s_ctx.pending_active && msg->data.nak.seq == s_ctx.pending_seq) {
            memset(&s_ctx.pending_reply, 0, sizeof(s_ctx.pending_reply));
            s_ctx.pending_reply.is_ack = false;
            s_ctx.pending_reply.seq = msg->data.nak.seq;
            snprintf(s_ctx.pending_reply.cmd, sizeof(s_ctx.pending_reply.cmd), "%s", msg->data.nak.cmd);
            s_ctx.pending_reply.err_code = msg->data.nak.err_code;
            snprintf(s_ctx.pending_reply.reason, sizeof(s_ctx.pending_reply.reason), "%s", msg->data.nak.reason);
            s_ctx.pending_active = false;
            xSemaphoreGive(s_ctx.cmd_reply_sem);
        }
        xSemaphoreGive(s_ctx.state_mutex);
    } else if (msg->type == STM32_MSG_EVT) {
        ESP_LOGI(TAG, "STM32 $EVT: %s -> %s", msg->data.evt.event_code, msg->data.evt.detail);
        if (strcmp(msg->data.evt.event_code, "BOOT") == 0) {
            xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
            s_ctx.mode = STM32_MODE_TEXT;
            s_ctx.rescue_needed = false;
            snprintf(s_ctx.last_boot_detail, sizeof(s_ctx.last_boot_detail), "%s", msg->data.evt.detail);
            if (s_ctx.waiting_boot_evt) {
                s_ctx.waiting_boot_evt = false;
                xSemaphoreGive(s_ctx.boot_evt_sem);
            }
            xSemaphoreGive(s_ctx.state_mutex);
        }
    }

    if (s_ctx.on_text_frame != NULL) {
        s_ctx.on_text_frame(msg->type, raw_line_crlf, raw_len, msg, s_ctx.user_ctx);
    }
}

/** 任意时刻监测到 AA 55 01 80 (OTA_EVT_READY) 立即切换救砖态并通知上层 */
static void handle_unsolicited_bl_ready(const ota_frame_t *frame)
{
    if (frame->cmd != OTA_EVT_READY || frame->len < sizeof(ota_info_payload_t)) {
        return;
    }

    ota_info_payload_t info;
    memcpy(&info, frame->payload, sizeof(info));
    bool rescue = (info.enter_reason == BOOT_REASON_APP_INVALID || info.app_valid == 0);

    bool first_detect = false;
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    if (s_ctx.mode != STM32_MODE_BOOTLOADER_RESCUE) {
        first_detect = true;
    }
    s_ctx.last_bl_info = info;
    s_ctx.bl_info_valid = true;
    s_ctx.last_rx_ms = now_ms();
    s_ctx.mode = STM32_MODE_BOOTLOADER_RESCUE;
    s_ctx.rescue_needed = rescue;
    xSemaphoreGive(s_ctx.state_mutex);

    if (first_detect) {
        ESP_LOGW(TAG, "侦测到 STM32 Bootloader OTA_EVT_READY (AA 55 01 80)! "
                      "bl_ver=0x%08lX reason=%s app_valid=%u baud=%lu%s",
                 (unsigned long)info.bl_version, ota_boot_reason_to_str(info.enter_reason),
                 (unsigned)info.app_valid, (unsigned long)info.cur_baudrate,
                 rescue ? " [需要救砖重刷]" : "");
    }

    if (s_ctx.on_bl_ready != NULL) {
        s_ctx.on_bl_ready(&info, rescue, s_ctx.user_ctx);
    }
}

/** UART2 双模式接收任务：文本按行切帧 + 后台二进制 OTA_EVT_READY 监听 */
static void stm32_rx_task(void *arg)
{
    (void)arg;
    uint8_t rx_chunk[128];
    char text_line[STM32_TEXT_MAX_FRAME_LEN + 8];
    size_t text_pos = 0;
    bool in_text = false;

    ota_frame_parser_t bin_parser;
    ota_parser_reset(&bin_parser);
    stm32_link_mode_t prev_mode = STM32_MODE_TEXT;

    static stm32_text_msg_t parsed_msg;
    static ota_frame_t bin_frame;

    while (1) {
        int len = uart_read_bytes(s_ctx.uart_num, rx_chunk, sizeof(rx_chunk), pdMS_TO_TICKS(15));
        stm32_link_mode_t cur_mode = stm32_uart_get_mode();
        if (cur_mode != prev_mode) {
            if (cur_mode == STM32_MODE_OTA || prev_mode == STM32_MODE_OTA) {
                in_text = false;
                text_pos = 0;
                ota_parser_reset(&bin_parser);
            }
            prev_mode = cur_mode;
        }

        if (len <= 0) {
            continue;
        }

        int64_t ts_ms = now_ms();
        for (int i = 0; i < len; i++) {
            uint8_t b = rx_chunk[i];

            /* 同步喂入二进制解析器：纯 ASCII 文本不含 0xAA 0x55 */
            bool got_bin = ota_parser_feed(&bin_parser, b, ts_ms, &bin_frame);
            if (cur_mode == STM32_MODE_OTA) {
                if (got_bin) {
                    if (bin_frame.cmd == OTA_EVT_READY && bin_frame.len >= sizeof(ota_info_payload_t)) {
                        xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
                        memcpy(&s_ctx.last_bl_info, bin_frame.payload, sizeof(ota_info_payload_t));
                        s_ctx.bl_info_valid = true;
                        s_ctx.last_rx_ms = ts_ms;
                        xSemaphoreGive(s_ctx.state_mutex);
                    }
                    if (xQueueSend(s_ctx.ota_rx_queue, &bin_frame, 0) != pdTRUE) {
                        ota_frame_t dropped;
                        (void)xQueueReceive(s_ctx.ota_rx_queue, &dropped, 0);
                        (void)xQueueSend(s_ctx.ota_rx_queue, &bin_frame, 0);
                    }
                }
                continue;
            }

            if (got_bin && bin_frame.cmd == OTA_EVT_READY) {
                in_text = false;
                text_pos = 0;
                handle_unsolicited_bl_ready(&bin_frame);
                continue;
            }

            if (b == '$') {
                in_text = true;
                text_pos = 0;
                text_line[text_pos++] = '$';
            } else if (in_text) {
                if (b == '\r' || b == '\n') {
                    if (text_pos >= 5U && text_pos + 3U < sizeof(text_line)) {
                        text_line[text_pos] = '\0';
                        if (proto_text_parse_line(text_line, ts_ms, &parsed_msg)) {
                            /* 补齐规范 \r\n 后零拷贝转发给 BLE 网关 */
                            text_line[text_pos]     = '\r';
                            text_line[text_pos + 1] = '\n';
                            text_line[text_pos + 2] = '\0';
                            dispatch_text_frame(text_line, text_pos + 2U, &parsed_msg);
                        }
                    }
                    in_text = false;
                    text_pos = 0;
                } else if (b >= 0x20U && b <= 0x7EU) {
                    if (text_pos < STM32_TEXT_MAX_FRAME_LEN - 3U) {
                        text_line[text_pos++] = (char)b;
                    } else {
                        in_text = false;
                        text_pos = 0;
                    }
                } else {
                    in_text = false;
                    text_pos = 0;
                }
            }
        }
    }
}

/* ==================== 公开 API 实现 ==================== */

esp_err_t stm32_uart_init(const stm32_uart_config_t *cfg)
{
    if (cfg == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_ctx.initialized) {
        return ESP_OK;
    }

    memset(&s_ctx, 0, sizeof(s_ctx));
    s_ctx.uart_num = cfg->uart_num;
    s_ctx.cur_baudrate = (cfg->baudrate > 0) ? cfg->baudrate : STM32_UART_DEFAULT_BAUDRATE;
    s_ctx.mode = STM32_MODE_TEXT;
    s_ctx.on_text_frame = cfg->on_text_frame;
    s_ctx.on_bl_ready = cfg->on_bl_ready;
    s_ctx.user_ctx = cfg->user_ctx;

    s_ctx.tx_mutex = xSemaphoreCreateMutex();
    s_ctx.cmd_mutex = xSemaphoreCreateMutex();
    s_ctx.state_mutex = xSemaphoreCreateMutex();
    s_ctx.cmd_reply_sem = xSemaphoreCreateBinary();
    s_ctx.boot_evt_sem = xSemaphoreCreateBinary();
    s_ctx.ota_rx_queue = xQueueCreate(OTA_RX_QUEUE_DEPTH, sizeof(ota_frame_t));

    if (!s_ctx.tx_mutex || !s_ctx.cmd_mutex || !s_ctx.state_mutex ||
        !s_ctx.cmd_reply_sem || !s_ctx.boot_evt_sem || !s_ctx.ota_rx_queue) {
        ESP_LOGE(TAG, "创建 FreeRTOS 同步原语失败");
        return ESP_ERR_NO_MEM;
    }

    const uart_config_t uart_cfg = {
        .baud_rate = (int)s_ctx.cur_baudrate,
        .data_bits = UART_DATA_8_BITS,
        .parity = UART_PARITY_DISABLE,
        .stop_bits = UART_STOP_BITS_1,
        .flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
        .rx_flow_ctrl_thresh = 0,
        .source_clk = UART_SCLK_DEFAULT,
    };

    esp_err_t err = uart_driver_install(s_ctx.uart_num, STM32_UART_RX_BUF_SIZE, STM32_UART_TX_BUF_SIZE, 0, NULL, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart_driver_install 失败: %s", esp_err_to_name(err));
        return err;
    }
    err = uart_param_config(s_ctx.uart_num, &uart_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart_param_config 失败: %s", esp_err_to_name(err));
        return err;
    }
    err = uart_set_pin(s_ctx.uart_num, cfg->tx_gpio, cfg->rx_gpio, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "uart_set_pin 失败: %s", esp_err_to_name(err));
        return err;
    }

    if (xTaskCreate(stm32_rx_task, "stm32_rx", STM32_RX_TASK_STACK_SIZE, NULL,
                    STM32_RX_TASK_PRIORITY, &s_ctx.rx_task_handle) != pdPASS) {
        ESP_LOGE(TAG, "创建 stm32_rx 任务失败");
        return ESP_ERR_NO_MEM;
    }

    s_ctx.initialized = true;
    ESP_LOGI(TAG, "UART%d 已就绪: TX=GPIO%d, RX=GPIO%d, %lu 8N1 (RX_BUF=%d B)",
             (int)s_ctx.uart_num, cfg->tx_gpio, cfg->rx_gpio,
             (unsigned long)s_ctx.cur_baudrate, STM32_UART_RX_BUF_SIZE);
    return ESP_OK;
}

stm32_link_mode_t stm32_uart_get_mode(void)
{
    if (!s_ctx.initialized) {
        return STM32_MODE_TEXT;
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    stm32_link_mode_t m = s_ctx.mode;
    xSemaphoreGive(s_ctx.state_mutex);
    return m;
}

void stm32_uart_set_mode(stm32_link_mode_t mode)
{
    if (!s_ctx.initialized) {
        return;
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    s_ctx.mode = mode;
    if (mode == STM32_MODE_TEXT) {
        s_ctx.rescue_needed = false;
    }
    xSemaphoreGive(s_ctx.state_mutex);
}

bool stm32_uart_is_rescue_mode(void)
{
    if (!s_ctx.initialized) {
        return false;
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    bool r = (s_ctx.mode == STM32_MODE_BOOTLOADER_RESCUE);
    xSemaphoreGive(s_ctx.state_mutex);
    return r;
}

bool stm32_uart_get_bl_info(ota_info_payload_t *out_info)
{
    if (!s_ctx.initialized || out_info == NULL) {
        return false;
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    bool ok = s_ctx.bl_info_valid;
    if (ok) {
        *out_info = s_ctx.last_bl_info;
    }
    xSemaphoreGive(s_ctx.state_mutex);
    return ok;
}

uint32_t stm32_uart_get_baudrate(void)
{
    if (!s_ctx.initialized) {
        return STM32_UART_DEFAULT_BAUDRATE;
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    uint32_t b = s_ctx.cur_baudrate;
    xSemaphoreGive(s_ctx.state_mutex);
    return b;
}

esp_err_t stm32_uart_set_baudrate(uint32_t baudrate)
{
    if (!s_ctx.initialized || !ota_is_valid_baudrate(baudrate)) {
        return ESP_ERR_INVALID_ARG;
    }
    esp_err_t err = uart_set_baudrate(s_ctx.uart_num, baudrate);
    if (err == ESP_OK) {
        xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
        s_ctx.cur_baudrate = baudrate;
        xSemaphoreGive(s_ctx.state_mutex);
        ESP_LOGI(TAG, "UART%d 波特率切换为 %lu bps", (int)s_ctx.uart_num, (unsigned long)baudrate);
    }
    return err;
}

const char *stm32_uart_get_status_str(uint32_t offline_timeout_ms)
{
    if (!s_ctx.initialized) {
        return "OFFLINE";
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    stm32_link_mode_t m = s_ctx.mode;
    int64_t last_rx = s_ctx.last_rx_ms;
    xSemaphoreGive(s_ctx.state_mutex);

    if (m == STM32_MODE_OTA) {
        return "OTA";
    }
    if (m == STM32_MODE_BOOTLOADER_RESCUE) {
        return "BOOTLOADER";
    }
    if (last_rx == 0 || (now_ms() - last_rx) > (int64_t)offline_timeout_ms) {
        return "OFFLINE";
    }
    return "APP";
}

esp_err_t stm32_uart_relay_text_frame(const char *frame, size_t len, bool is_estop)
{
    if (!s_ctx.initialized || frame == NULL || len == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (stm32_uart_get_mode() == STM32_MODE_OTA) {
        return ESP_ERR_INVALID_STATE;
    }
    /* ESTOP 绕过常规排队等待，5ms 内未获锁也强制直写硬件 FIFO */
    return uart_write_locked(frame, len, is_estop ? pdMS_TO_TICKS(5) : portMAX_DELAY);
}

esp_err_t stm32_uart_inject_disconnect_stop(void)
{
    if (!s_ctx.initialized) {
        return ESP_ERR_INVALID_STATE;
    }
    if (stm32_uart_get_mode() != STM32_MODE_TEXT) {
        /* STM32 处于 OTA 二进制刷写或 Bootloader 模式时，严禁注入文本帧干扰二进制协议 */
        return ESP_OK;
    }
    ESP_LOGW(TAG, "[BLE断连急停守护] 立即注入 HOLD=STOP 与 Z_HOLD=STOP 停止帧");
    esp_err_t e1 = uart_write_locked(STM32_FRAME_HOLD_STOP, strlen(STM32_FRAME_HOLD_STOP), pdMS_TO_TICKS(10));
    esp_err_t e2 = uart_write_locked(STM32_FRAME_Z_HOLD_STOP, strlen(STM32_FRAME_Z_HOLD_STOP), pdMS_TO_TICKS(10));
    return (e1 == ESP_OK && e2 == ESP_OK) ? ESP_OK : ESP_FAIL;
}

esp_err_t stm32_uart_send_cmd_sync(uint32_t seq, const char *op_and_args,
                                   uint32_t timeout_ms, stm32_cmd_reply_t *out_reply)
{
    if (!s_ctx.initialized || op_and_args == NULL || op_and_args[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    if (stm32_uart_get_mode() == STM32_MODE_OTA) {
        return ESP_ERR_INVALID_STATE;
    }

    xSemaphoreTake(s_ctx.cmd_mutex, portMAX_DELAY);

    uint32_t use_seq = (seq != 0U) ? seq : alloc_text_seq();
    char frame[STM32_TEXT_MAX_FRAME_LEN];
    size_t frame_len = proto_text_pack_cmd(frame, sizeof(frame), use_seq, op_and_args);
    if (frame_len == 0U) {
        xSemaphoreGive(s_ctx.cmd_mutex);
        return ESP_ERR_INVALID_ARG;
    }

    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    s_ctx.pending_seq = use_seq;
    s_ctx.pending_active = true;
    memset(&s_ctx.pending_reply, 0, sizeof(s_ctx.pending_reply));
    (void)xSemaphoreTake(s_ctx.cmd_reply_sem, 0);
    xSemaphoreGive(s_ctx.state_mutex);

    esp_err_t err = uart_write_locked(frame, frame_len, portMAX_DELAY);
    if (err != ESP_OK) {
        xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
        s_ctx.pending_active = false;
        xSemaphoreGive(s_ctx.state_mutex);
        xSemaphoreGive(s_ctx.cmd_mutex);
        return err;
    }

    TickType_t wait_ticks = pdMS_TO_TICKS(timeout_ms > 0 ? timeout_ms : STM32_UART_CMD_TIMEOUT_MS);
    if (xSemaphoreTake(s_ctx.cmd_reply_sem, wait_ticks) != pdTRUE) {
        xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
        s_ctx.pending_active = false;
        xSemaphoreGive(s_ctx.state_mutex);
        xSemaphoreGive(s_ctx.cmd_mutex);
        return ESP_ERR_TIMEOUT;
    }

    stm32_cmd_reply_t rep;
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    rep = s_ctx.pending_reply;
    xSemaphoreGive(s_ctx.state_mutex);
    xSemaphoreGive(s_ctx.cmd_mutex);

    if (out_reply != NULL) {
        *out_reply = rep;
    }
    return rep.is_ack ? ESP_OK : ESP_ERR_INVALID_RESPONSE;
}

esp_err_t stm32_uart_write_binary(const uint8_t *data, size_t len)
{
    if (!s_ctx.initialized) {
        return ESP_ERR_INVALID_STATE;
    }
    return uart_write_locked(data, len, portMAX_DELAY);
}

void stm32_uart_flush_input(void)
{
    if (s_ctx.initialized) {
        uart_flush_input(s_ctx.uart_num);
    }
}

void stm32_uart_flush_ota_rx_queue(void)
{
    if (!s_ctx.initialized) {
        return;
    }
    ota_frame_t dummy;
    while (xQueueReceive(s_ctx.ota_rx_queue, &dummy, 0) == pdTRUE) {
    }
}

bool stm32_uart_recv_ota_frame(ota_frame_t *out_frame, uint32_t timeout_ms)
{
    if (!s_ctx.initialized || out_frame == NULL) {
        return false;
    }
    return xQueueReceive(s_ctx.ota_rx_queue, out_frame, pdMS_TO_TICKS(timeout_ms)) == pdTRUE;
}

void stm32_uart_arm_boot_wait(void)
{
    if (!s_ctx.initialized) {
        return;
    }
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    s_ctx.waiting_boot_evt = true;
    s_ctx.last_boot_detail[0] = '\0';
    (void)xSemaphoreTake(s_ctx.boot_evt_sem, 0);
    xSemaphoreGive(s_ctx.state_mutex);
}

bool stm32_uart_wait_boot_evt(uint32_t timeout_ms, char *out_detail, size_t detail_size)
{
    if (!s_ctx.initialized) {
        return false;
    }
    bool ok = (xSemaphoreTake(s_ctx.boot_evt_sem, pdMS_TO_TICKS(timeout_ms)) == pdTRUE);
    xSemaphoreTake(s_ctx.state_mutex, portMAX_DELAY);
    s_ctx.waiting_boot_evt = false;
    if (ok && out_detail != NULL && detail_size > 0) {
        snprintf(out_detail, detail_size, "%s", s_ctx.last_boot_detail);
    }
    xSemaphoreGive(s_ctx.state_mutex);
    return ok;
}
