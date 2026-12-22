/*
 * The board's hardware under the command state machine (kestrel_board.c).
 *
 *   TIM1  frame clock: CH1/CH2 trigger pulses on PA8/PA9, TRGO on update.
 *   TIM8  strobe on PB6: reset and started by TIM1's TRGO, one pulse, combined PWM 2
 *         (CNT >= CCR1 AND CNT < CCR2), repeated once for the second flash.
 *         CH4 (no output) at mid-flash drives TRGO2, which starts the ADC's injected
 *         conversion of the shunt. Its break input is COMP1: the strobe output goes
 *         low in hardware when the current passes the trip level.
 *   COMP1 PB1 (the 0.05 ohm shunt under the strobe FET) against DAC3 channel 1.
 *   ADC1  PB1 = IN12. Injected: one reading mid-flash, from TIM8's TRGO2. Regular:
 *         read by software about every 10 ms, when the strobe is almost always dark
 *         (stuck-on detection), and the MCU's temperature once a second.
 *   TIM2  32-bit at 170 MHz, reset by TIM1's TRGO: PA0/PA1 capture each camera's
 *         exposure start. Read in TIM1's update interrupt, once a frame.
 *   USART2  the Pi (PA2/PA3), 921600 8N1: RX by circular DMA, TX by DMA.
 *   USART3  debug console (PB10/PB11), 115200 8N1: 'c' clears a fault, any other key
 *         prints the board's state.
 *   PA15  status LED (low = on): on while triggering, slow blink idle, fast in FAULT.
 *   PA5   the buck's power-good, reported in STATUS.
 *   PB14  event line to the Pi: a 2 ms pulse with every FAULT_EVENT.
 *
 * Start-up: DAC3 at the trip level, 10 us, COMP1 started and checked low, then the
 * break interrupt. A run starts TIM2, then TIM8's output (refused while COMP1 is
 * high), then TIM1 last. Interrupt priorities: TIM8 break 0, TIM1 frame 1, ADC 2,
 * USART2 and its DMA 3, USART3 4, SysTick 15.
 */
#include "kestrel_app.h"

#include <stdio.h>
#include <string.h>

#include "adc.h"
#include "comp.h"
#include "dac.h"
#include "kestrel_board.h"
#include "kestrel_proto.h"
#include "main.h"
#include "stm32g4xx_ll_adc.h"
#include "tim.h"
#include "usart.h"

/* Bench build (cmake -DKESTREL_BENCH=ON), for a NUCLEO-G491RE with a potentiometer on
 * PB1 and no LEDs: prints PB1 four times a second, and raises the stuck-on level above
 * the trip so that turning the pot up trips COMP1 first. */
#ifndef KESTREL_BENCH
#define KESTREL_BENCH 0
#endif

static kb_board_t board;
static uint8_t strobe_enabled;

static void delay_us(uint32_t us)
{
    for (volatile uint32_t i = 0; i < us * 34u; i++) { /* about 5 cycles a pass at 170 MHz */
    }
}

/* ---------------------------------------------------------------- strobe current */

static volatile uint16_t frame_adc[2] = {KP_ADC_NONE, KP_ADC_NONE};
static volatile uint32_t flash_index;

/* ADC1_2 interrupt, ahead of the HAL handler: the injected (mid-flash) reading. Kept
 * to a few register accesses. */
void kestrel_adc_irq(void)
{
    if (ADC1->ISR & ADC_ISR_JEOC) {
        uint16_t v = (uint16_t)ADC1->JDR1;
        ADC1->ISR = ADC_ISR_JEOC | ADC_ISR_JEOS;
        uint32_t i = flash_index;
        if (i < 2u) {
            frame_adc[i] = v;
        }
        flash_index = i + 1u;
    }
}

static uint8_t hw_comp_high(void *ctx)
{
    (void)ctx;
    return HAL_COMP_GetOutputLevel(&hcomp1) == COMP_OUTPUT_LEVEL_HIGH ? 1u : 0u;
}

static void hw_set_trip_dac(void *ctx, uint16_t counts)
{
    (void)ctx;
    HAL_DAC_SetValue(&hdac3, DAC_CHANNEL_1, DAC_ALIGN_12B_R, counts);
}

static void break_irq_on(void)
{
    TIM8->SR = ~TIM_SR_BIF;
    NVIC_ClearPendingIRQ(TIM8_BRK_IRQn);
    TIM8->DIER |= TIM_DIER_BIE;
}

static void hw_clear_break(void *ctx)
{
    (void)ctx;
    break_irq_on(); /* MOE stays 0 until the next START */
}

static volatile uint32_t event_line_ms;
static volatile uint8_t event_line_high;

static void event_line_pulse(void)
{
    HAL_GPIO_WritePin(MCU_EVENT_GPIO_Port, MCU_EVENT_Pin, GPIO_PIN_SET);
    event_line_ms = HAL_GetTick();
    event_line_high = 1u;
}

/* TIM8 break: COMP1 saw the strobe current pass the trip level. The hardware has
 * already cleared MOE; this keeps the strobe off and tells the main loop. */
void HAL_TIMEx_BreakCallback(TIM_HandleTypeDef *htim)
{
    if (htim->Instance != TIM8) {
        return;
    }
    TIM8->DIER &= ~TIM_DIER_BIE; /* BIF cannot be cleared while COMP1 is high */
    TIM8->CCER &= ~TIM_CCER_CC1E;
    kb_on_break(&board);
    event_line_pulse();
}

/* ---------------------------------------------------------------- timers */

static void read_captures(kb_captures_t *c)
{
    uint32_t sr = TIM2->SR;
    c->have1 = (sr & TIM_SR_CC1IF) ? 1u : 0u;
    c->have2 = (sr & TIM_SR_CC2IF) ? 1u : 0u;
    c->ticks1 = TIM2->CCR1; /* reading clears CCxIF */
    c->ticks2 = TIM2->CCR2;
    TIM2->SR = ~(TIM_SR_CC1IF | TIM_SR_CC2IF | TIM_SR_CC1OF | TIM_SR_CC2OF);
    c->adc[0] = frame_adc[0];
    c->adc[1] = frame_adc[1];
    frame_adc[0] = KP_ADC_NONE;
    frame_adc[1] = KP_ADC_NONE;
    flash_index = 0;
}

/* TIM1 update: a trigger has just fired, and TIM2 and TIM8 have been reset by it. */
void HAL_TIM_PeriodElapsedCallback(TIM_HandleTypeDef *htim)
{
    if (htim->Instance == TIM1) {
        kb_captures_t c;
        read_captures(&c);
        kb_on_trigger(&board, &c);
    }
}

static void outputs_off(void)
{
    TIM1->BDTR &= ~TIM_BDTR_MOE; /* camera triggers forced low (OSSI = 1, OIS = 0) */
    TIM8->BDTR &= ~TIM_BDTR_MOE; /* strobe forced low */
    TIM8->CCER &= ~TIM_CCER_CC1E;
}

static void load_tim8(uint16_t arr, uint8_t rcr, uint16_t ccr1, uint16_t ccr2, uint16_t ccr4)
{
    TIM8->CR1 &= ~TIM_CR1_CEN;
    TIM8->CR1 |= TIM_CR1_URS;
    TIM8->ARR = arr;
    TIM8->RCR = rcr;
    TIM8->CCR1 = ccr1;
    TIM8->CCR2 = ccr2;
    TIM8->CCR4 = ccr4; /* mid-flash: TRGO2 starts the ADC's reading */
    TIM8->EGR = TIM_EGR_UG;
    TIM8->SR = ~(TIM_SR_UIF | TIM_SR_CC1IF | TIM_SR_CC2IF | TIM_SR_CC4IF);
    TIM8->CNT = 0;
}

static void hw_arm(void *ctx, const kb_regs_t *r)
{
    (void)ctx;
    outputs_off();
    TIM1->CR1 &= ~TIM_CR1_CEN;
    TIM8->CR1 &= ~TIM_CR1_CEN;
    TIM1->DIER &= ~TIM_DIER_UIE;

    /* TIM1: load PSC, ARR and CCRs with an update event, without a TRGO pulse reaching
     * TIM2 and TIM8 (MMS = enable while the counter is off), and without an interrupt. */
    uint32_t mms = TIM1->CR2 & TIM_CR2_MMS;
    TIM1->CR2 = (TIM1->CR2 & ~TIM_CR2_MMS) | TIM_CR2_MMS_0;
    TIM1->CR1 |= TIM_CR1_URS;
    TIM1->PSC = r->tim1_psc;
    TIM1->ARR = r->tim1_arr;
    TIM1->CCR1 = r->tim1_ccr;
    TIM1->CCR2 = r->tim1_ccr;
    TIM1->EGR = TIM_EGR_UG;
    TIM1->SR = 0;
    TIM1->CR2 = (TIM1->CR2 & ~TIM_CR2_MMS) | mms;
    /* Past the pulse: the first trigger comes about one frame period after START. */
    TIM1->CNT = r->tim1_ccr;

    strobe_enabled = r->strobe;
    if (r->strobe) {
        load_tim8(r->tim8_arr, r->tim8_rcr, r->tim8_ccr1, r->tim8_ccr2, r->tim8_ccr4);
    }
}

static int hw_start(void *ctx)
{
    (void)ctx;
    if (strobe_enabled && hw_comp_high(ctx)) {
        return -1; /* never set MOE while the trip is active */
    }
    TIM2->SR = 0;
    TIM2->CCER |= TIM_CCER_CC1E | TIM_CCER_CC2E;
    TIM2->CR1 |= TIM_CR1_CEN;
    frame_adc[0] = frame_adc[1] = KP_ADC_NONE;
    flash_index = 0;
    if (strobe_enabled) {
        TIM8->CCER |= TIM_CCER_CC1E;
        TIM8->BDTR |= TIM_BDTR_MOE; /* nothing flashes until TIM1's first TRGO */
    }
    TIM1->SR = 0;
    TIM1->DIER |= TIM_DIER_UIE;
    TIM1->CCER |= TIM_CCER_CC1E | TIM_CCER_CC2E;
    TIM1->BDTR |= TIM_BDTR_MOE;
    TIM1->CR1 |= TIM_CR1_CEN;
    return 0;
}

static void hw_stop(void *ctx)
{
    (void)ctx;
    TIM1->CR1 &= ~TIM_CR1_CEN;
    outputs_off();
    TIM8->CR1 &= ~TIM_CR1_CEN;
    TIM8->CNT = 0;

    /* A trigger that fired just before the counter stopped may not have been counted
     * yet: count it here, then make sure the interrupt does not run for it again. */
    __disable_irq();
    if (TIM1->SR & TIM_SR_UIF) {
        kb_captures_t c;
        read_captures(&c);
        kb_on_trigger(&board, &c);
    }
    TIM1->DIER &= ~TIM_DIER_UIE;
    TIM1->SR = 0;
    NVIC_ClearPendingIRQ(TIM1_UP_TIM16_IRQn);
    __enable_irq();

    /* The last frame's exposure starts at most about 17 us after its trigger. */
    delay_us(50);
    kb_captures_t last;
    read_captures(&last);
    kb_on_stopped(&board, &last);
}

/* The trip chain's self-test: one 5 us flash, started by software with the triggers
 * stopped, with the trip lowered to test_dac (about 1 A). */
static uint8_t hw_selftest(void *ctx, uint16_t test_dac, uint16_t trip_dac, uint16_t *adc)
{
    (void)ctx;
    *adc = KP_ADC_NONE;
    if (hw_comp_high(ctx)) {
        return 0;
    }
    TIM8->DIER &= ~TIM_DIER_BIE; /* this trip is expected: no fault */
    hw_set_trip_dac(ctx, test_dac);
    delay_us(15);

    uint32_t smcr = TIM8->SMCR;
    TIM8->SMCR = smcr & ~TIM_SMCR_SMS; /* slave mode off: CEN starts it */
    load_tim8(250, 0, 200, 250, 225); /* 20.0 to 25.0 us, read at 22.5 us */
    frame_adc[0] = frame_adc[1] = KP_ADC_NONE;
    flash_index = 0;
    TIM8->SR = ~TIM_SR_BIF;
    TIM8->CCER |= TIM_CCER_CC1E;
    TIM8->BDTR |= TIM_BDTR_MOE;
    TIM8->CR1 |= TIM_CR1_CEN;
    delay_us(40);
    uint8_t tripped = (TIM8->SR & TIM_SR_BIF) ? 1u : 0u;
    outputs_off();
    TIM8->CR1 &= ~TIM_CR1_CEN;
    *adc = frame_adc[0];

    hw_set_trip_dac(ctx, trip_dac);
    delay_us(15);
    TIM8->SMCR = smcr;
    TIM8->CNT = 0;
    break_irq_on();
    return tripped;
}

static uint8_t hw_power_good(void *ctx)
{
    (void)ctx;
    return HAL_GPIO_ReadPin(PGOOD_5V_GPIO_Port, PGOOD_5V_Pin) == GPIO_PIN_SET ? 1u : 0u;
}

static uint32_t hw_now_ms(void *ctx)
{
    (void)ctx;
    return HAL_GetTick();
}

/* ---------------------------------------------------------------- dark readings */

static uint32_t next_dark_ms;
static uint32_t dark_count;
static uint8_t reading_temperature;
static uint32_t lfsr = 0xACE1u;
static uint16_t last_dark;

static int16_t temperature_dc(uint32_t raw)
{
    /* Calibrated at 30 and 130 C with VDDA = 3.0 V; this board runs at 3.3 V. */
    int32_t cal1 = (int32_t)*TEMPSENSOR_CAL1_ADDR;
    int32_t cal2 = (int32_t)*TEMPSENSOR_CAL2_ADDR;
    if (cal2 == cal1) {
        return 0;
    }
    int32_t scaled = (int32_t)(raw * 3300u / TEMPSENSOR_CAL_VREFANALOG);
    int32_t dc = (scaled - cal1) * (TEMPSENSOR_CAL2_TEMP - TEMPSENSOR_CAL1_TEMP) * 10 /
                     (cal2 - cal1) +
                 TEMPSENSOR_CAL1_TEMP * 10;
    return (int16_t)dc;
}

static void dark_poll(void)
{
    uint32_t now = HAL_GetTick();
    if ((int32_t)(now - next_dark_ms) < 0 || LL_ADC_REG_IsConversionOngoing(ADC1)) {
        return;
    }
    if (LL_ADC_IsActiveFlag_EOC(ADC1)) {
        uint32_t raw = LL_ADC_REG_ReadConversionData12(ADC1); /* clears EOC */
        if (reading_temperature) {
            board.temperature_dc = temperature_dc(raw);
        } else {
            last_dark = (uint16_t)raw;
            kb_on_dark_sample(&board, (uint16_t)raw);
        }
    }
    /* 8 to 12 ms apart, at random, so that the readings never keep landing on a flash
     * whatever the frame period. */
    lfsr = (lfsr >> 1) ^ (-(lfsr & 1u) & 0xB400u);
    next_dark_ms = now + 8u + lfsr % 5u;
    reading_temperature = (++dark_count % 100u) == 0u;
    LL_ADC_REG_SetSequencerRanks(ADC1, LL_ADC_REG_RANK_1,
                                 reading_temperature ? LL_ADC_CHANNEL_TEMPSENSOR_ADC1
                                                     : LL_ADC_CHANNEL_12);
    LL_ADC_ClearFlag_EOS(ADC1);
    LL_ADC_REG_StartConversion(ADC1);
}

/* ---------------------------------------------------------------- Pi link (USART2) */

#define RX_SIZE 256u
#define TX_SIZE 1024u
#define TX_RESERVE 64u /* telemetry leaves this much room for replies */

static uint8_t rx_dma[RX_SIZE];
static uint32_t rx_read;
static kp_splitter_t splitter;
static uint8_t tx_buf[2][TX_SIZE];
static size_t tx_len;
static uint8_t tx_fill;
static uint32_t tx_dropped;

static void link_start_rx(void)
{
    rx_read = 0;
    kp_splitter_init(&splitter);
    if (HAL_UARTEx_ReceiveToIdle_DMA(&huart2, rx_dma, RX_SIZE) == HAL_OK) {
        __HAL_DMA_DISABLE_IT(huart2.hdmarx, DMA_IT_HT);
    }
}

static int tx_queue(const uint8_t *data, size_t len, size_t reserve)
{
    if (len == 0) {
        return 1;
    }
    if (tx_len + len + reserve > TX_SIZE) {
        tx_dropped++;
        return 0;
    }
    memcpy(tx_buf[tx_fill] + tx_len, data, len);
    tx_len += len;
    return 1;
}

static void tx_pump(void)
{
    if (tx_len == 0 || huart2.gState != HAL_UART_STATE_READY) {
        return;
    }
    if (HAL_UART_Transmit_DMA(&huart2, tx_buf[tx_fill], (uint16_t)tx_len) == HAL_OK) {
        tx_fill ^= 1u;
        tx_len = 0;
    }
}

static void link_poll(void)
{
    if (huart2.RxState != HAL_UART_STATE_BUSY_RX) {
        link_start_rx(); /* reception stopped on a line error: start again */
    }
    uint32_t pos = RX_SIZE - __HAL_DMA_GET_COUNTER(huart2.hdmarx);
    if (pos >= RX_SIZE) {
        pos = 0;
    }
    uint8_t reply[KP_MAX_WIRE];
    while (rx_read != pos) {
        size_t n = kp_splitter_feed(&splitter, rx_dma[rx_read]);
        rx_read = (rx_read + 1u) % RX_SIZE;
        if (n) {
            size_t r = kb_handle_block(&board, splitter.buf, n, reply, sizeof reply);
            tx_queue(reply, r, 0);
        }
    }
    uint8_t packet[KP_MAX_WIRE];
    size_t t;
    while ((t = kb_poll_event(&board, packet, sizeof packet)) != 0) {
        tx_queue(packet, t, 0);
        event_line_pulse();
    }
    while ((t = kb_poll_telemetry(&board, packet, sizeof packet)) != 0) {
        if (!tx_queue(packet, t, TX_RESERVE)) {
            board.telemetry_dropped++;
        }
    }
    if ((t = kb_poll_summary(&board, packet, sizeof packet)) != 0) {
        tx_queue(packet, t, TX_RESERVE);
    }
    tx_pump();
}

/* ---------------------------------------------------------------- debug console (USART3) */

static char dbg_buf[2][512];
static size_t dbg_len;
static uint8_t dbg_fill;
static uint8_t dbg_rx;
static volatile uint8_t dbg_key;

static void dbg_print(const char *text)
{
    size_t n = strlen(text);
    if (dbg_len + n > sizeof dbg_buf[0]) {
        return;
    }
    memcpy(dbg_buf[dbg_fill] + dbg_len, text, n);
    dbg_len += n;
}

static void dbg_pump(void)
{
    if (dbg_len == 0 || huart3.gState != HAL_UART_STATE_READY) {
        return;
    }
    if (HAL_UART_Transmit_IT(&huart3, (uint8_t *)dbg_buf[dbg_fill], (uint16_t)dbg_len) == HAL_OK) {
        dbg_fill ^= 1u;
        dbg_len = 0;
    }
}

void HAL_UART_RxCpltCallback(UART_HandleTypeDef *huart)
{
    if (huart == &huart3) {
        dbg_key = dbg_rx ? dbg_rx : 1u;
        HAL_UART_Receive_IT(&huart3, &dbg_rx, 1);
    }
}

static const char *state_name(uint8_t s)
{
    static const char *const names[] = {"idle", "armed", "running", "fault"};
    return s < 4u ? names[s] : "?";
}

/* Milliamps for a reading of the shunt: counts x 3300 mV / 4095 / 0.05 ohm. */
static uint32_t adc_ma(uint32_t counts)
{
    return counts * 3300u * 20u / 4095u;
}

static void dbg_status_line(void)
{
    char line[256];
    kp_status_t s;
    kb_status(&board, &s);
    int t = s.temperature_dc;
    snprintf(line, sizeof line,
             "state %s, frames %lu, faults 0x%04X, pg %u, %s%d.%d C, PB1 %u (%lu mA), "
             "comp %s, trip %lu, base %lu/%lu, bad packets %lu, dropped %lu/%lu\r\n",
             state_name(s.state), (unsigned long)s.frame_counter, s.fault_flags, s.power_good,
             t < 0 ? "-" : "", (t < 0 ? -t : t) / 10, (t < 0 ? -t : t) % 10, last_dark,
             (unsigned long)adc_ma(last_dark), hw_comp_high(NULL) ? "HIGH" : "low",
             (unsigned long)board.config[KB_CFG_TRIP_DAC], (unsigned long)kb_baseline(&board, 0),
             (unsigned long)kb_baseline(&board, 1), (unsigned long)board.bad_packets,
             (unsigned long)board.telemetry_dropped, (unsigned long)tx_dropped);
    dbg_print(line);
}

static void dbg_poll(void)
{
    static uint8_t last_state = 0xFF;
    static uint16_t last_faults;
    static uint32_t bench_ms;
    if (huart3.RxState == HAL_UART_STATE_READY) {
        HAL_UART_Receive_IT(&huart3, &dbg_rx, 1);
    }
    uint8_t key = dbg_key;
    if (key == 'c' || key == 'C') {
        /* The same path as the Pi's CLEAR_FAULT. */
        uint8_t wire[16], reply[KP_MAX_WIRE], raw[KP_MAX_PACKET];
        size_t n = kp_frame(KP_CLEAR_FAULT, NULL, 0, wire, sizeof wire);
        size_t r = kb_handle_block(&board, wire, n - 1u, reply, sizeof reply);
        int m = r ? kp_unframe(reply, r - 1u, raw, sizeof raw) : -1;
        dbg_print(m == 3 && raw[2] == KP_OK ? "clear fault: done\r\n"
                                            : "clear fault: refused, the cause is still there\r\n");
    }
    if (board.state != last_state || board.faults != last_faults || key) {
        if (board.faults & ~last_faults & KP_FAULT_STROBE_OVERCURRENT) {
            char line[96];
            snprintf(line, sizeof line, "STROBE OVERCURRENT at frame %lu, %lu ms\r\n",
                     (unsigned long)board.config[KB_CFG_FAULT_FRAME],
                     (unsigned long)board.config[KB_CFG_FAULT_MS]);
            dbg_print(line);
        }
        dbg_status_line();
        last_state = board.state;
        last_faults = board.faults;
        dbg_key = 0;
    }
    if (KESTREL_BENCH && HAL_GetTick() - bench_ms >= 250u) {
        bench_ms = HAL_GetTick();
        char line[96];
        snprintf(line, sizeof line, "PB1 %4u counts, %4lu mV, %5lu mA, COMP1 %s\r\n", last_dark,
                 (unsigned long)(last_dark * 3300u / 4095u), (unsigned long)adc_ma(last_dark),
                 hw_comp_high(NULL) ? "HIGH" : "low");
        dbg_print(line);
    }
    dbg_pump();
}

/* ---------------------------------------------------------------- outputs */

static void led_poll(void)
{
    uint32_t now = HAL_GetTick();
    uint8_t on;
    switch (board.state) {
    case KP_STATE_RUNNING:
        on = 1u;
        break;
    case KP_STATE_FAULT:
        on = (now / 100u) % 2u == 0u;
        break;
    default:
        on = (now % 1000u) < 100u;
        break;
    }
    HAL_GPIO_WritePin(GPO_STATUS_LED_GPIO_Port, GPO_STATUS_LED_Pin, on ? GPIO_PIN_RESET : GPIO_PIN_SET);
    if (event_line_high && HAL_GetTick() - event_line_ms >= 2u) {
        HAL_GPIO_WritePin(MCU_EVENT_GPIO_Port, MCU_EVENT_Pin, GPIO_PIN_RESET);
        event_line_high = 0u;
    }
}

/* ---------------------------------------------------------------- entry points */

void kestrel_app_init(void)
{
    /* A breakpoint stops the timers; TIM1 and TIM8 then drive their outputs low
     * (OSSI = 1), so a halted core cannot hold the strobe on (RM0440 29.3.34). */
    __HAL_DBGMCU_FREEZE_TIM1();
    __HAL_DBGMCU_FREEZE_TIM2();
    __HAL_DBGMCU_FREEZE_TIM8();
    outputs_off();
    TIM8->DIER &= ~TIM_DIER_BIE;
    HAL_GPIO_WritePin(MCU_EVENT_GPIO_Port, MCU_EVENT_Pin, GPIO_PIN_RESET);

    const kb_hw_t hw = {
        .arm = hw_arm,
        .start = hw_start,
        .stop = hw_stop,
        .power_good = hw_power_good,
        .comp_high = hw_comp_high,
        .set_trip_dac = hw_set_trip_dac,
        .clear_break = hw_clear_break,
        .selftest = hw_selftest,
        .now_ms = hw_now_ms,
        .ctx = NULL,
    };
    /* The trip chain first: DAC3 at the trip level (kb_init sets it), at least 10 us
     * to settle, then COMP1. */
    HAL_DAC_Start(&hdac3, DAC_CHANNEL_1);
    kb_init(&board, &hw);
#if KESTREL_BENCH
    kb_set_config(&board, KB_CFG_STUCK_ADC, kb_config_limits[KB_CFG_STUCK_ADC].max);
#endif
    delay_us(15);
    HAL_COMP_Start(&hcomp1);
    delay_us(5);
    if (hw_comp_high(NULL)) {
        dbg_print("COMP1 is high at start-up: current in the shunt? The strobe stays off.\r\n");
    }
    break_irq_on(); /* a trip from now on latches STROBE_OVERCURRENT */

    /* ADC1: the temperature sensor's path and sampling time (they cannot change once
     * the injected group is waiting for triggers), calibration, then the injected
     * group armed on TIM8's TRGO2. */
    LL_ADC_SetCommonPathInternalCh(__LL_ADC_COMMON_INSTANCE(ADC1), LL_ADC_PATH_INTERNAL_TEMPSENSOR);
    LL_ADC_SetChannelSamplingTime(ADC1, LL_ADC_CHANNEL_TEMPSENSOR_ADC1,
                                  LL_ADC_SAMPLINGTIME_247CYCLES_5);
    HAL_ADCEx_Calibration_Start(&hadc1, ADC_SINGLE_ENDED);
    HAL_ADCEx_InjectedStart_IT(&hadc1);
    delay_us(120); /* the temperature sensor's start-up time */
    next_dark_ms = HAL_GetTick() + 10u;
    if (!LL_ADC_REG_IsConversionOngoing(ADC1)) {
        LL_ADC_REG_StartConversion(ADC1);
    }

    link_start_rx();
    char banner[96];
    snprintf(banner, sizeof banner,
             "\r\nkestrel control board, firmware %u.%u.%u, protocol %u%s\r\n", KB_FW_MAJOR,
             KB_FW_MINOR, KB_FW_PATCH, KP_PROTOCOL_VERSION, KESTREL_BENCH ? ", BENCH BUILD" : "");
    dbg_print(banner);
}

void kestrel_app_poll(void)
{
    kb_service(&board);
    dark_poll();
    link_poll();
    dbg_poll();
    led_poll();
}
