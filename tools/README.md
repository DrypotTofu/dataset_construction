# `tools/`: manually operated maintenance and verification tools

This directory groups reusable utilities by purpose. Deterministic automated tests
belong in `tests/`; local settings, logs, caches and generated output belong in
`var/`, with recordings and datasets in `data/`.

Run commands from the repository root with the `SurgDataColl` environment.
Hardware probes may access real devices, and maintenance scripts may write data;
read each tool's usage and default options before running it.

## Layout

- **`diagnostics/`** — reusable capture, timing and result-analysis tools.
- **`probes/`** — focused hardware, Web and frontend probes, often requiring a
  running service or physical devices.
- **`benchmark/`** — performance and throughput measurements for ADS, image
  encoding and related I/O paths.
- **`verification/`** — manually operated regression, replay and smoke checks.
- **`fixtures/`** — persistent synthetic-session builders for manual probes.
- **`cli/`** — standalone command-line tools and the CLI entry point.
- **`packaging/`** — configuration snapshot generation for wheel builds.

## Examples

```powershell
# Python automated tests
python tests\run_tests.py --verbose

# Throughput benchmark
python tools\benchmark\benchmark_twincat.py

# Hardware preflight probe
python tools\probes\probe_hardware_preflight.py

# Web verification against a running local service
python tools\verification\web_regression.py

# Timestamp-synchronized grid video from a four-stream SDK session
python tools\cli\make_video.py data\sessions\SESSION var\output\preview.mp4

# Frontend state checks without opening a browser
node tools\probes\check_frontend_state.mjs
node tools\probes\check_ui_logic.mjs
```

Do not add generic automated test files here. Add unit, contract, integration and
regression tests under `tests/`; see `tests/README.md`.
