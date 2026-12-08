#include "ble_bridge.h"

#include <stdio.h>
#include <string.h>

#include "app_config.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "host/ble_hs.h"
#include "host/ble_uuid.h"
#include "host/util/util.h"
#include "nimble/nimble_port.h"
#include "nimble/nimble_port_freertos.h"
#include "services/gap/ble_svc_gap.h"
#include "services/gatt/ble_svc_gatt.h"
#include "stm32_ota.h"
#include "stm32_uart.h"

static const char *TAG = "ble_bridge";

void ble_store_config_init(void);

/* ==================== GATT 128-bit UUID 定义 ==================== */

static const ble_uuid128_t s_nus_svc_uuid      = BLE_UUID128_INIT(BLE_UUID_NUS_SERVICE_BYTES);
static const ble_uuid128_t s_nus_rx_chr_uuid   = BLE_UUID128_INIT(BLE_UUID_NUS_RX_CHR_BYTES);
static const ble_uuid128_t s_nus_tx_chr_uuid   = BLE_UUID128_INIT(BLE_UUID_NUS_TX_CHR_BYTES);

static const ble_uuid128_t s_ota_svc_uuid      = BLE_UUID128_INIT(BLE_UUID_OTA_SERVICE_BYTES);
static const ble_uuid128_t s_ota_ctrl_chr_uuid = BLE_UUID128_INIT(BLE_UUID_OTA_CTRL_CHR_BYTES);
static const ble_uuid128_t s_ota_data_chr_uuid = BLE_UUID128_INIT(BLE_UUID_OTA_DATA_CHR_BYTES);

/* ==================== 数据结构与模块状态 ==================== */

typedef struct {
    uint16_t len;
    char data[STM32_TEXT_MAX_FRAME_LEN + 4];
} ble_text_pkt_t;

typedef struct {
    uint16_t len;
    char data[196];
} ble_ota_ctrl_pkt_t;

typedef struct {
    bool initialized;
    ble_bridge_conn_cb_t on_conn_change;
    void *user_ctx;

    uint8_t own_addr_type;
    uint16_t conn_handle;
    bool connected;
    bool peer_authorized;
    uint16_t att_mtu;

    /* GATT Characteristic Value Handles */
    uint16_t nus_rx_handle;
    uint16_t nus_tx_handle;
    uint16_t ota_ctrl_handle;
    uint16_t ota_data_handle;

    bool nus_tx_notify_en;
    bool ota_ctrl_notify_en;

    /* 下行 CMD/RX 跨包按 \r\n 重组缓冲（兼容 MTU=20 退化与大包多帧连发） */
    char rx_line_buf[STM32_TEXT_MAX_FRAME_LEN + 8];
    size_t rx_line_pos;

    /* 上行调度：高优可靠队列 ($ACK/$NAK/$EVT) + OTA_CTRL 队列 + $TEL 单槽覆盖 */
    QueueHandle_t rel_tx_q;
    QueueHandle_t ota_ctrl_q;
    SemaphoreHandle_t state_mutex;
    SemaphoreHandle_t tx_wake_sem;

    bool tel_has_new;
    ble_text_pkt_t tel_latest;
} ble_bridge_ctx_t;

static ble_bridge_ctx_t s_ble;

static void ble_start_advertising(void);
static int  ble_gap_event_cb(struct ble_gap_event *event, void *arg);

/* ==================== 可选 RDK 目标蓝牙名称核验（BLE_RDK_HOST_NAME 非空时启用） ==================== */

#if CONFIG_BT_NIMBLE_GATT_CLIENT
static int on_peer_gap_name_read(uint16_t conn_handle,
                                 const struct ble_gatt_error *error,
                                 struct ble_gatt_attr *attr,
                                 void *arg)
{
    (void)arg;
    if (error->status == 0 && attr != NULL && attr->om != NULL) {
        char peer_name[64] = {0};
        uint16_t out_len = 0;
        (void)ble_hs_mbuf_to_flat(attr->om, peer_name, sizeof(peer_name) - 1U, &out_len);
        peer_name[out_len] = '\0';

        if (strcmp(peer_name, BLE_RDK_HOST_NAME) == 0) {
            xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
            if (s_ble.connected && s_ble.conn_handle == conn_handle) {
                s_ble.peer_authorized = true;
            }
            xSemaphoreGive(s_ble.state_mutex);
            ESP_LOGI(TAG, "RDK 主机蓝牙名核验通过: \"%s\"", peer_name);
        } else {
            ESP_LOGW(TAG, "对端蓝牙名 \"%s\" 与配置 BLE_RDK_HOST_NAME=\"%s\" 不符，主动断开!",
                     peer_name, BLE_RDK_HOST_NAME);
            (void)ble_gap_terminate(conn_handle, BLE_ERR_REM_USER_CONN_TERM);
        }
        return 0;
    }

    if (error->status == BLE_HS_EDONE) {
        bool auth = false;
        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        auth = s_ble.peer_authorized;
        xSemaphoreGive(s_ble.state_mutex);
        if (!auth && s_ble.connected && s_ble.conn_handle == conn_handle) {
            ESP_LOGW(TAG, "未能读取到对端 GAP Device Name (0x2A00)，拒绝连接以保护设备安全");
            (void)ble_gap_terminate(conn_handle, BLE_ERR_REM_USER_CONN_TERM);
        }
    }
    return 0;
}
#endif

/* ==================== 下行 CMD/RX 行重组与 ESTOP 插队转发 ==================== */

static void process_completed_cmd_line(const char *line, size_t line_len)
{
    if (line_len == 0U) {
        return;
    }

    /* 检查是否已通过可选主机名认证 */
    xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
    bool authorized = s_ble.peer_authorized;
    xSemaphoreGive(s_ble.state_mutex);

    char payload[STM32_TEXT_MAX_PAYLOAD_LEN + 1];
    if (!proto_text_verify_frame(line, payload, sizeof(payload))) {
        ESP_LOGW(TAG, "BLE CMD/RX 收到校验失败帧，已丢弃: %s", line);
        char nak[64];
        size_t nlen = proto_text_pack_frame(nak, sizeof(nak), "NAK,0,FRAME,1,BAD_CS");
        if (nlen > 0U) {
            ble_bridge_enqueue_stm32_text(STM32_MSG_NAK, nak, nlen);
        }
        return;
    }

    bool is_estop = proto_text_is_estop_payload(payload);
    if (!authorized && !is_estop) {
        ESP_LOGW(TAG, "对端尚未通过 RDK 主机名核验，忽略普通指令");
        return;
    }

    /* 构造标准 \r\n 完整帧原样直发 UART2（不做任何坐标轴方向翻转） */
    char out_frame[STM32_TEXT_MAX_FRAME_LEN + 4];
    if (line_len + 2U >= sizeof(out_frame)) {
        return;
    }
    memcpy(out_frame, line, line_len);
    out_frame[line_len]     = '\r';
    out_frame[line_len + 1] = '\n';
    out_frame[line_len + 2] = '\0';

    if (is_estop) {
        ESP_LOGW(TAG, "[BLE->UART2] 检测到 ESTOP，绕过队列立即直写 UART2!");
    }

    esp_err_t err = stm32_uart_relay_text_frame(out_frame, line_len + 2U, is_estop);
    if (err == ESP_ERR_INVALID_STATE) {
        char nak[80];
        size_t nlen = proto_text_pack_frame(nak, sizeof(nak), "NAK,0,CMD,4,OTA_BUSY");
        if (nlen > 0U) {
            ble_bridge_enqueue_stm32_text(STM32_MSG_NAK, nak, nlen);
        }
    }
}

static void feed_ble_rx_bytes(const uint8_t *data, size_t len)
{
    for (size_t i = 0; i < len; i++) {
        uint8_t b = data[i];
        if (b == '\r' || b == '\n') {
            if (s_ble.rx_line_pos > 0U) {
                s_ble.rx_line_buf[s_ble.rx_line_pos] = '\0';
                process_completed_cmd_line(s_ble.rx_line_buf, s_ble.rx_line_pos);
                s_ble.rx_line_pos = 0;
            }
        } else if (b >= 0x20U && b <= 0x7EU) {
            if (b == '$' && s_ble.rx_line_pos > 0U && s_ble.rx_line_buf[0] != '$') {
                /* 清理前导杂散字符，从 '$' 重新对齐 */
                s_ble.rx_line_pos = 0;
            }
            if (s_ble.rx_line_pos < sizeof(s_ble.rx_line_buf) - 4U) {
                s_ble.rx_line_buf[s_ble.rx_line_pos++] = (char)b;
            } else {
                ESP_LOGW(TAG, "BLE CMD/RX 单行超长，已丢弃当前残帧");
                s_ble.rx_line_pos = 0;
            }
        }
    }
}

/* ==================== GATT 特征读写回调与服务表 ==================== */

static int gatt_chr_access_cb(uint16_t conn_handle, uint16_t attr_handle,
                              struct ble_gatt_access_ctxt *ctxt, void *arg)
{
    (void)conn_handle;
    (void)arg;

    if (ctxt->op != BLE_GATT_ACCESS_OP_WRITE_CHR) {
        return BLE_ATT_ERR_UNLIKELY;
    }

    uint16_t om_len = OS_MBUF_PKTLEN(ctxt->om);
    if (om_len == 0U || om_len > 520U) {
        return BLE_ATT_ERR_INVALID_ATTR_VALUE_LEN;
    }

    uint8_t flat[520];
    uint16_t copied = 0;
    if (ble_hs_mbuf_to_flat(ctxt->om, flat, sizeof(flat), &copied) != 0) {
        return BLE_ATT_ERR_UNLIKELY;
    }

    if (attr_handle == s_ble.nus_rx_handle) {
        feed_ble_rx_bytes(flat, copied);
        return 0;
    }

    if (attr_handle == s_ble.ota_ctrl_handle) {
        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        bool auth = s_ble.peer_authorized;
        uint16_t mtu = s_ble.att_mtu;
        xSemaphoreGive(s_ble.state_mutex);
        if (!auth) {
            return BLE_ATT_ERR_INSUFFICIENT_AUTHOR;
        }
        char cmd_buf[196];
        size_t n = (copied < sizeof(cmd_buf) - 1U) ? copied : (sizeof(cmd_buf) - 1U);
        memcpy(cmd_buf, flat, n);
        cmd_buf[n] = '\0';
        stm32_ota_handle_ctrl_cmd(cmd_buf, mtu);
        return 0;
    }

    if (attr_handle == s_ble.ota_data_handle) {
        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        bool auth = s_ble.peer_authorized;
        xSemaphoreGive(s_ble.state_mutex);
        if (!auth) {
            return BLE_ATT_ERR_INSUFFICIENT_AUTHOR;
        }
        stm32_ota_handle_data_chunk(flat, copied);
        return 0;
    }

    return BLE_ATT_ERR_ATTR_NOT_FOUND;
}

static const struct ble_gatt_svc_def s_gatt_svcs[] = {
    {
        /* 主透传服务：Nordic UART Service (NUS) */
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &s_nus_svc_uuid.u,
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                /* CMD/RX: RDK X5 -> ESP32 -> STM32 */
                .uuid = &s_nus_rx_chr_uuid.u,
                .access_cb = gatt_chr_access_cb,
                .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_WRITE_NO_RSP,
                .val_handle = &s_ble.nus_rx_handle,
            },
            {
                /* TEL/TX: STM32 -> ESP32 -> RDK X5 */
                .uuid = &s_nus_tx_chr_uuid.u,
                .access_cb = gatt_chr_access_cb,
                .flags = BLE_GATT_CHR_F_NOTIFY,
                .val_handle = &s_ble.nus_tx_handle,
            },
            { 0 },
        },
    },
    {
        /* STM32 远程 OTA 专用服务 */
        .type = BLE_GATT_SVC_TYPE_PRIMARY,
        .uuid = &s_ota_svc_uuid.u,
        .characteristics = (struct ble_gatt_chr_def[]) {
            {
                /* OTA_CTRL: 升级元数据/控制命令写入 + 状态/进度/救砖 Notify */
                .uuid = &s_ota_ctrl_chr_uuid.u,
                .access_cb = gatt_chr_access_cb,
                .flags = BLE_GATT_CHR_F_WRITE | BLE_GATT_CHR_F_NOTIFY,
                .val_handle = &s_ble.ota_ctrl_handle,
            },
            {
                /* OTA_DATA: [u32_le offset][payload] 固件分片高速写入 */
                .uuid = &s_ota_data_chr_uuid.u,
                .access_cb = gatt_chr_access_cb,
                .flags = BLE_GATT_CHR_F_WRITE_NO_RSP | BLE_GATT_CHR_F_WRITE,
                .val_handle = &s_ble.ota_data_handle,
            },
            { 0 },
        },
    },
    { 0 },
};

/* ==================== 上行 BLE Notify 分片与背压调度任务 ==================== */

static bool send_notify_chunked(uint16_t conn_handle, uint16_t attr_handle,
                                const uint8_t *data, size_t len, uint32_t max_retries)
{
    uint16_t mtu = ble_bridge_get_mtu();
    size_t max_payload = (mtu > 3U) ? (size_t)(mtu - 3U) : 20U;
    if (max_payload < 20U) {
        max_payload = 20U;
    }

    size_t offset = 0;
    while (offset < len) {
        size_t n = len - offset;
        if (n > max_payload) {
            n = max_payload;
        }

        bool sent = false;
        for (uint32_t attempt = 0; attempt <= max_retries; attempt++) {
            if (!ble_bridge_is_connected()) {
                return false;
            }
            struct os_mbuf *om = ble_hs_mbuf_from_flat(data + offset, n);
            if (om == NULL) {
                vTaskDelay(pdMS_TO_TICKS(5));
                continue;
            }
            int rc = ble_gatts_notify_custom(conn_handle, attr_handle, om);
            if (rc == 0) {
                sent = true;
                break;
            }
            if (rc == BLE_HS_ENOMEM || rc == BLE_HS_EBUSY) {
                vTaskDelay(pdMS_TO_TICKS(5));
                continue;
            }
            return false;
        }
        if (!sent) {
            return false;
        }
        offset += n;
    }
    return true;
}

/**
 * @brief BLE 上行发送调度任务（三层优先级）：
 *  1) OTA_CTRL 通知队列（窗口 RX_ACK/RX_NACK、校验/烧录进度、救砖事件）
 *  2) 可靠文本 FIFO 队列（$ACK / $NAK / $EVT，绝不丢弃）
 *  3) $TEL 单槽最新帧覆盖（Latest-Value Coalescing，零积压）
 */
static void ble_tx_task(void *arg)
{
    (void)arg;
    ble_ota_ctrl_pkt_t ota_pkt;
    ble_text_pkt_t text_pkt;

    while (1) {
        (void)xSemaphoreTake(s_ble.tx_wake_sem, pdMS_TO_TICKS(50));

        while (1) {
            xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
            bool conn = s_ble.connected;
            uint16_t ch = s_ble.conn_handle;
            bool nus_en = s_ble.nus_tx_notify_en;
            bool ota_en = s_ble.ota_ctrl_notify_en;
            xSemaphoreGive(s_ble.state_mutex);

            if (!conn) {
                break;
            }

            /* 优先级 1：OTA_CTRL 通知 */
            if (ota_en && xQueueReceive(s_ble.ota_ctrl_q, &ota_pkt, 0) == pdTRUE) {
                (void)send_notify_chunked(ch, s_ble.ota_ctrl_handle,
                                          (const uint8_t *)ota_pkt.data, ota_pkt.len, 30);
                continue;
            }

            /* 优先级 2：$ACK / $NAK / $EVT 可靠 FIFO（全部发完后才发 $TEL） */
            if (nus_en && xQueueReceive(s_ble.rel_tx_q, &text_pkt, 0) == pdTRUE) {
                (void)send_notify_chunked(ch, s_ble.nus_tx_handle,
                                          (const uint8_t *)text_pkt.data, text_pkt.len, 30);
                continue;
            }

            /* 优先级 3：$TEL 单槽最新值覆盖发送 */
            bool has_tel = false;
            if (nus_en) {
                xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
                if (s_ble.tel_has_new) {
                    text_pkt = s_ble.tel_latest;
                    s_ble.tel_has_new = false;
                    has_tel = true;
                }
                xSemaphoreGive(s_ble.state_mutex);
            }
            if (has_tel) {
                (void)send_notify_chunked(ch, s_ble.nus_tx_handle,
                                          (const uint8_t *)text_pkt.data, text_pkt.len, 2);
                continue;
            }

            break;
        }
    }
}

/* ==================== BLE 广播与 GAP 事件状态机 ==================== */

static void ble_start_advertising(void)
{
    struct ble_hs_adv_fields adv_fields;
    struct ble_hs_adv_fields rsp_fields;
    struct ble_gap_adv_params adv_params;
    int rc;

    /* 主广播包（<= 31 B）：Flags(3) + TxPower(3) + 完整广播名 "CoreXY_ESP32_B"(16) = 22 B */
    memset(&adv_fields, 0, sizeof(adv_fields));
    adv_fields.flags = BLE_HS_ADV_F_DISC_GEN | BLE_HS_ADV_F_BREDR_UNSUP;
    adv_fields.tx_pwr_lvl_is_present = 1;
    adv_fields.tx_pwr_lvl = BLE_HS_ADV_TX_PWR_LVL_AUTO;

    const char *name = ble_svc_gap_device_name();
    adv_fields.name = (uint8_t *)name;
    adv_fields.name_len = (uint8_t)strlen(name);
    adv_fields.name_is_complete = 1;

    rc = ble_gap_adv_set_fields(&adv_fields);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_gap_adv_set_fields 失败: rc=%d", rc);
        return;
    }

    /* 扫描响应包（<= 31 B）：放入完整 128-bit NUS Service UUID(18 B)，供 bleak / 手机过滤 */
    memset(&rsp_fields, 0, sizeof(rsp_fields));
    rsp_fields.uuids128 = &s_nus_svc_uuid;
    rsp_fields.num_uuids128 = 1;
    rsp_fields.uuids128_is_complete = 1;

    rc = ble_gap_adv_rsp_set_fields(&rsp_fields);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_gap_adv_rsp_set_fields 失败: rc=%d", rc);
        return;
    }

    memset(&adv_params, 0, sizeof(adv_params));
    adv_params.conn_mode = BLE_GAP_CONN_MODE_UND;
    adv_params.disc_mode = BLE_GAP_DISC_MODE_GEN;
    adv_params.itvl_min = BLE_GAP_ADV_FAST_INTERVAL1_MIN;
    adv_params.itvl_max = BLE_GAP_ADV_FAST_INTERVAL1_MAX;

    rc = ble_gap_adv_start(s_ble.own_addr_type, NULL, BLE_HS_FOREVER,
                           &adv_params, ble_gap_event_cb, NULL);
    if (rc != 0 && rc != BLE_HS_EALREADY) {
        ESP_LOGE(TAG, "ble_gap_adv_start 失败: rc=%d", rc);
        return;
    }
    ESP_LOGI(TAG, "BLE 广播已启动: 名称=\"%s\" (等待 RDK X5 连接...)", name);
}

static int ble_gap_event_cb(struct ble_gap_event *event, void *arg)
{
    (void)arg;
    struct ble_gap_conn_desc desc;

    switch (event->type) {
    case BLE_GAP_EVENT_CONNECT:
        if (event->connect.status != 0) {
            ESP_LOGW(TAG, "BLE 连接建立失败: status=%d，重新广播", event->connect.status);
            ble_start_advertising();
            return 0;
        }

        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        s_ble.conn_handle = event->connect.conn_handle;
        s_ble.connected = true;
        s_ble.att_mtu = 23U;
        s_ble.nus_tx_notify_en = false;
        s_ble.ota_ctrl_notify_en = false;
        s_ble.rx_line_pos = 0;
        s_ble.tel_has_new = false;
        s_ble.peer_authorized = (BLE_RDK_HOST_NAME[0] == '\0');
        xSemaphoreGive(s_ble.state_mutex);

        /* 清空历史残留上行队列 */
        ble_text_pkt_t dummy_t;
        while (xQueueReceive(s_ble.rel_tx_q, &dummy_t, 0) == pdTRUE) {}
        ble_ota_ctrl_pkt_t dummy_o;
        while (xQueueReceive(s_ble.ota_ctrl_q, &dummy_o, 0) == pdTRUE) {}

        if (ble_gap_conn_find(event->connect.conn_handle, &desc) == 0) {
            ESP_LOGI(TAG, "BLE 已连接! handle=%u peer=%02X:%02X:%02X:%02X:%02X:%02X itvl=%u",
                     (unsigned)desc.conn_handle,
                     desc.peer_ota_addr.val[5], desc.peer_ota_addr.val[4],
                     desc.peer_ota_addr.val[3], desc.peer_ota_addr.val[2],
                     desc.peer_ota_addr.val[1], desc.peer_ota_addr.val[0],
                     (unsigned)desc.conn_itvl);
        }

        /* 1. 主动协商大 MTU（目标 512 B） */
#if CONFIG_BT_NIMBLE_GATT_CLIENT
        (void)ble_gattc_exchange_mtu(event->connect.conn_handle, NULL, NULL);
#endif

        /* 2. 主动请求低连接间隔（7.5..15 ms, latency=0, supervision=3000 ms） */
        {
            struct ble_gap_upd_params upd = {
                .itvl_min = BLE_CONN_ITVL_MIN,
                .itvl_max = BLE_CONN_ITVL_MAX,
                .latency = BLE_CONN_SLAVE_LATENCY,
                .supervision_timeout = BLE_CONN_SUPERVISION_TIMEOUT,
                .min_ce_len = 0,
                .max_ce_len = 0,
            };
            int rc = ble_gap_update_params(event->connect.conn_handle, &upd);
            if (rc != 0) {
                ESP_LOGW(TAG, "请求更新低连接间隔返回 rc=%d", rc);
            }
        }

        /* 3. 若用户配置了 BLE_RDK_HOST_NAME，主动读取对端 GAP Device Name (0x2A00) 校验 */
#if CONFIG_BT_NIMBLE_GATT_CLIENT
        if (BLE_RDK_HOST_NAME[0] != '\0') {
            ESP_LOGI(TAG, "正在核验对端蓝牙名称（期望=\"%s\"）...", BLE_RDK_HOST_NAME);
            int rc = ble_gattc_read_by_uuid(event->connect.conn_handle, 1, 0xFFFF,
                                            BLE_UUID16_DECLARE(0x2A00),
                                            on_peer_gap_name_read, NULL);
            if (rc != 0) {
                ESP_LOGW(TAG, "读取对端 GAP 名称失败 rc=%d，断开连接", rc);
                (void)ble_gap_terminate(event->connect.conn_handle, BLE_ERR_REM_USER_CONN_TERM);
            }
        }
#endif

        if (s_ble.on_conn_change != NULL) {
            s_ble.on_conn_change(true, s_ble.user_ctx);
        }
        return 0;

    case BLE_GAP_EVENT_DISCONNECT:
        ESP_LOGW(TAG, "BLE 连接已断开 (reason=0x%02X)，立即执行安全停机并重新广播!",
                 (unsigned)event->disconnect.reason);

        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        s_ble.connected = false;
        s_ble.conn_handle = BLE_HS_CONN_HANDLE_NONE;
        s_ble.nus_tx_notify_en = false;
        s_ble.ota_ctrl_notify_en = false;
        s_ble.rx_line_pos = 0;
        s_ble.tel_has_new = false;
        s_ble.peer_authorized = false;
        xSemaphoreGive(s_ble.state_mutex);

        /* 强制安全守护：立即向 STM32 注入 HOLD=STOP 与 Z_HOLD=STOP（仅文本模式下注入） */
        (void)stm32_uart_inject_disconnect_stop();

        /* 通知 OTA 模块处理断连（暂存期中止，已进本地串口烧录则不中断） */
        stm32_ota_on_ble_disconnect();

        if (s_ble.on_conn_change != NULL) {
            s_ble.on_conn_change(false, s_ble.user_ctx);
        }

        /* 断开后立即自动重新开始广播 */
        ble_start_advertising();
        return 0;

    case BLE_GAP_EVENT_MTU:
        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        s_ble.att_mtu = event->mtu.value;
        xSemaphoreGive(s_ble.state_mutex);
        ESP_LOGI(TAG, "BLE ATT MTU 协商完成: %u B (单包最大有效载荷 %u B)",
                 (unsigned)event->mtu.value,
                 (unsigned)((event->mtu.value > 3U) ? (event->mtu.value - 3U) : 20U));
        return 0;

    case BLE_GAP_EVENT_CONN_UPDATE:
        if (ble_gap_conn_find(event->conn_update.conn_handle, &desc) == 0) {
            ESP_LOGI(TAG, "BLE 连接参数更新 (status=%d): itvl=%.2f ms, latency=%u, timeout=%u ms",
                     event->conn_update.status,
                     desc.conn_itvl * 1.25,
                     (unsigned)desc.conn_latency,
                     (unsigned)(desc.supervision_timeout * 10U));
        }
        return 0;

    case BLE_GAP_EVENT_SUBSCRIBE:
        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        if (event->subscribe.attr_handle == s_ble.nus_tx_handle) {
            s_ble.nus_tx_notify_en = (event->subscribe.cur_notify != 0);
            ESP_LOGI(TAG, "RDK %s NUS TEL/TX Notify", s_ble.nus_tx_notify_en ? "已订阅" : "已取消订阅");
        } else if (event->subscribe.attr_handle == s_ble.ota_ctrl_handle) {
            s_ble.ota_ctrl_notify_en = (event->subscribe.cur_notify != 0);
            ESP_LOGI(TAG, "RDK %s OTA_CTRL Notify", s_ble.ota_ctrl_notify_en ? "已订阅" : "已取消订阅");
        }
        xSemaphoreGive(s_ble.state_mutex);

        /* 若订阅 OTA_CTRL 时 STM32 已经停在 Bootloader 救砖态，立即推送一次状态告警 */
        if (event->subscribe.attr_handle == s_ble.ota_ctrl_handle &&
            event->subscribe.cur_notify != 0 &&
            stm32_uart_is_rescue_mode()) {
            ota_info_payload_t bl_info;
            if (stm32_uart_get_bl_info(&bl_info)) {
                stm32_ota_on_bl_ready(&bl_info, (bl_info.app_valid == 0));
            }
        }
        xSemaphoreGive(s_ble.tx_wake_sem);
        return 0;

    case BLE_GAP_EVENT_ADV_COMPLETE:
        if (!ble_bridge_is_connected()) {
            ble_start_advertising();
        }
        return 0;

    default:
        return 0;
    }
}

static void ble_on_reset(int reason)
{
    ESP_LOGE(TAG, "NimBLE 主机复位: reason=%d", reason);
}

static void ble_on_sync(void)
{
    int rc = ble_hs_util_ensure_addr(0);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_hs_util_ensure_addr 失败: rc=%d", rc);
        return;
    }
    rc = ble_hs_id_infer_auto(0, &s_ble.own_addr_type);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_hs_id_infer_auto 失败: rc=%d", rc);
        return;
    }

    uint8_t addr[6] = {0};
    (void)ble_hs_id_copy_addr(s_ble.own_addr_type, addr, NULL);
    ESP_LOGI(TAG, "ESP32 BLE 地址: %02X:%02X:%02X:%02X:%02X:%02X",
             addr[5], addr[4], addr[3], addr[2], addr[1], addr[0]);
    ble_start_advertising();
}

static void nimble_host_task(void *param)
{
    (void)param;
    nimble_port_run();
    nimble_port_freertos_deinit();
}

/* ==================== 对外公开 API ==================== */

esp_err_t ble_bridge_init(const ble_bridge_config_t *cfg)
{
    if (s_ble.initialized) {
        return ESP_OK;
    }
    memset(&s_ble, 0, sizeof(s_ble));
    s_ble.conn_handle = BLE_HS_CONN_HANDLE_NONE;
    s_ble.att_mtu = 23U;
    if (cfg != NULL) {
        s_ble.on_conn_change = cfg->on_conn_change;
        s_ble.user_ctx = cfg->user_ctx;
    }

    s_ble.state_mutex = xSemaphoreCreateMutex();
    s_ble.tx_wake_sem = xSemaphoreCreateBinary();
    s_ble.rel_tx_q = xQueueCreate(BLE_REL_TX_QUEUE_DEPTH, sizeof(ble_text_pkt_t));
    s_ble.ota_ctrl_q = xQueueCreate(BLE_OTA_CTRL_TX_QUEUE_DEPTH, sizeof(ble_ota_ctrl_pkt_t));
    if (!s_ble.state_mutex || !s_ble.tx_wake_sem || !s_ble.rel_tx_q || !s_ble.ota_ctrl_q) {
        return ESP_ERR_NO_MEM;
    }

    esp_err_t err = nimble_port_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nimble_port_init 失败: %s", esp_err_to_name(err));
        return err;
    }

    ble_hs_cfg.reset_cb = ble_on_reset;
    ble_hs_cfg.sync_cb = ble_on_sync;
    ble_hs_cfg.store_status_cb = ble_store_util_status_rr;

    int rc = ble_att_set_preferred_mtu(BLE_PREFERRED_MTU);
    if (rc != 0) {
        ESP_LOGW(TAG, "ble_att_set_preferred_mtu(%u) 返回 rc=%d", (unsigned)BLE_PREFERRED_MTU, rc);
    }

    ble_svc_gap_init();
    ble_svc_gatt_init();

    rc = ble_gatts_count_cfg(s_gatt_svcs);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_gatts_count_cfg 失败: rc=%d", rc);
        return ESP_FAIL;
    }
    rc = ble_gatts_add_svcs(s_gatt_svcs);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_gatts_add_svcs 失败: rc=%d", rc);
        return ESP_FAIL;
    }

    rc = ble_svc_gap_device_name_set(BLE_DEVICE_NAME);
    if (rc != 0) {
        ESP_LOGE(TAG, "ble_svc_gap_device_name_set 失败: rc=%d", rc);
        return ESP_FAIL;
    }

    ble_store_config_init();

    if (xTaskCreate(ble_tx_task, "ble_tx", BLE_TX_TASK_STACK_SIZE, NULL,
                    BLE_TX_TASK_PRIORITY, NULL) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }

    nimble_port_freertos_init(nimble_host_task);
    s_ble.initialized = true;
    ESP_LOGI(TAG, "NimBLE 网关初始化完成: 广播名=\"%s\", RDK限定名=\"%s\"",
             BLE_DEVICE_NAME, BLE_RDK_HOST_NAME[0] ? BLE_RDK_HOST_NAME : "<不限/任意Central>");
    return ESP_OK;
}

void ble_bridge_enqueue_stm32_text(stm32_msg_type_t type, const char *raw_frame, size_t len)
{
    if (!s_ble.initialized || raw_frame == NULL || len == 0 || len > STM32_TEXT_MAX_FRAME_LEN + 2U) {
        return;
    }
    if (!ble_bridge_is_connected()) {
        return;
    }

    if (type == STM32_MSG_TEL) {
        /* $TEL 单槽最新帧覆盖：BLE 忙碌时新帧直接覆盖旧帧，绝不积压延迟 */
        xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
        memcpy(s_ble.tel_latest.data, raw_frame, len);
        s_ble.tel_latest.data[len] = '\0';
        s_ble.tel_latest.len = (uint16_t)len;
        s_ble.tel_has_new = true;
        xSemaphoreGive(s_ble.state_mutex);
        xSemaphoreGive(s_ble.tx_wake_sem);
        return;
    }

    /* $ACK / $NAK / $EVT 进高优先级可靠 FIFO，严禁静默丢弃 */
    ble_text_pkt_t pkt;
    pkt.len = (uint16_t)len;
    memcpy(pkt.data, raw_frame, len);
    pkt.data[len] = '\0';
    if (xQueueSend(s_ble.rel_tx_q, &pkt, pdMS_TO_TICKS(5)) != pdTRUE) {
        ESP_LOGW(TAG, "可靠上行队列满，丢弃最旧一条为新 $ACK/$NAK/$EVT 腾位");
        ble_text_pkt_t dropped;
        (void)xQueueReceive(s_ble.rel_tx_q, &dropped, 0);
        (void)xQueueSend(s_ble.rel_tx_q, &pkt, 0);
    }
    xSemaphoreGive(s_ble.tx_wake_sem);
}

void ble_bridge_notify_ota_ctrl(const char *text)
{
    if (!s_ble.initialized || text == NULL || text[0] == '\0') {
        return;
    }
    if (!ble_bridge_is_connected()) {
        return;
    }
    ble_ota_ctrl_pkt_t pkt;
    int n = snprintf(pkt.data, sizeof(pkt.data), "%s", text);
    if (n <= 0) {
        return;
    }
    pkt.len = (uint16_t)((size_t)n < sizeof(pkt.data) ? (size_t)n : (sizeof(pkt.data) - 1U));
    if (xQueueSend(s_ble.ota_ctrl_q, &pkt, pdMS_TO_TICKS(10)) != pdTRUE) {
        ble_ota_ctrl_pkt_t dropped;
        (void)xQueueReceive(s_ble.ota_ctrl_q, &dropped, 0);
        (void)xQueueSend(s_ble.ota_ctrl_q, &pkt, 0);
    }
    xSemaphoreGive(s_ble.tx_wake_sem);
}

bool ble_bridge_is_connected(void)
{
    if (!s_ble.initialized) {
        return false;
    }
    xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
    bool c = s_ble.connected;
    xSemaphoreGive(s_ble.state_mutex);
    return c;
}

uint16_t ble_bridge_get_mtu(void)
{
    if (!s_ble.initialized) {
        return 23U;
    }
    xSemaphoreTake(s_ble.state_mutex, portMAX_DELAY);
    uint16_t m = s_ble.att_mtu;
    xSemaphoreGive(s_ble.state_mutex);
    return m;
}
