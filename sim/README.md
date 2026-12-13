# sim

Simulated rig for development without hardware. Python package `kestrel.sim`, command `kestrel-sim`.

Each piece of hardware gets a stand-in that the real code talks to through the same interface. See section 10.12 of `docs/project-notes.md`.

| Stand-in | Replaces | Status |
|---|---|---|
| `ogs_server.py` | OpenGolfSim's Developer API | Built |
| Shot model and renderer | Ball, club, lenses, sensor, strobe | Not started |
| Simulated camera | Daheng MER2 through gxipy | Not started |
| Simulated controller | STM32 control board | Not started |

```
uv run kestrel-sim ogs-server            # listen on 127.0.0.1:3111 and print what arrives
```

The carry distance the stand-in server reports is a drag-free estimate, not a ball-flight model.
