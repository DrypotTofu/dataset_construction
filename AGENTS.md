# Agent Notes

## Project layout

### Source code

- `src/domain/` holds the session, stream, annotation, Episode, quality,
  structured diagnostics (`diagnostics.py`), and middle-95% post-capture audit
  (`acquisition_audit.py`) models. `alignment/` holds timestamp matching and
  clock fitting, and `kinematics/` holds transforms and forward kinematics.
  Keep this layer independent of filesystem operations, SDKs, and the other
  project layers.
- `src/application/` orchestrates use cases. `acquisition/` manages recording
  sessions and defines the data-source contract. `alignment/`, `review/`,
  `annotation/`, `episode/`, and `export/` coordinate the dataset workflow.
  `analysis/`, `calibration/`, and `jobs/` hold analysis, calibration, and
  background task logic. The workbench is the entry point for cleaning,
  annotation, Episode acceptance, and export. The CLI exposes `adjust`,
  `annotate validate`, `session audit`, and `dataset check/generate/batch-export`. Application code depends on domain contracts and its
  own ports. Wire concrete adapters in infrastructure or at an entry point.
- `src/infrastructure/` implements integrations. `acquisition/` contains HWS,
  MVS, TwinCAT, and offline reserved-arm adapters, plus camera workers and
  preflight checks. `config/` loads settings, profiles, and exporter schemes,
  `persistence/` reads and writes compact session artifacts (`alignment/*/meta.json`,
  `annotations/workbench/state.json`, `session.json["capture_audit"]`) and task
  state, `video/` handles frame I/O (unified `by_source` Web preview cache) and
  video encoding, `process/` runs recording and background jobs, and
  `exporters/` implements LeRobot and Open-H. `runtime_paths.py` resolves
  source and installed paths.
- `src/interfaces/cli/` exposes the unified CLI, standalone capture and
  processing commands, and project-specific maintenance commands such as
  hardware preflight, LeRobot round-trip verification, and video composition.
  `src/interfaces/web/` contains the FastAPI app and launcher, API routers in
  `routers/`, and browser assets in `static/`.
- `src/resources/` is the package for bundled resources. The build hook copies
  YAML and JSON from `config/` into the wheel's `resources/configs/`. Edit
  templates under `config/` and resolve them with
  `infrastructure.runtime_paths.config_path()`.

### Repository files

- `config/acquisition/` holds the production YAML and hardware examples.
  `config/processing/` holds alignment and cleanup parameters.
  `config/exporters/` holds LeRobot profiles. `config/vocabularies/` holds
  workbench vocabularies and versions retained for annotation locks. [Configuration index](config/README.md)
- `docs/architecture/` explains module boundaries and records migrations.
  `docs/guides/` covers acquisition, runtime paths, and troubleshooting.
  `docs/reference/` contains annotation and kinematics references.
  `docs/reports/` and `docs/archive/` preserve reports and historical material.
  [Documentation index](docs/README.md)
- `tools/` is flat. It contains the `build_py.py` wheel build hook, Windows
  network and camera inventory scripts, and their README. Put commands that
  use project code under `src/interfaces/cli/`. The repository has no
  `tests/` directory. [Tool index](tools/README.md)
- `run_acquisition.py` and `start_web_platform.bat` are the root recording and
  Web entry points. `pyproject.toml` configures packaging, package data and
  installed commands. `environment.yml` defines the Conda environment and
  `requirements.txt` lists dependencies for pip installation. `.gitignore`
  excludes generated and machine-local files.

### Local files

Git ignores `data/`, `log/`, and `var/`. Create runtime directories on demand.

- `data/sessions/` is the default location for recordings and their derived
  artifacts. `data/calibrations/` holds default calibration output.
  `data/state/` holds Web settings, stop markers, and job state.
  `data/cache/` holds generated previews. `data/reference/` holds local SDK
  reference copies.
- `log/` holds project runtime logs. Use `log_dir()` for Web, acquisition,
  worker, job, diagnostics, and process-level MVS logs. The vendor's Windows
  logging service has its own machine-level configuration. [Runtime guide](docs/guides/runtime.md)
- `var/tmp/` holds Agent scratch files. Keep runtime state, caches, and logs in
  their respective directories above.

## What to update when making changes

| Change | Related files and checks |
| --- | --- |
| Root layout, module moves, or public commands | Update the structure and examples in `README.md` and this file. Record renamed public paths in `docs/architecture/migration-map.md` and update the affected guide or tool index. |
| Device sources, YAML fields, or timestamp semantics | Check the source registry, domain config rules, YAML loader, default YAML and affected examples. Update `docs/guides/acquisition.md` and check the relevant hardware preflight or offline acquisition entry point. |
| Session layout, artifact format, or export contract | Update the affected producers and readers together, including Web, CLI and exporters where applicable. Tag temporary old-session fallbacks with `# LEGACY-COMPAT(remove-after-v2): ...` and document new or migrated output paths in the relevant guide. |
| Quality checks, audit rules, or Web diagnostics | Register stable `E-`/`W-` error codes and Chinese copy in `src/domain/diagnostics.py`, preserve frame-reuse human-review exemptions (`_FRAME_REUSE_CHECKS`), and verify rendering via `renderDiagnosticItem`. |
| Default configuration, dependencies, or wheel assets | Edit templates under `config/`. For dependency or packaging changes, update `pyproject.toml`, `environment.yml`, and `requirements.txt` as applicable. Check that the installed wheel contains the affected config or Web assets and exposes the documented commands. |
| State, cache, or log locations | Update `src/infrastructure/runtime_paths.py`, its consumers, `.gitignore` and `docs/guides/runtime.md` as applicable. Check paths from both the source checkout and the installed wheel, including worker subprocesses. |
| Web entry point or launcher | Update the launch instructions in `README.md` and `docs/guides/runtime.md`. Verify the Windows launcher and its log hints. Save batch files as GBK with CRLF. |

## Environment

Activate the `SurgDataColl` Conda environment defined in `environment.yml`.
Use `python -m pip install -e . --no-deps` to install the top-level packages.

## Acquisition

`run_acquisition.py` delegates to `interfaces.cli.acquisition`. Implement new
sources under `infrastructure.acquisition`, subclass
`application.acquisition.base_source.DataSource`, and add its builder to
`SOURCE_BUILDERS` in `infrastructure.acquisition.registry`. For a source that
needs a separate writer, register it in `WRITER_FACTORIES`. The YAML loader
and session layout helpers live in `infrastructure.config.acquisition` and
`infrastructure.persistence.session_layout`.

HWS selects by `device_name`. MVS selects by `ip_address`. Each camera uses a
distinct `stream_id`. Omitting an MVS `fps` leaves the device setting intact.
The alignment grid is configured separately. Recordings automatically run the
middle-95% post-capture completeness audit (`session.json["capture_audit"]`,
exit code `2` on failure while retaining data; re-runnable via
`datacollection session audit`). [Acquisition guide](docs/guides/acquisition.md)
