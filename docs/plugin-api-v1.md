# Plugin API v1 Domain Contracts

This document specifies the implemented **Plugin API v1** Python contracts: the canonical 29-name `omnibci.sdk` export surface, single-argument context construction, value invariants, and role lifecycles. The docstrings and type annotations on the exported symbols in [omnibci/sdk/__init__.py](../omnibci/sdk/__init__.py) and [omnibci/domain/ports/](../omnibci/domain/ports/) are normative. See the [manifest guide](plugin-manifest.md) for `manifest.toml` and schema rules, the [developer guide](plugin-development.md) for author workflows (`validate`, `package`, `develop`), the [decoder guide](decoder-plugin-development.md) for the runnable starter, and [validation](validation.md) for automated and physical-device verification.

Terminology follows the [manifest guide](plugin-manifest.md): a **Package** declares **Contributions**; an owning **Module Host** constructs their **Instances**. The seven public role classes are contracts implemented by Contribution entry-point classes, and their methods are invoked on Instances with positional arguments. Package, catalog, profile, and binding identities stay outside the SDK.

## 1. Scope and compatibility rules

- Keep the public API sufficient for all seven contribution kinds. Reducing exposed types does not remove checkpoint/resume, preview, channel mapping, baseline correction, trial feedback, output settlement, or package/configuration management.
- Pass only a role-scoped context (`PluginContext` or `ProcessingContext`) carrying the plugin's validated parameters, its own verified resource directory, and (for processing roles) the mapped `SignalInfo`. Keep module, revision, connection, and generation identities and global configuration in the host.
- Invoke constructors and role callbacks with **positional arguments** so authors may choose parameter names freely and future `1.x` hosts can add optional fields to frozen `kw_only=True` context/info records without breaking `1.0` plugins.
- Use normal Python exceptions (`ValueError`/`TypeError` for invalid values, ordinary exceptions for runtime failures). The host owns error categories, command receipts, and operational identity; no SDK exception hierarchy exists.
- `omnibci.sdk` is a thin public export path over canonical domain contracts, depending only on the Python standard library and NumPy. The package ships a PEP 561 `py.typed` marker (`omnibci/py.typed`).

## 2. Public export inventory

[omnibci.sdk](../omnibci/sdk/__init__.py) exports **29 public names** (`__all__`), each backed directly by its canonical domain definition (or constant/alias):

| Group | Public names | Purpose |
| --- | --- | --- |
| Version | `API_VERSION` (`"1"`) | Exact Plugin API major contract identifier. |
| Contribution roles (7) | `SignalSource`, `Filter`, `Decoder`, `EpochDetector`, `Paradigm`, `TriggerEmitter`, `Effector` | Base ABCs implemented by the seven contribution kinds. |
| Construction contexts (2) | `PluginContext`, `ProcessingContext` | Frozen single-argument constructor contexts. |
| Signal layout & acquisition (5) | `SignalInfo`, `ChannelDescriptor`, `SourceChunk`, `SourceObservation`, `SourceCheckpoint` | Typed layouts, separate signal/event chunks, inspection, and checkpoints. |
| Processing info & results (6) | `FilterInfo`, `DecodeInfo`, `Prediction`, `Abstention`, `DecodeResult`, `EpochBoundary` | Per-call info, ordered boundaries, and all three decoder outcomes (`Prediction \| Abstention \| None`). |
| Stimulation & drawing (7) | `ParadigmCapabilities`, `FrameInfo`, `RenderSurface`, `Color`, `Rect`, `TextureHandle`, `TriggerOutput` | Capabilities borrowed during setup, frame clock, drawing primitives, and trigger output. |
| Actuation (1) | `ActionCommand` | Resolved effector action with optional confidence. |

The following remain host-private: internal `SignalChunk` timestamps/counters, internal epoch buffers, host-enriched `Classification`, source/connection/generation IDs, configuration revisions, mapping plans, fingerprints, command envelopes, runtime receipts, artifact locks, event buses, workers, repositories, and the full host `Renderer` protocol.

## 3. Construction and allowed inputs

The loader constructs every plugin with a single positional `context` argument (`cls(context)`). Every role ABC provides a concrete default `__init__(self, context)` that accepts and ignores the context so stateless subclasses need not override `__init__`.

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class PluginContext:
    parameters: Mapping[str, object]
    resource_root: Path


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessingContext(PluginContext):
    input_signal: SignalInfo
```

- **Acquisition, Paradigm, TriggerEmitter, Effector** receive `PluginContext`.
- **EpochDetector, Filter, Decoder** receive `ProcessingContext` (which adds `input_signal: SignalInfo`).

| Field | Required boundary |
| --- | --- |
| `parameters` | Independent, schema-validated copy of this contribution's JSON parameters after schema defaults and recursive `"format": "path"` resolution on the executing node. |
| `resource_root` | Verified read-only package root directory on the executing node. Never use the process working directory to locate packaged assets. |
| `input_signal` | Prepared mapped `SignalInfo` describing the actual signal rows delivered to processing roles. |
| Runtime capabilities | Drawing (`RenderSurface`) and trigger (`TriggerOutput`) enter `Paradigm.setup(capabilities: ParadigmCapabilities)` — never the constructor. |

Constructors initialize local state only; I/O, device claims, model loading, and texture uploads belong in `connect()` / `setup()`. Module import must have no side effects.

## 4. Shared values and invariants

### Signal layout

```python
@dataclass(frozen=True, slots=True)
class ChannelDescriptor:
    index: int
    name: str
    channel_id: str = field(kw_only=True)
    signal_type: str = "unknown"
    unit: str | None = None
    name_provenance: str | None = None


@dataclass(frozen=True, slots=True)
class SignalInfo:
    sample_rate: float
    channels: tuple[ChannelDescriptor, ...]

    @property
    def signal_channel_count(self) -> int: ...
```

- `sample_rate` is a positive finite `float` (rejecting `bool`; positive `int` values are normalized to `float`).
- `channels` is nonempty with contiguous zero-based `index` values, unique stable `channel_id`s, normalized lowercase `signal_type`, optional `unit` where Unicode micro-volt spellings `µV` (U+00B5) and `μV` (U+03BC) normalize to ASCII `uV` without altering sample values, and `name_provenance` in `(None, "generated")`.
- Legacy event-row properties (`trigger_row_index`, `output_row_count`) are not part of `SignalInfo`; events travel in their own vector on `SourceChunk`.

### `SourceChunk`, ownership, and safe-integer IDs

```python
@dataclass(frozen=True, slots=True, kw_only=True)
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
    target_id: int               # safe integer in [0, 2**53 - 1]
    confidence: float | None = None  # finite in [0.0, 1.0] or None


@dataclass(frozen=True, slots=True, kw_only=True)
class Abstention:
    detail: str = ""             # str (TypeError otherwise), len <= 256 (ValueError otherwise)


DecodeResult: TypeAlias = Prediction | Abstention | None


@dataclass(frozen=True, slots=True, kw_only=True)
class EpochBoundary:
    offset: int                  # 0 <= offset < N
    kind: Literal["start", "end"]
    event_id: int | None         # safe integer in [1, 2**53 - 1] for "start"; None for "end"
```

## 5. Role contracts

All role callbacks return `None` unless a return type is specified; returning a non-`None` value (such as `False`) or an unawaited coroutine from a synchronous callback fails the contract.

### Default hooks summary

| Role | Required abstract methods | Optional hooks with concrete defaults |
| --- | --- | --- |
| `SignalSource` | `trigger_mode`, `connect`, `observe`, `start_stream`, `read_chunk`, `stop_stream`, `disconnect` | `resume_mode = "restart-only"`, `checkpoint() -> None`, `restore_checkpoint()` (raises `NotImplementedError`) |
| `EpochDetector` | `detect(chunk)` | — |
| `Filter` | `apply(data, info)` | `setup()`, `teardown()` |
| `Decoder` | `decode(filtered_window, info)` | `setup()`, `begin_epoch()`, `should_decode(raw_window) -> True`, `teardown()` |
| `Paradigm` | `setup(capabilities)`, `present_trial(parameters)`, `render_frame(frame)`, `is_presenting()` | `required_refresh_rate_hz = None`, `present_result(prediction)` (no-op), `teardown()` |
| `TriggerEmitter` | `send(event_id)`, `clear()` | `setup()`, `teardown()` |
| `Effector` | `execute(command)`, `quiesce()` | `setup()`, `teardown()` |

### 5.1 `SignalSource` (Acquisition)

```python
class SignalSource(ABC):
    def __init__(self, context: PluginContext) -> None: ...

    @property
    @abstractmethod
    def trigger_mode(self) -> Literal["events", "level"]: ...

    @property
    def resume_mode(self) -> Literal["restart-only", "live-current", "checkpoint"]:
        return "restart-only"

    @abstractmethod
    async def connect(self) -> None: ...
    @abstractmethod
    async def observe(self) -> SourceObservation: ...
    @abstractmethod
    async def start_stream(self) -> None: ...
    @abstractmethod
    async def read_chunk(self) -> SourceChunk | None: ...
    @abstractmethod
    async def stop_stream(self) -> None: ...
    @abstractmethod
    async def disconnect(self) -> None: ...
    def checkpoint(self) -> SourceCheckpoint | None: return None
    def restore_checkpoint(self, checkpoint: SourceCheckpoint) -> None: raise NotImplementedError(...)
```

- `trigger_mode` and `resume_mode` are fixed after construction without I/O. In `"level"` mode, `TriggerEdgePreprocessor` normalizes held levels across chunk boundaries (`7, 7, 8, 8` → `7, 0, 8, 0`) on `events`.
- `observe()` returns `SourceObservation(native_text=..., signal_info=..., native_event=..., provenance=..., layout_error=...)`. When native metadata is readable without a valid layout, `signal_info=None` with a nonempty `layout_error` (≤ 4096 chars).
- One `read_chunk()` is active at a time; returning `None` signals clean EOF. Cancellation settles the pending read before `stop_stream()` / `checkpoint()` / `disconnect()`.
- Checkpoint sources return `SourceCheckpoint(resource_id=..., resource_revision=..., state=...)` (≤ 65536 JSON bytes) while connected and stopped; `restore_checkpoint()` stages resumption at the next undelivered sample.

### 5.2 `EpochDetector` (Processing)

```python
class EpochDetector(ABC):
    def __init__(self, context: ProcessingContext) -> None: ...

    @abstractmethod
    def detect(self, chunk: SourceChunk) -> tuple[EpochBoundary, ...]: ...
```

The host normalizes `chunk.events` to `int64` before calling `detect(chunk)` positionally with read-only views. Returned boundaries must have integer offsets in `[0, N)`, sorted by ascending offset with `"end"` before `"start"` on ties, at most one boundary of each kind per offset, and at most `2 * N` entries.

### 5.3 `Filter` (Processing)

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class FilterInfo:
    pre_trigger_data: np.ndarray  # always 2D (C, P); P == 0 when absent


class Filter(ABC):
    def __init__(self, context: ProcessingContext) -> None: ...
    def setup(self) -> None: ...
    @abstractmethod
    def apply(self, data: np.ndarray, info: FilterInfo) -> np.ndarray: ...
    def teardown(self) -> None: ...
```

- Ordered filters run `setup()` once per binding before `Decoder.setup()`, and `teardown()` once per entered instance in reverse order (decoder first, then filters in reverse) on stop, replacement, or partial setup failure (including the failing instance).
- `apply(data, info)` transforms the whole accumulated post-trigger window `(C, N)` (not incremental samples). `info.pre_trigger_data` is always a 2D read-only `(C, P)` reference (`P == 0` when absent), identical for every filter stage.
- Returned arrays must match `(C, N)` and one of the 11 accepted sample dtypes.

### 5.4 `Decoder` (Processing)

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class DecodeInfo:
    is_final: bool


class Decoder(ABC):
    def __init__(self, context: ProcessingContext) -> None: ...
    def setup(self) -> None: ...
    def begin_epoch(self) -> None: ...
    def should_decode(self, raw_window: np.ndarray) -> bool: return True
    @abstractmethod
    def decode(self, filtered_window: np.ndarray, info: DecodeInfo) -> DecodeResult: ...
    def teardown(self) -> None: ...
```

- `should_decode(raw_window)` sees the accumulated post-trigger window before filters and must return a Python or NumPy boolean scalar. A closing boundary bypasses `should_decode()` and calls `decode(filtered_window, DecodeInfo(is_final=True))`.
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
class RenderSurface(Protocol):
    @property
    def viewport_size(self) -> tuple[int, int]: ...  # framebuffer pixels; (0, 0) when minimized
    def refresh_rate_hz(self) -> float | None: ...   # nominal monitor Hz or None
    def upload_texture(self, image: np.ndarray) -> TextureHandle: ...
    def release_texture(self, handle: TextureHandle) -> None: ...
    def clear(self, color: Color = Color(0.0, 0.0, 0.0)) -> None: ...
    def draw_texture(self, handle: TextureHandle, rect: Rect) -> None: ...
    def draw_rect(self, rect: Rect, color: Color) -> None: ...


class TriggerOutput(Protocol):
    def send(self, event_id: int) -> None: ...
    def clear(self) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class ParadigmCapabilities:
    renderer: RenderSurface
    trigger: TriggerOutput


@dataclass(frozen=True, slots=True, kw_only=True)
class FrameInfo:
    elapsed_seconds: float


class Paradigm(ABC):
    required_refresh_rate_hz: float | None = None

    def __init__(self, context: PluginContext) -> None: ...
    @abstractmethod
    def setup(self, capabilities: ParadigmCapabilities) -> None: ...
    @abstractmethod
    def present_trial(self, parameters: Mapping[str, object]) -> None: ...
    def present_result(self, prediction: Prediction) -> None: ...  # default no-op for open-loop paradigms
    @abstractmethod
    def render_frame(self, frame: FrameInfo) -> None: ...
    @abstractmethod
    def is_presenting(self) -> bool: ...
    def teardown(self) -> None: ...
```

- All paradigm and trigger methods run serially on the renderer owner thread. `render_frame()` must be synchronous and return `None`; async overrides or non-`None` returns fail before frame submission.
- `required_refresh_rate_hz` validates nominal monitor refresh rate at startup (requiring positive window-monitor overlap) before `trigger.setup()` or `paradigm.setup()`.
- `present_trial(parameters)` receives a validated copy matching `trial_schema` without default insertion.
- `present_result(prediction)` receives a validated `Prediction(target_id=..., confidence=...)` forwarded across local or external peer transport. Malformed feedback payloads are logged and discarded; if a plugin's `present_result()` raises, the rendering window stays open while the error is logged and reported via `StimulationAck(command="PresentResult", status="error", message=...)`.

### 5.6 `Effector` (Actuation)

```python
@dataclass(frozen=True, slots=True, kw_only=True)
class ActionCommand:
    action_id: str
    confidence: float | None = None


class Effector(ABC):
    def __init__(self, context: PluginContext) -> None: ...
    def setup(self) -> None: ...
    @abstractmethod
    def execute(self, command: ActionCommand) -> None: ...
    @abstractmethod
    def quiesce(self) -> None: ...
    def teardown(self) -> None: ...
```

- The actuation host validates incoming intents (`target_id` in `0 .. 2**53 - 1`), preserves latest-wins queue superseding before target mapping (`superseded` → `unmapped`), translates bound targets through the operator's `TargetMapping` into `ActionCommand(action_id=..., confidence=...)`, and passes `command` positionally to `execute(command)`.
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

`omnibci.sdk` uses an unversioned import path for the `1.x` major line (`API_VERSION = "1"`). An unchanged `1.0` plugin whose declared `platforms`, `package.engines.omnibci`, and `[package.requires]` constraints are met must continue to load and preserve its observable behavior on every `1.x` host:

| Evolution surface | 1.x compatibility rule |
| --- | --- |
| New host inputs | Added only as defaulted `kw_only=True` fields on existing context/info dataclasses (`PluginContext`, `ProcessingContext`, `FilterInfo`, `DecodeInfo`, `ParadigmCapabilities`, `FrameInfo`, `ActionCommand`). Existing callbacks never gain positional or keyword parameters. |
| New hooks | Added only as concrete base methods whose default reproduces `1.0` behavior exactly. |
| New plugin outputs | Plugin-returned dataclasses (`Prediction`, `Abstention`, `SourceChunk`, `SourceObservation`) gain only defaulted fields; omitted fields retain `1.0` meaning for the entire major. |
| Value ranges & dtypes | ID bounds (`0 .. 2**53 - 1`), accepted dtypes, and validation limits start strict; widening within `1.x` is compatible, narrowing is breaking. |
| New roles | Introduced as a new `contributions[*].kind`; packages using a new kind declare the first supporting host in `package.engines.omnibci` so older hosts reject them before import. |

Within a compatible release line, `target_id` and `action_id` keep their behavioral meaning: display labels may change, whereas a different physical action requires a new `action_id`. When a Profile upgrades to a package version that removes an `action_id`, saved bindings referencing that ID require explicit operator rebinding or removal before activation. Any future per-action arguments require explicit opt-in from the selected action declaration, and unsupported binding arguments are rejected before activation.

See [plugin-manifest.md](plugin-manifest.md#identity-and-version-grammar) for the distinct roles of `manifest_version`, `package.api_version`, `package.engines.omnibci`, `package.version`, and `configuration.schema_version`.
