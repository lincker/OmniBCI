# Develop an OmniBCI plugin

This guide describes the implemented **Plugin API v1** author workflow. Install the selected OmniBCI host release in your Python 3.14 environment; it supplies `omnibci.sdk` (with PEP 561 `py.typed`) and `omnibci-plugin`. No separate SDK runtime is needed. The executable [Decoder starter](../examples/decoder_plugin/) is exercised by automated tests and embedded in the app's offline guide.

## Choose a Contribution

A Package is an immutable release archive. Each Contribution in `manifest.toml` declares one capability; mixed-kind packages are supported and UI categories are derived directly from `contributions[*].kind`. Installing or enabling a package never executes its code.

| Kind | Owning module | Required role behavior |
| --- | --- | --- |
| `acquisition` | Acquisition | Fixed `trigger_mode` (`"events"` / `"level"`), async connect/observe/start/read (`SourceChunk`)/stop/disconnect; optional `resume_mode` & checkpoints. |
| `epoch_detector` | Processing | `detect(chunk: SourceChunk)` returning ordered `EpochBoundary` records. |
| `filter` | Processing | Whole-window `apply(data, info: FilterInfo)` preserving shape/layout; optional `setup()`/`teardown()`. |
| `decoder` | Processing | `decode(filtered_window, info: DecodeInfo) -> DecodeResult` (`Prediction`, `Abstention`, or `None`); optional `setup()`/`begin_epoch()`/`should_decode()`/`teardown()`. |
| `paradigm` | Stimulation | `setup(capabilities: ParadigmCapabilities)`, `present_trial(params)`, `render_frame(frame: FrameInfo)`, `is_presenting()`; optional `present_result(prediction)` (default no-op), `teardown()`, `required_refresh_rate_hz`. |
| `trigger` | Stimulation | `send(event_id)` and `clear()` on the renderer owner thread; optional `setup()`/`teardown()`. |
| `effector` | Actuation | `execute(command: ActionCommand)` and `quiesce()` through one serial owner; optional `setup()`/`teardown()`. |

Use the [API reference](plugin-api-v1.md) for exact signatures and invariants.

## Write the files and imports

Keep `manifest.toml` at the selected project root. Reference your Python module, optional parameter schema, and packaged resources from the manifest. No registry decorator, build hook, `setup.py`, or plugin wheel is needed.

Import only from `omnibci.sdk` (plus the standard library and declared installed distributions). Every role receives a single positional `context` argument; stateless plugins may inherit the base constructor:

```python
from omnibci.sdk import PluginContext, ProcessingContext

# Acquisition, Paradigm, TriggerEmitter, or Effector
def __init__(self, context: PluginContext) -> None:
    self.params = context.parameters
    self.assets = context.resource_root / "assets"

# Decoder, Filter, or EpochDetector
def __init__(self, context: ProcessingContext) -> None:
    self.params = context.parameters
    self.assets = context.resource_root / "assets"
    self.input_signal = context.input_signal
```

- `context.parameters` is the selected Contribution's validated copy (with any `"format": "path"` strings resolved on the executing node).
- `context.resource_root` points to the verified package root; locate packaged assets beneath it rather than using the working directory.
- `context.input_signal` describes only the mapped signal rows and positive `float` sample rate (`µV`/`μV` normalized to `uV`).
- Static AST validation rejects imports from private `omnibci.*` modules and relative imports escaping the package root. Do not vendor `omnibci`.
- Acquire heavy/device resources in `connect()`/`setup()` and release partial initialization in `disconnect()`/`teardown()`. Do not mutate borrowed NumPy arrays in place.
- Declare `manifest_version = 1`, `api_version = "1"`, lowercase `publisher` / `id` / `contribution_id`, exact dot-numeric `version`, and kind-specific declarations (`trial_schema` for paradigms, `actions` for effectors, optional `configuration` / `channel_requirements` / `targets`) as documented in [plugin-manifest.md](plugin-manifest.md).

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
