#ifndef HOST_PROTOCOL_H
#define HOST_PROTOCOL_H
#include <stddef.h>
#include <stdint.h>

#define HOST_PROTO_VERSION 3U
#define HOST_FRAME_CAPACITY 320U
#define HOST_COMMAND_CAPACITY 192U
#define HOST_HEARTBEAT_TIMEOUT_MS 1000U
#define HOST_FRAME_TIMEOUT_MS 250U

typedef struct {
    char line[HOST_FRAME_CAPACITY];
    size_t length;
    uint8_t discard;
    uint32_t last_byte_ms;
} HostRx_t;

typedef struct {
    uint32_t last_seq;
    char last_command[HOST_COMMAND_CAPACITY];
} HostSequence_t;

typedef enum {
    HOST_SEQ_NEW, HOST_SEQ_DUPLICATE, HOST_SEQ_STALE, HOST_SEQ_CONFLICT
} HostSequenceResult_t;

/* LF ends a frame; CR is accepted only immediately before LF. Invalid/expired
 * frames are discarded through the next LF, never interpreted as a suffix. */
int HostProto_Feed(HostRx_t *rx, uint8_t byte, uint32_t now);
void HostProto_Expire(HostRx_t *rx, uint32_t now);
/* Decode in place after CRC validation; command points into line. */
int HostProto_Decode(char *line, uint32_t *seq, char **command);
size_t HostProto_Encode(char *out, size_t capacity, const char *payload);
HostSequenceResult_t HostProto_Sequence(HostSequence_t *state, uint32_t seq,
                                      const char *command);
#endif
