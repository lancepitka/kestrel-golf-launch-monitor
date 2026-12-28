# mechanical

The metal parts that hold the unit together, designed in Autodesk Fusion. The cameras, the Raspberry Pi with its control board and the three IR LED boards all hang from one plate.

![Render of the full assembly, seen from below](assembly.png)

## Parts for one unit

| Part | Quantity | Size (mm) | Files |
|---|---|---|---|
| Camera plate | 1 | 420 x 100 x 9.5 | [STEP](camera-plate/camera-plate.step), [Fusion](camera-plate/camera-plate.f3d) |
| Camera bracket | 2 | 40 x 40 x 30, from 2 mm sheet | [STEP](camera-bracket/camera-bracket.step), [flat pattern DXF](camera-bracket/camera-bracket-flat.dxf), [Fusion](camera-bracket/camera-bracket.f3d) |
| LED mount | 2 | 99.8 x 53.2 x 10, from 2 mm sheet | [STEP](led-mount/led-mount.step), [flat pattern DXF](led-mount/led-mount-flat.dxf), [Fusion](led-mount/led-mount.f3d) |

The STEP file is the finished shape. The flat pattern is the outline to cut before bending, in mm, with the bend lines on the `BEND` layer: those are not cuts. The `.f3d` file is the editable original.

**Material:** not settled. The STEP files say steel for all three parts, but the [project notes](../docs/project-notes.md) call for 6061 aluminium for the plate. Tell the shop which you want; don't rely on the file. The flat patterns depend on the material and the shop's tooling, so ask the shop to check the bend allowance.

### Camera plate

[![Camera plate](camera-plate/camera-plate.png)](camera-plate/camera-plate.step)

| Feature | Size and position |
|---|---|
| Camera openings | 2, 37 x 34.5 mm, 300 mm apart centre to centre |
| Camera bracket holes | 3 x Ø3.5 beside each opening |
| Raspberry Pi holes | 4 x Ø3.5, 58 x 49 mm |
| LED mount holes | 4 x Ø5, 140 x 89.2 mm |
| Ceiling mount holes | 4 x Ø7, 77.8 mm square (110 mm bolt circle) |
| Cable hole | Ø30 |

### Camera bracket

[![Camera bracket](camera-bracket/camera-bracket.png)](camera-bracket/camera-bracket.step)

One 90° bend, with three Ø3.5 holes in each leg. One leg goes on the plate and the other on the side of the camera.

### LED mount

[![LED mount](led-mount/led-mount.png)](led-mount/led-mount.step)

The two mounts sit 140 mm apart and carry the three LED boards ([`PCB/LEDStrips`](../PCB/LEDStrips/)) between them. The middle board faces straight out from the plate and the outer two are tilted 7° away from it, to spread the light along the target line. Three Ø3.5 holes hold the boards and two Ø4 holes fix the mount to the plate.

## Not here

The camera's own STEP model belongs to Daheng and is not redistributed. Get it from VA Imaging's customer downloads page. Don't commit an assembly export that contains it.

The enclosure and calibration board drawings are not in the repository yet. They are listed in section 16 of the [project notes](../docs/project-notes.md).
