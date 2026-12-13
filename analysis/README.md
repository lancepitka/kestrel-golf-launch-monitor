# analysis

Analysis service that runs on the golf simulator PC. Python package `kestrel.analysis`.

It will compute ball and marker centroids, the stereo 3D solve, speed, launch angles, spin and club path from each shot bundle the Pi sends, then pass the shot to the golf simulator. See sections 2, 10.9 and 10.15 of `docs/project-notes.md`.

| Part | Status |
|---|---|
| `sinks/opengolfsim.py`: OpenGolfSim output (Developer API, TCP port 3111) | Built; tested against the stand-in server, not yet against the real app |
| `sinks/` GSPro Open Connect output | Not started |
| Ball detection, stereo, launch, spin, club | Not started |
| Service that receives shot bundles from the Pi | Not started |

Settings are in `config/analysis.toml`.
