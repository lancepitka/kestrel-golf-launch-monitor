# firmware

STM32G431CBT6 firmware for the kestrel control PCB. Not started.

It will run the TIM1 frame clock and camera triggers, the TIM8 double-flash strobe, TIM2 exposure capture, COMP1 + DAC3 overcurrent shutdown, ADC monitoring and the UART command link to the Pi. Prototype on a Nucleo-G491RE, which uses the same pins. See sections 6 and 10 of `docs/project-notes.md` and `docs/pcb-schematic-connections.md`.
