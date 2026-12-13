# Plugin API v1 Domain Contracts

This document specifies the implemented **Plugin API v1** contracts: the canonical 13-name `omnibci.sdk` Python export surface, keyword-argument role construction, value invariants, role lifecycles, and the `manifest.toml` v1 / JSON Schema / static AST validation / packaging rules. The docstrings and type annotations on the exported symbols in [omnibci/sdk/__init__.py](../omnibci/sdk/__init__.py) and [omnibci/domain/ports/](../omnibci/domain/ports/) are normative. See the [developer guide](plugin-development.md) for author workflows (`validate`, `package`, `develop`) and the runnable Decoder starter.

Terminology follows Section 8 below: a **Package** declares **Contributions**; an owning **Module Host** constructs their **Instances**. The seven public role classes are contracts implemented by Contribution entry-point classes. Package, catalog, profile, and binding identities stay outside the SDK.

## 1. Scope and compatibility rules

- Keep the public API sufficient for all seven contribution kinds without wrapper boilerplate. Checkpoint/resume, preview, channel mapping, baseline correction, trial feedback, output settlement, and package/configuration management work directly over plain Python primitives, NumPy arrays, and the six core value types.
- Pass only role-scoped keyword inputs (`parameters`, `resource_root`, and `input_signal` for processing roles) carrying the plugin's validated parameters, its own verified resource directory, and the mapped `SignalInfo`. Keep module, revision, connection, and generation identities and global configuration in the host.
- Invoke role callbacks with **positional arguments** so authors may choose parameter names freely while keeping signatures direct and free of single-field wrapper classes.
- Use normal Python exceptions (`ValueError`/`TypeError` for invalid values, ordinary exceptions for runtime failures). The host owns error categories, command receipts, and operational identity; no SDK exception hierarchy exists.
- `omnibci.sdk` is a thin public export path over canonical domain contracts, depending only on the Python standard library and NumPy. The package ships a PEP 561 `py.typed` marker (`omnibci/py.typed`).

## 2. Public export inventory

[omnibci.sdk](../omnibci/sdk/__init__.py) exports **13 public names** (`__all__`), each backed directly by its canonical domain definition:

| Group | Public names | Purpose |
| --- | --- | --- |
| Contribution roles (7) | `SignalSource`, `TriggerEmitter`, `EpochDetector`, `Filter`, `Decoder`, `Paradigm`, `Effector` | Base ABCs implemented by the seven contribution kinds. |
| Signal layout & acquisition (3) | `SignalInfo`, `ChannelDescriptor`, `SourceChunk` | Typed signal layouts and separated signal/event chunks. |
| Processing boundaries & outcomes (3) | `EpochBoundary`, `Prediction`, `Abstention` | Ordered epoch boundaries and explicit decoder outcomes (`Prediction \| Abstention \| None`). |

The following remain host-private: internal `SignalChunk` timestamps/counters, internal `SourceObservation` / `SourceCheckpoint` / `ActionCommand` host records, internal `RenderSurface` / `TriggerOutput` host protocols, epoch buffers, host-enriched `Classification`, source/connection/generation IDs, configuration revisions, mapping plans, fingerprints, command envelopes, runtime receipts, artifact locks, event buses, workers, and repositories.

## 3. Construction and allowed inputs

The loader constructs every plugin with keyword arguments (`cls(**kwargs)`). Every role ABC provides a concrete `__init__` that validates its arguments and stores detached attributes on `self`, so stateless subclasses need not override `__init__`.

```python
# Non-processing roles: SignalSource, TriggerEmitter, Paradigm, Effector
def __init__(
    self,
    *,
    parameters: Mapping[str, object] = ...,
    resource_root: Path = Path("."),
) -> None: ...  # stores self.parameters (dict) and self.resource_root (Path)

# Processing roles: EpochDetector, Filter, Decoder
def __init__(
    self,
    *,
    input_signal: SignalInfo,
    parameters: Mapping[str, object] = ...,
    resource_root: Path = Path("."),
) -> None: ...  # stores self.input_signal, self.parameters, and self.resource_root
```

| Input | Required boundary |
| --- | --- |
| `parameters` | Independent, schema-validated `dict` copy of this contribution's JSON parameters after schema defaults and recursive `"format": "path"` resolution on the executing node. |
| `resource_root` | Verified read-only package root directory on the executing node. Never use the process working directory to locate packaged assets. |
| `input_signal` | Prepared mapped `SignalInfo` describing the actual signal rows delivered to processing roles. |
| Runtime capabilities | Drawing (`renderer`) and trigger (`trigger`) enter `Paradigm.setup(renderer, trigger)` — never the constructor. |

Constructors initialize local state only; I/O, device claims, model loading, and texture uploads belong in `connect()` / `setup()`. Module import must have no side effects.

## 4. Shared values and invariants

### Signal layout

```python
@dataclass(frozen=True, slots=True)
class ChannelDescriptor:
    name: str
    signal_type: str = "eeg"
    unit: str | None = "uV"
    index: int | None = field(default=None, kw_only=True)
    channel_id: str | None = field(default=None, kw_only=True)
    name_provenance: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class SignalInfo:
    sample_rate: float
    channels: tuple[ChannelDescriptor, ...]

    @property
    def signal_channel_count(self) -> int: ...


# Typical named EEG layout (defaults to signal_type="eeg", unit="uV", channel_id=name):
eeg_info = SignalInfo(250, (ChannelDescriptor("Oz"), ChannelDescriptor("O1")))

# Unnamed protocol rows (must be mapped by source_channel_index):
raw_rows = SignalInfo(
    500,
    tuple(
        ChannelDescriptor(f"CH{i + 1}", signal_type="unknown", unit=None, name_provenance="generated")
        for i in range(8)
    ),
)
```

- `sample_rate` is a positive finite `float` (rejecting `bool`; positive `int` values are normalized to `float`).
- `ChannelDescriptor` defaults `signal_type="eeg"` and `unit="uV"` for common EEG sources; sources whose wire protocol does not report channel type or physical unit pass `signal_type="unknown", unit=None` explicitly.
- When `index` is omitted (`None`), `SignalInfo` auto-populates contiguous zero-based `index = 0..C-1`. When `channel_id` is omitted (`None`), `SignalInfo` defaults `channel_id` to `name` whenever `name_provenance != "generated"` and `name` is unique in `channels`, and falls back to positional `f"channel-{idx}"` for generated or duplicate names. Generated or duplicate-named channels without an explicit stable `channel_id` must be bound by `source_channel_index` (row-index mode) rather than `source_channel_id`. Serialized descriptors (`from_dict`) require a valid integer `index` and non-empty string `channel_id`. Explicit indices and IDs are validated for contiguity (`0..C-1`) and uniqueness.
- Unicode micro-volt spellings `µV` (U+00B5) and `μV` (U+03BC) normalize to ASCII `uV` without altering sample values; `name_provenance` is in `(None, "generated")`.
- Legacy event-row properties (`trigger_row_index`, `output_row_count`) are not part of `SignalInfo`; events travel in their own vector on `SourceChunk`.

### `SourceChunk`, ownership, and safe-integer IDs

```python
@dataclass(frozen=True, slots=True)
class SourceChunk:
    samples: np.ndarray  # shape (C, N), C >= 1, N >= 1
    events: np.ndarray   # shape (N,), exact integers in [0, 2**53 - 1]
```

- `samples` must be a plain (non-masked) 2D NumPy array `(C, N)` with `C >= 1, N >= 1` and one of the 11 accepted `<= 8`-byte real numeric dtypes (`float16`, `float32`, `float64`, `int8`, `int16`, `int32`, `int64`, `uint8`, `uint16`, `uint32`, `uint64`). `bool`, `complex`, `> 8`-byte, and object dtypes are rejected. `NaN` in signal rows is permitted.
- `events` must be a plain (non-masked) 1D NumPy array of length `N` with one of the 8 accepted `<= 8`-byte integer dtypes (`int8`..`int64`, `uint8`..`uint64`), every entry within `0 .. 2**53 - 1` (`MAX_SAFE_INT`, ensuring lossless JSON/JavaScript precision). `0` denotes no event.
- Within a single `start_stream()` run, `samples.dtype` must remain fixed; changing sample dtype after stream start fails as a source error.
- Source reads transfer ownership to the host. The host lends **read-only** views to `EpochDetector`, `Filter`, and `Decoder`; plugins must copy any data they retain or mutate.
- All portable target and event IDs (`Prediction.target_id`, `EpochBoundary.event_id`, `DecoderTarget`, `TargetBinding`, REST/WS IDs) enforce the safe-integer bound `0 .. 2**53 - 1` (`event_id` starts at `1`).

### Predictions, abstentions, and boundaries

```python
@dataclass(frozen=True, slots=True)
class Prediction:
    target_id: int                   # safe integer in [0, 2**53 - 1]
    confidence: float | None = None  # finite in [0.0, 1.0] or None


@dataclass(frozen=True, slots=True)
class Abstention:
    detail: str = ""                 # str (TypeError otherwise), len <= 256 (ValueError otherwise)


@dataclass(frozen=True, slots=True)
class EpochBoundary:
    offset: int                              # 0 <= offset < N
    kind: Literal["start", "end"] = "start"
    event_id: int | None = None              # safe integer in [1, 2**53 - 1] for "start"; None for "end"
```

## 5. Role contracts

All role callbacks return `None` unless a return type is specified; returning a non-`None` value (such as `False`) or an unawaited coroutine from a synchronous callback fails the contract.

### Default hooks summary

| Role | Required abstract methods | Optional attributes & hooks with concrete defaults |
| --- | --- | --- |
| `SignalSource` | `trigger_mode`, `connect`, `observe`, `start_stream`, `read_chunk`, `stop_stream`, `disconnect` | `resume_mode = "restart-only"`, `provenance = "user-declared"`, `native_metadata() -> ""`, `checkpoint() -> None`, `restore_checkpoint()` (raises `NotImplementedError`) |
| `EpochDetector` | `detect(chunk)` | — |
| `Filter` | `apply(data, pre_trigger_data)` | `setup()`, `teardown()` |
| `Decoder` | `decode(filtered_window, is_final=False)` | `setup()`, `begin_epoch()`, `should_decode(raw_window) -> True`, `teardown()` |
| `Paradigm` | `setup(renderer, trigger)`, `present_trial(parameters)`, `render_frame(elapsed_seconds)`, `is_presenting()` | `required_refresh_rate_hz = None`, `present_result(prediction)` (no-op), `teardown()` |
| `TriggerEmitter` | `send(event_id)`, `clear()` | `setup()`, `teardown()` |
| `Effector` | `execute(action_id, confidence=None)`, `quiesce()` | `setup()`, `teardown()` |

### 5.1 `SignalSource` (Acquisition)

```python
class SignalSource(ABC):
    parameters: dict[str, object]
    resource_root: Path
    provenance: Literal["device-reported", "file-reported", "protocol-defined", "user-declared"] = "user-declared"

    def __init__(self, *, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...

    @property
    @abstractmethod
    def trigger_mode(self) -> Literal["events", "level"]: ...

    @property
    def resume_mode(self) -> Literal["restart-only", "live-current", "checkpoint"]:
        return "restart-only"

    @abstractmethod
    async def connect(self) -> None: ...
    @abstractmethod
    async def observe(self) -> SignalInfo: ...
    def native_metadata(self) -> str: return ""
    @abstractmethod
    async def start_stream(self) -> None: ...
    @abstractmethod
    async def read_chunk(self) -> SourceChunk | None: ...
    @abstractmethod
    async def stop_stream(self) -> None: ...
    @abstractmethod
    async def disconnect(self) -> None: ...
    def checkpoint(self) -> dict[str, object] | None: return None
    def restore_checkpoint(self, checkpoint: Mapping[str, object]) -> None: raise NotImplementedError(...)
```

- `trigger_mode`, `resume_mode`, and `provenance` are fixed without I/O. `provenance` defaults to `"user-declared"` so sources that echo configuration parameters remain `"unverified"` until a driver explicitly declares `"device-reported"`, `"file-reported"`, or `"protocol-defined"`. In `"level"` mode, `TriggerEdgePreprocessor` normalizes held levels across chunk boundaries (`7, 7, 8, 8` → `7, 0, 8, 0`) on `events`.
- `observe()` returns `SignalInfo` for the connected stopped source. `native_metadata() -> str` reads cached diagnostic text without new device I/O; if `native_metadata()` raises an exception, the host logs a warning and falls back to `""` without invalidating a valid `observe()` result. If a valid layout is unavailable, `observe()` raises `ValueError` or `NotImplementedError`; the host records a non-empty normalized `layout_error` (≤ 4096 chars).
- One `read_chunk()` is active at a time; returning `None` signals clean EOF. Cancellation settles the pending read before `stop_stream()` / `checkpoint()` / `disconnect()`.
- Checkpoint sources return `{"resource_id": str, "resource_revision": str, "state": dict[str, object]}` (`state` ≤ 65536 JSON bytes) while connected and stopped; `restore_checkpoint(checkpoint)` stages resumption at the next undelivered sample.

### 5.2 `EpochDetector` (Processing)

```python
class EpochDetector(ABC):
    input_signal: SignalInfo
    parameters: dict[str, object]
    resource_root: Path

    def __init__(self, *, input_signal: SignalInfo, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...

    @abstractmethod
    def detect(self, chunk: SourceChunk) -> tuple[EpochBoundary, ...]: ...
```

The host normalizes `chunk.events` to `int64` before calling `detect(chunk)` positionally with read-only views. Returned boundaries must have integer offsets in `[0, N)`, sorted by ascending offset with `"end"` before `"start"` on ties, at most one boundary of each kind per offset, and at most `2 * N` entries.

### 5.3 `Filter` (Processing)

```python
class Filter(ABC):
    input_signal: SignalInfo
    parameters: dict[str, object]
    resource_root: Path

    def __init__(self, *, input_signal: SignalInfo, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...
    def setup(self) -> None: ...
    @abstractmethod
    def apply(self, data: np.ndarray, pre_trigger_data: np.ndarray) -> np.ndarray: ...
    def teardown(self) -> None: ...
```

- Ordered filters run `setup()` once per binding before `Decoder.setup()`, and `teardown()` once per entered instance in reverse order (decoder first, then filters in reverse) on stop, replacement, or partial setup failure (including the failing instance).
- `apply(data, pre_trigger_data)` transforms the whole accumulated post-trigger window `(C, N)` (not incremental samples). `pre_trigger_data` is always a 2D read-only `(C, P)` reference (`P == 0` when absent), identical for every filter stage.
- Returned arrays must match `(C, N)` and one of the 11 accepted sample dtypes.

### 5.4 `Decoder` (Processing)

```python
class Decoder(ABC):
    input_signal: SignalInfo
    parameters: dict[str, object]
    resource_root: Path

    def __init__(self, *, input_signal: SignalInfo, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...
    def setup(self) -> None: ...
    def begin_epoch(self) -> None: ...
    def should_decode(self, raw_window: np.ndarray) -> bool: return True
    @abstractmethod
    def decode(self, filtered_window: np.ndarray, is_final: bool = False) -> Prediction | Abstention | None: ...
    def teardown(self) -> None: ...
```

- `should_decode(raw_window)` sees the accumulated post-trigger window before filters and must return a Python or NumPy boolean scalar. A closing boundary bypasses `should_decode()` and calls `decode(filtered_window, True)`.
- Decision table:

| Call kind | Return value | Host action |
| --- | --- | --- |
| Ordinary (`is_final=False`) | `Prediction` | Closes epoch as `decoded` (`reason="prediction"`), emits `TrialCompleted` + feedback + actuation. |
| Ordinary (`is_final=False`) | `Abstention(detail=...)` | Closes epoch immediately as `no_result` (`reason="decoder_abstained"`, verbatim `detail`), releases buffer, emits zero feedback/actuation; subsequent unmarked chunks do not interrupt it. |
| Ordinary (`is_final=False`) | `None` | Keeps epoch open for more samples. |
| Final (`is_final=True`) | `Prediction` | Closes epoch as `decoded` (`reason="prediction"`, `forced=True`), emits `TrialCompleted` + feedback + actuation. |
| Final (`is_final=True`) | `Abstention(detail=...)` | Closes epoch as `no_result` (`reason="decoder_abstained"`, verbatim `detail`), zero feedback/actuation. |
| Final (`is_final=True`) | `None` | Closes epoch once as `no_result` with the closing boundary cause (`"end_marker"` or `"next_start"`). |

### 5.5 Drawing, trigger, and `Paradigm` (Stimulation)

```python
class Paradigm(ABC):
    required_refresh_rate_hz: float | None = None
    parameters: dict[str, object]
    resource_root: Path

    def __init__(self, *, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...
    @abstractmethod
    def setup(self, renderer: Any, trigger: Any) -> None: ...
    @abstractmethod
    def present_trial(self, parameters: Mapping[str, object]) -> None: ...
    def present_result(self, prediction: Prediction) -> None: ...  # default no-op for open-loop paradigms
    @abstractmethod
    def render_frame(self, elapsed_seconds: float) -> None: ...
    @abstractmethod
    def is_presenting(self) -> bool: ...
    def teardown(self) -> None: ...
```

- `setup(renderer, trigger)` lends the host drawing surface (`viewport_size`, `refresh_rate_hz()`, `upload_texture(image)`, `release_texture(handle)`, `clear(color)`, `draw_texture(handle, rect)`, `draw_rect(rect, color)`) and trigger output (`send(event_id)`, `clear()`). Rectangles use 4-tuples `(x, y, w, h)` in NDC (`-1..1`), and colors use 3- or 4-tuples `(r, g, b[, a])` in `0.0..1.0`.
- All paradigm and trigger methods run serially on the renderer owner thread. `render_frame(elapsed_seconds)` receives a non-negative monotonic `float`, must be synchronous, and must return `None`.
- `required_refresh_rate_hz` validates nominal monitor refresh rate at startup (requiring positive window-monitor overlap) before `trigger.setup()` or `paradigm.setup()`.
- `present_trial(parameters)` receives a validated copy matching `trial_schema` without default insertion.
- `present_result(prediction)` receives a validated `Prediction(target_id=..., confidence=...)`. If a plugin's `present_result()` raises, the rendering window stays open while the error is logged and reported via `StimulationAck(command="PresentResult", status="error", message=...)`.

### 5.6 `TriggerEmitter` (Stimulation)

```python
class TriggerEmitter(ABC):
    parameters: dict[str, object]
    resource_root: Path

    def __init__(self, *, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...
    def setup(self) -> None: ...
    @abstractmethod
    def send(self, event_id: int) -> None: ...
    @abstractmethod
    def clear(self) -> None: ...
    def teardown(self) -> None: ...
```

- `setup`, `send`, `clear`, and `teardown` run on the host's rendering owner thread. The host clears trigger output during startup and before teardown.

### 5.7 `Effector` (Actuation)

```python
class Effector(ABC):
    parameters: dict[str, object]
    resource_root: Path

    def __init__(self, *, parameters: Mapping[str, object] = ..., resource_root: Path = Path(".")) -> None: ...
    def setup(self) -> None: ...
    @abstractmethod
    def execute(self, action_id: str, confidence: float | None = None) -> None: ...
    @abstractmethod
    def quiesce(self) -> None: ...
    def teardown(self) -> None: ...
```

- The actuation host validates incoming intents (`target_id` in `0 .. 2**53 - 1`), preserves latest-wins queue superseding before target mapping (`superseded` → `unmapped`), translates bound targets through the operator's `TargetMapping` into a declared `action_id` and optional `confidence`, and calls `execute(action_id, confidence)` positionally.
- Unbound targets acknowledge `"unmapped"` with zero `execute()` calls and unchanged settlement state.
- `Actuator` serializes `setup`, `execute`, `quiesce`, and `teardown` on one worker thread. Required `quiesce()` must confirm prior physical work has finished or been safely cancelled; failed quiescence stays visible after teardown.

## 6. Failures and resource ownership

| Owner | Required execution discipline |
| --- | --- |
| Acquisition | One asynchronous read at a time; join it before stop, checkpoint, or disconnect. |
| Processing | Ordered detector/filter/decoder calls; one active epoch; `Filter.setup()` then `Decoder.setup()`, reverse-order `teardown()` once per entered instance. |
| Stimulation | Marshal trial/result input, readiness, drawing, and trigger operations to the renderer owner thread; `paradigm.teardown()` → `trigger.clear()` → `trigger.teardown()` → `renderer.shutdown()`. |
| Actuation | One execution owner for `setup`, `execute`, `quiesce`, and `teardown`; keep transport/heartbeat responsive. |

## 7. Compatibility guarantees across 1.x

`omnibci.sdk` uses an unversioned import path for the `1.x` major line (`api_version = "1"` in `manifest.toml`). An unchanged `1.0` plugin whose declared `platforms`, `package.engines.omnibci`, and `[package.requires]` constraints are met must continue to load and preserve its observable behavior on every `1.x` host:

| Evolution surface | 1.x compatibility rule |
| --- | --- |
| Role callbacks & constructors | Existing `1.0` constructor keyword sets (`parameters`, `resource_root`, plus `input_signal` on processing roles) and callback signatures remain fixed across `1.x`. |
| New hooks | Added only as concrete base methods whose default reproduces `1.0` behavior exactly. |
| Value dataclasses | Exported dataclasses (`SignalInfo`, `ChannelDescriptor`, `SourceChunk`, `EpochBoundary`, `Prediction`, `Abstention`) gain only defaulted fields; omitted fields retain `1.0` meaning for the entire major. |
| Value ranges & dtypes | ID bounds (`0 .. 2**53 - 1`), accepted dtypes, and validation limits start strict; widening within `1.x` is compatible, narrowing is breaking. |
| New roles | Introduced as a new `contributions[*].kind`; packages using a new kind declare the first supporting host in `package.engines.omnibci` so older hosts reject them before import. |

Within a compatible release line, `target_id` and `action_id` keep their behavioral meaning: display labels may change, whereas a different physical action requires a new `action_id`. When a Profile upgrades to a package version that removes an `action_id`, saved bindings referencing that ID require explicit operator rebinding or removal before activation.

See [Identity and version grammar](#identity-and-version-grammar) below for the distinct roles of `manifest_version`, `package.api_version`, `package.engines.omnibci`, `package.version`, and `configuration.schema_version`.

---

## 8. Manifest, Schema, Validation, and Packaging

A **Package** is the installation unit. A **Contribution** declares one selectable capability. An **Instance** is an object created by its owning module host. Plugin Management owns package files and enablement; Configuration owns parameter bindings; module hosts own execution and cleanup. Static discovery, validation, installation, enablement, and Profile editing never import or execute plugin Python.

### Manifest version 1

```toml
manifest_version = 1

[package]
id = "device_kit"
publisher = "example"
version = "1.0.0"
api_version = "1"
# Optional OS restriction: ["darwin", "linux", "win32"]
# platforms = ["darwin", "linux", "win32"]

# Optional host and distribution checks (evaluated on the executing node before import):
# [package.engines]
# omnibci = ">=1.0,<2"
# [package.requires]
# numpy = ">=2.0"

[[contributions]]
id = "reader"
kind = "acquisition"
entrypoint = "driver:Reader"
display_name = "Example Reader"

[contributions.configuration]
schema = "reader.schema.json"
schema_version = 1

[[contributions]]
id = "trigger"
kind = "trigger"
entrypoint = "driver:Trigger"
display_name = "Example Trigger"
```

The manifest belongs at the package/ZIP root.

### Identity and version grammar

- `manifest_version = 1` selects the document format. `api_version = "1"` selects the only supported plugin contract.
- `publisher`, `package.id`, `contributions[*].id`, and `actions[*].action_id` must match `^[a-z0-9][a-z0-9_-]{0,63}$` (lowercase ASCII). The package identity is `publisher.id`.
- `package.version` must be an exact dot-separated numeric release matching `^[0-9]+(?:\.[0-9]+)*$` (at most 128 characters, e.g. `1`, `0.1.0`, `1.2.3`). Pre-release and build-metadata suffixes are rejected in package identities.
- Configuration and runtime status identify every plugin strictly by `PluginSelection(package_id, contribution_id, version)` (canonical string `package_id/contribution_id@version`). No legacy `plugin_type` alias or implicit latest version exists.
- Removed legacy fields (`package.domain`, `package.host_version`, `contributions[*].payload_schemas`) are rejected by manifest validation. UI category filters are derived from `contributions[*].kind`.

| Version field | Contract it identifies |
| --- | --- |
| `manifest_version` | Package envelope grammar (`1`). Incompatible parser changes require a new format version. |
| `package.api_version` | Major plugin calling and behavioral contract (`"1"`). Only breaking SDK changes increment this major. |
| `package.engines.omnibci` | Minimum OmniBCI host release required for additive `1.x` features or newly introduced contribution kinds. |
| `package.version` | Exact distributed archive identity; increment whenever any distributed byte (code, schema, label, or asset) changes. |
| `configuration.schema_version` | Saved parameter structure version; increment when constructor parameters change shape or meaning in a migration-requiring way. |

### Role-specific declarations

- `contributions[*].kind` must be one of `acquisition`, `decoder`, `epoch_detector`, `filter`, `paradigm`, `trigger`, `effector`.
- `contributions[*].configuration` is **optional**. When omitted, it defaults to `schema_version = 1` and a closed empty object schema (`{"type": "object", "properties": {}, "additionalProperties": false}`).
- **Decoder (`kind = "decoder"`)**:
  - `channel_requirements` is optional (defaults to empty): `description`, `signal_type`, `min_count`, `min_sample_rate` (positive finite float), `required_names`, `default_names`.
  - `targets` is optional and advisory (`[{target_id, label}]`, unique safe integer `target_id` in `0 .. 2**53 - 1`), displayed as suggestions in the Actuation target-mapping UI.
- **Paradigm (`kind = "paradigm"`)**:
  - `trial_schema` is **required** (package-relative JSON Schema file path). Result feedback uses `Prediction` directly without a result schema.
  - Optional `controls` describe Web trial-batch controls referencing keys in `trial_schema`.
- **Effector (`kind = "effector"`)**:
  - `actions` is **required** and nonempty (`[{action_id, label, description?}]`, unique `action_id`). Runtime commands pass `(action_id, confidence)` directly to `Effector.execute(action_id, confidence)` without a command schema.

Unknown fields and invalid role declarations invalidate the whole manifest. Schema paths stay inside the package, exclude symlinks, and are bounded to 1 MiB.

### Parameter schemas and `"format": "path"`

Schemas use the [supported closed JSON Schema subset](../omnibci/application/plugin_management/schema.py): object root, `additionalProperties: false` on every object, finite numbers, bounded nesting/size, and no `$ref` or unknown keywords. Legacy `"x-widget"` is rejected.

- String fields representing filesystem paths declare `"format": "path"` (supported in configuration schemas only; rejected in `trial_schema`; unknown `format` values are rejected).
- Empty string `""` is permitted when `minLength` allows it and remains empty; whitespace-only path strings are rejected.
- Saved Profiles, module snapshots, node projections, and binding digests retain the original portable string. Before constructing the plugin on the executing node, the host recursively resolves non-empty relative `"format": "path"` strings against the node's active configuration directory (or the `--configuration` file's directory during `omnibci-plugin develop`).
- Constructor `parameters` receive schema defaults and an independent validated copy; `trial_schema` validates trial payloads without inserting defaults.

### Static AST validation and cross-OS admission

Static checks (`omnibci-plugin validate`, `package`, controller `install`, `enable`, and Profile editing) never execute plugin code:

1. **AST import check**: Parses original source bytes (`ast.parse(path.read_bytes())`) for every `.py` file in the package. Under `omnibci`, only `omnibci.sdk` (and `from omnibci import sdk`) is permitted; private host imports and relative imports escaping the package root are rejected.
2. **Cross-OS static admission**: Installing, enabling, and creating Profiles for packages targeting another OS (e.g. managing a `win32` plugin from macOS) succeed statically. Execution checks (`platforms`, `package.engines.omnibci`, `[package.requires]`) run on the **executing node** before importing plugin code.
3. **Host and dependency specifiers**: Optional `package.engines.omnibci` and `[package.requires]` require explicit comma-separated comparison operators (`>=`, `>`, `<=`, `<`, `==`, such as `">=1.0,<2"` or `"==1.0.0"`). Bare unprefixed versions are rejected. Eight host-internal distribution names (`omnibci`, `fastapi`, `uvicorn`, `starlette`, `pydantic`, `websockets`, `tomlkit`, `platformdirs`, matched case-insensitively with PEP 503 normalization) are **reserved** and rejected in `[package.requires]` during static validation (host constraints belong in `package.engines.omnibci`). `numpy` and `scipy` are the guaranteed baseline distributions and may still declare version bounds in `[package.requires]` alongside any other allowed Python distribution. On the executing node before import, declared constraints are matched against installed metadata via `importlib.metadata` and `packaging` PEP 440 semantics (supporting tags such as `2.6.0+cu124`); the host never installs dependencies automatically.
4. **Cross-node content pinning and readable logs**: Controller node projections pin per-slot expected `content_sha256` digests; external nodes verify local package bytes before import and report their receipt digests during peer handshake (`PeerIdentity.accepts()`). Executing-node logs format internal `_omnibci_plugin_<sha256>` module loggers with readable `package_id@version` labels alongside the owning module host.

### Packaging, installation, and legacy cleanup

- Use `omnibci-plugin validate PROJECT` and `omnibci-plugin package PROJECT --output ARCHIVE.zip`. Output archives must be outside `PROJECT`. Archives have deterministic order, timestamps, and permissions; VCS directories, virtual environments, caches, and `.omnibci-dev` are excluded; symlinks and vendored `omnibci` namespaces are rejected.
- Marketplace packages carry signed metadata without a `domain` field; installation verifies SHA-256 and archive rules identically to local ZIP upload.
- Installing an archive never enables or executes it. Changed bytes require a new `package.version`.
- Pre-v1 incompatible state cleanup is explicit and safe by default: running `omnibci-plugin clean-legacy` (optional `--plugin-dir` / `--config-dir`) **only inspects** legacy enablements, packages, profiles, and module files, printing JSON with `"applied": false` without modifying disk state. Running `omnibci-plugin clean-legacy --apply` disables legacy enablements and moves affected legacy packages, profiles, and module files into `legacy-backup/<timestamp>/` under the corresponding plugin/config root while preserving valid v1 entries. Re-run `omnibci-plugin clean-legacy` without `--apply` to confirm no legacy entries remain.
