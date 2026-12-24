# Ordering the boards from JLCPCB

Everything you need to upload is in the repository. You don't need KiCad.

One kestrel unit takes **one control board** and **three IR LED boards**. They are two separate designs, so upload each one separately.

> The boards have not been built and tested yet (2026-12-24). Order the smallest quantity.

## Files

| Upload | Control board | IR LED board |
|---|---|---|
| Folder | [`PCB/Controller/production/`](../PCB/Controller/production/) | [`PCB/LEDStrips/KestrelLEDStrips/production/`](../PCB/LEDStrips/KestrelLEDStrips/production/) |
| Gerbers and drills | `kestrel-controller-v1.0.zip` (don't unzip it) | `kestrel-led-strip-rev-A.zip` (don't unzip it) |
| BOM (parts list) | `kestrel-controller-v1.0_bom.csv` | `kestrel-led-strip-rev-A_bom.csv` |
| CPL (part positions) | `kestrel-controller-v1.0_positions.csv` | `kestrel-led-strip-rev-A_positions.csv` |

The other files, `*_designators.csv` and `netlist.ipc`, are not needed for the order.

## Settings

Leave anything not listed here at JLCPCB's default. Names on the order page may differ slightly.

| Setting | Control board | IR LED board |
|---|---|---|
| Size (read from the Gerbers) | about 100 x 57 mm | 150 x 20 mm |
| Layers | 4 | 2 |
| Thickness | 1.6 mm | 1.6 mm |
| Outer copper | 1 oz | 1 oz |
| Surface finish | ENIG suggested, for the fine-pitch chips; lead-free HASL is cheaper | Lead-free HASL |
| Assembly type | Standard (see below) | Economic |
| Assembly side | Both | Top |
| Assembled boards per unit | 1 | 3 |

JLCPCB's assembly minimum is 2 boards. If the page doesn't offer 3 LED boards, choose the next quantity up.

**LED board: use Economic.** Standard needs boards of at least 70 x 70 mm, and this one is only 20 mm wide.

**Control board: pick one of these.** It has parts on both sides, and Economic only assembles one.

- **Standard, both sides.** JLCPCB fits everything. The board is 57 mm on its short side, under Standard's 70 mm minimum, so it may have to be made with edge rails or as a small panel. If the order page rejects the size, ask JLCPCB support.
- **Economic, top side only.** You then solder the seven parts on the underside yourself: the Raspberry Pi socket J2 (C2685107) and six 10 uF 1210 capacitors, C34 to C39 (C77102). Order those parts separately.

## Steps

Do this once for each board.

1. Go to [jlcpcb.com](https://jlcpcb.com), start a quote and upload the Gerber `.zip`. Check that the preview shows the right outline and number of layers.
2. Enter the settings above and turn on PCB assembly.
3. Upload the BOM and the CPL. If JLCPCB asks which column is which, `Value` is the comment and `LCSC Part #` is the part number.
4. Check that every line of the BOM is matched and in stock. Don't accept a substitute unless you have checked its package and ratings. Two parts to watch:
   - **SFH 4554 LED (C2900380):** 14 per LED board, 42 per unit. Don't swap it for the SFH 4550, whose beam is much narrower.
   - **Pi socket J2 (C2685107):** only about 200 were in stock on 2026-12-24.
5. Check the placement preview (next section).
6. Order both designs together to share the shipping.

## Check the placement preview

JLCPCB and KiCad don't always agree on which way round a part starts, so a part can appear rotated in the preview even though the files are right. Compare each of these with the board's silkscreen, and correct it in the preview or leave a note for JLCPCB's engineers.

**Control board**
- U1 to U5, Y1 and Q1 to Q7: pin 1 or the tab is in the right place, and the pins sit on the pads.
- D1 to D5: the cathode is on pad 1. D3 and D4 matter most.
- C28 to C33: the positive leg is at the `+`.
- J1, J3, J4, J9 and J10: the wire openings face the board edge.
- J6 to J8: the openings face the board edge.
- J2: on the **underside**, with its pins on both rows of pads.

**IR LED board**
- All 14 LEDs: the positive (longer) leg is at the `+`, and the flat side is away from it. One LED the wrong way round stops its whole string of seven.
- J1: the opening faces out over the board edge.

## When the boards arrive

Do this before connecting a Raspberry Pi, a camera or the LED boards.

1. Look for solder bridges, missing parts and parts the wrong way round.
2. With a multimeter, check that +24V, +5V, +12V and +3V3 are not shorted to GND.
3. Power J1 from a current-limited 24 V bench supply set to a few hundred milliamps. Check the polarity first. The 5 V converter only starts above about 18 V.
4. Check for about 5.1 V, 12 V and 3.3 V.

Don't look into the LEDs up close. Their light is invisible, so check them with a camera.

## Updating the production files

If you change a board in KiCad, export its production files again and commit them with the change, or the next person orders the old board.

1. Run DRC and save the board.
2. Run the Fabrication Toolkit plugin. Its settings are in each project's `fabrication-toolkit-options.json`, and it writes to `production/`.
3. If you change the version in the file names, delete the old files and update this page.

## Sources

JLCPCB's limits were checked on 2026-12-24 and may change: [assembly capabilities](https://jlcpcb.com/capabilities/pcb-assembly-capabilities), [assembly FAQ](https://jlcpcb.com/help/article/pcb-assembly-faqs), [BOM format](https://jlcpcb.com/help/article/bill-of-materials-for-pcb-assembly), [CPL format](https://jlcpcb.com/help/article/pick-place-file-for-pcb-assembly).
