#include "kestrel_board.h"

#include <string.h>

/* The same table as CONFIG in protocol/src/kestrel/protocol/controller.py; the host
 * tests compare them through the golden vectors. */
const kb_config_limits_t kb_config_limits[KB_CFG_COUNT] = {
    [0] = {0, 0, 0, 0},
    [KB_CFG_TRIP_DAC] = {465, 31, 620, 1},
    [KB_CFG_NOMINAL_ADC] = {0, 0, 4095, 1},
    [KB_CFG_HEALTH_LOW_PCT] = {85, 10, 100, 1},
    [KB_CFG_HEALTH_HIGH_PCT] = {115, 100, 400, 1},
    [KB_CFG_HEALTH_FRAMES] = {10, 1, 10000, 1},
    [KB_CFG_BASELINE_FRAMES] = {200, 10, 100000, 1},
    [KB_CFG_STUCK_ADC] = {31, 5, 620, 1},
    [KB_CFG_STUCK_SAMPLES] = {3, 2, 100, 1},
    [KB_CFG_RETRIP_WINDOW_S] = {10, 0, 3600, 1},
    [KB_CFG_SELFTEST_ENABLE] = {1, 0, 1, 1},
    [KB_CFG_SELFTEST_DAC] = {62, 16, 465, 1},
    [KB_CFG_NO_LOAD_ADC] = {16, 1, 620, 1},
    [KB_CFG_BASELINE1_ADC] = {0, 0, 0xFFFFFFFFu, 0},
    [KB_CFG_BASELINE2_ADC] = {0, 0, 0xFFFFFFFFu, 0},
    [KB_CFG_FAULT_FRAME] = {0, 0, 0xFFFFFFFFu, 0},
    [KB_CFG_FAULT_MS] = {0, 0, 0xFFFFFFFFu, 0},
};

/* Faults and warnings the Pi is told about as they happen. */
#define KB_EVENT_FLAGS                                                                \
    (KP_FAULT_LATCHING | KP_FAULT_SELFTEST_NO_LOAD | KP_FAULT_HEALTH_LOW |            \
     KP_FAULT_HEALTH_HIGH | KP_FAULT_CLEAR_LOCKED)

/* ---------------------------------------------------------------- timing */

int kb_timing_allowed(const kp_timing_t *t)
{
    if (t->period_us < KB_MIN_PERIOD_US || t->period_us > KB_MAX_PERIOD_US) {
        return 0;
    }
    if (t->mode == KP_MODE_OFF) {
        return 1;
    }
    if (t->mode != KP_MODE_SINGLE && t->mode != KP_MODE_DOUBLE) {
        return 0;
    }
    if (t->width_us < 1u || t->width_us > KB_MAX_WIDTH_US) {
        return 0;
    }
    if (t->flash1_us < KB_MIN_FLASH_US) {
        return 0;
    }
    uint32_t first_end = (uint32_t)t->flash1_us + t->width_us;
    uint32_t last_end = first_end;
    if (t->mode == KP_MODE_DOUBLE) {
        /* TIM8 repeats its cycle once, so the second flash starts flash2 - flash1 after
         * the first, and the first must be over before that cycle ends. */
        if ((uint32_t)t->flash2_us <= (uint32_t)t->flash1_us + first_end) {
            return 0;
        }
        last_end = (uint32_t)t->flash2_us + t->width_us;
    }
    return last_end <= KB_MAX_FLASH_END_US && last_end <= t->period_us;
}

void kb_timing_regs(const kp_timing_t *t, kb_regs_t *r)
{
    memset(r, 0, sizeof *r);
    /* 170 MHz timer clock. PSC 16: 0.1 us ticks, up to 6553 us. PSC 169: 1 us ticks. */
    if (t->period_us * 10u <= 65536u) {
        r->tim1_psc = 16u;
        r->tim1_arr = (uint16_t)(t->period_us * 10u - 1u);
        r->tim1_ccr = KB_TRIGGER_PULSE_US * 10u;
    } else {
        r->tim1_psc = 169u;
        r->tim1_arr = (uint16_t)(t->period_us - 1u);
        r->tim1_ccr = KB_TRIGGER_PULSE_US;
    }
    if (t->mode == KP_MODE_OFF) {
        return;
    }
    r->strobe = 1u;
    r->tim8_ccr1 = (uint16_t)(t->flash1_us * 10u);
    r->tim8_ccr2 = (uint16_t)((t->flash1_us + t->width_us) * 10u);
    r->tim8_ccr4 = (uint16_t)((r->tim8_ccr1 + r->tim8_ccr2) / 2u);
    if (t->mode == KP_MODE_DOUBLE) {
        r->tim8_arr = (uint16_t)((t->flash2_us - t->flash1_us) * 10u - 1u);
        r->tim8_rcr = 1u;
    } else {
        r->tim8_arr = r->tim8_ccr2;
        r->tim8_rcr = 0u;
    }
}

/* ---------------------------------------------------------------- config */

uint32_t kb_baseline(const kb_board_t *b, unsigned slot)
{
    if (b->config[KB_CFG_NOMINAL_ADC] != 0u) {
        return b->config[KB_CFG_NOMINAL_ADC];
    }
    const kb_stats_t *s = &b->baseline[slot];
    if (s->n < b->config[KB_CFG_BASELINE_FRAMES] || s->n == 0u) {
        return 0;
    }
    return (s->sum + s->n / 2u) / s->n;
}

uint32_t kb_get_config(const kb_board_t *b, uint8_t key)
{
    switch (key) {
    case KB_CFG_BASELINE1_ADC:
        return kb_baseline(b, 0);
    case KB_CFG_BASELINE2_ADC:
        return kb_baseline(b, 1);
    default:
        return key < KB_CFG_COUNT ? b->config[key] : 0u;
    }
}

uint8_t kb_set_config(kb_board_t *b, uint8_t key, uint32_t value)
{
    if (key == 0u || key >= KB_CFG_COUNT || !kb_config_limits[key].writable) {
        return KP_INVALID;
    }
    if (value < kb_config_limits[key].min || value > kb_config_limits[key].max) {
        return KP_INVALID;
    }
    b->config[key] = value;
    if (key == KB_CFG_TRIP_DAC && b->hw.set_trip_dac) {
        b->hw.set_trip_dac(b->hw.ctx, (uint16_t)value);
    }
    if (key == KB_CFG_BASELINE_FRAMES || key == KB_CFG_NOMINAL_ADC) {
        memset(b->low_run, 0, sizeof b->low_run);
        memset(b->high_run, 0, sizeof b->high_run);
    }
    return KP_OK;
}

/* ---------------------------------------------------------------- faults */

static void latch(kb_board_t *b, uint16_t flag, uint32_t frame, uint32_t ms)
{
    b->faults |= flag;
    if (flag & KP_FAULT_LATCHING) {
        b->state = KP_STATE_FAULT;
        b->config[KB_CFG_FAULT_FRAME] = frame;
        b->config[KB_CFG_FAULT_MS] = ms;
    }
}

static uint32_t now_ms(const kb_board_t *b)
{
    return b->hw.now_ms ? b->hw.now_ms(b->hw.ctx) : 0u;
}

void kb_on_break(kb_board_t *b)
{
    b->trip_frame = b->frames;
    b->trip_ms = now_ms(b);
    b->trips = b->trips + 1u; /* last: the main loop reads the frame and time after this */
}

void kb_service(kb_board_t *b)
{
    uint32_t trips = b->trips;
    if (trips == b->trips_seen) {
        return;
    }
    b->trips_seen = trips;
    uint32_t ms = b->trip_ms;
    if (b->has_cleared &&
        ms - b->last_clear_ms < b->config[KB_CFG_RETRIP_WINDOW_S] * 1000u) {
        b->faults |= KP_FAULT_CLEAR_LOCKED; /* until a reset */
    }
    /* The cameras keep their triggers; only the strobe is dark (the break did that). */
    latch(b, KP_FAULT_STROBE_OVERCURRENT, b->trip_frame, ms);
}

static void stop_run(kb_board_t *b)
{
    if (b->running) {
        b->hw.stop(b->hw.ctx);
        b->running = 0u;
        b->flush = 1u;
    }
}

void kb_on_dark_sample(kb_board_t *b, uint16_t adc)
{
    b->last_dark_adc = adc;
    if (adc < b->config[KB_CFG_STUCK_ADC]) {
        b->stuck_count = 0;
        return;
    }
    /* A reading that lands on a 20 us flash is rare and never several in a row. */
    if (++b->stuck_count < b->config[KB_CFG_STUCK_SAMPLES] ||
        (b->faults & KP_FAULT_STROBE_STUCK_ON)) {
        return;
    }
    uint32_t frame = b->frames;
    stop_run(b);
    latch(b, KP_FAULT_STROBE_STUCK_ON, frame, now_ms(b));
}

/* ---------------------------------------------------------------- state machine */

void kb_init(kb_board_t *b, const kb_hw_t *hw)
{
    memset(b, 0, sizeof *b);
    b->hw = *hw;
    b->state = KP_STATE_IDLE;
    b->timing.period_us = 2050u;
    b->timing.mode = KP_MODE_OFF;
    for (unsigned k = 1; k < KB_CFG_COUNT; k++) {
        b->config[k] = kb_config_limits[k].def;
    }
    if (b->hw.set_trip_dac) {
        b->hw.set_trip_dac(b->hw.ctx, (uint16_t)b->config[KB_CFG_TRIP_DAC]);
    }
    b->second_ms = now_ms(b);
}

static size_t ack(uint8_t cmd, uint8_t result, uint8_t *out, size_t cap)
{
    return kp_encode_ack(cmd, result, out, cap);
}

static size_t clear_fault(kb_board_t *b, uint8_t *out, size_t cap)
{
    /* Refused while the cause is still there; the Pi tries again later. */
    if (b->faults & KP_FAULT_CLEAR_LOCKED) {
        return ack(KP_CLEAR_FAULT, KP_FAULT, out, cap);
    }
    if ((b->faults & KP_FAULT_STROBE_OVERCURRENT) && b->hw.comp_high(b->hw.ctx)) {
        return ack(KP_CLEAR_FAULT, KP_FAULT, out, cap);
    }
    if ((b->faults & KP_FAULT_STROBE_STUCK_ON) &&
        b->last_dark_adc >= b->config[KB_CFG_STUCK_ADC]) {
        return ack(KP_CLEAR_FAULT, KP_FAULT, out, cap);
    }
    /* Always ends in IDLE with the triggers stopped: the Pi arms and starts again, so a
     * frame or more passes before START sets MOE again. */
    stop_run(b);
    if (b->faults & KP_FAULT_STROBE_OVERCURRENT) {
        b->hw.clear_break(b->hw.ctx);
        b->has_cleared = 1u;
        b->last_clear_ms = now_ms(b);
    }
    b->faults = 0;
    b->reported = 0;
    b->exposure_missing = 0;
    b->stuck_count = 0;
    memset(b->low_run, 0, sizeof b->low_run);
    memset(b->high_run, 0, sizeof b->high_run);
    b->state = KP_STATE_IDLE;
    return ack(KP_CLEAR_FAULT, KP_OK, out, cap);
}

/* The trip chain's self-test, before the first flash. Returns 0 if arming may go on. */
static int selftest(kb_board_t *b)
{
    if (b->selftest_passed || !b->config[KB_CFG_SELFTEST_ENABLE] || !b->hw.selftest) {
        return 0;
    }
    uint16_t adc = KP_ADC_NONE;
    uint8_t tripped = b->hw.selftest(b->hw.ctx, (uint16_t)b->config[KB_CFG_SELFTEST_DAC],
                                     (uint16_t)b->config[KB_CFG_TRIP_DAC], &adc);
    if (tripped) {
        b->selftest_passed = 1u;
        b->faults &= (uint16_t)~KP_FAULT_SELFTEST_NO_LOAD;
        return 0;
    }
    if (adc == KP_ADC_NONE || adc < b->config[KB_CFG_NO_LOAD_ADC]) {
        b->faults |= KP_FAULT_SELFTEST_NO_LOAD; /* no LEDs: try again at the next ARM */
        return 0;
    }
    latch(b, KP_FAULT_SELFTEST_FAIL, b->frames, now_ms(b));
    return -1;
}

static size_t command(kb_board_t *b, uint8_t kind, const uint8_t *p, size_t len, uint8_t *out,
                      size_t cap)
{
    switch (kind) {
    case KP_PING:
        return kp_encode_pong(KB_FW_MAJOR, KB_FW_MINOR, KB_FW_PATCH, out, cap);
    case KP_GET_STATUS: {
        kp_status_t s;
        kb_status(b, &s);
        return kp_encode_status(&s, out, cap);
    }
    case KP_GET_CONFIG:
        if (p[0] == 0u || p[0] >= KB_CFG_COUNT) {
            return ack(kind, KP_INVALID, out, cap);
        }
        return kp_encode_config(p[0], kb_get_config(b, p[0]), out, cap);
    case KP_STOP:
        stop_run(b);
        if (b->state != KP_STATE_FAULT) {
            b->state = KP_STATE_IDLE;
        }
        return ack(kind, KP_OK, out, cap);
    case KP_CLEAR_FAULT:
        return clear_fault(b, out, cap);
    default:
        break;
    }
    if (kind == KP_SET_TIMING) {
        kp_timing_t t;
        (void)kp_decode_timing(p, len, &t); /* length checked by the caller */
        if (t.mode > KP_MODE_DOUBLE) {
            return ack(kind, KP_INVALID, out, cap); /* not a mode at all */
        }
    }
    if (b->state == KP_STATE_FAULT) {
        return ack(kind, KP_FAULT, out, cap);
    }
    switch (kind) {
    case KP_SET_TIMING: {
        kp_timing_t t;
        (void)kp_decode_timing(p, len, &t);
        if (b->state != KP_STATE_IDLE) {
            return ack(kind, KP_BAD_STATE, out, cap);
        }
        if (!kb_timing_allowed(&t)) {
            b->faults |= KP_FAULT_TIMING_REJECTED; /* a flag, not a latched fault */
            return ack(kind, KP_INVALID, out, cap);
        }
        b->timing = t;
        return ack(kind, KP_OK, out, cap);
    }
    case KP_SET_CONFIG: {
        uint8_t key;
        uint32_t value;
        (void)kp_decode_config(p, len, &key, &value);
        if (b->state != KP_STATE_IDLE) {
            return ack(kind, KP_BAD_STATE, out, cap);
        }
        return ack(kind, kb_set_config(b, key, value), out, cap);
    }
    case KP_ARM: {
        if (b->state != KP_STATE_IDLE) {
            return ack(kind, KP_BAD_STATE, out, cap);
        }
        kb_regs_t r;
        kb_timing_regs(&b->timing, &r);
        if (r.strobe && selftest(b) != 0) {
            return ack(kind, KP_FAULT, out, cap);
        }
        b->hw.arm(b->hw.ctx, &r);
        b->state = KP_STATE_ARMED;
        return ack(kind, KP_OK, out, cap);
    }
    case KP_START:
        if (b->state != KP_STATE_ARMED) {
            return ack(kind, KP_BAD_STATE, out, cap);
        }
        b->frames = 0;
        b->head = b->tail = 0;
        b->flush = 0;
        memset(b->second, 0, sizeof b->second);
        b->second_ms = now_ms(b);
        if (b->hw.start(b->hw.ctx) != 0) {
            /* COMP1 is high with the strobe dark: current where there should be none. */
            latch(b, KP_FAULT_STROBE_OVERCURRENT, 0, now_ms(b));
            return ack(kind, KP_FAULT, out, cap);
        }
        b->running = 1u;
        b->state = KP_STATE_RUNNING;
        return ack(kind, KP_OK, out, cap);
    default:
        return ack(kind, KP_UNKNOWN, out, cap);
    }
}

static size_t payload_size(uint8_t kind)
{
    switch (kind) {
    case KP_PING:
    case KP_GET_STATUS:
    case KP_ARM:
    case KP_START:
    case KP_STOP:
    case KP_CLEAR_FAULT:
        return 0;
    case KP_SET_TIMING:
        return KP_TIMING_PAYLOAD;
    case KP_GET_CONFIG:
        return 1;
    case KP_SET_CONFIG:
        return KP_CONFIG_PAYLOAD;
    default:
        return (size_t)-1; /* not a command this board takes */
    }
}

size_t kb_handle_block(kb_board_t *b, const uint8_t *block, size_t len, uint8_t *out, size_t cap)
{
    uint8_t raw[KP_MAX_PACKET];
    int n = kp_unframe(block, len, raw, sizeof raw);
    if (n < 1) {
        b->bad_packets++;
        return 0;
    }
    uint8_t kind = raw[0];
    size_t want = payload_size(kind);
    if (want == (size_t)-1) {
        return ack(kind, KP_UNKNOWN, out, cap);
    }
    if ((size_t)n - 1u != want) {
        return ack(kind, KP_INVALID, out, cap);
    }
    b->commands++;
    kb_service(b);
    return command(b, kind, raw + 1, (size_t)n - 1u, out, cap);
}

void kb_status(const kb_board_t *b, kp_status_t *s)
{
    memset(s, 0, sizeof *s);
    s->state = b->state;
    /* No 24 V or 5 V sense on this board (2026-12-22). */
    s->temperature_dc = b->temperature_dc;
    s->power_good = b->hw.power_good ? b->hw.power_good(b->hw.ctx) : 0u;
    s->fault_flags = (uint16_t)(b->faults | (b->exposure_missing ? KP_FAULT_EXPOSURE_MISSING : 0u));
    s->frame_counter = b->frames;
}

/* ---------------------------------------------------------------- telemetry */

static uint16_t delay_ticks(uint8_t have, uint32_t ticks)
{
    if (!have) {
        return KP_DELAY_MISSING;
    }
    return ticks >= KP_DELAY_MISSING ? (uint16_t)(KP_DELAY_MISSING - 1u) : (uint16_t)ticks;
}

static void record(kb_board_t *b, uint32_t frame, const kb_captures_t *c)
{
    if (!c->have1 || !c->have2) {
        b->exposure_missing = 1u;
    }
    uint32_t head = b->head;
    if (head - b->tail >= KB_RING) {
        b->telemetry_dropped++;
        return;
    }
    kp_record_t *r = &b->ring[head % KB_RING];
    r->frame_counter = frame;
    r->cam1_delay_ticks = delay_ticks(c->have1, c->ticks1);
    r->cam2_delay_ticks = delay_ticks(c->have2, c->ticks2);
    r->flash1_adc = c->adc[0];
    r->flash2_adc = c->adc[1];
    b->head = head + 1u;
}

void kb_on_trigger(kb_board_t *b, const kb_captures_t *prev)
{
    uint32_t frames = b->frames;
    if (frames > 0u) {
        record(b, frames - 1u, prev);
    }
    b->frames = frames + 1u;
}

void kb_on_stopped(kb_board_t *b, const kb_captures_t *last)
{
    if (b->frames > 0u) {
        record(b, b->frames - 1u, last);
    }
}

static void stats_add(kb_stats_t *s, uint16_t v)
{
    if (s->n == 0u || v < s->min) {
        s->min = v;
    }
    if (s->n == 0u || v > s->max) {
        s->max = v;
    }
    s->n++;
    s->sum += v;
}

/* Each flash's reading against its baseline (main loop, as records are sent). */
static void check_health(kb_board_t *b, const kp_record_t *r)
{
    const uint16_t values[2] = {r->flash1_adc, r->flash2_adc};
    for (unsigned slot = 0; slot < 2; slot++) {
        uint16_t v = values[slot];
        if (v == KP_ADC_NONE) {
            continue;
        }
        stats_add(&b->second[slot], v);
        b->second_frame = r->frame_counter;
        if (b->state != KP_STATE_RUNNING) {
            continue; /* after a trip the strobe is dark on purpose */
        }
        if (b->baseline[slot].n < b->config[KB_CFG_BASELINE_FRAMES]) {
            stats_add(&b->baseline[slot], v);
        }
        uint32_t base = kb_baseline(b, slot);
        if (base == 0u) {
            continue;
        }
        if ((uint32_t)v * 100u < base * b->config[KB_CFG_HEALTH_LOW_PCT]) {
            if (++b->low_run[slot] >= b->config[KB_CFG_HEALTH_FRAMES]) {
                b->faults |= KP_FAULT_HEALTH_LOW;
            }
        } else {
            b->low_run[slot] = 0;
        }
        if ((uint32_t)v * 100u > base * b->config[KB_CFG_HEALTH_HIGH_PCT]) {
            if (++b->high_run[slot] >= b->config[KB_CFG_HEALTH_FRAMES]) {
                b->faults |= KP_FAULT_HEALTH_HIGH;
            }
        } else {
            b->high_run[slot] = 0;
        }
    }
}

size_t kb_poll_telemetry(kb_board_t *b, uint8_t *out, size_t cap)
{
    uint32_t tail = b->tail;
    uint32_t ready = b->head - tail;
    if (ready == 0u || (ready < KB_TELEMETRY_BATCH && !b->flush)) {
        if (ready == 0u) {
            b->flush = 0u;
        }
        return 0;
    }
    uint32_t n = ready < KB_TELEMETRY_BATCH ? ready : KB_TELEMETRY_BATCH;
    kp_record_t batch[KB_TELEMETRY_BATCH];
    for (uint32_t i = 0; i < n; i++) {
        batch[i] = b->ring[(tail + i) % KB_RING];
    }
    size_t w = kp_encode_telemetry(batch, n, out, cap);
    if (w) {
        b->tail = tail + n;
        for (uint32_t i = 0; i < n; i++) {
            check_health(b, &batch[i]);
        }
    }
    return w;
}

size_t kb_poll_summary(kb_board_t *b, uint8_t *out, size_t cap)
{
    uint32_t now = now_ms(b);
    if (!b->running) {
        b->second_ms = now;
        memset(b->second, 0, sizeof b->second);
        return 0;
    }
    if (now - b->second_ms < KB_SUMMARY_MS) {
        return 0;
    }
    kp_summary_t s;
    memset(&s, 0, sizeof s);
    s.frame_counter = b->second_frame;
    for (unsigned slot = 0; slot < 2; slot++) {
        const kb_stats_t *st = &b->second[slot];
        s.count[slot] = st->n > 0xFFFFu ? 0xFFFFu : (uint16_t)st->n;
        if (st->n == 0u) {
            s.mean[slot] = s.min[slot] = s.max[slot] = KP_ADC_NONE;
        } else {
            s.mean[slot] = (uint16_t)((st->sum + st->n / 2u) / st->n);
            s.min[slot] = st->min;
            s.max[slot] = st->max;
        }
    }
    size_t w = kp_encode_summary(&s, out, cap);
    if (w) {
        b->second_ms = now;
        memset(b->second, 0, sizeof b->second);
    }
    return w;
}

size_t kb_poll_event(kb_board_t *b, uint8_t *out, size_t cap)
{
    uint16_t fresh = (uint16_t)(b->faults & KB_EVENT_FLAGS & ~b->reported);
    if (!fresh) {
        return 0;
    }
    /* A latched fault carries when it latched; a warning, now. */
    uint8_t latched = (fresh & KP_FAULT_LATCHING) != 0u;
    uint32_t frame = latched ? b->config[KB_CFG_FAULT_FRAME] : b->frames;
    uint32_t ms = latched ? b->config[KB_CFG_FAULT_MS] : now_ms(b);
    size_t w = kp_encode_fault_event(b->state, b->faults, frame, ms, out, cap);
    if (w) {
        b->reported |= fresh;
    }
    return w;
}
