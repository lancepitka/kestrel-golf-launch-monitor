"""Versioned message schemas shared by every kestrel component.

Modules:
    messages    Pi <-> PC message types (HELLO, STATUS, SHOT, ...)
    framing     Pi <-> PC wire framing (length prefix + JSON header + binary payload)
    bundle      Shot bundle: a SHOT message plus its image patches; `.kshot` files
    controller  Pi <-> STM32 binary protocol (COBS + CRC-16)
    calibfile   Calibration file schema
    result      Shot result and the sign conventions for launch and spin
    config      TOML config loading
    version     The release's version number
"""
