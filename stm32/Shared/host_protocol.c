#include "host_protocol.h"
#include "crc_util.h"
#include <stdio.h>
#include <string.h>

void HostProto_Expire(HostRx_t *rx, uint32_t now)
{
    if (rx->length && (uint32_t)(now - rx->last_byte_ms) >= HOST_FRAME_TIMEOUT_MS) {
        rx->length = 0U;
        rx->discard = 1U;
    }
}

int HostProto_Feed(HostRx_t *rx, uint8_t byte, uint32_t now)
{
    HostProto_Expire(rx, now);
    rx->last_byte_ms = now;
    if (byte == '\n') {
        if (rx->discard) {
            rx->discard = 0U;
            rx->length = 0U;
            return -1;
        }
        size_t n = rx->length;
        rx->length = 0U;
        if (n && rx->line[n - 1U] == '\r') n--;
        rx->line[n] = '\0';
        return n ? 1 : 0;
    }
    if (rx->discard) return 0;
    if ((byte < 32U && byte != '\r') || byte > 126U ||
        (rx->length && rx->line[rx->length - 1U] == '\r') ||
        rx->length >= sizeof(rx->line) - 1U) {
        rx->discard = 1U;
        rx->length = 0U;
        return 0;
    }
    rx->line[rx->length++] = (char)byte;
    return 0;
}

static int HexDigit(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}

int HostProto_Decode(char *line, uint32_t *seq, char **command)
{
    if (!line || !seq || !command || strncmp(line, "@3,CMD,", 7U)) return 0;
    char *star = strchr(line, '*');
    if (!star || strlen(star + 1) != 4U) return 0;
    uint16_t supplied = 0U;
    for (unsigned i = 1U; i <= 4U; i++) {
        int digit = HexDigit(star[i]);
        if (digit < 0) return 0;
        supplied = (uint16_t)((supplied << 4) | (unsigned)digit);
    }
    if (supplied != Crc16_Ccitt((const uint8_t *)line + 1, (size_t)(star - line - 1))) return 0;
    char *p = line + 7;
    uint32_t value = 0U;
    if (*p < '0' || *p > '9') return 0;
    while (*p >= '0' && *p <= '9') {
        uint32_t digit = (uint32_t)(*p++ - '0');
        if (value > (UINT32_MAX - digit) / 10U) return 0;
        value = value * 10U + digit;
    }
    if (!value || *p++ != ',' || p >= star || (size_t)(star - p) >= HOST_COMMAND_CAPACITY) return 0;
    /* Canonical uppercase commands, no spaces/control bytes or embedded frames. */
    for (char *q = p; q < star; q++) {
        char c = *q;
        if (!((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
              c == '_' || c == '=' || c == ',' || c == '.' || c == '+' || c == '-')) return 0;
    }
    *star = '\0';
    *seq = value;
    *command = p;
    return 1;
}

size_t HostProto_Encode(char *out, size_t capacity, const char *payload)
{
    if (!out || !payload || !capacity) return 0U;
    int n = snprintf(out, capacity, "@3,%s", payload);
    if (n < 0 || (size_t)n + 8U > capacity) return 0U;
    uint16_t crc = Crc16_Ccitt((const uint8_t *)out + 1, (size_t)n - 1U);
    int suffix = snprintf(out + n, capacity - (size_t)n, "*%04X\r\n", (unsigned)crc);
    return suffix == 7 ? (size_t)n + 7U : 0U;
}

HostSequenceResult_t HostProto_Sequence(HostSequence_t *state, uint32_t seq,
                                      const char *command)
{
    if (!seq || seq < state->last_seq) return HOST_SEQ_STALE;
    if (seq == state->last_seq) {
        return strcmp(command, state->last_command) ? HOST_SEQ_CONFLICT : HOST_SEQ_DUPLICATE;
    }
    state->last_seq = seq;
    strcpy(state->last_command, command); /* Decode enforces the capacity. */
    return HOST_SEQ_NEW;
}
