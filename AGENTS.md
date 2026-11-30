# Agent Notes

## Project layout

- `src/domain/` contains models and pure rules. Keep filesystem calls, SDKs,
  UI modules, and application imports out of this layer.
- `src/application/` coordinates acquisition, alignment, annotation, Episode
  building, review, calibration, and export. Application code imports domain
  contracts and accepts adapter dependencies through its own ports. Wire the
  concrete implementations in infrastructure or at an entry point.
- `src/infrastructure/` contains SDK adapters, runtime paths, video, persistence,
  process control, and dataset format implementations.
- `src/interfaces/` contains FastAPI and the command-line entry points.
- `config/` is the editable configuration tree. The wheel build snapshots it
  into `resources/configs/`. Resolve product paths with
  `infrastructure.runtime_paths`.
- `tools/` holds manually run utilities. `tests/run_tests.py` runs deterministic
  tests, with hardware tests opt-in.
- `data/` contains recordings and outputs. `var/` holds local logs, state,
  caches, and scratch files.

## Environment

Activate the `SurgDataColl` Conda environment defined in `environment.yml`.
Use `python -m pip install -e . --no-deps` to install the top-level packages.

## Acquisition

`run_acquisition.py` delegates to `interfaces.cli.acquisition`. Implement new
sources under `infrastructure.acquisition`, subclass
`application.acquisition.base_source.DataSource`, and register the source and
any writer in `infrastructure.acquisition.registry`. The YAML loader and
session layout helpers live in `infrastructure.config.acquisition` and
`infrastructure.persistence.session_layout`.

HWS selects by `device_name`. MVS selects by `ip_address`. Each camera uses a
distinct `stream_id`. Omitting an MVS `fps` leaves the device setting intact.
The alignment grid is configured separately. See [the acquisition guide](docs/guides/acquisition.md).

Use GBK with CRLF for Windows batch launchers.
