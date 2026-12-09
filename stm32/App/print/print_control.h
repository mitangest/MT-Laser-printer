/**
 * Reserved C contract for a future host-sliced print executor.
 * DECLARATIONS ONLY: no .c implementation, scheduler registration or USB
 * command exists. Calling these functions before implementation will fail
 * at link time, deliberately avoiding a fake successful/no-op print API.
 * See docs/print_pipeline_handover.md before implementing or using this API.
 * These C types are NOT a packed USB wire format.
 */
#ifndef PRINT_CONTROL_H
#define PRINT_CONTROL_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    PRINT_RESULT_OK = 0,
    PRINT_RESULT_BAD_ARGUMENT,
    PRINT_RESULT_BAD_STATE,
    PRINT_RESULT_BUSY,
    PRINT_RESULT_QUEUE_FULL,
    PRINT_RESULT_SEQUENCE,
    PRINT_RESULT_INTERLOCK,
    PRINT_RESULT_UNSUPPORTED
} PrintResult_t;

typedef enum {
    PRINT_STATE_IDLE = 0,
    PRINT_STATE_BUFFERING,
    PRINT_STATE_RUNNING,
    PRINT_STATE_PAUSING,
    PRINT_STATE_PAUSED,
    PRINT_STATE_COMPLETED,
    PRINT_STATE_ABORTED,
    PRINT_STATE_FAULT
} PrintState_t;

/* Host supplies ordered absolute endpoints; firmware performs real-time
 * coordinated execution. All positions are work-coordinate micrometres.
 * Z millimetre calibration and direction must be implemented/validated first.
 * Feed is path speed in micrometres/second, NOT motor RPM. */
typedef struct {
    uint32_t job_id;          /* nonzero, unique for this connected session */
    uint32_t segment_id;      /* 1..total_segments, no wrap */
    int32_t x_um;
    int32_t y_um;
    int32_t z_um;
    uint32_t feed_um_s;       /* >0; validated against machine limits */
    uint16_t laser_permille; /* 0..1000; 0 means travel with laser off */
    uint16_t fan_permille;   /* 0..1000 */
} PrintSegment_t;

typedef struct {
    uint32_t job_id;
    uint32_t total_segments; /* >0, known before Begin; no infinite stream */
} PrintJob_t;

typedef struct {
    PrintState_t state;
    uint32_t job_id;
    uint32_t accepted_segment_id;  /* copied into queue, not yet executed */
    uint32_t completed_segment_id; /* completed by defined execution criterion */
    uint32_t active_segment_id;    /* 0 if none */
    uint32_t queue_free;
    uint32_t fault_code;           /* codes to define with the future protocol */
    uint8_t input_closed;          /* FinishInput received successfully */
} PrintStatus_t;

/* Future implementation must be nonblocking, main-loop owned, and mutually
 * exclusive with manual GOTO/HOLD/zeroing. Begin/Submit never move or lase.
 * Submit copies data before returning OK; caller retains ownership. Duplicate
 * identical job/segment is idempotent; different data at the same ID is error.
 * Queue full must not advance accepted_segment_id. */
void PrintControl_Init(void);
PrintResult_t PrintControl_Begin(const PrintJob_t *job);
PrintResult_t PrintControl_Submit(const PrintSegment_t *segment);
PrintResult_t PrintControl_Start(uint32_t job_id);
PrintResult_t PrintControl_Pause(uint32_t job_id);
PrintResult_t PrintControl_Resume(uint32_t job_id);
PrintResult_t PrintControl_FinishInput(uint32_t job_id);
/* Abort: laser off, queued work invalidated, stop motion; never auto-resume. */
void PrintControl_Abort(void);
void PrintControl_GetStatus(PrintStatus_t *status);
void PrintControl_Tick(uint32_t now_ms);

#ifdef __cplusplus
}
#endif
#endif
