# tools

Command-line tools. Python package `kestrel.tools`.

## kestrel-fake-shot

Sends one made-up shot to the golf simulator. Use it to check the connection and to settle the sign conventions.

```
uv run kestrel-fake-shot --speed 70 --vla 12 --hla 5 --spin 2800 --axis 10
```

Angles use kestrel's convention: a positive `--hla` starts the ball **left** of the target line, and a positive `--axis` curves it **left**. If the simulator shows the opposite, flip `hla_positive` or `spin_axis_positive` under `[sinks.opengolfsim]` in `config/analysis.toml`.

`--mph` gives the speed in mph instead of m/s. `--host` and `--port` override the config.
