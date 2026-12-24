/* The kestrel control board's firmware, on top of the CubeMX-generated set-up. */
#ifndef KESTREL_APP_H
#define KESTREL_APP_H

/* After the MX_..._Init calls: freeze the timers under a debugger, start the links. */
void kestrel_app_init(void);
/* Call from the main loop, as often as possible. */
void kestrel_app_poll(void);
/* From ADC1_2_IRQHandler: the injected group's mid-flash strobe-current reading. */
void kestrel_adc_irq(void);

#endif
