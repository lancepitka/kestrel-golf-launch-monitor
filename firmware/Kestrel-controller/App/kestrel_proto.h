/*
 * Pi <-> STM32 control link, protocol version 3 (docs/project-notes.md 10.5,
 * protocol/README.md). Plain C with no HAL, so it is tested on a PC against the golden
 * packets in protocol/vectors/controller-v3.json (firmware/tests).
 *
 * One packet on the wire:  COBS( type:u8 | payload | crc16:u16 LE ) | 0x00
 * CRC-16/CCITT-FALSE over type and payload. Multi-byte fields are little-endian.
 */
#ifndef KESTREL_PROTO_H
#define KESTREL_PROTO_H

#include <stddef.h>
#include <stdint.h>

#define KP_PROTOCOL_VERSION 3u
#define KP_MAX_PACKET 255u        /* type + payload + CRC, before COBS */
#define KP_MAX_WIRE (KP_MAX_PACKET + KP_MAX_PACKET / 254u + 2u) /* COBS + delimiter */
#define KP_MAX_TELEMETRY_RECORDS 20u
#define KP_DELAY_MISSING 0xFFFFu  /* no ExposureActive edge captured for that frame */
#define KP_ADC_NONE 0xFFFFu       /* no strobe current reading: that flash was not fired */

/* Message types */
enum {
    KP_PING = 0x01,
    KP_GET_STATUS = 0x02,
    KP_SET_TIMING = 0x03,
    KP_ARM = 0x04,
    KP_START = 0x05,
    KP_STOP = 0x06,
    /* 0x07 was LASER until protocol 2: unused, so an old host's command is refused. */
    KP_CLEAR_FAULT = 0x08,
    KP_GET_CONFIG = 0x09,
    KP_SET_CONFIG = 0x0A,
    KP_PONG = 0x81,
    KP_STATUS = 0x82,
    KP_ACK = 0x83,
    KP_TELEMETRY = 0x84,
    KP_CONFIG = 0x85,
    KP_STROBE_SUMMARY = 0x86, /* sent on its own once a second while running */
    KP_FAULT_EVENT = 0x87,    /* sent on its own when a fault or warning appears */
};

enum kp_mode { KP_MODE_OFF = 0, KP_MODE_SINGLE = 1, KP_MODE_DOUBLE = 2 };
enum kp_state { KP_STATE_IDLE = 0, KP_STATE_ARMED = 1, KP_STATE_RUNNING = 2, KP_STATE_FAULT = 3 };
enum kp_result {
    KP_OK = 0,
    KP_INVALID = 1,   /* out of range, over a safety limit, or the wrong payload length */
    KP_BAD_STATE = 2,
    KP_UNKNOWN = 3,
    KP_FAULT = 4,
};
enum kp_fault {
    KP_FAULT_STROBE_OVERCURRENT = 0x0001, /* COMP1 tripped TIM8's break (latches) */
    KP_FAULT_UNDERVOLTAGE = 0x0002,       /* no voltage sense on this board: never set */
    KP_FAULT_EXPOSURE_MISSING = 0x0004,
    KP_FAULT_TIMING_REJECTED = 0x0008,
    KP_FAULT_STROBE_STUCK_ON = 0x0010,    /* current while the strobe should be dark (latches) */
    KP_FAULT_SELFTEST_FAIL = 0x0020,      /* the test flash did not trip (latches) */
    KP_FAULT_SELFTEST_NO_LOAD = 0x0040,   /* the test flash drew no current */
    KP_FAULT_HEALTH_LOW = 0x0080,
    KP_FAULT_HEALTH_HIGH = 0x0100,
    KP_FAULT_CLEAR_LOCKED = 0x0200,       /* tripped again soon after a clear: no more clears */
};
#define KP_FAULT_LATCHING \
    (KP_FAULT_STROBE_OVERCURRENT | KP_FAULT_STROBE_STUCK_ON | KP_FAULT_SELFTEST_FAIL)

typedef struct {
    uint32_t period_us;
    uint16_t flash1_us;
    uint16_t flash2_us; /* ignored unless DOUBLE */
    uint16_t width_us;
    uint8_t mode;       /* enum kp_mode */
} kp_timing_t;

typedef struct {
    uint8_t state;
    uint16_t vin_mv;
    uint16_t v5_mv;
    uint8_t power_good;
    uint16_t fault_flags;
    int16_t temperature_dc;
    uint32_t frame_counter;
} kp_status_t;

typedef struct {
    uint32_t frame_counter;
    uint16_t cam1_delay_ticks; /* TIM2 ticks at 170 MHz from the trigger edge */
    uint16_t cam2_delay_ticks;
    uint16_t flash1_adc;       /* strobe current mid-flash, ADC counts; KP_ADC_NONE */
    uint16_t flash2_adc;
} kp_record_t;

typedef struct {
    uint32_t frame_counter; /* the last frame counted */
    uint16_t count[2];      /* per flash: readings, mean, min and max over the second */
    uint16_t mean[2];
    uint16_t min[2];
    uint16_t max[2];
} kp_summary_t;

#define KP_TIMING_PAYLOAD 11u
#define KP_STATUS_PAYLOAD 14u
#define KP_RECORD_SIZE 12u
#define KP_CONFIG_PAYLOAD 5u

uint16_t kp_crc16(const uint8_t *data, size_t len);

/* COBS-encode `len` bytes into `out` (room for len + len/254 + 1). No delimiter. */
size_t kp_cobs_encode(const uint8_t *in, size_t len, uint8_t *out);

/* Decode a COBS block without its delimiter. Returns the length, or -1 if malformed
 * or longer than `cap`. */
int kp_cobs_decode(const uint8_t *in, size_t len, uint8_t *out, size_t cap);

/* A whole packet as sent: COBS(type | payload | CRC) followed by 0x00. Returns its
 * length, or 0 if the packet would exceed KP_MAX_PACKET or `cap`. */
size_t kp_frame(uint8_t type, const uint8_t *payload, size_t len, uint8_t *out, size_t cap);

/* One received block (between delimiters, without them) back to type | payload.
 * Returns the length of type + payload, or -1 for bad COBS, length or CRC. */
int kp_unframe(const uint8_t *block, size_t len, uint8_t *raw, size_t cap);

/* Packets of each device -> host message. Each returns the wire length, or 0. */
size_t kp_encode_pong(uint8_t major, uint8_t minor, uint8_t patch, uint8_t *out, size_t cap);
size_t kp_encode_status(const kp_status_t *s, uint8_t *out, size_t cap);
size_t kp_encode_ack(uint8_t cmd, uint8_t result, uint8_t *out, size_t cap);
size_t kp_encode_telemetry(const kp_record_t *r, size_t n, uint8_t *out, size_t cap);
size_t kp_encode_config(uint8_t key, uint32_t value, uint8_t *out, size_t cap);
size_t kp_encode_summary(const kp_summary_t *s, uint8_t *out, size_t cap);
size_t kp_encode_fault_event(uint8_t state, uint16_t faults, uint32_t frame, uint32_t ms,
                             uint8_t *out, size_t cap);
/* Host -> device, for tests and a host-side tool. */
size_t kp_encode_timing(const kp_timing_t *t, uint8_t *out, size_t cap);
size_t kp_encode_get_config(uint8_t key, uint8_t *out, size_t cap);
size_t kp_encode_set_config(uint8_t key, uint32_t value, uint8_t *out, size_t cap);

/* SET_TIMING's payload. Returns 0, or -1 for the wrong length. The mode is not checked. */
int kp_decode_timing(const uint8_t *payload, size_t len, kp_timing_t *t);
int kp_decode_status(const uint8_t *payload, size_t len, kp_status_t *s);
/* SET_CONFIG's (and CONFIG's) payload: key u8, value u32. */
int kp_decode_config(const uint8_t *payload, size_t len, uint8_t *key, uint32_t *value);

/* Splits a byte stream at 0x00 delimiters. */
typedef struct {
    uint8_t buf[KP_MAX_WIRE];
    size_t len;
    uint8_t overflowed; /* this block grew too long: dropped when its delimiter arrives */
    uint32_t dropped;   /* blocks thrown away for length */
} kp_splitter_t;

void kp_splitter_init(kp_splitter_t *s);
/* Feed one byte. Returns the length of a finished block (in s->buf) when `byte` is its
 * delimiter, else 0. An empty block (two delimiters in a row) returns 0. */
size_t kp_splitter_feed(kp_splitter_t *s, uint8_t byte);

#endif
