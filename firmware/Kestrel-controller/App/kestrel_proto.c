/* Pi <-> STM32 packet codec. Byte for byte the same as the Python reference,
 * protocol/src/kestrel/protocol/controller.py. */
#include "kestrel_proto.h"

#include <string.h>

uint16_t kp_crc16(const uint8_t *data, size_t len)
{
    uint32_t crc = 0xFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= (uint32_t)data[i] << 8;
        for (int bit = 0; bit < 8; bit++) {
            crc = (crc & 0x8000u) ? ((crc << 1) ^ 0x1021u) : (crc << 1);
            crc &= 0xFFFFu;
        }
    }
    return (uint16_t)crc;
}

size_t kp_cobs_encode(const uint8_t *in, size_t len, uint8_t *out)
{
    size_t code_index = 0;
    size_t n = 1; /* out[0] is the first code byte */
    uint8_t code = 1;
    for (size_t i = 0; i < len; i++) {
        if (in[i] == 0) {
            out[code_index] = code;
            code_index = n++;
            code = 1;
        } else {
            out[n++] = in[i];
            code++;
            if (code == 0xFF) {
                out[code_index] = code;
                code_index = n++;
                code = 1;
            }
        }
    }
    out[code_index] = code;
    return n;
}

int kp_cobs_decode(const uint8_t *in, size_t len, uint8_t *out, size_t cap)
{
    size_t i = 0;
    size_t n = 0;
    while (i < len) {
        uint8_t code = in[i];
        if (code == 0) {
            return -1;
        }
        size_t end = i + code;
        if (end > len) {
            return -1;
        }
        size_t run = (size_t)code - 1u;
        if (n + run > cap) {
            return -1;
        }
        memcpy(out + n, in + i + 1, run);
        n += run;
        i = end;
        if (code != 0xFF && i < len) {
            if (n >= cap) {
                return -1;
            }
            out[n++] = 0;
        }
    }
    return (int)n;
}

size_t kp_frame(uint8_t type, const uint8_t *payload, size_t len, uint8_t *out, size_t cap)
{
    uint8_t raw[KP_MAX_PACKET];
    size_t n = 1u + len + 2u;
    if (n > KP_MAX_PACKET) {
        return 0;
    }
    raw[0] = type;
    if (len) {
        memcpy(raw + 1, payload, len);
    }
    uint16_t crc = kp_crc16(raw, 1u + len);
    raw[1u + len] = (uint8_t)(crc & 0xFFu);
    raw[2u + len] = (uint8_t)(crc >> 8);
    if (cap < n + n / 254u + 2u) {
        return 0;
    }
    size_t w = kp_cobs_encode(raw, n, out);
    out[w++] = 0;
    return w;
}

int kp_unframe(const uint8_t *block, size_t len, uint8_t *raw, size_t cap)
{
    int n = kp_cobs_decode(block, len, raw, cap);
    if (n < 3 || n > (int)KP_MAX_PACKET) {
        return -1;
    }
    uint16_t crc = (uint16_t)(raw[n - 2] | (raw[n - 1] << 8));
    if (kp_crc16(raw, (size_t)n - 2u) != crc) {
        return -1;
    }
    return n - 2;
}

/* ---------------------------------------------------------------- little-endian */

static void put16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

static void put32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

static uint16_t get16(const uint8_t *p)
{
    return (uint16_t)(p[0] | (p[1] << 8));
}

static uint32_t get32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

/* ---------------------------------------------------------------- messages */

size_t kp_encode_pong(uint8_t major, uint8_t minor, uint8_t patch, uint8_t *out, size_t cap)
{
    const uint8_t p[4] = {KP_PROTOCOL_VERSION, major, minor, patch};
    return kp_frame(KP_PONG, p, sizeof p, out, cap);
}

size_t kp_encode_status(const kp_status_t *s, uint8_t *out, size_t cap)
{
    uint8_t p[KP_STATUS_PAYLOAD];
    p[0] = s->state;
    put16(p + 1, s->vin_mv);
    put16(p + 3, s->v5_mv);
    p[5] = s->power_good;
    put16(p + 6, s->fault_flags);
    put16(p + 8, (uint16_t)s->temperature_dc);
    put32(p + 10, s->frame_counter);
    return kp_frame(KP_STATUS, p, sizeof p, out, cap);
}

size_t kp_encode_ack(uint8_t cmd, uint8_t result, uint8_t *out, size_t cap)
{
    const uint8_t p[2] = {cmd, result};
    return kp_frame(KP_ACK, p, sizeof p, out, cap);
}

size_t kp_encode_telemetry(const kp_record_t *r, size_t n, uint8_t *out, size_t cap)
{
    uint8_t p[1u + KP_MAX_TELEMETRY_RECORDS * KP_RECORD_SIZE];
    if (n > KP_MAX_TELEMETRY_RECORDS) {
        return 0;
    }
    p[0] = (uint8_t)n;
    for (size_t i = 0; i < n; i++) {
        uint8_t *q = p + 1u + i * KP_RECORD_SIZE;
        put32(q, r[i].frame_counter);
        put16(q + 4, r[i].cam1_delay_ticks);
        put16(q + 6, r[i].cam2_delay_ticks);
        put16(q + 8, r[i].flash1_adc);
        put16(q + 10, r[i].flash2_adc);
    }
    return kp_frame(KP_TELEMETRY, p, 1u + n * KP_RECORD_SIZE, out, cap);
}

size_t kp_encode_config(uint8_t key, uint32_t value, uint8_t *out, size_t cap)
{
    uint8_t p[KP_CONFIG_PAYLOAD];
    p[0] = key;
    put32(p + 1, value);
    return kp_frame(KP_CONFIG, p, sizeof p, out, cap);
}

size_t kp_encode_summary(const kp_summary_t *s, uint8_t *out, size_t cap)
{
    uint8_t p[20];
    put32(p, s->frame_counter);
    for (size_t i = 0; i < 2; i++) {
        uint8_t *q = p + 4 + i * 8u;
        put16(q, s->count[i]);
        put16(q + 2, s->mean[i]);
        put16(q + 4, s->min[i]);
        put16(q + 6, s->max[i]);
    }
    return kp_frame(KP_STROBE_SUMMARY, p, sizeof p, out, cap);
}

size_t kp_encode_fault_event(uint8_t state, uint16_t faults, uint32_t frame, uint32_t ms,
                             uint8_t *out, size_t cap)
{
    uint8_t p[11];
    p[0] = state;
    put16(p + 1, faults);
    put32(p + 3, frame);
    put32(p + 7, ms);
    return kp_frame(KP_FAULT_EVENT, p, sizeof p, out, cap);
}

size_t kp_encode_get_config(uint8_t key, uint8_t *out, size_t cap)
{
    return kp_frame(KP_GET_CONFIG, &key, 1, out, cap);
}

size_t kp_encode_set_config(uint8_t key, uint32_t value, uint8_t *out, size_t cap)
{
    uint8_t p[KP_CONFIG_PAYLOAD];
    p[0] = key;
    put32(p + 1, value);
    return kp_frame(KP_SET_CONFIG, p, sizeof p, out, cap);
}

int kp_decode_config(const uint8_t *payload, size_t len, uint8_t *key, uint32_t *value)
{
    if (len != KP_CONFIG_PAYLOAD) {
        return -1;
    }
    *key = payload[0];
    *value = get32(payload + 1);
    return 0;
}

size_t kp_encode_timing(const kp_timing_t *t, uint8_t *out, size_t cap)
{
    uint8_t p[KP_TIMING_PAYLOAD];
    put32(p, t->period_us);
    put16(p + 4, t->flash1_us);
    put16(p + 6, t->flash2_us);
    put16(p + 8, t->width_us);
    p[10] = t->mode;
    return kp_frame(KP_SET_TIMING, p, sizeof p, out, cap);
}

int kp_decode_timing(const uint8_t *payload, size_t len, kp_timing_t *t)
{
    if (len != KP_TIMING_PAYLOAD) {
        return -1;
    }
    t->period_us = get32(payload);
    t->flash1_us = get16(payload + 4);
    t->flash2_us = get16(payload + 6);
    t->width_us = get16(payload + 8);
    t->mode = payload[10];
    return 0;
}

int kp_decode_status(const uint8_t *payload, size_t len, kp_status_t *s)
{
    if (len != KP_STATUS_PAYLOAD) {
        return -1;
    }
    s->state = payload[0];
    s->vin_mv = get16(payload + 1);
    s->v5_mv = get16(payload + 3);
    s->power_good = payload[5];
    s->fault_flags = get16(payload + 6);
    s->temperature_dc = (int16_t)get16(payload + 8);
    s->frame_counter = get32(payload + 10);
    return 0;
}

/* ---------------------------------------------------------------- stream splitting */

void kp_splitter_init(kp_splitter_t *s)
{
    memset(s, 0, sizeof *s);
}

size_t kp_splitter_feed(kp_splitter_t *s, uint8_t byte)
{
    if (byte != 0) {
        if (s->len < sizeof s->buf) {
            s->buf[s->len++] = byte;
        } else {
            s->overflowed = 1;
        }
        return 0;
    }
    size_t n = s->len;
    uint8_t bad = s->overflowed;
    s->len = 0;
    s->overflowed = 0;
    if (bad) {
        s->dropped++;
        return 0;
    }
    return n;
}
