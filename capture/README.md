# capture

Raspberry Pi 5 capture daemon. Python package `kestrel.capture`. Not started.

It will capture both Daheng MER2 cameras (Galaxy SDK / gxipy) into a RAM ring buffer, detect impact, crop the ball and club around impact, and send each shot to the PC over Ethernet. See sections 2, 10.6 and 10.7 of `docs/project-notes.md`.

The cameras and the STM32 sit behind interfaces, so the same daemon runs on Windows against the simulated rig in `sim/`.
