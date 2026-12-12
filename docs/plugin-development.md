# Develop an OmniBCI plugin

This guide describes the implemented **Plugin API v1** author workflow. Install the selected OmniBCI host release in your Python 3.14 environment; it supplies `omnibci.sdk` (with PEP 561 `py.typed`) and `omnibci-plugin`. No separate SDK runtime is needed. The executable [Decoder starter](../examples/decoder_plugin/) is exercised by automated tests and embedded in the app's offline guide.

## Choose a Contribution

A Package is an immutable release archive. Each Contribution in `manifest.toml` declares one capability; mixed-kind packages are supported and UI categories are derived directly from `contributions[*].kind`. Installing or enabling a package never executes its code.

| Kind | Owning module | Required role behavior |
| --- | --- | --- |
| `acquisition` | Acquisition | Fixed `trigger_mode` (`"events"` / `"level"`), async connect/observe/start/read (`SourceChunk`)/stop/disconnect; optional `resume_mode` & checkpoints. |
| `epoch_detector` | Processing | `detect(chunk: SourceChunk)` returning ordered `EpochBoundary` records. |
| `filter` | Processing | Whole-window `apply(data, pre_trigger_data)` preserving shape/layout; optional `setup()`/`teardown()`. |
| `decoder` | Processing | `decode(filtered_window, is_final: bool = False) -> Prediction \| Abstention \| None`; optional `setup()`/`begin_epoch()`/`should_decode()`/`teardown()`. |
| `paradigm` | Stimulation | `setup(renderer, trigger)`, `present_trial(params)`, `render_frame(elapsed_seconds: float)`, `is_presenting()`; optional `present_result(prediction)` (default no-op), `teardown()`, `required_refresh_rate_hz`. |
| `trigger` | Stimulation | `send(event_id)` and `clear()` on the renderer owner thread; optional `setup()`/`teardown()`. |
| `effector` | Actuation | `execute(action_id: str, confidence: float \| None = None)` and `quiesce()` through one serial owner; optional `setup()`/`teardown()`. |

Use the [API reference](plugin-api-v1.md) for exact signatures and invariants.

## Write the files and imports

Keep `manifest.toml` at the selected project root. Reference your Python module, optional parameter schema, and packaged resources from the manifest. No registry decorator, build hook, `setup.py`, or plugin wheel is needed.

Import only from `omnibci.sdk` (plus the standard library and declared installed distributions). `omnibci.sdk` exposes 13 public names:
- **7 role ABCs**: `SignalSource`, `TriggerEmitter`, `EpochDetector`, `Filter`, `Decoder`, `Paradigm`, `Effector`
- **6 value types**: `SignalInfo`, `ChannelDescriptor`, `SourceChunk`, `EpochBoundary`, `Prediction`, `Abstention`

Role constructors receive keyword arguments (`parameters`, `resource_root`, and `input_signal` for processing roles) and automatically store typed `self.parameters: dict[str, object]`, `self.resource_root: Path`, and (for processing roles) `self.input_signal: SignalInfo`. Stateless plugins can omit `__init__` entirely and still pass `mypy`; override `__init__` only when validating constructor inputs or computing local attributes:

```python
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from omnibci.sdk import (
    Abstention,
    ChannelDescriptor,
    Decoder,
    Effector,
    EpochBoundary,
    EpochDetector,
    Filter,
    Paradigm,
    Prediction,
    SignalInfo,
    SignalSource,
    SourceChunk,
    TriggerEmitter,
)


# 1. Acquisition source (provenance defaults to "user-declared"; set "device-reported" or
#    "file-reported" only when observe() reads actual device/file hardware metadata).
class DemoSource(SignalSource):
    trigger_mode = "events"
    provenance = "device-reported"

    async def connect(self) -> None: ...

    async def observe(self) -> SignalInfo:
        # ChannelDescriptor defaults signal_type="eeg", unit="uV", and unique names
        # automatically receive channel_id=name ("Oz", "O1") for stable remapping.
        return SignalInfo(250, (ChannelDescriptor("Oz"), ChannelDescriptor("O1")))

    async def start_stream(self) -> None: ...
    async def read_chunk(self) -> SourceChunk | None:
        return SourceChunk(np.zeros((2, 25), dtype=np.float32), np.zeros(25, dtype=np.int64))
    async def stop_stream(self) -> None: ...
    async def disconnect(self) -> None: ...


# 2. Processing roles (inherit self.input_signal, self.parameters, self.resource_root)
class NonZeroStartDetector(EpochDetector):
    def detect(self, chunk: SourceChunk) -> tuple[EpochBoundary, ...]:
        return tuple(
            EpochBoundary(int(i), "start", int(chunk.events[i]))
            for i in np.flatnonzero(chunk.events > 0)
        )


class MeanBaselineFilter(Filter):
    def apply(self, data: NDArray, pre_trigger_data: NDArray) -> NDArray:
        if pre_trigger_data.shape[1] == 0:
            return data
        return data - pre_trigger_data.mean(axis=1, keepdims=True)


class ThresholdDecoder(Decoder):
    def decode(self, filtered_window: NDArray, is_final: bool = False) -> Prediction | Abstention | None:
        needed = int(self.input_signal.sample_rate)
        if filtered_window.shape[1] < needed:
            return Abstention("short epoch") if is_final else None
        return Prediction(target_id=1, confidence=0.9)


# 3. Stimulation & Actuation roles (colors use (r, g, b[, a]); rects use NDC (x, y, w, h))
class FlashParadigm(Paradigm):
    def setup(self, renderer: Any, trigger: Any) -> None:
        self._renderer = renderer
        self._trigger = trigger

    def present_trial(self, parameters: Mapping[str, object]) -> None:
        target_id = parameters.get("target_id")
        if type(target_id) is int:
            self._trigger.send(target_id)

    def render_frame(self, elapsed_seconds: float) -> None:
        self._renderer.clear((0.0, 0.0, 0.0, 1.0))
        self._renderer.draw_rect((-0.25, -0.25, 0.5, 0.5), (1.0, 1.0, 1.0, 1.0))

    def is_presenting(self) -> bool:
        return False


class SerialEffector(Effector):
    def execute(self, action_id: str, confidence: float | None = None) -> None: ...
    def quiesce(self) -> None: ...
```

- `self.parameters` is the selected Contribution's validated `dict` copy (with any `"format": "path"` strings resolved on the executing node).
- `self.resource_root` points to the verified package root; locate packaged assets beneath it rather than using the working directory.
- `self.input_signal` describes only the mapped signal rows and positive `float` sample rate (`µV`/`μV` normalized to `uV`). Unique non-generated channel names automatically become stable `channel_id`s; unnamed placeholder rows (`name_provenance="generated"`) have no electrode identity and must be mapped by zero-based `source_channel_index`.
- Static AST validation rejects imports from private `omnibci.*` modules and relative imports escaping the package root. Do not vendor `omnibci`.
- Acquire heavy/device resources in `connect()`/`setup()` and release partial initialization in `disconnect()`/`teardown()`. Do not mutate borrowed NumPy arrays in place.
- Declare `manifest_version = 1`, `api_version = "1"`, lowercase `publisher` / `id` / `contribution_id`, exact dot-numeric `version`, and kind-specific declarations (`trial_schema` for paradigms, `actions` for effectors, optional `configuration` / `channel_requirements` / `targets`) as documented in [Plugin API v1 §8](plugin-api-v1.md#8-manifest-schema-validation-and-packaging).

## Writing a Decoder plugin

Open **Plugins → Decoder developer guide** in the console for this offline reference and the actual starter files. The executable [Oz Polarity Demo](../examples/decoder_plugin/) is validated, installed, and executed in repository tests (demonstrating the interface rather than a validated BCI classifier).

### Starter project layout

```text
my-decoder/
  manifest.toml          # Required at the project / ZIP root
  decoder.py             # Implementation named by the entrypoint
  default.schema.json    # Parameters, defaults, and validation
  README.md              # Usage, model assumptions, and validation notes
  assets/                # Optional packaged model resources
```

Only `manifest.toml` has a prescribed filename; the manifest references the other paths.

### Channel requirements and `processing_input`

Declare `kind = "decoder"`, a package-relative `module:Class` entrypoint, and optional `[contributions.channel_requirements]` (omitted defaults to empty requirements; omitted `[contributions.configuration]` defaults to `schema_version = 1` and an empty closed object):

| Field | Meaning |
| --- | --- |
| `description` | Explain the model's assumptions; this text does not run validation. |
| `signal_type` | Optional type required for every final input channel, such as `eeg`. |
| `min_count` | Minimum signal-channel count after mapping, excluding the event row. |
| `min_sample_rate` | Optional positive minimum sample rate (Hz) validated during preview and execution preparation. |
| `required_names` | Required name subset; extra channels are allowed and order is not prescribed. |
| `default_names` | Ordered label suggestions for mapping. Names alone do not identify source rows. |

Names match the final mapped inputs exactly. Additional assumptions about exact channel order, units, or sample rate belong in constructor validation against `input_signal`.

Configuration owns `processing_input`: source selection, order, renamed outputs, and declarations for unknown signal types (do not duplicate channel preferences in `parameters`). An empty `outputs` list uses all source signal channels; individual rows use `source_channel_id` for identified electrodes or zero-based `source_channel_index` for unnamed/generated rows (such as `CH1..CH9` on Scan 4.5), excluding the event row:

```json
{"name": "Oz", "source_channel_id": "Oz", "signal_type": "eeg"}
```

Preview and runtime preparation reject missing rows, duplicate source selection, and incompatible layouts. Offline Profiles remain unverified until a source descriptor is available.

### Decoder lifecycle and window semantics

| Method | Required behavior |
| --- | --- |
| `__init__(self, *, input_signal: SignalInfo, parameters=..., resource_root=...)` | Initialize local state and check mapped input assumptions. Calling `super().__init__(...)` stores `self.input_signal`, `self.parameters`, and `self.resource_root`. Stateless decoders can omit `__init__`. |
| `setup(self)` | Optional hook (default no-op). Load reusable model resources once per binding. |
| `begin_epoch(self)` | Optional hook (default no-op). Reset working state for every epoch, including repeated event IDs. |
| `should_decode(self, raw_window)` | Optional hook (default `True`). Return a boolean readiness result on the accumulated window before filters. |
| `decode(self, filtered_window, is_final: bool = False) -> Prediction \| Abstention \| None` | Return `Prediction`, `Abstention`, or `None`; calling it may update working state. |
| `teardown(self)` | Optional hook (default no-op). Release resources, including after partially failed setup. |

- `raw_window` and `filtered_window` are borrowed read-only NumPy arrays shaped **signal channels × samples**, without pre-trigger samples or an event row. `should_decode()` runs before the ordered Filter chain; `decode()` sees the post-filter accumulated window. (Pre-trigger buffering is passed to `Filter.apply(data, pre_trigger_data)` only.)
- `Prediction` ends collection of the current epoch and publishes a decoded trial (`target_id` is a safe integer in `0 .. 2**53 - 1`; `confidence` is `None` or finite in `[0, 1]`). The decoder never receives ground-truth event labels.
- `Abstention(detail=...)` ends either an ordinary or final call immediately as `no_result` (`reason = "decoder_abstained"`, `detail` up to 256 chars) with zero feedback or actuation.
- Returning `None` keeps collection open on an ordinary call (`is_final=False`), whereas on a closing-boundary final call (`is_final=True`, which bypasses `should_decode()`) it closes the epoch once as `no_result` (`end_marker` or `next_start`). Handle short and non-finite windows explicitly.
- Stream drain retains the readiness gate and checks for pending samples so unchanged windows are not decoded twice.

### Verify decoder behavior

The starter tests cover static installation, mapped/reordered named inputs, missing required channels, short/forced/non-finite windows, unchanged borrowed arrays, and end-to-end File Reader → Decoder → Logger correlation. For stateful models, also test repeated epochs, `None` returns, partial setup failure, `teardown()`, and live candidate replacement. Validate decoding accuracy on actual datasets and measure hardware/display timing directly on target equipment.

## Validate and package

From the repository root, with the host environment active:

```sh
omnibci-plugin validate examples/decoder_plugin
omnibci-plugin package examples/decoder_plugin --output dist/oz-polarity-demo.zip
```

You can also run `python -m omnibci.plugin_cli` with the same arguments. Select the directory containing `manifest.toml` and place output archives outside that directory.

Both commands run identical static manifest, JSON Schema, and AST import checks without executing plugin code. Archives have deterministic order, timestamps, and permissions; VCS metadata, virtual environments, caches, bytecode, and `.omnibci-dev` are excluded; symlinks and vendored `omnibci` namespaces are rejected.

## Develop a fixed snapshot

Create a JSON file mapping module names to their current configuration objects (`expected_revision`, `settings`, `bindings`). Use `expected_revision: null`; every run begins with isolated configuration. Decoder bindings require `processing_input`, and Effector bindings accept `target_mapping`.

This example runs the tested Decoder starter with the built-in File Reader and epoch detector. Replace `data_file_path` with an existing recording path whose mapped EEG channels include `Oz`:

```json
{
  "acquisition": {
    "expected_revision": null,
    "settings": {},
    "bindings": [{
      "slot": "acquisition.source",
      "selection": {"package_id": "omnibci.file_reader", "contribution_id": "default", "version": "0.1.0"},
      "parameters": {"data_file_path": "/absolute/path/recording.cnt", "file_reader_chunk_size": 1000}
    }]
  },
  "processing": {
    "expected_revision": null,
    "settings": {"ALGORITHM.baseline_duration": 0.0},
    "bindings": [
      {
        "slot": "processing.decoder",
        "selection": {"package_id": "example.oz-polarity-demo", "contribution_id": "oz-polarity", "version": "0.1.0"},
        "parameters": {},
        "processing_input": {"schema_version": 2, "outputs": []}
      },
      {
        "slot": "processing.epoch_detector",
        "selection": {"package_id": "omnibci.default_epoch_detector", "contribution_id": "default", "version": "0.1.0"},
        "parameters": {}
      }
    ]
  }
}
```

Relative `"format": "path"` strings in `--configuration` resolve against the configuration file's directory during development, and against the executing node's configuration directory (`OMNIBCI_CONFIG_DIR` or platform user config dir) at runtime.

```sh
omnibci-plugin develop examples/decoder_plugin --contribution oz-polarity --configuration /absolute/path/development.json --command-timeout 60
```

- `--command-timeout` sets the host command timeout for this isolated run (default 10 s).
- The command prints the fixed snapshot path/SHA-256 and starts the normal API at `http://127.0.0.1:8002` (`--port` overrides).
- Use repeated `--companion /path/release.zip` arguments for non-builtin companions.
- Modules start through normal host lifecycles without auto-reading, dispatching trials, or replaying device commands.

## Edit, stop, restart

Press Ctrl+C (or Ctrl+Break on Windows) and wait for confirmed shutdown. Clean runs remove their `.omnibci-dev/run-*` snapshot automatically; unconfirmed shutdown retains the run directory for diagnostics without blocking later runs. Edit source and relaunch for a fresh snapshot and digest (no hot reload).

Development is not an OS security sandbox; plugins execute under the operator-trusted host model.

## Share or install a release

Increment `package.version` whenever distributed bytes change, package with `omnibci-plugin package`, and install via **Plugins → Install ZIP…** (or a signed market repository). Enable the exact version, select the Contribution in its owning module, and Connect/Start. Packages targeting another OS can be installed, enabled, and configured on the controller while execution checks run on the target node before import.
