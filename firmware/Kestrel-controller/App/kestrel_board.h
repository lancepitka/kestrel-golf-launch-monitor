/*
 * The control board's command state machine, safety limits, strobe-current monitoring
 * and per-frame telemetry (docs/project-notes.md 10.4 and 10.5). Plain C with no HAL:
 * the hardware is reached through kb_hw_t, so this is tested on a PC (firmware/tests).
 * It behaves as the simulated board does (sim/src/kestrel/sim/controller.py), which
 * the Pi's capture daemon is tested against.
 *
 * Strobe protection, in order of speed:
 *   1. COMP1 (PB1, the shunt) against DAC3 trips TIM8's break in hardware: the strobe
 *      output goes low with no software in the path. kb_on_break then latches
 *      STROBE_OVERCURRENT; only CLEAR_FAULT, with COMP1 low again, lets it flash.
 *   2. The timing limits below hold whatever the Pi asks.
 *   3. A reading of current while the strobe should be dark, several times in a row,
 *      latches STROBE_STUCK_ON and stops everything (a FET or driver failed on).
 *   4. A test flash at a low trip level before the first flash proves the chain trips.
 */
#ifndef KESTREL_BOARD_H
#define KESTREL_BOARD_H

#include <stddef.h>
#include <stdint.h>

#include "kestrel_proto.h"

#define KB_FW_MAJOR 0u
#define KB_FW_MINOR 2u
#define KB_FW_PATCH 0u

/* Timing limits, enforced whatever the Pi asks (notes 10.4). */
#define KB_MIN_PERIOD_US 2050u     /* TIM1 ARR >= 20490: the cameras' minimum at 480 rows */
#define KB_MAX_PERIOD_US 65535u    /* TIM1 is 16-bit: 1 us ticks above 6553 us */
#define KB_MAX_WIDTH_US 50u
#define KB_MIN_FLASH_US 20u        /* CCR1 >= 200: the exposure has started by then */
#define KB_MAX_FLASH_END_US 1300u  /* every flash over before the 1300 us exposure is */

#define KB_TRIGGER_PULSE_US 10u
#define KB_TELEMETRY_BATCH 8u
#define KB_RING 64u                /* telemetry records the frame interrupt may queue */
#define KB_SUMMARY_MS 1000u        /* STROBE_SUMMARY interval while running */

/* Strobe current scale: 0.05 ohm shunt, 12-bit ADC and DAC on 3.3 V.
 * I [A] = counts x 3.3 / 4095 / 0.05 = counts x 0.016117. */
#define KB_ADC_PER_AMP_X100 1241u  /* counts per amp, x100 (12.41) */

/* Config keys (GET_CONFIG / SET_CONFIG), the same as ConfigKey in
 * protocol/src/kestrel/protocol/controller.py. */
enum kb_config_key {
    KB_CFG_TRIP_DAC = 1,        /* overcurrent trip, DAC3 counts: 465 = 0.375 V = 7.5 A */
    KB_CFG_NOMINAL_ADC = 2,     /* expected flash current; 0 = learn it after power-up */
    KB_CFG_HEALTH_LOW_PCT = 3,
    KB_CFG_HEALTH_HIGH_PCT = 4,
    KB_CFG_HEALTH_FRAMES = 5,   /* frames in a row outside the limits before a warning */
    KB_CFG_BASELINE_FRAMES = 6, /* readings averaged for the learnt baseline */
    KB_CFG_STUCK_ADC = 7,       /* a dark-time reading this high counts as "on": 31 = 0.5 A */
    KB_CFG_STUCK_SAMPLES = 8,   /* dark-time readings in a row that latch STUCK_ON */
    KB_CFG_RETRIP_WINDOW_S = 9, /* a trip this soon after a clear locks out clears */
    KB_CFG_SELFTEST_ENABLE = 10,
    KB_CFG_SELFTEST_DAC = 11,   /* the test flash's trip level: 62 = 1.0 A */
    KB_CFG_NO_LOAD_ADC = 12,    /* a test flash reading under this means no LEDs */
    KB_CFG_BASELINE1_ADC = 13,  /* read only */
    KB_CFG_BASELINE2_ADC = 14,  /* read only */
    KB_CFG_FAULT_FRAME = 15,    /* read only: frame counter when the last fault latched */
    KB_CFG_FAULT_MS = 16,       /* read only: milliseconds since power-up then */
    KB_CFG_COUNT = 17,
};

typedef struct {
    uint32_t def, min, max;
    uint8_t writable;
} kb_config_limits_t;

extern const kb_config_limits_t kb_config_limits[KB_CFG_COUNT]; /* by key; [0] unused */

/* Timer register values for one timing (TIM1 frame clock, TIM8 strobe). */
typedef struct {
    uint16_t tim1_psc;
    uint16_t tim1_arr;
    uint16_t tim1_ccr;  /* trigger pulse, CH1 and CH2 */
    uint16_t tim8_arr;
    uint16_t tim8_ccr1; /* flash start in each TIM8 cycle (combined PWM mode 2) */
    uint16_t tim8_ccr2; /* flash end */
    uint16_t tim8_ccr4; /* mid-flash: TRGO2 starts the ADC's current reading here */
    uint8_t tim8_rcr;   /* 0: one flash a frame, 1: two */
    uint8_t strobe;     /* 0 in mode OFF: TIM8's output is never enabled */
} kb_regs_t;

/* 1 if the timing is within every limit above and the timers can produce it. */
int kb_timing_allowed(const kp_timing_t *t);
/* Register values for an allowed timing. TIM8 counts 0.1 us from each trigger. */
void kb_timing_regs(const kp_timing_t *t, kb_regs_t *r);

/* One frame's readings, given at the next trigger. */
typedef struct {
    uint8_t have1, have2;  /* TIM2 captured each camera's exposure start */
    uint32_t ticks1, ticks2;
    uint16_t adc[2];       /* each flash's current, KP_ADC_NONE if not read */
} kb_captures_t;

typedef struct {
    void (*arm)(void *ctx, const kb_regs_t *regs); /* load the timers; outputs stay low */
    /* TIM2, then TIM8, then TIM1 last. Returns -1, starting nothing, if COMP1's output
     * is high: the strobe may not be enabled while the trip is active. */
    int (*start)(void *ctx);
    void (*stop)(void *ctx);  /* TIM1 and TIM8 stopped, outputs low; calls kb_on_stopped */
    uint8_t (*power_good)(void *ctx);
    uint8_t (*comp_high)(void *ctx);
    void (*set_trip_dac)(void *ctx, uint16_t counts);
    void (*clear_break)(void *ctx);  /* TIM8's break flag; MOE is set again only by start */
    /* One short flash with the trip at test_dac, then back to trip_dac. Returns 1 if
     * the break tripped; *adc is the current read during the flash (KP_ADC_NONE). */
    uint8_t (*selftest)(void *ctx, uint16_t test_dac, uint16_t trip_dac, uint16_t *adc);
    uint32_t (*now_ms)(void *ctx);
    void *ctx;
} kb_hw_t;

typedef struct {
    uint32_t n;
    uint32_t sum;
    uint16_t min, max;
} kb_stats_t;

typedef struct {
    kb_hw_t hw;
    uint8_t state;            /* enum kp_state */
    uint8_t running;          /* the triggers are on (also in FAULT after a trip) */
    uint16_t faults;          /* enum kp_fault, except EXPOSURE_MISSING */
    uint16_t reported;        /* fault bits already sent in a FAULT_EVENT */
    volatile uint8_t exposure_missing; /* set from the frame interrupt */
    volatile uint32_t trips;  /* TIM8 breaks, counted by the break interrupt */
    uint32_t trips_seen;
    volatile uint32_t trip_frame;
    volatile uint32_t trip_ms;
    kp_timing_t timing;
    uint32_t config[KB_CFG_COUNT];
    uint8_t selftest_passed;
    uint8_t has_cleared;      /* an overcurrent has been cleared since power-up */
    uint32_t last_clear_ms;
    uint32_t stuck_count;
    uint16_t last_dark_adc;
    int16_t temperature_dc;   /* the MCU's sensor, set by the hardware layer */
    kb_stats_t baseline[2];   /* learnt from the first readings after power-up */
    uint32_t low_run[2], high_run[2];
    kb_stats_t second[2];     /* this second's readings, for STROBE_SUMMARY */
    uint32_t second_frame;
    uint32_t second_ms;
    volatile uint32_t frames; /* triggers issued in this run */
    kp_record_t ring[KB_RING];
    volatile uint32_t head;   /* written by the frame interrupt */
    volatile uint32_t tail;   /* written by the main loop */
    volatile uint32_t telemetry_dropped;
    uint8_t flush;            /* send what is left of a stopped run */
    uint32_t commands;
    uint32_t bad_packets;
} kb_board_t;

void kb_init(kb_board_t *b, const kb_hw_t *hw);

/* Latch what the interrupts have reported. Call from the main loop; kb_handle_block
 * calls it too, so a command always sees the latest faults. */
void kb_service(kb_board_t *b);

/* A block received between delimiters. Writes the reply packet to `out` and returns its
 * length; 0 means no reply (a damaged packet: the host times out). */
size_t kb_handle_block(kb_board_t *b, const uint8_t *block, size_t len, uint8_t *out, size_t cap);

/* From the TIM8 break interrupt. The hardware has already turned the strobe off. */
void kb_on_break(kb_board_t *b);
/* From the frame (TIM1 update) interrupt: a trigger has just fired. `prev` holds the
 * readings of the frame before it. */
void kb_on_trigger(kb_board_t *b, const kb_captures_t *prev);
/* From hw.stop, once the triggers have stopped: the last frame's readings. */
void kb_on_stopped(kb_board_t *b, const kb_captures_t *last);
/* From the main loop, about every 10 ms: the shunt read by software, at a time the
 * strobe is almost always dark. */
void kb_on_dark_sample(kb_board_t *b, uint16_t adc);

/* Packets due now. Each returns a packet's length, or 0; call until it returns 0. */
size_t kb_poll_telemetry(kb_board_t *b, uint8_t *out, size_t cap);
size_t kb_poll_summary(kb_board_t *b, uint8_t *out, size_t cap);
size_t kb_poll_event(kb_board_t *b, uint8_t *out, size_t cap);

void kb_status(const kb_board_t *b, kp_status_t *s);
/* The baseline a flash slot is checked against, 0 if not known yet. */
uint32_t kb_baseline(const kb_board_t *b, unsigned slot);
/* Set a config value as SET_CONFIG would, without the state check. Returns enum kp_result. */
uint8_t kb_set_config(kb_board_t *b, uint8_t key, uint32_t value);
uint32_t kb_get_config(const kb_board_t *b, uint8_t key);

#endif
