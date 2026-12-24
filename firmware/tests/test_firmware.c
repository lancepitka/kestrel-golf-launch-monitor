/*
 * Host tests of the firmware's portable code (App/kestrel_proto.c, App/kestrel_board.c):
 * the golden packets and config table, the safety limits, the timer register values,
 * the command state machine (which must behave as the simulated board does,
 * sim/src/kestrel/sim/controller.py), and the strobe protection: the overcurrent trip
 * and its clear rules, stuck-on detection, the self-test and the current health checks.
 * Run with `make -C firmware/tests`.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kestrel_board.h"
#include "kestrel_proto.h"

static int failures;
static int checks;
static int vectors_checked;

#define CHECK_MSG(cond, msg)                                                       \
    do {                                                                           \
        checks++;                                                                  \
        if (!(cond)) {                                                             \
            failures++;                                                            \
            printf("FAIL %s:%d: %s (%s)\n", __FILE__, __LINE__, #cond, msg);       \
        }                                                                          \
    } while (0)
#define CHECK(cond) CHECK_MSG(cond, "")

/* Split a wire packet at its delimiter and undo COBS and the CRC. */
static int vector_decode(const uint8_t *wire, size_t len, uint8_t *raw)
{
    kp_splitter_t s;
    kp_splitter_init(&s);
    size_t block = 0;
    for (size_t i = 0; i < len; i++) {
        size_t n = kp_splitter_feed(&s, wire[i]);
        if (n) {
            block = n;
        }
    }
    if (!block) {
        return -1;
    }
    return kp_unframe(s.buf, block, raw, KP_MAX_PACKET);
}

#include "vectors.inc"

static uint16_t get16(const uint8_t *p)
{
    return (uint16_t)(p[0] | p[1] << 8);
}

static uint32_t get32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

/* ---------------------------------------------------------------- codec */

static void test_crc_and_cobs(void)
{
    CHECK(kp_crc16((const uint8_t *)"123456789", 9) == 0x29B1);
    CHECK(kp_crc16(NULL, 0) == 0xFFFF);

    /* The examples from the COBS paper, as in protocol/tests/test_controller.py. */
    static const struct {
        const char *plain, *encoded;
    } cases[] = {
        {"00", "0101"},         {"0000", "010101"},         {"001100", "01021101"},
        {"11220033", "0311220233"}, {"11223344", "0511223344"}, {"11000000", "0211010101"},
    };
    for (size_t c = 0; c < sizeof cases / sizeof cases[0]; c++) {
        uint8_t plain[8], enc[16], dec[16];
        size_t pn = strlen(cases[c].plain) / 2, en = strlen(cases[c].encoded) / 2;
        for (size_t i = 0; i < pn; i++) {
            sscanf(cases[c].plain + 2 * i, "%2hhx", &plain[i]);
        }
        uint8_t want[16];
        for (size_t i = 0; i < en; i++) {
            sscanf(cases[c].encoded + 2 * i, "%2hhx", &want[i]);
        }
        size_t got = kp_cobs_encode(plain, pn, enc);
        CHECK_MSG(got == en && memcmp(enc, want, en) == 0, cases[c].plain);
        CHECK(kp_cobs_decode(want, en, dec, sizeof dec) == (int)pn && memcmp(dec, plain, pn) == 0);
    }

    /* Round trips of every length a packet can have, and beyond. */
    static uint8_t in[600], enc[620], dec[600];
    for (size_t len = 0; len <= 600; len++) {
        for (size_t i = 0; i < len; i++) {
            in[i] = (uint8_t)((i * 7u + len) % 3u == 0 ? 0 : 1u + (i % 255u));
        }
        size_t n = kp_cobs_encode(in, len, enc);
        CHECK(n <= len + len / 254u + 1u);
        CHECK(memchr(enc, 0, n) == NULL);
        CHECK(kp_cobs_decode(enc, n, dec, sizeof dec) == (int)len && memcmp(in, dec, len) == 0);
    }
    uint8_t zero_inside[] = {0x02, 0x11, 0x00, 0x01};
    CHECK(kp_cobs_decode(zero_inside, sizeof zero_inside, dec, sizeof dec) == -1);
    uint8_t truncated[] = {0x05, 0x11, 0x22};
    CHECK(kp_cobs_decode(truncated, sizeof truncated, dec, sizeof dec) == -1);
}

static void test_splitter_drops_an_overlong_block(void)
{
    kp_splitter_t s;
    kp_splitter_init(&s);
    for (int i = 0; i < 400; i++) {
        CHECK(kp_splitter_feed(&s, 0x55) == 0);
    }
    CHECK(kp_splitter_feed(&s, 0) == 0 && s.dropped == 1);
    CHECK(kp_splitter_feed(&s, 0x01) == 0 && kp_splitter_feed(&s, 0) == 1); /* recovers */
    CHECK(kp_splitter_feed(&s, 0) == 0);                                    /* empty block */
}

static void test_a_full_telemetry_packet_fits(void)
{
    kp_record_t rec[KP_MAX_TELEMETRY_RECORDS];
    memset(rec, 0xAB, sizeof rec);
    uint8_t out[KP_MAX_WIRE];
    CHECK(kp_encode_telemetry(rec, KP_MAX_TELEMETRY_RECORDS, out, sizeof out) > 0);
    CHECK(kp_encode_telemetry(rec, KP_MAX_TELEMETRY_RECORDS + 1u, out, sizeof out) == 0);
}

/* ---------------------------------------------------------------- limits and registers */

static kp_timing_t timing(uint32_t period, uint16_t f1, uint16_t f2, uint16_t w, uint8_t mode)
{
    kp_timing_t t = {period, f1, f2, w, mode};
    return t;
}

static void test_limits(void)
{
    kp_timing_t t;
    CHECK(kb_timing_allowed((t = timing(2050, 20, 1220, 20, KP_MODE_DOUBLE), &t)));
    CHECK(kb_timing_allowed((t = timing(2050, 20, 0, 20, KP_MODE_SINGLE), &t)));
    CHECK(kb_timing_allowed((t = timing(20000, 20, 0, 20, KP_MODE_SINGLE), &t))); /* setup mode */
    CHECK(kb_timing_allowed((t = timing(2050, 0, 0, 0, KP_MODE_OFF), &t)));
    CHECK(kb_timing_allowed((t = timing(2050, 20, 1220, 50, KP_MODE_DOUBLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2050, 20, 1220, 51, KP_MODE_DOUBLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2050, 20, 1220, 0, KP_MODE_DOUBLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2049, 20, 1220, 20, KP_MODE_DOUBLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2049, 0, 0, 0, KP_MODE_OFF), &t)));
    CHECK(kb_timing_allowed((t = timing(65535, 20, 0, 20, KP_MODE_SINGLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(65536, 20, 0, 20, KP_MODE_SINGLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2050, 19, 1220, 20, KP_MODE_DOUBLE), &t)));
    CHECK(kb_timing_allowed((t = timing(2050, 20, 1280, 20, KP_MODE_DOUBLE), &t)));  /* ends 1300 */
    CHECK(!kb_timing_allowed((t = timing(2050, 20, 1281, 20, KP_MODE_DOUBLE), &t)));
    CHECK(kb_timing_allowed((t = timing(2050, 1280, 0, 20, KP_MODE_SINGLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2050, 1281, 0, 20, KP_MODE_SINGLE), &t)));
    /* The second flash must come after TIM8's first cycle has ended. */
    CHECK(!kb_timing_allowed((t = timing(2050, 20, 60, 20, KP_MODE_DOUBLE), &t)));
    CHECK(kb_timing_allowed((t = timing(2050, 20, 61, 20, KP_MODE_DOUBLE), &t)));
    CHECK(!kb_timing_allowed((t = timing(2050, 20, 1220, 20, 3), &t)));
}

/* Where each flash starts and ends, in 0.1 us from the trigger, from the registers. */
static void check_flashes(const kp_timing_t *t)
{
    kb_regs_t r;
    kb_timing_regs(t, &r);
    CHECK(r.strobe == (t->mode != KP_MODE_OFF));
    if (!r.strobe) {
        return;
    }
    CHECK(r.tim8_ccr1 < r.tim8_ccr2 && r.tim8_ccr2 <= r.tim8_arr);
    CHECK(r.tim8_rcr == (t->mode == KP_MODE_DOUBLE ? 1u : 0u));
    /* The current is read mid-flash, in every TIM8 cycle, so once per flash. */
    CHECK(r.tim8_ccr4 == (r.tim8_ccr1 + r.tim8_ccr2) / 2u);
    CHECK(r.tim8_ccr4 > r.tim8_ccr1 && r.tim8_ccr4 < r.tim8_ccr2);
    uint32_t cycle = (uint32_t)r.tim8_arr + 1u;
    for (uint32_t k = 0; k <= r.tim8_rcr; k++) {
        uint32_t start = k * cycle + r.tim8_ccr1, end = k * cycle + r.tim8_ccr2;
        uint32_t want = (k == 0 ? t->flash1_us : t->flash2_us) * 10u;
        CHECK(start == want && end - start == t->width_us * 10u);
        CHECK(end <= KB_MAX_FLASH_END_US * 10u && start >= KB_MIN_FLASH_US * 10u);
    }
}

static void test_registers(void)
{
    kb_regs_t r;
    kp_timing_t t = timing(2050, 20, 1220, 20, KP_MODE_DOUBLE);
    kb_timing_regs(&t, &r);
    CHECK(r.tim1_psc == 16 && r.tim1_arr == 20499 && r.tim1_ccr == 100);
    CHECK(r.tim8_ccr1 == 200 && r.tim8_ccr2 == 400 && r.tim8_arr == 11999 && r.tim8_rcr == 1);
    CHECK(r.tim8_ccr4 == 300);
    CHECK(r.tim1_arr >= 20490); /* never below the cameras' minimum at 480 rows */
    CHECK(r.tim8_arr + 1u + r.tim8_ccr2 < 13000u); /* the second flash ends inside the exposure */

    t = timing(20000, 20, 0, 20, KP_MODE_SINGLE);
    kb_timing_regs(&t, &r);
    CHECK(r.tim1_psc == 169 && r.tim1_arr == 19999 && r.tim1_ccr == 10);
    t = timing(6553, 20, 0, 20, KP_MODE_SINGLE);
    kb_timing_regs(&t, &r);
    CHECK(r.tim1_psc == 16 && r.tim1_arr == 65529);
    t = timing(6554, 20, 0, 20, KP_MODE_SINGLE);
    kb_timing_regs(&t, &r);
    CHECK(r.tim1_psc == 169 && r.tim1_arr == 6553);

    /* Every allowed timing on a grid puts its flashes exactly where it was asked to. */
    int allowed = 0;
    for (uint32_t period = 2040; period <= 2100; period += 10) {
        for (uint16_t f1 = 0; f1 <= 100; f1 += 5) {
            for (uint16_t f2 = 0; f2 <= 1320; f2 += 20) {
                for (uint16_t w = 0; w <= 60; w += 5) {
                    for (uint8_t mode = 0; mode <= 2; mode++) {
                        t = timing(period, f1, f2, w, mode);
                        if (kb_timing_allowed(&t)) {
                            allowed++;
                            check_flashes(&t);
                        }
                    }
                }
            }
        }
    }
    CHECK(allowed > 1000);
}

/* ---------------------------------------------------------------- a board on fake hardware */

typedef struct {
    int arms, starts, stops, clears, selftests;
    kb_regs_t regs;
    kb_board_t *board;
    kb_captures_t last;
    uint8_t comp;            /* COMP1's output */
    uint16_t dac;            /* DAC3's value */
    uint8_t selftest_trips;  /* what the test flash does */
    uint16_t selftest_adc;
    uint16_t selftest_dac_seen;
    uint32_t ms;
} fake_hw_t;

static void fake_arm(void *ctx, const kb_regs_t *r)
{
    fake_hw_t *f = ctx;
    f->arms++;
    f->regs = *r;
}

static int fake_start(void *ctx)
{
    fake_hw_t *f = ctx;
    if (f->regs.strobe && f->comp) {
        return -1;
    }
    f->starts++;
    return 0;
}

static void fake_stop(void *ctx)
{
    fake_hw_t *f = ctx;
    f->stops++;
    kb_on_stopped(f->board, &f->last);
}

static uint8_t fake_power_good(void *ctx)
{
    (void)ctx;
    return 1;
}

static uint8_t fake_comp_high(void *ctx)
{
    return ((fake_hw_t *)ctx)->comp;
}

static void fake_set_trip_dac(void *ctx, uint16_t counts)
{
    ((fake_hw_t *)ctx)->dac = counts;
}

static void fake_clear_break(void *ctx)
{
    ((fake_hw_t *)ctx)->clears++;
}

static uint8_t fake_selftest(void *ctx, uint16_t test_dac, uint16_t trip_dac, uint16_t *adc)
{
    fake_hw_t *f = ctx;
    f->selftests++;
    f->selftest_dac_seen = test_dac;
    f->dac = trip_dac;
    *adc = f->selftest_adc;
    return f->selftest_trips;
}

static uint32_t fake_now_ms(void *ctx)
{
    return ((fake_hw_t *)ctx)->ms;
}

static kb_board_t board;
static fake_hw_t fake;

static void new_board(void)
{
    memset(&fake, 0, sizeof fake);
    fake.board = &board;
    fake.selftest_trips = 1;
    fake.selftest_adc = 40;
    fake.ms = 5000;
    kb_hw_t hw = {fake_arm,       fake_start,        fake_stop,     fake_power_good,
                  fake_comp_high, fake_set_trip_dac, fake_clear_break, fake_selftest,
                  fake_now_ms,    &fake};
    kb_init(&board, &hw);
}

/* Send one command packet; return the reply's type | payload in `reply`, its length. */
static int send(uint8_t type, const uint8_t *payload, size_t len, uint8_t *reply)
{
    uint8_t wire[KP_MAX_WIRE], out[KP_MAX_WIRE];
    size_t n = kp_frame(type, payload, len, wire, sizeof wire);
    size_t r = kb_handle_block(&board, wire, n - 1u, out, sizeof out); /* without the 0x00 */
    if (!r) {
        return 0;
    }
    return vector_decode(out, r, reply);
}

static int ack_of(uint8_t type, const uint8_t *payload, size_t len)
{
    uint8_t reply[KP_MAX_PACKET];
    int n = send(type, payload, len, reply);
    if (n != 3 || reply[0] != KP_ACK || reply[1] != type) {
        return -1;
    }
    return reply[2];
}

static int set_timing(kp_timing_t t)
{
    uint8_t wire[KP_MAX_WIRE], raw[KP_MAX_PACKET];
    size_t n = kp_encode_timing(&t, wire, sizeof wire);
    int r = vector_decode(wire, n, raw);
    return ack_of(KP_SET_TIMING, raw + 1, (size_t)r - 1u);
}

static int set_config(uint8_t key, uint32_t value)
{
    uint8_t p[KP_CONFIG_PAYLOAD] = {key, (uint8_t)value, (uint8_t)(value >> 8),
                                    (uint8_t)(value >> 16), (uint8_t)(value >> 24)};
    return ack_of(KP_SET_CONFIG, p, sizeof p);
}

/* GET_CONFIG's value, or -1 if it was refused. */
static long long get_config(uint8_t key)
{
    uint8_t reply[KP_MAX_PACKET];
    int n = send(KP_GET_CONFIG, &key, 1, reply);
    if (n != 6 || reply[0] != KP_CONFIG || reply[1] != key) {
        return -1;
    }
    return get32(reply + 2);
}

static kp_status_t status(void)
{
    uint8_t reply[KP_MAX_PACKET];
    kp_status_t s;
    memset(&s, 0, sizeof s);
    int n = send(KP_GET_STATUS, NULL, 0, reply);
    CHECK(n == 1 + (int)KP_STATUS_PAYLOAD && reply[0] == KP_STATUS);
    kp_decode_status(reply + 1, (size_t)n - 1u, &s);
    return s;
}

static void start_double(void)
{
    CHECK(set_timing(timing(2050, 20, 1220, 20, KP_MODE_DOUBLE)) == KP_OK);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK && ack_of(KP_START, NULL, 0) == KP_OK);
}

/* Triggers with these readings: each call's readings are the frame before's. */
static void frames_adc(int count, uint8_t have1, uint8_t have2, uint16_t adc1, uint16_t adc2)
{
    kb_captures_t c = {have1, have2, 2185u, 2702u, {adc1, adc2}};
    for (int i = 0; i < count; i++) {
        kb_on_trigger(&board, &c);
    }
    fake.last = c;
}

static void frames(int count, uint8_t have1, uint8_t have2)
{
    frames_adc(count, have1, have2, 323, 319);
}

/* Telemetry packets due now, as records. Returns how many records. */
static int drain(kp_record_t *records, int max, int *packets)
{
    uint8_t out[KP_MAX_WIRE], raw[KP_MAX_PACKET];
    int got = 0;
    *packets = 0;
    size_t n;
    while ((n = kb_poll_telemetry(&board, out, sizeof out)) != 0) {
        int r = vector_decode(out, n, raw);
        CHECK(r >= 2 && raw[0] == KP_TELEMETRY && r == 2 + raw[1] * (int)KP_RECORD_SIZE);
        (*packets)++;
        for (int i = 0; i < raw[1] && got < max; i++) {
            const uint8_t *q = raw + 2 + (size_t)i * KP_RECORD_SIZE;
            records[got].frame_counter = get32(q);
            records[got].cam1_delay_ticks = get16(q + 4);
            records[got].cam2_delay_ticks = get16(q + 6);
            records[got].flash1_adc = get16(q + 8);
            records[got].flash2_adc = get16(q + 10);
            got++;
        }
    }
    return got;
}

/* Everything recorded so far, partial batches too (as after a stop). */
static void drain_all(void)
{
    kp_record_t rec[KB_RING];
    int packets;
    board.flush = 1u;
    drain(rec, (int)KB_RING, &packets);
}

/* Many frames, drained as they go so the ring never fills. */
static void run(int count, uint16_t adc1, uint16_t adc2)
{
    while (count > 0) {
        int n = count < 32 ? count : 32;
        frames_adc(n, 1, 1, adc1, adc2);
        drain_all();
        count -= n;
    }
}

/* The next FAULT_EVENT, if one is due: returns 1 and fills the fields. */
static int event(uint8_t *state, uint16_t *faults, uint32_t *frame, uint32_t *ms)
{
    uint8_t out[KP_MAX_WIRE], raw[KP_MAX_PACKET];
    size_t n = kb_poll_event(&board, out, sizeof out);
    if (!n) {
        return 0;
    }
    int r = vector_decode(out, n, raw);
    CHECK(r == 12 && raw[0] == KP_FAULT_EVENT);
    *state = raw[1];
    *faults = get16(raw + 2);
    *frame = get32(raw + 4);
    *ms = get32(raw + 8);
    return 1;
}

/* ---------------------------------------------------------------- state machine */

static void test_ping_and_status(void)
{
    new_board();
    uint8_t reply[KP_MAX_PACKET];
    int n = send(KP_PING, NULL, 0, reply);
    CHECK(n == 5 && reply[0] == KP_PONG && reply[1] == KP_PROTOCOL_VERSION);
    CHECK(reply[2] == KB_FW_MAJOR && reply[3] == KB_FW_MINOR && reply[4] == KB_FW_PATCH);
    kp_status_t s = status();
    CHECK(s.state == KP_STATE_IDLE && s.fault_flags == 0 && s.frame_counter == 0);
    CHECK(s.power_good == 1 && s.vin_mv == 0 && s.v5_mv == 0);
    CHECK(fake.dac == 465); /* the trip level is set at power-up */
}

static void test_a_run(void)
{
    new_board();
    CHECK(set_timing(timing(2050, 20, 1220, 20, KP_MODE_DOUBLE)) == KP_OK);
    CHECK(ack_of(KP_START, NULL, 0) == KP_BAD_STATE); /* not armed */
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK && fake.arms == 1);
    CHECK(fake.regs.tim8_arr == 11999 && fake.regs.tim1_arr == 20499 && fake.regs.tim8_ccr4 == 300);
    CHECK(set_timing(timing(2050, 20, 0, 20, KP_MODE_SINGLE)) == KP_BAD_STATE);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_BAD_STATE);
    CHECK(ack_of(KP_START, NULL, 0) == KP_OK && fake.starts == 1);
    CHECK(status().state == KP_STATE_RUNNING);

    /* Frame 0's record is made when frame 1's trigger fires. */
    frames(20, 1, 1);
    CHECK(status().frame_counter == 20);
    kp_record_t rec[64];
    int packets;
    int got = drain(rec, 64, &packets);
    CHECK(got == 16 && packets == 2); /* batches of 8; frame 19 is still open */
    for (int i = 0; i < got; i++) {
        CHECK(rec[i].frame_counter == (uint32_t)i && rec[i].cam1_delay_ticks == 2185u);
        CHECK(rec[i].cam2_delay_ticks == 2702u);
        CHECK(rec[i].flash1_adc == 323u && rec[i].flash2_adc == 319u);
    }
    /* The captures given at a trigger are the frame before's: camera 2 misses 19 to 21. */
    frames(2, 1, 0);
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK && fake.stops == 1);
    got = drain(rec, 64, &packets);
    CHECK(got == 6 && packets == 1); /* what was left: frames 16 to 21 */
    CHECK(rec[0].frame_counter == 16 && rec[5].frame_counter == 21);
    CHECK(rec[3].cam2_delay_ticks == KP_DELAY_MISSING && rec[5].cam2_delay_ticks == KP_DELAY_MISSING);
    CHECK(rec[2].cam2_delay_ticks == 2702u && rec[3].cam1_delay_ticks == 2185u);
    kp_status_t s = status();
    CHECK(s.state == KP_STATE_IDLE && (s.fault_flags & KP_FAULT_EXPOSURE_MISSING));
    CHECK(s.frame_counter == 22);

    /* START again counts from 0. */
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK && ack_of(KP_START, NULL, 0) == KP_OK);
    CHECK(status().frame_counter == 0);
    frames(9, 1, 1);
    got = drain(rec, 64, &packets);
    CHECK(got == 8 && rec[0].frame_counter == 0);
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK && ack_of(KP_STOP, NULL, 0) == KP_OK);
    CHECK(fake.stops == 2); /* a second STOP is answered but stops nothing */
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK && status().fault_flags == 0);
    CHECK(fake.selftests == 1); /* the trip chain is tested once, before the first flash */
}

static void test_a_long_delay_and_a_full_ring(void)
{
    new_board();
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK && ack_of(KP_START, NULL, 0) == KP_OK);
    kb_captures_t c = {1, 1, 100000u, 0u, {KP_ADC_NONE, KP_ADC_NONE}};
    kb_on_trigger(&board, &c);
    kb_on_trigger(&board, &c);
    for (int i = 0; i < 100; i++) { /* the main loop is not draining */
        kb_on_trigger(&board, &c);
    }
    CHECK(board.telemetry_dropped == 101u - KB_RING);
    kp_record_t rec[80];
    int packets;
    CHECK(drain(rec, 80, &packets) == (int)KB_RING);
    CHECK(rec[0].cam1_delay_ticks == KP_DELAY_MISSING - 1u); /* clamped, not "missing" */
    CHECK(rec[0].flash1_adc == KP_ADC_NONE && rec[0].flash2_adc == KP_ADC_NONE);
    CHECK(fake.selftests == 0); /* mode OFF: no strobe, no self-test */
}

static void test_refused_timings(void)
{
    new_board();
    CHECK(set_timing(timing(2050, 20, 1220, 20, KP_MODE_DOUBLE)) == KP_OK);
    CHECK(set_timing(timing(2050, 20, 1220, 51, KP_MODE_DOUBLE)) == KP_INVALID);
    CHECK(status().fault_flags == KP_FAULT_TIMING_REJECTED); /* a flag, not FAULT */
    CHECK(status().state == KP_STATE_IDLE);
    CHECK(board.timing.width_us == 20 && board.timing.mode == KP_MODE_DOUBLE); /* kept */
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK && status().fault_flags == 0);
    /* Not a mode at all: refused like a malformed message, without the flag. */
    CHECK(set_timing(timing(2050, 20, 1220, 20, 7)) == KP_INVALID);
    CHECK(status().fault_flags == 0);
}

static void test_bad_packets(void)
{
    new_board();
    uint8_t reply[KP_MAX_PACKET];
    CHECK(ack_of(0x07, NULL, 0) == KP_UNKNOWN); /* LASER, gone in protocol 2 */
    CHECK(ack_of(0x42, NULL, 0) == KP_UNKNOWN);
    CHECK(ack_of(KP_PONG, NULL, 0) == KP_UNKNOWN); /* a device -> host type */
    const uint8_t extra[] = {1};
    CHECK(ack_of(KP_ARM, extra, 1) == KP_INVALID);
    CHECK(ack_of(KP_SET_TIMING, extra, 1) == KP_INVALID);
    CHECK(ack_of(KP_SET_CONFIG, extra, 1) == KP_INVALID);
    CHECK(ack_of(KP_GET_CONFIG, NULL, 0) == KP_INVALID);

    uint8_t wire[KP_MAX_WIRE], out[KP_MAX_WIRE];
    size_t n = kp_frame(KP_PING, NULL, 0, wire, sizeof wire);
    wire[1] ^= 0x40; /* damage the type byte: the CRC no longer matches */
    CHECK(kb_handle_block(&board, wire, n - 1u, out, sizeof out) == 0);
    const uint8_t junk[] = {0x09, 0x01};
    CHECK(kb_handle_block(&board, junk, sizeof junk, out, sizeof out) == 0);
    CHECK(board.bad_packets == 2);
    CHECK(send(KP_PING, NULL, 0, reply) == 5); /* still answering */
}

/* ---------------------------------------------------------------- strobe protection */

static void test_an_overcurrent_trip(void)
{
    new_board();
    start_double();
    frames(30, 1, 1);
    fake.ms = 9000;
    fake.comp = 1;
    kb_on_break(&board); /* from the break interrupt: the hardware has the strobe off */
    kp_status_t s = status();
    CHECK(s.state == KP_STATE_FAULT && (s.fault_flags & KP_FAULT_STROBE_OVERCURRENT));
    CHECK(fake.stops == 0); /* the cameras keep their triggers; only the strobe is dark */
    CHECK(get_config(KB_CFG_FAULT_FRAME) == 30 && get_config(KB_CFG_FAULT_MS) == 9000);

    uint8_t state;
    uint16_t faults;
    uint32_t frame, ms;
    CHECK(event(&state, &faults, &frame, &ms) == 1);
    CHECK(state == KP_STATE_FAULT && (faults & KP_FAULT_STROBE_OVERCURRENT));
    CHECK(frame == 30 && ms == 9000);
    CHECK(event(&state, &faults, &frame, &ms) == 0); /* once */

    /* Telemetry carries on, and a dark strobe does not count against its health. */
    frames_adc(40, 1, 1, 0, 0);
    drain_all();
    CHECK((status().fault_flags & KP_FAULT_HEALTH_LOW) == 0);

    CHECK(ack_of(KP_ARM, NULL, 0) == KP_FAULT);
    CHECK(set_timing(timing(2050, 20, 1220, 20, KP_MODE_DOUBLE)) == KP_FAULT);
    CHECK(set_config(KB_CFG_TRIP_DAC, 500) == KP_FAULT);
    CHECK(get_config(KB_CFG_TRIP_DAC) == 465); /* reading is always allowed */

    /* Cleared only once COMP1 is low again. */
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_FAULT);
    CHECK(status().state == KP_STATE_FAULT && fake.clears == 0);
    fake.comp = 0;
    fake.ms = 12000;
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK);
    s = status();
    CHECK(s.state == KP_STATE_IDLE && s.fault_flags == 0);
    CHECK(fake.clears == 1 && fake.stops == 1);

    /* Tripping again within 10 s of the clear locks out clearing until a reset. */
    start_double();
    fake.ms = 21000;
    fake.comp = 1;
    kb_on_break(&board);
    fake.comp = 0;
    s = status();
    CHECK(s.state == KP_STATE_FAULT && (s.fault_flags & KP_FAULT_CLEAR_LOCKED));
    CHECK(event(&state, &faults, &frame, &ms) == 1 && (faults & KP_FAULT_CLEAR_LOCKED));
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_FAULT);
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK && status().state == KP_STATE_FAULT);
}

static void test_a_trip_long_after_a_clear_is_not_locked(void)
{
    new_board();
    start_double();
    fake.ms = 1000;
    kb_on_break(&board);
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK);
    start_double();
    fake.ms = 1000 + 10000; /* exactly the window: no longer "soon" */
    kb_on_break(&board);
    CHECK((status().fault_flags & KP_FAULT_CLEAR_LOCKED) == 0);
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK);
    /* A window of 0 never locks. */
    CHECK(set_config(KB_CFG_RETRIP_WINDOW_S, 0) == KP_OK);
    start_double();
    kb_on_break(&board);
    CHECK((status().fault_flags & KP_FAULT_CLEAR_LOCKED) == 0);
}

static void test_start_is_refused_while_comp1_is_high(void)
{
    new_board();
    CHECK(set_timing(timing(2050, 20, 1220, 20, KP_MODE_DOUBLE)) == KP_OK);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK);
    fake.comp = 1;
    CHECK(ack_of(KP_START, NULL, 0) == KP_FAULT);
    kp_status_t s = status();
    CHECK(s.state == KP_STATE_FAULT && (s.fault_flags & KP_FAULT_STROBE_OVERCURRENT));
    CHECK(fake.starts == 0);
}

static void test_a_stuck_strobe(void)
{
    new_board();
    start_double();
    frames(5, 1, 1);
    kb_on_dark_sample(&board, 2);
    kb_on_dark_sample(&board, 40);
    kb_on_dark_sample(&board, 40);
    kb_on_dark_sample(&board, 3); /* a reading on a flash, then dark again: nothing */
    kb_on_dark_sample(&board, 40);
    kb_on_dark_sample(&board, 40);
    CHECK(status().state == KP_STATE_RUNNING && fake.stops == 0);
    kb_on_dark_sample(&board, 40); /* the third in a row */
    kp_status_t s = status();
    CHECK(s.state == KP_STATE_FAULT && (s.fault_flags & KP_FAULT_STROBE_STUCK_ON));
    CHECK(fake.stops == 1); /* triggers and strobe stopped */
    CHECK(get_config(KB_CFG_FAULT_FRAME) == 5);
    uint8_t state;
    uint16_t faults;
    uint32_t frame, ms;
    CHECK(event(&state, &faults, &frame, &ms) == 1 && (faults & KP_FAULT_STROBE_STUCK_ON));

    /* Cleared only once the current reads 0 again. */
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_FAULT);
    kb_on_dark_sample(&board, 1);
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK && status().state == KP_STATE_IDLE);
    CHECK(fake.clears == 0); /* not a break */

    /* Idle with no run: still latched, nothing to stop. */
    for (int i = 0; i < 3; i++) {
        kb_on_dark_sample(&board, 31);
    }
    CHECK(status().state == KP_STATE_FAULT && fake.stops == 1);
}

static void test_the_self_test(void)
{
    /* It trips: armed, and never tested again. */
    new_board();
    start_double();
    CHECK(fake.selftests == 1 && fake.selftest_dac_seen == 62 && fake.dac == 465);
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK);
    start_double();
    CHECK(fake.selftests == 1);

    /* No current: no LEDs. A warning; arming goes on and the test is tried again. */
    new_board();
    fake.selftest_trips = 0;
    fake.selftest_adc = 3;
    start_double();
    kp_status_t s = status();
    CHECK(s.state == KP_STATE_RUNNING && s.fault_flags == KP_FAULT_SELFTEST_NO_LOAD);
    uint8_t state;
    uint16_t faults;
    uint32_t frame, ms;
    CHECK(event(&state, &faults, &frame, &ms) == 1 && faults == KP_FAULT_SELFTEST_NO_LOAD);
    CHECK(state == KP_STATE_RUNNING);
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK);
    fake.selftest_trips = 1;
    start_double();
    CHECK(fake.selftests == 2 && (status().fault_flags & KP_FAULT_SELFTEST_NO_LOAD) == 0);

    /* Current flowed and nothing tripped: the chain is broken. No flashing. */
    new_board();
    fake.selftest_trips = 0;
    fake.selftest_adc = 300;
    CHECK(set_timing(timing(2050, 20, 1220, 20, KP_MODE_DOUBLE)) == KP_OK);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_FAULT && fake.arms == 0);
    s = status();
    CHECK(s.state == KP_STATE_FAULT && (s.fault_flags & KP_FAULT_SELFTEST_FAIL));
    CHECK(ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_FAULT && fake.selftests == 2); /* tested again */

    /* Switched off by config. */
    new_board();
    CHECK(set_config(KB_CFG_SELFTEST_ENABLE, 0) == KP_OK);
    start_double();
    CHECK(fake.selftests == 0);
}

static void test_flash_current_health(void)
{
    new_board();
    start_double();
    CHECK(get_config(KB_CFG_BASELINE1_ADC) == 0); /* not learnt yet */
    /* The baseline: the first 200 frames after power-up. */
    run(201, 320, 300);
    CHECK(get_config(KB_CFG_BASELINE1_ADC) == 320 && get_config(KB_CFG_BASELINE2_ADC) == 300);
    CHECK(status().fault_flags == 0);

    /* One string open: 270 of 320 is 84 %, under 85 %. Nine frames are not enough. */
    frames_adc(9, 1, 1, 270, 300);
    drain_all();
    CHECK(status().fault_flags == 0);
    frames_adc(1, 1, 1, 320, 300); /* back in range: the count starts again */
    frames_adc(9, 1, 1, 270, 300);
    drain_all();
    CHECK(status().fault_flags == 0);
    frames_adc(2, 1, 1, 270, 300);
    drain_all();
    CHECK(status().fault_flags == KP_FAULT_HEALTH_LOW && status().state == KP_STATE_RUNNING);
    uint8_t state;
    uint16_t faults;
    uint32_t frame, ms;
    CHECK(event(&state, &faults, &frame, &ms) == 1 && faults == KP_FAULT_HEALTH_LOW);
    CHECK(state == KP_STATE_RUNNING && frame == board.frames); /* a warning: now */

    /* Over 115 %: 346 of 300 on the second flash. */
    frames_adc(12, 1, 1, 320, 346);
    drain_all();
    CHECK(status().fault_flags & KP_FAULT_HEALTH_HIGH);

    /* A stored nominal overrides the learnt baseline. */
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK && ack_of(KP_CLEAR_FAULT, NULL, 0) == KP_OK);
    CHECK(set_config(KB_CFG_NOMINAL_ADC, 400) == KP_OK);
    CHECK(get_config(KB_CFG_BASELINE1_ADC) == 400 && get_config(KB_CFG_BASELINE2_ADC) == 400);
    start_double();
    frames_adc(12, 1, 1, 320, 330);
    drain_all();
    CHECK(status().fault_flags == KP_FAULT_HEALTH_LOW); /* 80 %, both flashes */

    /* One flash a frame: the second reading is absent and never counts. */
    new_board();
    CHECK(set_timing(timing(2050, 20, 0, 20, KP_MODE_SINGLE)) == KP_OK);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK && ack_of(KP_START, NULL, 0) == KP_OK);
    run(260, 323, KP_ADC_NONE);
    CHECK(get_config(KB_CFG_BASELINE1_ADC) == 323 && get_config(KB_CFG_BASELINE2_ADC) == 0);
    CHECK(status().fault_flags == 0);
}

static int summary(kp_summary_t *s)
{
    uint8_t out[KP_MAX_WIRE], raw[KP_MAX_PACKET];
    size_t n = kb_poll_summary(&board, out, sizeof out);
    if (!n) {
        return 0;
    }
    int r = vector_decode(out, n, raw);
    CHECK(r == 21 && raw[0] == KP_STROBE_SUMMARY);
    s->frame_counter = get32(raw + 1);
    for (int i = 0; i < 2; i++) {
        const uint8_t *q = raw + 5 + i * 8;
        s->count[i] = get16(q);
        s->mean[i] = get16(q + 2);
        s->min[i] = get16(q + 4);
        s->max[i] = get16(q + 6);
    }
    return 1;
}

static void test_the_strobe_summary(void)
{
    new_board();
    kp_summary_t s;
    CHECK(summary(&s) == 0); /* not running */
    CHECK(set_timing(timing(2050, 20, 0, 20, KP_MODE_SINGLE)) == KP_OK);
    CHECK(ack_of(KP_ARM, NULL, 0) == KP_OK && ack_of(KP_START, NULL, 0) == KP_OK);
    frames_adc(5, 1, 1, 310, KP_ADC_NONE);
    frames_adc(5, 1, 1, 330, KP_ADC_NONE);
    frames_adc(1, 1, 1, 320, KP_ADC_NONE);
    drain_all(); /* 10 records, frames 0 to 9: the summary counts what has been sent */
    /* Each trigger carries the frame before's readings: frames 0-3 310, 4-8 330, 9 320. */
    fake.ms += 999;
    CHECK(summary(&s) == 0);
    fake.ms += 1;
    CHECK(summary(&s) == 1);
    CHECK(s.frame_counter == 9 && s.count[0] == 10 && s.mean[0] == 321);
    CHECK(s.min[0] == 310 && s.max[0] == 330);
    CHECK(s.count[1] == 0 && s.mean[1] == KP_ADC_NONE && s.max[1] == KP_ADC_NONE);
    CHECK(summary(&s) == 0); /* the next one a second later */
    CHECK(ack_of(KP_STOP, NULL, 0) == KP_OK);
    drain_all();
    fake.ms += 5000;
    CHECK(summary(&s) == 0); /* stopped */
}

static void test_config(void)
{
    new_board();
    for (uint8_t k = 1; k < KB_CFG_COUNT; k++) {
        if (k != KB_CFG_FAULT_MS) {
            CHECK(get_config(k) == (long long)kb_config_limits[k].def);
        }
    }
    CHECK(get_config(0) == -1 && get_config(KB_CFG_COUNT) == -1);
    CHECK(set_config(KB_CFG_TRIP_DAC, 500) == KP_OK && fake.dac == 500);
    CHECK(get_config(KB_CFG_TRIP_DAC) == 500);
    CHECK(set_config(KB_CFG_TRIP_DAC, 621) == KP_INVALID); /* over 10 A is no protection */
    CHECK(set_config(KB_CFG_TRIP_DAC, 30) == KP_INVALID);
    CHECK(fake.dac == 500);
    CHECK(set_config(KB_CFG_BASELINE1_ADC, 100) == KP_INVALID); /* read only */
    CHECK(set_config(KB_CFG_FAULT_FRAME, 0) == KP_INVALID);
    CHECK(set_config(0, 1) == KP_INVALID && set_config(99, 1) == KP_INVALID);
    CHECK(set_config(KB_CFG_HEALTH_LOW_PCT, 90) == KP_OK);
    start_double();
    CHECK(set_config(KB_CFG_HEALTH_LOW_PCT, 80) == KP_BAD_STATE);
    CHECK(get_config(KB_CFG_HEALTH_LOW_PCT) == 90);
}

int main(void)
{
    CHECK(VECTORS_PROTOCOL_VERSION == KP_PROTOCOL_VERSION);
    check_vectors();
    check_config_table();
    test_crc_and_cobs();
    test_splitter_drops_an_overlong_block();
    test_a_full_telemetry_packet_fits();
    test_limits();
    test_registers();
    test_ping_and_status();
    test_a_run();
    test_a_long_delay_and_a_full_ring();
    test_refused_timings();
    test_bad_packets();
    test_an_overcurrent_trip();
    test_a_trip_long_after_a_clear_is_not_locked();
    test_start_is_refused_while_comp1_is_high();
    test_a_stuck_strobe();
    test_the_self_test();
    test_flash_current_health();
    test_the_strobe_summary();
    test_config();
    printf("%d golden packets, %d checks, %d failed\n", vectors_checked, checks, failures);
    return failures ? 1 : 0;
}
