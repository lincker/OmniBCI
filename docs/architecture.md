# OmniBCI System Architecture

Updated: 2026-12-13.

This document describes the **current implemented architecture** of OmniBCI across its Python backend, multi-process real-time runtime, IPC protocols, plugin system, React web console, and Electron desktop application.

---

## 1. System Overview & Architectural Principles

OmniBCI is a cross-platform (macOS, Windows, Linux) brain-computer interface (BCI) framework supporting EEG signal acquisition, real-time preprocessing and decoding, visual stimulation, external-device actuation, plugin management, and unified Web/Desktop operation.

### Core Architectural Principles

1. **Clean Architecture & Domain-Driven Design (DDD):** Business contracts and domain models sit at the center; outer layers (`presentation`, `infrastructure`) depend inward on `application` and `domain` ports. Static dependency direction is continuously enforced by **17 `import-linter` contracts** in [pyproject.toml](../pyproject.toml) plus a manifest-driven recursive AST SDK import guard in [test_plugin_sdk.py](../tests/infrastructure/test_plugin_sdk.py), core layer types (`omnibci.domain`, `omnibci.sdk`, `omnibci.application`) are enforced by `mypy` in CI, and concrete bindings are assembled exclusively in the composition root ([omnibci/bootstrap.py](../omnibci/bootstrap.py)).
2. **Strict Separation of Data Plane and Control Plane:** Continuous, high-rate EEG sample chunks flow exclusively through a dedicated inter-process data channel ([DataManager](../omnibci/infrastructure/ipc/data_manager.py)) inside `NeuroEngine`, isolated from TCP control events, stimulus commands, and device acknowledgements hosted on the server-resident [IpcRuntime](../omnibci/infrastructure/ipc/runtime.py).
3. **Independent Subsystem Lifecycles & Explicit Ownership:** Starting the API server starts neither `NeuroEngine` nor any hardware/display host. `NeuroEngine` owns the signal data-plane workers (`Acquisition` and `Processing`), while `Stimulation` and `Actuation` run as independent output sessions ([OutputSession](../omnibci/application/services/output_session.py)) on `IpcRuntime`—capable of running standalone or linking into closed-loop `NeuroEngine` trials in any startup order. No process or channel is replaced until cleanup of the previous owner is confirmed.
4. **Immutable Runtime Snapshots & Optimistic Concurrency:** Workers and output hosts never read user TOML files or mutate global settings. Each transition materializes an explicit `settings_snapshot` stamped with SHA-256 content revisions (`engine_revision`, `module_revisions`), a session UUID (`CONFIG.generation`), and an `operation_id`. Conflicting edits are rejected via `expected_revision` checks, and runtime scopes are guarded by [RuntimeAdmission](../omnibci/application/runtime_admission.py).
5. **Zero-Import Plugin Discovery & Cryptographically Pinned Execution:** Plugin discovery ([catalog.py](../omnibci/infrastructure/plugin_management/catalog.py)) parses static `manifest.toml` and JSON Schema files without importing Python code. Execution prepares immutable package inventories, verifies per-file SHA-256 digests at import time ([loader.py](../omnibci/infrastructure/plugin_management/loader.py)), and records signed-off [PluginExecutionReceipt](../omnibci/application/plugin_management/execution.py) evidence.
6. **Single Active Server per OS Process:** At most one `FastAPI` / `AppContainer` lifespan may be active concurrently within a single OS process, enforced both at the FastAPI lifespan boundary (`ServerLogging._owner` in [server_logging.py](../omnibci/infrastructure/server_logging.py)) and directly inside `AppContainer.start()` / `_stop()` (`AppContainer._active_owner` raising `ControllerOwnershipError` in [bootstrap.py](../omnibci/bootstrap.py), released only after `IpcRuntime` cleanup and `NeuroEngine` thread exit). Process-level resources—the `omnibci` logger hierarchy, startup environment bindings such as `OMNIBCI_PLUGIN_DIR`, and `--desktop` standard-stream / OS process-tree ownership ([server.py](../omnibci/presentation/server.py), [process_tree.py](../omnibci/infrastructure/process_tree.py))—are intentionally owned once per process rather than multiplexed across concurrent in-process instances. Concurrent independent servers (e.g., Desktop alongside `omnibci-plugin develop`) isolate via separate OS processes and distinct `config_root` / `plugin_root` directories; sequential lifespans in one process (such as `pytest` suites) remain supported after prior teardown completes.

---

## 2. Subsystem & Deployment Architecture

### 2.1 High-Level Runtime Architecture

```mermaid
flowchart TB
    subgraph Clients["Operator Clients"]
        WebUI["React Web Console (Browser)"]
        DeskUI["Electron Desktop App (Renderer + Main Proxy)"]
    end

    subgraph ServerProc["OmniBCI Server Process"]
        subgraph Pres["Presentation Layer (FastAPI)"]
            MW["ApiAccessMiddleware + RequestGate"]
            Routers["13 REST Router Modules (/api/v1/* + /runtime/snapshot)"]
            WS["App-Scoped ResultsBroadcaster (app.state, /api/v1/ws/results)"]
        end

        subgraph App["Application Layer (Async-First)"]
            RuntimeCfg["RuntimeConfigurationService + RuntimeApplyCoordinator"]
            CfgSvc["ConfigurationService + PluginPackageService"]
            Admission["RuntimeAdmission (Scopes + Quarantine)"]
            EngSvc["NeuroEngineService"]
            StimSvc["StimulationAppService (OutputSession)"]
            ActSvc["ActuationAppService (OutputSession)"]
            Proj["RuntimeStateProjection (instance_id + revision)"]
            ResSvc["ResultsService + SignalSetupService"]
        end

        subgraph Foundations["Server-Resident Runtime Foundations"]
            NE["NeuroEngine Thread (Data-Plane Coordinator + Worker EventBus)"]
            IPC["IpcRuntime Thread (Control EventBus + PeerGateway)"]
        end
    end

    subgraph DataWorkers["EEG Signal Data Plane (Managed Subprocesses)"]
        AcqW["AcquisitionWorker (SignalSource + PreviewCapture)"]
        ProcW["SignalProcessingWorker (EpochDetector + Filters + Decoder)"]
    end

    subgraph OutputHosts["Independent Output Subsystems (Shared OutputNodeHost — Local or Remote LAN)"]
        StimP["Stimulation Host (OutputNodeHost + OpenGL/GLFW RenderLoop + Paradigm + Trigger)"]
        ActP["Actuation Host (OutputNodeHost + Latest-Value Mailbox + Actuator + Effector)"]
    end

    WebUI <-->|"REST + Cookie/Bearer + WS"| MW
    DeskUI <-->|"Main-Process Proxy + Stdin/Stdout JSONL"| MW
    MW --> Routers
    MW --> WS
    Routers --> App
    EngSvc --> NE
    StimSvc --> IPC
    ActSvc --> IPC
    EngSvc --> Proj
    StimSvc --> Proj
    ActSvc --> Proj
    Proj -.->|"RuntimeStateChanged"| WS
    NE <-->|"mp.Queue Commands / Events"| AcqW
    NE <-->|"mp.Queue Commands / Events"| ProcW
    AcqW -->|"DataManager (mp.Queue SignalChunk + Barriers)"| ProcW
    AcqW -.->|"PreviewChannel (Binary Frames)"| NE
    NE -.->|"TrialCompleted / EpochProcessed"| ResSvc
    NE -.->|"TrialCompleted"| WS
    NE -.->|"Generation-Checked Closed-Loop Bridge"| StimSvc
    NE -.->|"Generation-Checked Closed-Loop Bridge"| ActSvc
    IPC <-->|"Framed TCP PeerChannel (Port 8765)"| StimP
    IPC <-->|"Framed TCP PeerChannel + Watchdog (Port 8001)"| ActP
    IPC -.->|"StimulationAck"| WS
    ActSvc -.->|"ActuationFault / ActuationState"| WS
```

### 2.2 Supported Deployment Topologies

| Mode | Entrypoint(s) | Process & Network Topology |
| --- | --- | --- |
| **1. Standalone Web Server** | `uvicorn omnibci.presentation.main:app` or `python -m omnibci.presentation.server` + Browser | Single Server process on loopback or LAN; browser connects via same-origin proxy (Vite in dev, reverse proxy in prod). |
| **2. Desktop — Owned Local Server** | Electron App (**Start local service**) -> [server.py](../omnibci/presentation/server.py) `--desktop` | Electron spawns bundled CPython 3.14 on `127.0.0.1:0` with a per-launch random token over a private `stdin`/`stdout` JSONL control pipe and OS process-tree containment. |
| **3. Shared Multi-Client Server** | Independent Server + concurrent Web and Desktop (**Connect to existing service**) clients | Multiple clients share live Engine/output state and WebSocket results while optimistic `expected_revision` checks prevent silent config overwrites; one-click cross-module Session macro-orchestration targets single active operator control on the client ([session-runner.ts](../web/src/domain/session-runner.ts)), and closing any client leaves the Server running. |
| **4. Distributed Output Nodes** | Server (`auto_spawn = false`) + [run_stimulation.py](../scripts/run_stimulation.py) / [run_actuation.py](../scripts/run_actuation.py) | Remote display/device machines on a controlled laboratory LAN poll `/api/v1/config/nodes/{role}`, validate local plugins, complete a `PeerHello`/`PeerAccepted` TCP handshake with `IpcRuntime`, and operate with or without `NeuroEngine` running. |
| **5. Isolated Plugin Development** | `omnibci-plugin develop` ([plugin_development.py](../omnibci/plugin_development.py)) | Packages a source plugin into a temporary directory with isolated `plugins/`, `configuration/`, and normal managed module hosts without touching user profiles or installed packages; relative `"format": "path"` parameters in `--configuration` resolve against the configuration file's directory when snapshotted. |

---

## 3. Code Layering & Static Architecture Contracts

### 3.1 Package Layout

| Layer / Package | Directory / File | Responsibility |
| --- | --- | --- |
| **Domain** | [omnibci/domain/](../omnibci/domain/) | Pure domain value objects (`SignalChunk`, `SignalInfo`, `ChannelDescriptor`, `ChannelBinding`, `ProcessingInput`, `ResolvedSignalPlan`, `Classification`, `Rect`, `Color`, `TextureHandle`) and core plugin/renderer ports (`SignalSource`, `TriggerEmitter`, `EpochDetector`, `Filter`, `Decoder`, `Paradigm`, `RenderSurface`, `Effector`). Zero infrastructure or framework dependencies. |
| **Public Plugin SDK** | [omnibci/sdk/__init__.py](../omnibci/sdk/__init__.py) | Re-exports the canonical Plugin API v1 public surface ([plugin-api-v1.md](plugin-api-v1.md#2-public-export-inventory), with PEP 561 `py.typed`) for third-party plugin authors. |
| **Shared Kernel** | [omnibci/shared/](../omnibci/shared/) | Cross-process `EventType` integer enum and lightweight slotted `Event` envelope with zero internal package dependencies. |
| **Application** | [omnibci/application/](../omnibci/application/) | Use-case services (`services/`), command/query DTOs (`commands/`, `queries/`), command payload/receipt contracts (`command_contracts.py`), runtime admission (`runtime_admission.py`), configuration models & validation (`configuration/`), plugin catalog/package/market services (`plugin_management/`), and outbound ports (`ports/`). |
| **Infrastructure** | [omnibci/infrastructure/](../omnibci/infrastructure/) | Concrete implementations: `acquisition/`, `signal_processing/`, `neuroengine/`, `ipc/`, `stimulation/`, `actuation/`, `plugin_management/`, `repositories/` (TOML storage), built-in `plugins/`, OS `process_lifecycle.py` & `process_tree.py`, and `server_logging.py`. |
| **Presentation** | [omnibci/presentation/](../omnibci/presentation/) | FastAPI application factory ([main.py](../omnibci/presentation/main.py)), `--desktop` sidecar runner ([server.py](../omnibci/presentation/server.py)), authentication & write-draining middleware ([security.py](../omnibci/presentation/security.py)), async service providers ([dependencies.py](../omnibci/presentation/dependencies.py)), 13 REST router modules (`routers/`, including `/api/v1/runtime/snapshot`), Pydantic REST & WS schemas (`schemas/`), error mapping (`errors.py`), and app-scoped WebSocket fan-out (`app.state.results_broadcaster`, [websockets/results.py](../omnibci/presentation/websockets/results.py)). |
| **Composition Root** | [omnibci/bootstrap.py](../omnibci/bootstrap.py) | Wires concrete infrastructure adapters into application services (`assemble()` for pure in-memory wiring; `build_container()` for full I/O assembly; `configured_market_service()`), binds output peers via `bind_output_peers()`, registers cross-bus event listeners (including `ActuationAppService.on_actuation_ack` for server-side command acknowledgement logging), and owns `AppContainer.start()` / `start_async()` / `stop()` (in-process `_active_owner` guard, dual-root controller locks, and `IpcRuntime` lifecycle). |
| **Web Console** | [web/](../web/) | Shared React + TypeScript workbench (`@omnibci/web`, sibling root npm workspace alongside `desktop/` via [package.json](../package.json) & [tsconfig.base.json](../tsconfig.base.json)): 5 root entry files (`App.tsx`, `BrowserApp.tsx`, `DesktopApp.tsx`, `main.tsx`, `i18n.tsx`), `PlatformHost` boundary ([web/src/platform/](../web/src/platform/)), 4-space workbench shell & routing ([web/src/app/](../web/src/app/)), AST-verified pure UI domain logic ([web/src/domain/](../web/src/domain/)), zero-dependency native primitives & shared dialogs ([web/src/shared/ui/](../web/src/shared/ui/)), co-located Session, Results, Plugins & Settings features ([web/src/features/](../web/src/features/)), OpenAPI-generated REST & WS types (`src/api/rest-types.ts`, `src/api/ws-types.ts`), event-driven runtime hooks (`src/hooks/`), and complete bilingual `en`/`zh` locales (`src/locales/`). |
| **Desktop Host** | [desktop/](../desktop/) | Electron main process ([main.ts](../desktop/src/main.ts)), restricted preload bridge ([preload.ts](../desktop/src/preload.ts)) typed via `@omnibci/web/platform/contracts`, authenticated server/WS proxy ([connection.ts](../desktop/src/connection.ts)), sidecar controller ([local-server.ts](../desktop/src/local-server.ts)), renderer bundler ([build.mjs](../desktop/scripts/build.mjs) copying `web/dist` into `desktop/dist/renderer`), and relocatable CPython runtime builder (`desktop/scripts/`, `desktop/runtime/`). |

### 3.2 Enforced `import-linter` Architecture Contracts

All 17 architecture contracts in [pyproject.toml](../pyproject.toml) are verified via `lint-imports`:

```mermaid
flowchart TD
    Pres["omnibci.presentation"] --> App["omnibci.application"]
    App --> Dom["omnibci.domain"]
    Infra["omnibci.infrastructure"] --> App
    Infra --> Dom
    SDK["omnibci.sdk"] --> Dom
    Pres["omnibci.presentation"] --> Boot["omnibci.bootstrap (Composition Root)"]
    Boot --> App
    Boot --> Infra
    Shared["omnibci.shared (Zero Internal Deps)"]
```

| Contract Group | Enforced Rule (`pyproject.toml`) |
| --- | --- |
| **Core Clean Architecture** | 1. Layered flow `presentation -> application -> domain`<br>2. `application` must never import `infrastructure`<br>3. `domain` must never import `infrastructure`<br>4. `infrastructure` must never import `presentation`<br>5. `infrastructure` must never import `application.{services,plugin_management.market_service,plugin_management.package_service,configuration.service}`<br>6. `presentation.{routers,dependencies}` must never import `infrastructure`<br>7. `presentation.websockets` must never import `infrastructure`<br>8. `shared` must have zero internal dependencies |
| **Subsystem Isolation** | 9. `infrastructure.signal_processing` must not import `infrastructure.neuroengine`<br>10. `infrastructure.{ipc,stimulation,actuation}` must not import `infrastructure.neuroengine`<br>11. `stimulation_service` and `actuation_service` must not import `engine_service` |
| **Configuration & Plugin Boundaries** | 12. `application.configuration` must not import `application.services` or `runtime_admission`<br>13. `application.plugin_management` must not import `application.services` or `runtime_admission`<br>14. `plugin_management.manifest` must remain static (no catalog/loader/runtime/installer imports)<br>15. `plugin_management.catalog` must remain read-only (no loader or plugin implementation imports)<br>16. `infrastructure.plugin_management` must not import built-in `infrastructure.plugins`<br>17. Built-in `infrastructure.plugins` must depend only on the public `omnibci.sdk` (no direct `domain`, `application`, `presentation`, `shared`, `bootstrap`, or sibling `infrastructure` imports); paired with a manifest-driven recursive AST test in [test_plugin_sdk.py](../tests/infrastructure/test_plugin_sdk.py) covering namespace plugin subdirectories without `__init__.py` |

---

## 4. Process, Thread, and Concurrency Architecture

### 4.1 Multi-Process & Multi-Thread Map

OmniBCI isolates GIL-heavy numerical processing, native OpenGL windowing, blocking hardware drivers, and async HTTP/WebSocket serving across dedicated OS processes and threads:

| Process / Thread | Execution Model | Owned Components & Purpose |
| --- | --- | --- |
| **Server — Main Thread** | `uvicorn` `asyncio` event loop | HTTP request routing, `ApiAccessMiddleware`, `RequestGate`, async control routes & `dependencies.py`, `CommandResultBroker.request()` event-driven waits, async `OutputSession` / `RuntimeApplyCoordinator` transitions, event-driven `RuntimeStateProjection` publisher (`RuntimeStateChanged`), app-scoped `ResultsBroadcaster` WebSocket fan-out, and 15 s WS heartbeat. |
| **Server — Worker Thread Pools** | AnyIO thread pool (sync `def` routes) & event-loop default executor (`asyncio.to_thread`) | Synchronous `def` read routes, file-locked TOML reads/writes, container `flock` startup/stop, and blocking `process_manager` start/stop transitions (control routes never block worker threads on command correlation). |
| **Server — `OmniBCI-IPC` Thread** | Daemon thread + dedicated `asyncio` loop ([IpcRuntime](../omnibci/infrastructure/ipc/runtime.py)) | Always-on server control bus (`EventBus(Queue)`) and `PeerGateway` managing on-demand TCP `ListenTransport` channels for `stimulation` and `actuation`, emitting idle external peer connect/disconnect transitions to `RuntimeStateProjection`. |
| **Server — `neuro-engine` Thread** | Daemon thread + single-use `asyncio` loop ([NeuroEngine](../omnibci/infrastructure/neuroengine/engine.py), [WorkerSupervisor](../omnibci/infrastructure/neuroengine/worker_supervisor.py), [CommandRouter](../omnibci/infrastructure/neuroengine/command_router.py)) | Created per Engine generation on `POST /engine/start`: consumes cross-process `EventBus(mp.Queue)`, runs `PreviewCache` consumer, routes commands to worker queues via `CommandRouter`, and supervises worker lifecycles/liveness every `0.05 s` via `WorkerSupervisor` with an immediate exit callback (`set_module_exit_listener`) into `NeuroEngineService` and `RuntimeStateProjection`. |
| **Server — Auxiliary Threads** | Daemon threads | `omnibci-server-log-writer` ([server_logging.py](../omnibci/infrastructure/server_logging.py), bounded async rotating-file sink), `AcquisitionLogListener` (drains child acquisition logs into server logger), autonomous managed-child exit watcher ([process_lifecycle.py](../omnibci/infrastructure/process_lifecycle.py)), and `desktop-control` (reads Electron JSONL commands from `stdin` in `--desktop` mode). |
| **Child — `AcquisitionWorker`** | `mp.Process` + `asyncio` loop ([worker.py](../omnibci/infrastructure/acquisition/worker.py)) | Instantiates `SignalSource` plugin inside child, uses event-driven blocking command waits (no `10 ms` idle poll loop), reads hardware/file chunks, runs trigger-edge preprocessing, and feeds `DataManager` and `PreviewCapture`. |
| **Child — `SignalProcessingWorker`** | `mp.Process` + `asyncio` loop + executor ([worker.py](../omnibci/infrastructure/signal_processing/worker.py)) | Runs `SignalProcessor` epoch state machine, channel mapping, `PreTriggerBuffer`, `EpochDetector`, `Filter` pipeline, and `Decoder`. |
| **Child / Node — `Stimulation`** | `mp.Process` or standalone script + main-thread `asyncio` ([output_node_host.py](../omnibci/infrastructure/ipc/output_node_host.py), [stimulation/application.py](../omnibci/infrastructure/stimulation/application.py)) | Inherits shared `OutputNodeHost` (in-process `EventBus(queue.Queue)` with mutable-payload deep-copy isolation, event-driven wakeups, and per-event cooperative yield alongside `PeerChannel(ConnectTransport)`) and runs the GLFW/OpenGL `RenderLoop` as a coroutine on the **main thread** (required for macOS Cocoa window/event polling). |
| **Child / Node — `Actuation`** | `mp.Process` or standalone script + `asyncio` + 1-worker `ThreadPoolExecutor` ([output_node_host.py](../omnibci/infrastructure/ipc/output_node_host.py), [actuation/application.py](../omnibci/infrastructure/actuation/application.py)) | Inherits shared `OutputNodeHost` (in-process `EventBus(queue.Queue)` + `PeerChannel(ConnectTransport)` + event-driven command wakeups), runs the `watchdog_timeout_s / 2` state heartbeat and 1-slot latest-value intent mailbox, and serializes all `Effector` `setup`/`execute`/`quiesce`/`teardown` calls on a single dedicated device thread. |

### 4.2 Child Readiness Handshake & Process-Tree Containment

- **Spawn-Safe Readiness Pipes, Console Signal Masking, Dual-Root Worker Locks & Teardown Confirmation ([process_lifecycle.py](../omnibci/infrastructure/process_lifecycle.py), [storage.py](../omnibci/infrastructure/storage.py)):** Every managed worker/output process masks console `SIGINT` and Windows `SIGBREAK` (`ignore_console_interrupts()`) so terminal `Ctrl+C` or `CTRL_BREAK_EVENT` broadcasts defer to host-orchestrated graceful shutdown, enters `managed_worker_lifetime()` to hold `locks/worker-<module>.lock` on both resolved `config_root` and `plugin_root` through teardown while watching parent process exit so surviving workers request local shutdown after an abrupt controller crash, and receives a unidirectional `mp.Pipe` wrapped in `StartupReporter`. `Process.start()` alone never counts as readiness; the parent waits boundedly in `wait_for_startup_report()` for an explicit `StartupReport(READY | FAILED)` verifying `module_revisions`, `engine_revision`, `generation`, and `PluginExecutionReceipt`. Exception details (`error_type`, `message`) inside `StartupReport` are reduced to primitive strings so unpickleable third-party plugin exceptions cannot crash the parent. Managed output children also track `cleanup_confirmed` after `_shutdown()` and exit with `CLEAN_FAILURE_EXITCODE` (`65`) when a startup or runtime error follows confirmed teardown, allowing immediate retry while genuine teardown failure (`exitcode=1`), crashes, or forced kills retain in-memory quarantine.
- **OS Process-Tree Cleanup:**
  - **Windows ([process_tree.py](../omnibci/infrastructure/process_tree.py)):** In `--desktop` mode, the server creates a Win32 Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (`0x2000`) and assigns itself to the job, guaranteeing the OS kernel terminates all descendant workers if the server exits or is killed.
  - **macOS / Linux ([local-server.ts](../desktop/src/local-server.ts)):** `LocalServer` spawns the Python server with `detached: true` (its own POSIX process group) and issues `process.kill(-child.pid, "SIGKILL")` upon exit/force-quit.
  - **Desktop Hardware Safety Gate:** `create_app(desktop=True)` sets `allow_process_termination = False`, preventing automatic `SIGTERM`/`SIGKILL` escalation on unresponsive hardware workers during graceful stop; instead, Electron prompts the operator to **Continue waiting** or explicitly **Force exit**.

### 4.3 Scoped Admission Control & Command Correlation

- **[RuntimeAdmission](../omnibci/application/runtime_admission.py):** Uses an `RLock` for short non-awaiting reservations, `asyncio.Event` waiters for `stop_transition()`, `reserve_command()` / `command(..., reservation=...)` for ownership handoff into background service tasks, `add_state_listener()` for projection refreshes, and a `ContextVar` to track nested ownership across async tasks:
  - Scope `"engine"` expands only to `ENGINE_MODULES = ("acquisition", "processing")`, leaving `"stimulation"` and `"actuation"` completely unblocked during Engine startup, stop, or rebuild.
  - Scope `"all"` reserves all four modules exclusively during `ServerShutdownService.prepare()`.
  - `stop_transition` closes new command admission for the target scope, awaits overlapping live reservations to release, and then executes cleanup exclusively.
  - Uncertain command outcomes or failed stops mark only the affected scope in `_quarantine` (`recovery_status`), blocking ordinary commands until explicit recovery or confirmed stop clears the quarantine.
  - **Quarantine Epoch Guard (`_clear_epochs` / `quarantine_epoch` / `expected_epoch`):** Every `clear_quarantine()` call unconditionally increments `_clear_epochs` for the target scope(s) even when `_quarantine` was already empty (`"engine"` increments `engine`, `acquisition`, and `processing`; `None` or `"all"` increments all scopes). Every non-transition path that observes a fault or process exit and subsequently calls `quarantine()` must sample `expected_epoch = quarantine_epoch(scope)` **before** observing state, and pass `expected_epoch` into `quarantine()` so any write arriving after a concurrent `clear_quarantine()` is discarded (`False`). This rule covers all four asynchronous/cross-thread quarantine sites:
    1. `SignalSetupService.on_input_fault()` and `SignalSetupService.prepare()` failure/compensation paths (`"processing"`),
    2. `NeuroEngineService.stop_module("acquisition")` drain failures when `"processing"` was running before the drain (`"processing"`),
    3. `OutputSession._observe_managed_exit()` — callers (`StimulationAppService.status()`, `ActuationAppService.status()`, `OutputSession.owner_identity()`, `OutputSession.is_active`, `ActuationAppService.is_active`) sample `epoch = quarantine_epoch(self.role)`, snapshot `(config, enabled)` under `_state_lock`, and only then read physical `process_alive` before calling `_observe_managed_exit(process_alive=False, expected_epoch=epoch)` (preventing a stale pre-start `process_alive=False` from falsely quarantining a newly started healthy child); each managed session preparation binds that session's `quarantine_epoch(self.role)` into the zero-argument exit listener registered on `OutputProcess.set_exit_listener()` so even a delayed exit-watcher callback from a prior child cannot quarantine a newly started replacement,
    4. `OutputSession.on_peer_delivery_fault()` — samples `epoch = quarantine_epoch(self.role)` before checking `is_current_peer_channel()` and passes `expected_epoch=epoch` to `quarantine()`.
- **[CommandResultBroker](../omnibci/application/services/command_result_service.py) & Shielded Dispatched Operations:** Two independent brokers are wired in [bootstrap.py](../omnibci/bootstrap.py)—one bound to `NeuroEngineService` (for Acquisition/Processing commands) and one bound to `IpcRuntime` (`dispatcher_name="IPC"`, for Stimulation/Actuation commands). Async control routes await `request()` directly on the event loop (backed by `asyncio.Event` with immediate wakeups on `EventType.CommandResult`, `PeerDeliveryFault`, and `notify_state_changed()` for dispatcher/module stops, without consuming worker threads). Both brokers validate payloads and frozen dataclass receipts via [command_contracts.py](../omnibci/application/command_contracts.py) and [events.py](../omnibci/application/events.py), paired with immutable `RuntimeIdentity` / `PreparedModuleConfig` contracts in [definitions.py](../omnibci/application/configuration/definitions.py), distinguishing:
  - `CommandRejectedError` (state/validation rejection — safe on normal commands without quarantine; failed stop transitions still quarantine the target module),
  - `CommandExecutionError` (internal worker failure),
  - `CommandDeliveryError(execution_unknown=False)` (unsent queued frame), and
  - `CommandDeliveryError(execution_unknown=True)` / `CommandTimeoutError` (triggers quarantine on output modules).
  - For dispatched stimulation trials, `StimulationAppService.request()` hands command admission and `_commands_lock` ownership to a shielded service-owned task so client HTTP cancellation cannot drop pending receipt tracking or admit a second `StartStimTrial` before the first command either completes or times out into quarantine.

### 4.4 Lock Ownership, Acquisition Order, Callback Threads & Worker Waits

This section records the current synchronization model across `omnibci/application/` and `omnibci/bootstrap.py`.

#### Target Synchronization Rules vs. Implemented Baseline Exceptions

1. **Logical reservations and async locks may span `await`:**
   - `RuntimeAdmission.reserve_command()` and `reserve_transition()` register opaque owner tokens in `_owners` under `_lock`; entering the corresponding context managers (`command()`, `transition()`, `stop_transition()`) binds that owner token to the `ContextVar` for nested-scope enforcement without holding an OS thread mutex across an `await` or worker wait.
   - Plain `asyncio.Lock` serializes coroutines on one event loop without owner-token tracking or re-entrancy; all production async service locks use plain `asyncio.Lock`.
2. **Thread mutexes should remain short and non-awaiting (with documented baseline exceptions):**
   - Short `threading.Lock` / `threading.RLock` guards must never span an `await`, a `CommandResultBroker` worker wait, or an OS process join.
   - **Implemented baseline exceptions:**
     - `ConfigurationService._server_lock` spans synchronous repository reads and writes (`read_server()`, `save_server()`).
     - `RuntimeConfigurationService._lock` (nested inside `package_references_lock`) spans synchronous `resolve_plan()`, queuing, and `_notify_state_changed()` in direct synchronous `submit()` calls; the async REST endpoint (`POST /api/v1/config/apply` -> `submit_async()`) offloads `resolve_plan()` to `asyncio.to_thread()` before acquiring `package_references_lock -> _lock` for in-memory revision-epoch/active-write/package-epoch/runtime recheck and queuing, and `execute_current()` offloads `profiles.get_engine()` before the lock (rejecting concurrent stop/epoch changes) and `_execute_current()` validation/pinning (holding `package_references_lock` in a worker thread across `validate_module()`, acquiring `_lock` only to publish metadata and pending references).
     - `ManagedOutputProcessManager._lifecycle_lock` (infrastructure, queried indirectly by `OutputSession.process_alive` / `current_paradigm` / `current_effector`) can span child process startup/stop joins.
   - **Thread offload rules (`asyncio.to_thread`):**
     - `package_references_lock`, `RuntimeConfigurationService._lock`, and `NeuroEngineService._configuration_lock` are `threading.RLock` instances and are **never** held by the event loop across `await asyncio.to_thread(...)`; any offloaded synchronous block acquires and releases locks strictly inside its worker thread (`package_references_lock -> _lock`).
     - Coarse blocking blocks on async control paths are offloaded via `asyncio.to_thread()`: `NeuroEngineService._start_engine_locked()` (`snapshot_provider()`), `RuntimeApplyCoordinator` (`read_configuration`, `validate_module`, `prepare_config`, `persist`, `rollback_saved` + `check_selected`, `record_module_history`, and `execute_current_action()` `get_engine` / `prepare_config`), `RuntimeConfigurationService` (`submit_async()` `resolve_plan`, `execute_current()` `get_engine`, `_execute_current()` `propose` / `get_module` / `validate_module` / `_prepare` / candidate pinning), `OutputSession` (`_build_prepared_config()` and `_resolve_external_config()`), and `SignalSetupService._prepare()` (`_compile_preparation()` decoder catalog lookup).
     - **D-4 measurement conclusion (Classic40 default configuration, 100 runs):** Before offloading, event-loop `reference_guard + _lock` hold P95 exceeded the 20 ms gate (`submit(processing)` 35.53 ms, `submit(engine)` 57.79 ms, `_execute_current()` candidate pin 23.42 ms; `execute_current()` enqueue 2.80 ms). Moving pre-read/validation into `asyncio.to_thread()` before the lock reduced event-loop lock-held P95 to `submit_async(processing)` 0.34 ms, `submit_async(engine)` 0.19 ms, `execute_current()` enqueue 0.09 ms, and 0 event-loop lock acquisitions for `_execute_current()` candidate pinning (strictly worker-thread).
3. **Listeners should run outside state guards (with documented baseline exceptions):**
   - `_notify_state_changed()` and `RuntimeStateProjection.request_refresh()` are intended to run after releasing short state locks and must never block the notifying thread.
   - **Implemented baseline exceptions:**
     - `SignalSetupService.prepare()` (success and failure paths) and `detach()` (via `reset()`) call `_notify_state_changed()` while `_input_lock` remains held.
     - `RuntimeConfigurationService.submit()` and `execute_current()` call `_notify_state_changed()` while holding `package_references_lock` and `_lock`.
     - `ActuationAppService._clear()` holds `_state_lock` around `super()._clear()`, which calls `_notify_state_changed()`.
     - `ActuationAppService.on_actuation_fault()` calls `self._admission.quarantine()` (which invokes admission state listeners) while holding `_state_lock`.

#### Lock Hierarchy & Ordering Rules

To prevent deadlocks across async control flows, synchronous EventBus callbacks, and composition-root guards, locks follow a strict partial order (outermost to innermost):

1. **Async admission & control serialization (`asyncio.Lock` / logical `RuntimeAdmission` reservations):**
   - `ServerShutdownService._lock` -> `RuntimeAdmission` (`stop_transition` / `transition` / `command`) -> `NeuroEngineService._lifecycle_lock` (foundation `"engine"` scope only) -> `SignalSetupService._input_lock` -> `AcquisitionAppService._lifecycle_lock` (entered internally or via `run_serialized()`).
   - **Documented exception:** `StimulationAppService.request()` acquires `StimulationAppService._commands_lock` before `RuntimeAdmission.reserve_command("stimulation")`, while `StimulationAppService.stop()` uses `RuntimeAdmission.stop_transition("stimulation")` without touching `_commands_lock`.
2. **Synchronous composition & read-model locks (`threading.Lock` / `RLock`):**
   - `AppContainer._lifecycle_lock` -> `AppContainer._release_lock` -> `AppContainer._process_lock` (leaf).
   - `package_references_lock` -> `RuntimeConfigurationService._lock` (never reverse); `package_references_lock` also serializes multi-section `RuntimeApplyCoordinator.persist()` / rollback blocks and `startup_snapshot()` default engine initialization above repository section locks and OS `file_lock` (with a standalone per-coordinator `RLock` fallback when `change_guard` is not wired in unit tests).
   - `NeuroEngineService._configuration_lock` -> `AcquisitionAppService._state_lock` (leaf, via `EngineRuntimeView.acquisition_owner_guard()`).
   - `RuntimeStateProjection._refresh_lock` -> individual status-slice locks (`NeuroEngineService._configuration_lock`, `AcquisitionAppService._state_lock`, `SignalSetupService._state_lock`, `OutputSession._state_lock`, `RuntimeConfigurationService._lock`, and `ManagedOutputProcessManager._lifecycle_lock` via `StimulationAppService.status()` / `ActuationAppService.status()`); never enters `AcquisitionAppService._lifecycle_lock`, blocking transitions, or `ResultsService._lock`.
   - `ResultsService._lock` -> `NeuroEngineService._configuration_lock` (via the generation provider `EngineRuntimeView.generation`).
   - `SignalSetupService._state_lock`, `CommandResultBroker._lock`, and `RuntimeStateProjection._signal_lock` are strict leaf locks (never held across dispatch, awaits, or external callbacks).

#### Application & Bootstrap Lock Inventory

| Owner & Lock | Primitive | Protected State & Scope | Spans Worker / I/O Wait? |
| --- | --- | --- | --- |
| `RuntimeAdmission._lock` ([runtime_admission.py](../omnibci/application/runtime_admission.py)) | `RLock` | `_owners`, `_stopping`, `_quarantine`, `_clear_epochs`, `_waiters`, `_state_listeners` | Mutex: **No** (short). Opaque owner reservations registered in `_owners` and bound to `ContextVar` on context entry span `await` / worker waits. |
| `NeuroEngineService._lifecycle_lock` ([engine_service.py](../omnibci/application/services/engine_service.py)) | `asyncio.Lock` | Serializes **foundation** Engine start, stop, rebuild, and `runtime_transition()` only when admission owns the complete `"engine"` scope. Individual module starts/stops use scoped `RuntimeAdmission` plus infrastructure-level `WorkerSupervisor.module_locks[module]` ([worker_supervisor.py](../omnibci/infrastructure/neuroengine/worker_supervisor.py)). | **Yes** (foundation worker spawn/teardown). |
| `NeuroEngineService._configuration_lock` ([engine_service.py](../omnibci/application/services/engine_service.py)) | `RLock` | `_applied_config`, `_state_listeners`, and transition-fenced configuration publication (initial `_graph_config` assignment during startup occurs under `_lifecycle_lock` outside `_configuration_lock`). | **No**. |
| `AcquisitionAppService._lifecycle_lock` & `_state_lock` ([acquisition_service.py](../omnibci/application/services/acquisition_service.py)) | `asyncio.Lock`, `RLock` | Private `_lifecycle_lock` serializes acquisition worker-command entry points (`ConnectDataProvider`, `StartStream`, `StopAndDrain`, `GetSourceMetadata`, and preview commands). Entered directly with `async with` by `handle_connect`, `handle_start_stream`, `handle_stop_and_drain`, `get_metadata`, `get_descriptor`, `start_preview`, `get_preview`, `get_preview_chunk`, and indirectly via `run_serialized()` by `SignalSetupService._detach_input()` and `SignalSetupService._prepare()` (`AttachProcessingInput` fence). Helpers such as `handle_stop_stream()`, `_capture_descriptor()`, and `_preview_request()` delegate lock acquisition to those entry points or rely on the caller holding `_lifecycle_lock`, and optional signal preparation runs outside `_lifecycle_lock` after acquisition command completion. `_state_lock` is a short leaf guard protecting atomic replacement/reads of the immutable `AcquisitionObservation` snapshot (`observe()`, `handle_get_status()`, `cached_descriptor_for()`, `on_acquisition_state()`, `reset()`, and stale-reply owner/connection/generation validation on metadata publication) and `_state_listeners`. When wired at construction through `EngineRuntimeView` ([runtime_view.py](../omnibci/application/ports/runtime_view.py)), ownership checks follow `NeuroEngineService._configuration_lock -> AcquisitionAppService._state_lock` (never holding `_state_lock` across another service). Command-completion notifications (`get_metadata()`, `get_descriptor()`) run after releasing both `_state_lock` and `_lifecycle_lock`; independent EventBus `on_acquisition_state()` / `reset()` notifications release `_state_lock` before notifying listeners and may occur while a worker command still holds `_lifecycle_lock`. | `_lifecycle_lock`: **Yes** (worker command waits). `_state_lock`: **No** (short in-memory snapshot leaf guard). |
| `SignalSetupService._input_lock` & `_state_lock` ([signal_setup_service.py](../omnibci/application/services/signal_setup_service.py)) | `asyncio.Lock`, `RLock` | `_input_lock` serializes `async prepare()` and `async detach()` non-re-entrantly; `_prepare()` invokes internal `_detach_and_reset_locked()` (which calls `_detach_input()` + `_reset_state()`) instead of re-entering `detach()`, and reads engine state through the read-only `EngineRuntimeView` port. `_state_lock` is a strict leaf lock protecting `_receipt`, `_pending_receipt`, `_bound_key` (independent deep copy preserving container types), `_source_fingerprint`, `_preparation_error`, `_fault_epoch`, `_reset_epoch`, and `_state_listeners`; `read()` snapshots state under `_state_lock` before computing outside it, and `_notify_state_changed()` always runs after releasing `_state_lock`. | `_input_lock`: **Yes** (worker command waits). `_state_lock`: **No** (short in-memory leaf guard). |
| `OutputSession._state_lock` ([output_session.py](../omnibci/application/services/output_session.py)) | `RLock` | `_config`, `_enabled`, `_state_listeners`, and `ActuationAppService` fault/state/telemetry fields; released before `process_alive` / `is_connected` checks (except nested listener paths in `ActuationAppService._clear()` and `on_actuation_fault()`). | **No**. |
| `StimulationAppService._commands_lock` ([stimulation_service.py](../omnibci/application/services/stimulation_service.py)) | `asyncio.Lock` | Serializes dispatched stimulation commands (`StartStimTrial`, etc.); in `async request()`, acquired lock ownership and the admission reservation are handed off to a shielded background task (`asyncio.shield(task)`). | **Yes** (peer command waits). |
| `CommandResultBroker._lock` ([command_result_service.py](../omnibci/application/services/command_result_service.py)) | `Lock` | `_pending` correlated waiter map. | **No** (never held while waiting or dispatching). |
| `RuntimeConfigurationService._lock` ([runtime_configuration_service.py](../omnibci/application/services/runtime_configuration_service.py)) | `RLock` | Planned/active configuration operation records, `_revision_epochs`, `_active_writes`, and listeners. `_plan()` stores plans under `_lock` alone; `submit_async()` (used by `POST /api/v1/config/apply`) runs `resolve_plan()` in `asyncio.to_thread()` before nesting `package_references_lock -> _lock` for in-memory epoch/active-write/per-package-epoch/admission/runtime recheck, queuing, and `_notify_state_changed()`; `execute_current()` offloads `get_engine()` before the lock (guarded by `quarantine_epoch` and exception-path idempotency) and `_execute_current()` holds `package_references_lock` in a worker thread during `validate_module()`, acquiring `_lock` only for in-memory publication. Direct synchronous `submit()` keeps inline `resolve_plan()` under `package_references_lock -> _lock`. | **No on async REST paths** (event-loop `_lock` holds are in-memory only; worker-thread catalog validation in `_pin_candidate()` holds `package_references_lock` without `_lock`; direct sync `submit()` retains inline `resolve_plan()`). |
| `ConfigurationService._server_lock` ([service.py](../omnibci/application/configuration/service.py)) | `RLock` | Active startup server settings and `_change_listeners`. | **Sync repository I/O** (`read_server()` / `save_server()`). |
| `ResultsService._lock` ([results_service.py](../omnibci/application/services/results_service.py)) | `RLock` | Bounded in-memory trials/epochs deques and generation watermark. | **No**. |
| `ServerShutdownService._lock` ([shutdown_service.py](../omnibci/application/services/shutdown_service.py)) | `asyncio.Lock` | Single shutdown sequence coordination. | **Yes** (async service stops). |
| `RuntimeStateProjection._refresh_lock` & `_signal_lock` ([runtime_state_projection.py](../omnibci/application/services/runtime_state_projection.py)) | `Lock`, `Lock` | `_refresh_lock` serializes `_collect_state()` and monotonic `_revision` updates across both `publish_loop()` (`asyncio.to_thread()`) and synchronous `GET /api/v1/runtime/snapshot` (FastAPI AnyIO worker pool). `_signal_lock` guards loop wakeup coalescing. | `_signal_lock`: **No**. `_refresh_lock`: reads TOML repositories and status slices (reusing one captured `AcquisitionObservation` without acquiring `AcquisitionAppService._lifecycle_lock`, with a bounded retry and consistency reconciliation on connection churn); can still wait behind `ManagedOutputProcessManager._lifecycle_lock` (child joins). |
| `AppContainer._lifecycle_lock`, `_release_lock`, `_process_lock`, and `package_references_lock` ([bootstrap.py](../omnibci/bootstrap.py)) | `RLock`, `Lock`, `Lock`, `RLock` | `_lifecycle_lock` fences container startup/stop; `_release_lock` guards controller-lock teardown and encloses `_process_lock` (process-wide single-server slot); `package_references_lock` guards plugin package reference checks, preparation, pinning, and multi-section configuration persistence/rollback (`RuntimeApplyCoordinator.persist()` / rollback and `startup_snapshot()` default engine initialization). | `_process_lock`: **No** (in-memory only). `_release_lock`: **Sync file I/O** (controller lock-file unlocking and descriptor closure). `_lifecycle_lock`: sync I/O via `to_thread` in `start_async()`/`stop()`. `package_references_lock`: sync file I/O/hashing/persistence executed strictly inside worker threads (`asyncio.to_thread()` from async control paths, or AnyIO worker threads from sync package/profile routes), above repository section locks and OS `file_lock`. |

#### Admission, Service Lock, and Worker Wait Paths

Control operations do **not** share one uniform lock chain; each path follows its own verified sequence:

1. **Acquisition connect vs. stream start (`AcquisitionAppService` & owning use cases):**
   - `async handle_connect()`: enters local `"acquisition"` command admission -> `AcquisitionAppService._lifecycle_lock` -> `ConnectDataProvider` wait -> **releases both local guards** -> `_capture_descriptor()` -> optional `prepare_processing()` when `prepare_processing=True` (standalone unit-test hook only; production composition passes `prepare_processing=False` and coordinates preparation in the owning use case).
   - `async handle_start_stream()`: runs `_capture_descriptor()` **first** -> enters local `"acquisition"` command admission -> `AcquisitionAppService._lifecycle_lock` -> `StartStream` wait -> releases both local guards -> optional `prepare_processing()` when `prepare_processing=True`.
   - **Owning use-case coordination (`bootstrap.py`):** Production wiring passes a read-only `EngineRuntimeView` to `AcquisitionAppService`, `SignalSetupService`, `_RuntimeSettings`, and `ResultsService` at construction without post-construction `set_metadata_binding()` or `set_signal_preparer()` callbacks. Because `RuntimeAdmission._nested()` rejects nested `"processing"` admission inside an `"acquisition"`-only transition, both REST paths pass `prepare_processing=False` and run best-effort `SignalSetupService.try_prepare()` **after** releasing acquisition ownership:
     - Connect (`POST /api/v1/acquisition/connect`): `RuntimeApplyCoordinator.execute_current_action()` awaits `handle_connect(..., prepare_processing=False)` inside `RuntimeConfigurationService._execute_current()`'s `transition(scopes)` block, and `RuntimeApplyCoordinator.prepare_processing()` calls `SignalSetupService.try_prepare()` after exiting that transition ([runtime_apply_service.py](../omnibci/application/services/runtime_apply_service.py), [runtime_configuration_service.py](../omnibci/application/services/runtime_configuration_service.py)).
     - Stream start (`POST /api/v1/acquisition/stream/start` -> `NeuroEngineService.start_reading()`): awaits `handle_start_stream(..., prepare_processing=False)` inside `_owned_lifecycle("read", "acquisition", ...)` and defers `SignalSetupService.try_prepare()` to `after_transition`, after the `"acquisition"` transition reservation is released ([engine_service.py](../omnibci/application/services/engine_service.py)).
   - Inside enclosing multi-module apply transitions (`"engine"` or `("acquisition", "processing")`), `RuntimeApplyCoordinator.restore_source()` and `resume_stream()` also pass `prepare_processing=False` to `handle_connect()` / `handle_start_stream()` and explicitly invoke coordinator-owned `prepare_processing()` (`try_prepare`) right after reconnect and after confirmed stream start, alongside strict `prepare_pipeline()` (`prepare`) before persisting and resuming a streaming source.
2. **Acquisition disconnect, stream stop, and direct drain (`NeuroEngineService` & `AcquisitionAppService`):**
   - Disconnect (`POST /api/v1/acquisition/disconnect` -> `NeuroEngineService.stop_module("acquisition")`): acquires `RuntimeAdmission.stop_transition("acquisition")`. When the engine is ready and the acquisition worker is running, it first awaits `AcquisitionAppService.handle_stop_and_drain()` (`_lifecycle_lock` -> `StopAndDrain` broker wait) before stopping the worker via `stop_module_for_configuration("acquisition")` (the worker disconnects the device in its graceful `serve() -> shutdown() -> _on_disconnect()` path, or `WorkerSupervisor` terminates the process on join timeout when process termination is permitted) and resetting the acquisition projection inside the stop transition before `clear_quarantine("acquisition")`. Drain failures (timeout, rejection, or worker exit before receipt) quarantine `"processing"` only when `"processing"` was running before the drain, log a warning, still stop the acquisition worker, and return HTTP 200; worker stop failures map to HTTP 503 via `command_errors()`. Device disconnect errors during worker shutdown are logged by the worker rather than returned as HTTP 500. When the engine is already stopped (not running and not restart-blocked), the early-return path still executes `acquisition.reset()` inside `stop_transition("acquisition")` before clearing quarantine; `_stop_engine_locked()` similarly resets `acquisition` and `signal_setup` before clearing quarantine on both early-return and normal shutdown paths.
   - `async handle_stop_stream()`: acquires `RuntimeAdmission.stop_transition(("acquisition", "processing"))` -> `handle_stop_and_drain()` -> `AcquisitionAppService._lifecycle_lock` -> `StopAndDrain` broker wait.
   - Direct `async handle_stop_and_drain()` callers enter `@admitted(scopes="acquisition", recovery=True)` -> `AcquisitionAppService._lifecycle_lock` -> `StopAndDrain` broker wait.
3. **Descriptor & metadata lookup (`async get_descriptor` / `async get_metadata`):**
   `@admitted(scopes=())` -> `AcquisitionAppService._lifecycle_lock` -> `GetSourceMetadata` broker wait (no `"acquisition"` or `"processing"` admission is acquired here unless inherited from an outer caller).
4. **Signal detach (`async SignalSetupService.detach` / `_detach_input`):**
   `@admitted(scopes="processing", recovery=True)` -> `SignalSetupService._input_lock` -> `AcquisitionAppService.run_serialized()` (`_lifecycle_lock`) -> `DetachProcessingInput` or `ResetProcessingInput` broker wait.
5. **Signal preparation & attachment (`async SignalSetupService.prepare`):**
   `@admitted(scopes="processing")` -> `SignalSetupService._input_lock` -> fast-checks `RuntimeAdmission.has_foreign_stop_or_transition("acquisition")`, acquisition liveness, and current observed `connection_id` before `get_descriptor()` / `PrepareSignalProcessing` (returning `None` cleanly on conflict) -> acquires/releases `AcquisitionAppService._lifecycle_lock` during `get_descriptor()`, optional internal receipt replacement `_detach_input()`, and **attachment fence** `run_serialized()` around the recheck (liveness, foreign stop/transition, and matching observed `connection_id`) + `AttachProcessingInput` dispatch only. Any post-attach compensation (`ResetProcessingInput` on fence rejection or `_detach_input()` on dispatch failure/invalidation) runs strictly **outside** `run_serialized()` because `AcquisitionAppService._lifecycle_lock` is a non-reentrant `asyncio.Lock`.
6. **Acquisition preview (`async start_preview` vs. `async get_preview` / `async get_preview_chunk`):**
   - `start_preview()`: `@admitted(scopes="acquisition")` -> `AcquisitionAppService._lifecycle_lock` -> `StartAcquisitionPreview` broker wait.
   - `get_preview()` / `get_preview_chunk()`: acquires `AcquisitionAppService._lifecycle_lock` directly (no `"acquisition"` scope wrapper) -> enters the broker's `@admitted(scopes=())` -> `GetAcquisitionPreview` broker wait.
7. **Checkpoint commands (`RuntimeApplyCoordinator`):**
   `GetSourceCheckpoint` and `RestoreSourceCheckpoint` dispatch directly through `RuntimeApplyCoordinator`'s `CommandResultBroker` under the enclosing apply transition without acquiring `AcquisitionAppService._lifecycle_lock`.
8. **Documented exception — `async StimulationAppService.request`:**
   Acquires `StimulationAppService._commands_lock` (`asyncio.Lock`) **before** `RuntimeAdmission.reserve_command(STIMULATION_PEER)` -> `CommandResultBroker` peer wait (nested calls inside an enclosing transition covering `STIMULATION_PEER` reuse that enclosing admission ownership, in which case `reserve_command()` returns `None`).
   - This does not deadlock with stop paths because `async StimulationAppService.stop()` uses `RuntimeAdmission.stop_transition(STIMULATION_PEER)` without acquiring `_commands_lock`. Stop transitions close new admission and wait for active `"stimulation"` command reservations to drain while `_commands_lock` serializes competing `request()` callers.
   - Both `_commands_lock` and any newly acquired admission reservation are transferred to a shielded background task (`asyncio.shield(task)`), dividing cleanup across three mechanisms so neither lock nor reservation can leak: (a) the `started` guard in `request()`'s `finally` block handles admission, validation, or task-creation failures before handoff, (b) the `entered` guard in the `finish()` done callback releases any non-`None` reservation and `_commands_lock` if the task is cancelled before `run()` begins, and (c) once `run()` enters, its `self._admission.command(..., reservation=reservation)` context manager and `finally` block release admission and `_commands_lock` on normal completion, execution failure, or timeout (after conditional quarantine).
9. **Runtime projection (`RuntimeStateProjection.snapshot()` / `refresh()`):**
   - Entered from two separate execution paths: `publish_loop()` via `asyncio.to_thread()`, and synchronous `GET /api/v1/runtime/snapshot` ([runtime_config.py](../omnibci/presentation/routers/runtime_config.py)) via FastAPI's AnyIO worker pool.
   - Acquires `_refresh_lock` and reads status slices (`_configuration_lock`, `AcquisitionAppService._state_lock`, `OutputSession._state_lock`, `RuntimeConfigurationService._lock`, plus `ManagedOutputProcessManager._lifecycle_lock` via `OutputSession.process_alive` / `current_paradigm` / `current_effector`). Captures one `AcquisitionObservation` and shares it across `AcquisitionAppService.status_from_observation()` and `SignalSetupService.read(acquisition_observation=...)` without holding `_state_lock` across services, performing at most one bounded retry on connection changes and enforcing cross-service descriptor/readiness consistency before returning.
   - Never enters blocking `RuntimeAdmission` transitions (output status queries perform only non-blocking `command` / `requires_recovery` probes), but `StimulationAppService.status()` and `ActuationAppService.status()` can observe an exited managed child via inherited `_observe_managed_exit()`, conditionally quarantining the module and scheduling a refresh notification.

#### Callback Threads & Worker Wait Boundaries

| Callback Thread | Entry Points Invoked | Concurrency Contract |
| --- | --- | --- |
| **`neuro-engine` thread** (`NeuroEngine` EventBus consumer & liveness monitor loop) | EventBus: `CommandResultBroker.on_result`, `ResultsService.on_trial_completed` / `on_epoch_processed`, `AcquisitionAppService.on_acquisition_state`, `SignalSetupService.on_input_fault`, `ActuationAppService.on_trial_completed`, `StimulationAppService.on_trial_completed`, `ResultsBroadcaster.on_trial_completed`. Liveness monitor loop (outside EventBus dispatch): `NeuroEngineService._on_unexpected_module_exit` | Strictly synchronous and non-blocking: update in-memory state under short locks, signal broker waiters, and call `RuntimeStateProjection.request_refresh()` (which wakes the main loop via `loop.call_soon_threadsafe`). Never await, wait on workers, or acquire `asyncio.Lock`. |
| **`OmniBCI-IPC` thread** (`IpcRuntime` EventBus, `PeerGateway`, & scheduled `forward_to_peer` callbacks) | Output `CommandResultBroker.on_result` / `notify_state_changed`, `OutputSession.on_peer_delivery_fault`, `ActuationAppService.on_actuation_ack` / `on_actuation_fault` / `on_actuation_state`, `ResultsBroadcaster.on_stimulation_ack` / `on_actuation_telemetry`, deferred Actuation `eligible()` checks in `IpcRuntime.forward_to_peer()`, and `RuntimeStateProjection.request_refresh` | Same non-blocking contract as `neuro-engine` (note baseline nested lock exception in `ActuationAppService.on_actuation_fault()`). |
| **Managed child exit watchers** (`ManagedOutputProcessManager`) | `OutputSession.on_managed_process_exit()` -> conditional `RuntimeAdmission.quarantine()` (only when managed, `_enabled`, and not already requiring recovery) -> `CommandResultBroker.notify_state_changed()` -> `RuntimeStateProjection.request_refresh()` | Short locks only; wakes broker waiters to re-evaluate dispatcher/module readiness (does not unconditionally cancel a waiter if the dispatcher/peer still reports ready) and notifies the projection loop without awaiting child cleanup. |
| **Worker & blocking wait boundaries** | `CommandResultBroker.request()` (main event loop `asyncio.Event`, bounded timeout + `0.1 s` liveness check + readiness wakeup via `on_result` / `on_peer_delivery_fault` / `notify_state_changed`), and `asyncio.to_thread()` wrappers for managed OS process start/stop, container `flock` startup/stop, and `RuntimeStateProjection.publish_loop()` refreshes (while `GET /api/v1/runtime/snapshot` runs on FastAPI's AnyIO worker pool) | Keeps the main FastAPI event loop responsive for async control paths while preserving bounded wait deadlines and prompt stop/fault re-evaluation. |

#### Known Limitations

- **Managed output child exit between `READY` and activation:** If a managed stimulation or actuation child process exits in the narrow window after `process_manager.start()` returns `READY` and before `start()` sets `_enabled = True`, `start()` still returns success and the exit is lazily observed and quarantined on the next `status()`, `is_active`, or `owner_identity()` check.
- **Concurrent `package_references_lock` contention on configuration submission:** While another worker thread holds `package_references_lock` (during plugin hashing ~100 ms, multi-section configuration persistence/rollback writes, or package archive installation up to several seconds), an overlapping `submit_async()` or `execute_current()` call on the event loop can wait on `package_references_lock` during its queuing critical section. This overlap is accepted without introducing worker-thread admission.

---

## 5. EEG Signal Data Plane (`NeuroEngine`)

### 5.1 End-to-End Signal & Trial Pipeline

```mermaid
sequenceDiagram
    participant Src as SignalSource Plugin
    participant Acq as AcquisitionRuntime
    participant DM as DataManager (mp.Queue)
    participant Proc as SignalProcessor
    participant EP as EpochProcessor
    participant Bus as Engine EventBus
    participant Out as Results / WS / Outputs

    Acq->>Src: read_chunk()
    Src-->>Acq: SourceChunk (samples (C, N), events (N,)) or None at EOF
    Acq->>Acq: TriggerEdgePreprocessor (if trigger_mode == "level") + wrap SignalChunk
    Acq->>DM: put_data(SignalChunk) (if processing_active is set)
    Acq--)Acq: PreviewCapture.offer() (bounded side-channel)
    DM-->>Proc: get_data() -> ResolvedSignalPlan.apply(chunk)
    Proc->>Proc: EpochDetector.detect(chunk) + PreTriggerBuffer
    alt Start Marker Detected
        Proc->>EP: initialize_epoch(chunk, start_idx, event_id, pre_trigger)
    end
    EP->>EP: append samples -> Filters -> Decoder.decode(window, is_final)
    alt Prediction Produced (or End/Start Forced, or Ready at Barrier)
        Proc->>Bus: TrialCompleted(TrialOutcome) + EpochProcessed
        Bus-->>Out: ResultsService + WS Broadcaster + Stimulation/Actuation Bridge
    else Non-Decoded Close (decoder_abstained / no_result / interrupted / error)
        Proc->>Bus: EpochProcessed (inspection record only)
    end
```

### 5.2 Key Data-Plane Mechanisms

1. **Normalized `SourceChunk` / `SignalChunk` & Trigger Modes ([signal.py](../omnibci/domain/signal.py), [preprocessing.py](../omnibci/infrastructure/acquisition/preprocessing.py)):**
   - Every `SignalSource.read_chunk()` returns a `SourceChunk(samples=(C, N), events=(N,))` (or `None` at EOF) with separated signal samples (fixed dtype per stream run) and safe-integer event codes (`0 .. 2**53 - 1`), which `AcquisitionRuntime` wraps into an internal `SignalChunk` carrying a monotonically increasing `sequence_id` and nanosecond timestamp.
   - Sources declaring `trigger_mode = "level"` automatically pass through `TriggerEdgePreprocessor` to convert sustained TTL level high states into single-sample rising-edge pulses (`0 -> event_id`) on `events`.
2. **Ordered Stream Attachment & Lossless Drain Barriers ([data_manager.py](../omnibci/infrastructure/ipc/data_manager.py), [processing_attachment.py](../omnibci/infrastructure/acquisition/processing_attachment.py), [metadata_inspector.py](../omnibci/infrastructure/acquisition/metadata_inspector.py), [signal_setup_service.py](../omnibci/application/services/signal_setup_service.py)):**
   - `Acquisition` can stream and serve waveform previews while `Processing` is stopped (`processing_active` event cleared -> `DataManager.put_data()` drops chunks in O(1) without blocking the device).
   - Attaching `Processing` validates observed `SignalInfo` against `ProcessingInput` channel bindings ([channel_mapping.py](../omnibci/domain/channel_mapping.py)), prepares `SignalProcessor`, enqueues `ProcessingInputStart(command_id, receipt, last_sequence)` directly into the same FIFO `mp.Queue`, and then sets `processing_active` before new chunks.
   - Detaching `Processing` or calling `StopAndDrain` injects `StreamBarrier(last_sequence)` into the FIFO; `SignalProcessor` verifies exact sequence continuity, calls `decode_if_ready()` to complete any ready epoch (or marks an incomplete in-flight epoch as `interrupted`; forced decoding applies only to end markers and unexpected starts), clears `PreTriggerBuffer`, and returns a correlated `StreamDrainReceipt`. Samples from separate connections or configurations are never concatenated into one epoch.
   - If `DataManager`'s bounded `mp.Queue(queue_size)` fills up, `Acquisition` emits `ProcessingInputFault` and detaches delivery while continuing source reading and previewing without dropping the hardware connection.
3. **Epoch State Machine, Pre-Trigger Capture & Read-Only Safety ([signal_processor.py](../omnibci/infrastructure/signal_processing/signal_processor.py), [epoch_engine.py](../omnibci/infrastructure/signal_processing/epoch_engine.py), [command_controller.py](../omnibci/infrastructure/signal_processing/command_controller.py), [epoch_processor.py](../omnibci/infrastructure/signal_processing/epoch/epoch_processor.py)):**
   - `SignalProcessor` composes `EpochProcessingEngine` (stateful `AwaitingEpochState` / `AssemblingEpochState` machine, `PreTriggerBuffer` sized to `round(ALGORITHM.baseline_duration * sample_rate)`, and plugin setup/teardown lifecycle) separately from `SignalCommandController` (worker command dispatch, `PrepareSignalProcessing`, `ResetProcessingInput`, and staged hot-swap transactions).
   - Each start marker creates a fresh `EpochProcessor` with geometric buffer growth (`_append_samples`) so incremental `decode()` calls run without quadratic reallocation.
   - Post-trigger and pre-trigger `numpy.ndarray` views passed to plugins are marked `writeable = False` (`arrays.readonly`), preventing buggy filters or decoders from mutating shared history in place.
4. **Monotonic Generation Counters & Bounded Results ([builder.py](../omnibci/infrastructure/neuroengine/builder.py), [results_service.py](../omnibci/application/services/results_service.py)):**
   - `NeuroEngineBuilder` allocates `mp.Array("q", (0, 0, -1))` shared between workers so `trial_number`, `epoch_number`, and `last_sequence` stay strictly monotonic across individual worker restarts within the same Engine `generation`.
   - `ResultsService` retains the latest 200 decoded `TrialOutcome` records plus up to the latest 2,000 `EpochProcessed` summaries (`decoded`, `no_result`, `interrupted`, `error`) in a bounded in-memory `deque` (`1 <= max_epochs <= 2000`), guarded by a monotonic `_last_epoch_number` watermark (rejecting stale or duplicate numbers after eviction), `O(1)` empty-page short-circuiting when `offset >= len(self._epochs)` (preventing `sys.maxsize` slice overflow), and reverse-sliced pagination in `O(offset + limit)` without per-request sorting or disk spill, scoped to the active Engine `generation`.
5. **Bounded Binary Preview Side-Channel ([preview_capture.py](../omnibci/infrastructure/acquisition/preview_capture.py), [preview_codec.py](../omnibci/infrastructure/acquisition/preview_codec.py), [preview_channel.py](../omnibci/infrastructure/acquisition/preview_channel.py), [preview_cache.py](../omnibci/infrastructure/acquisition/preview_cache.py)):**
   - `PreviewCapture` slices selected rows/samples into versioned binary frames (`OBP\x01` magic + 4-byte length prefix + strict UTF-8 JSON header + raw C-contiguous `ndarray` bytes; zero `pickle`) over a shared-memory `RawArray` ring buffer (`PreviewChannel`) and records `last_enqueued_sequence` after each successful enqueue.
   - `PreviewCache` validates frame header/dtype/byte bounds once on `accept()` and decodes numeric sample arrays lazily on `read()`, retaining up to 32 chunks without affecting the main signal stream.

---

## 6. Independent Output Subsystems & Peer IPC Protocol (`IpcRuntime`)

### 6.1 `IpcRuntime` & `OutputSession` Lifecycle

Both `Stimulation` and `Actuation` inherit from [OutputSession](../omnibci/application/services/output_session.py) on the server, run on shared [OutputNodeHost](../omnibci/infrastructure/ipc/output_node_host.py) plumbing on the host/node side, and communicate over [IpcRuntime](../omnibci/infrastructure/ipc/runtime.py). Unexpected managed-child exits ([process_lifecycle.py](../omnibci/infrastructure/process_lifecycle.py) -> `OutputSession.on_managed_process_exit`) and idle external peer connect/disconnect transitions ([peer_gateway.py](../omnibci/infrastructure/ipc/peer_gateway.py), [runtime.py](../omnibci/infrastructure/ipc/runtime.py)) immediately notify `RuntimeStateProjection` without requiring client commands or polling:

```mermaid
stateDiagram-v2
    [*] --> Stopped
    Stopped --> Prepared: "prepare_external() or start(auto_spawn=false, disconnected)"
    Stopped --> Active: "start(auto_spawn=true) or start(auto_spawn=false, connected)"
    Prepared --> Active: "External node connects + start()"
    Prepared --> Stopped: "stop() (unaccepted listener cancelled) or release() (settled disconnected external Actuation)"
    Active --> Prepared: "stop() (connected external Actuation settled; retained listener stays prepared)"
    Active --> Stopped: "stop() (managed child joined or external Stimulation stopped)"
    Prepared --> Quarantined: "PeerDeliveryFault / unconfirmed stop"
    Active --> Quarantined: "Subprocess crash / PeerDeliveryFault / ActuationFault (LINK_LOST, COMMAND_FAILED) / timeout / unconfirmed settlement"
    Quarantined --> Quarantined: "prepare_external() (republishes retained listener for recovery; stays quarantined)"
    Quarantined --> Prepared: "Confirmed stop() (connected external Actuation settled)"
    Quarantined --> Stopped: "Confirmed stop() / release()"
```

| Aspect | Stimulation ([stimulation_service.py](../omnibci/application/services/stimulation_service.py)) | Actuation ([actuation_service.py](../omnibci/application/services/actuation_service.py)) |
| --- | --- | --- |
| **Default TCP Listener** | `127.0.0.1:8765` (bound on demand; `max_clients=1` when external) | `127.0.0.1:8001` (bound on demand; always `max_clients=1`) |
| **Session Identity** | Independent session UUID (`CONFIG.generation`), `engine_revision = None` | Independent session UUID (`CONFIG.generation`), `engine_revision = None` |
| **Closed-Loop Link** | `engine_linked` when Engine ready + Stimulation active & connected; forwards `TrialCompleted` for visual feedback | `engine_linked` when Engine ready + Actuation active & connected; translates `TrialCompleted` -> `ActuationCommand(ActuationIntent)` |
| **Command Queuing** | FIFO `_QueuedStimTrial` queue correlated back to caller upon trial presentation; emits `StimulationAck` | **1-slot latest-value mailbox** (supersedes older pending intents with `status="superseded"`) + optional `max_command_age_s` staleness gate (`status="stale"`); `ActuationAppService.on_actuation_ack` subscribes directly on `IpcRuntime` to log validated `ok` / `superseded` / `stale` / `cancelled` receipts by `command_id` without requiring WebSocket clients or `NeuroEngine` |
| **Liveness & Safety** | Nominal display refresh rate check (`validate_display_refresh_rate`), monotonic elapsed-seconds `RenderLoop`, `TriggerEmitter.clear()` on teardown | Periodic `ActuationState` heartbeat (`watchdog_timeout_s / 2`), channel-tagged `PeerChannel` watchdog (`LINK_LOST` failsafe) and classified `ActuationFault` handling (`INVALID_COMMAND` recorded without quarantine; `LINK_LOST` during unsettled execution and `COMMAND_FAILED` / `COMMAND_INTERRUPTED` pause the actuation node, cancel pending intents, and quarantine `"actuation"` while ignoring stale `channel_id` alarms), session-scoped `last_fault`/`last_state` surfaced in `GET /api/v1/actuation/status` and pushed as `ActuationFault`/`ActuationState` WebSocket telemetry, plus mandatory `SettleActuation` receipt (`paused`, `execution_complete`, `outputs_settled`) before resume, stop, or replacement |

### 6.2 Wire Protocol & External-Node Handshake

All `IpcRuntime <-> Output Host` links use [protocol.py](../omnibci/infrastructure/ipc/protocol.py), [contracts.py](../omnibci/infrastructure/ipc/contracts.py), [network.py](../omnibci/infrastructure/ipc/network.py) (sharing `_FramedEventTransport` for length-prefixed framing, dispatch, write-timeout drainage, and connection cleanup across `NetworkClient` and `NetworkServer`), and [peer_channel.py](../omnibci/infrastructure/ipc/peer_channel.py):

```text
+---------------------------+---------------------------+-------------------------------+
| version: uint32 BE (4 B)  | body_size: uint32 BE (4 B)| UTF-8 JSON Body (0 .. 1 MiB)  |
| PROTOCOL_VERSION = 1      | 0 = keep-alive frame      | {"type": <EventType>, "data"} |
+---------------------------+---------------------------+-------------------------------+
```

1. **Pre-Allocation Header Validation:** Readers validate the 8-byte header (`version == 1`, `body_size <= 1,048,576`) before reading the body, preventing peer-controlled memory exhaustion.
2. **Pinned Execution Handshake (External Nodes):**
   - External nodes ([node_client.py](../omnibci/infrastructure/node_client.py)) poll `GET /api/v1/config/nodes/{role}` until the role is prepared (`state == "running"`), receiving a role-scoped `NodeConfiguration` with `generation`, `module_revisions`, `operation_id`, and controller-pinned per-slot `content_sha256` digests.
   - After verifying local plugin digests and execution requirements (`platforms`, `engines.omnibci`, `[package.requires]`) before import and initializing local hardware/display, the node dials TCP and sends `EventType.PeerHello` carrying its local `PluginExecutionReceipt` (artifact, bindings, content, and environment SHA-256 digests).
   - `NetworkServer` enforces `max_clients` across its tracked writers (`_clients`, `_pending_clients`, `_closing_writers`), verifies `PeerIdentity.accepts(receipt)`, pins the accepted `execution_receipt` (rejecting mismatched receipts on reconnect), records it in `PluginExecutionHistory`, and replies `EventType.PeerAccepted` before admitting business events.
3. **Bounded Non-Blocking Sender, Cooperative Burst Yield & Anti-Replay:**
   - Each `PeerChannel` owns a bounded `asyncio.Queue` (default 64 items) tagged with the active socket's `connection_token`. EventBus callbacks enqueue without awaiting socket I/O; queue overflow or write timeout closes the socket, publishes `PeerDeliveryFault` (listing `unsent_command_ids`), and never replays queued messages onto a subsequent reconnection.
   - Inside output hosts (`OutputNodeHost`), the in-process `EventBus(queue.Queue)` ([event_bus.py](../omnibci/infrastructure/ipc/event_bus.py)) deep-copies mutable container payloads (`dict`/`list`/`set`/`bytearray`) to preserve value isolation without `pickle`, wakes via `asyncio.Event`, and yields cooperatively (`await asyncio.sleep(0)`) after dispatching each event so burst traffic (such as superseded `ActuationCommand` receipts) lets `PeerChannel._send_outbound()` drain before the send queue fills.

---

## 7. Configuration, Runtime Identity & Transactional Apply Engine

### 7.1 User Configuration & State Directory Layout

Located at `OMNIBCI_CONFIG_DIR` or platform default (`~/Library/Application Support/OmniBCI` on macOS, `~/.config/OmniBCI` on Linux, `%LOCALAPPDATA%/OmniBCI` on Windows; see [config_paths.py](../omnibci/infrastructure/config_paths.py)). Saved Profiles, snapshots, and node projections retain portable strings; on the executing node, `resolve_config_path()` and the plugin loader's recursive `"format": "path"` resolution resolve relative paths against this active `config_root` before constructing plugins (such as the built-in `FileReader`), while preserving absolute and `~`-expanded paths directly:

```text
<config_root>/
├── settings.toml                       # Shared file: [engine] runtime settings + Server startup settings
├── activation/
│   ├── acquisition.toml                # Accepted Acquisition settings + pinned plugin bindings
│   ├── processing.toml                 # Accepted Processing settings + decoder/detector/filter bindings
│   ├── stimulation.toml                # Accepted Stimulation settings + paradigm/trigger bindings
│   ├── actuation.toml                  # Accepted Actuation settings + effector binding
│   └── history/<module>/<entry_id>.toml # Accepted module activation history (A -> B -> A supported)
├── plugin-profiles/
│   └── <profile_id>/
│       ├── current.toml                # Reusable named parameter profile (integer revision)
│       └── history/<rev>.toml          # Immutable profile history
├── execution-history/
│   └── <sha256>.json                   # Recorded PluginExecutionReceipts from workers and external nodes
└── locks/
    ├── controller.lock                 # Server lifespan exclusive OS lock (paired with <plugin_root>/locks/controller.lock)
    ├── worker-{acquisition,processing,stimulation,actuation}.lock # Managed child OS locks (held in both roots through teardown)
    └── {settings,profiles,acquisition,processing,stimulation,actuation}.lock
```

At lifespan startup, `AppContainer.start()` / `start_async()` claims the process-wide `_active_owner` slot before acquiring `locks/controller.lock` immediately on both resolved `config_root` and `plugin_root` in sorted path order via [storage.py](../omnibci/infrastructure/storage.py) (creating no lock files when merely constructing the FastAPI app or when rejected by an active in-process container), then probes all four `locks/worker-<module>.lock` files under one shared `3 s` grace deadline so workers exiting after an abrupt prior controller crash can finish cleanup before takeover; contention or timeout rolls back both controller locks and process ownership without mutating state.

### 7.2 Three-Tier Configuration & Apply Strategies

1. **Saved Profiles (`PluginProfile`):** Optional reusable parameter presets per plugin contribution; editing or saving a Profile never mutates a running module.
2. **Accepted Configuration (`ModuleActivation` / `EngineSettings`):** Persisted in `activation/*.toml` and `settings.toml` (`[engine]`), versioned by deterministic SHA-256 content hashes. Note that `[engine]` and Server startup settings (`LOGGING.*`, `NEUROENGINE.command_timeout_s`, `PLUGINS.user_dir`) share `settings.toml` under `locks/settings.lock` while hashing and validating independently so invalid values in one never block repairing the other.
3. **Applied Runtime Configuration:** Held in memory by the owning runtime (`NeuroEngineService` for `engine`/`acquisition`/`processing`; `StimulationAppService` for `stimulation`; `ActuationAppService` for `actuation`).

**[RuntimeConfigurationService](../omnibci/application/services/runtime_configuration_service.py), [RuntimeApplyCoordinator](../omnibci/application/services/runtime_apply_service.py) & [runtime_apply_strategies.py](../omnibci/application/services/runtime_apply_strategies.py) Transition Matrix:** (`RuntimeApplyCoordinator` is the single transaction owner for admission, revision/peer checks, persistence, rollback policy via `run_transaction()`, recovery classification, and explicit `acquisition_status()` queries, dispatching strategy-specific worker steps to `runtime_apply_strategies.py`.)

| Change Scope | Selected Strategy | Execution Behavior |
| --- | --- | --- |
| Identical revision | `no_change` | No runtime restart or history entry. |
| Stopped owner / stopped worker | `select_on_start` | Validates and persists accepted configuration; acknowledges on inactive Engine graph if applicable. |
| Decoder/Filter parameters marked `x-apply: "trial"` | `trial_boundary` | Stages candidate pipeline in `SignalProcessor` via `StageProcessingConfiguration`; installs immediately when no epoch is active or swaps atomically at the next epoch boundary (`CancelProcessingConfiguration` reconciles timeouts). |
| Other Decoder/Filter changes (same detector/mapping/baseline) | `module` (processing) | Detaches and drains Processing input, replaces pipeline inside the live worker, persists TOML, and re-prepares/re-attaches input; rolls back pipeline and TOML if persistence fails before re-attachment when rollback is permitted and prior revisions remain current, whereas ineligible rollback or post-persistence re-attachment failure marks recovery required without rolling back. |
| Stimulation or Actuation changes | `module` (output) | Pauses/settles and stops/releases only that output session via `OutputSession`, starts/prepares replacement, and persists TOML without touching `NeuroEngine`; rolls back to the previous session on replacement or persistence failure when rollback is permitted, otherwise marks recovery required. |
| Processing detector, `baseline_duration`, or channel mapping | `rebuild` (processing) | Detaches input, stops and respawns `SignalProcessingWorker`, persists TOML, re-attaches input. |
| Acquisition source or parameters | `rebuild` (acquisition) | Drains stream, captures `SourceCheckpoint` (if supported), restarts `AcquisitionWorker`, reconnects, restores checkpoint or verifies `live-current` support (`restart-only` sources pause safely rather than rewinding), persists TOML, and resumes streaming. |
| Engine foundation (`queue_size`, `startup_timeout_s`, `debug`) | `rebuild` (engine) | Quiesces Acquisition/Processing, rebuilds `NeuroEngine` with a new `generation`, restores previously active A/P workers and source state, while leaving independent `Stimulation` and `Actuation` sessions uninterrupted. |

---

## 8. Plugin Architecture (Plugin API v1)

### 8.1 Contribution Kinds & Canonical SDK (`omnibci.sdk`)

| Subsystem | Contribution Kind | Base Contract in `omnibci.sdk` | Execution Process |
| --- | --- | --- | --- |
| **Acquisition** | `acquisition` | `SignalSource` (+ `SignalInfo`, `ChannelDescriptor`, `SourceChunk`) | `AcquisitionWorker` |
| **Processing** | `epoch_detector`<br>`filter`<br>`decoder` | `EpochDetector` (`EpochBoundary`)<br>`Filter`<br>`Decoder` (`Prediction`, `Abstention`) | `SignalProcessingWorker` |
| **Stimulation** | `paradigm`<br>`trigger` | `Paradigm`<br>`TriggerEmitter` | `Stimulation` process / external node |
| **Actuation** | `effector` | `Effector` | `Actuation` process / external node |

`omnibci.sdk` exposes 13 public names (the 7 role ABCs plus the 6 core value types `SignalInfo`, `ChannelDescriptor`, `SourceChunk`, `EpochBoundary`, `Prediction`, and `Abstention`, with zero single-field wrapper classes). Constructors follow one keyword-argument rule across API v1: the loader passes `input_signal=signal, parameters=params, resource_root=root` for the three Processing kinds or `parameters=params, resource_root=root` for all other kinds (with schema defaults and `"format": "path"` resolution applied on the executing node), and every role ABC provides a concrete `__init__` storing those detached attributes on `self`; see [plugin-api-v1.md](plugin-api-v1.md#3-construction-and-allowed-inputs).

### 8.2 Four-Stage Plugin Pipeline

```mermaid
flowchart LR
    M["manifest.toml + *.schema.json"] -->|"1. Static Parse (No Import)"| Cat["PluginCatalog"]
    Cat -->|"2. Store & In-Memory RLock"| Store["ManagedPluginPackageStore + RLock"]
    Store -->|"3. Pin & Hash Inventory"| Prep["PluginArtifactPreparer -> PluginExecutionReceipt"]
    Prep -->|"4. SHA-256 Verified Import"| Load["PluginLoader (_ArtifactFinder / _ArtifactSourceLoader)"]
```

1. **Built-in & Managed Package Discovery ([catalog.py](../omnibci/infrastructure/plugin_management/catalog.py), [manifest.py](../omnibci/infrastructure/plugin_management/manifest.py)):** Scans built-in plugins (`omnibci/infrastructure/plugins/`) and enabled user packages (`OMNIBCI_PLUGIN_DIR`, `PLUGINS.user_dir`, or the platform default `<user_data>/plugins/`—on Windows, `%LOCALAPPDATA%\OmniBCI\plugins` with automatic upgrade fallback to legacy `%LOCALAPPDATA%\OmniBCI\OmniBCI\plugins` when only the legacy directory contains installed packages or `state/enabled.json`, and an explicit `PluginPackageStorageError` if both directories hold installed plugin state), validating `manifest.toml` v1, JSON Schemas, and AST import rules without executing plugin code. Cross-OS `platforms`, `engines.omnibci`, and `[package.requires]` checks are deferred to executing-node preparation before import.
2. **Package Store, Marketplace & Reference Protection ([store.py](../omnibci/infrastructure/plugin_management/store.py), [execution_history.py](../omnibci/infrastructure/plugin_management/execution_history.py), [package_service.py](../omnibci/application/plugin_management/package_service.py)):** Manages `.zip` archive installation, enable/disable state, marketplace downloads ([market.py](../omnibci/infrastructure/plugin_management/market.py)), and execution-receipt audit history with zero persistent runtime state files. A shared in-memory `threading.RLock` wired in [bootstrap.py](../omnibci/bootstrap.py) serializes configuration writes, artifact preparation, and package mutations: additive operations (`install`, `enable`) stay non-blocking while modules run, and `PluginPackageService` inspects saved profiles, accepted configurations, pending operations, and live runtime snapshots across `Engine`, `Stimulation`, and `Actuation` to block disabling or uninstalling in-use packages.
3. **Artifact Preparation & Execution Receipts ([preparation.py](../omnibci/infrastructure/plugin_management/preparation.py)):** Before spawning a local host (or activating on an external node), `PluginArtifactPreparer` checks executing-node `platforms`, `engines.omnibci`, and PEP 440 `[package.requires]`, inventories every file in each selected plugin directory, embeds verified file maps (`PLUGINS.artifacts`) and `content_sha256` digests into the snapshot, and generates a `PluginExecutionReceipt` recorded on startup confirmation.
4. **Verified On-Demand Loading & Operator-Trusted Integrity Model ([loader.py](../omnibci/infrastructure/plugin_management/loader.py)):** Installs a custom `sys.meta_path` finder (`_ArtifactFinder`) that loads each plugin under an isolated synthetic package root `_omnibci_plugin_<sha256>` (formatted in executing-node logs as readable `package_id@version` labels), resolves `"format": "path"` parameters on the executing node, forbids bytecode-only `.pyc` imports, refuses symlink/path escapes, and re-verifies every `.py` and native extension file's SHA-256 against the prepared inventory at load time. Third-party plugins follow an **operator-trusted code model** (provenance and SHA-256 integrity verification without OS sandboxing), and distributed output nodes target controlled laboratory LAN environments.

---

## 9. Presentation, Security, Web Console & Desktop Architecture

### 9.1 REST API, WebSocket Stream & Security Middleware

- **REST Contract (`/api/v1`):** 13 modular FastAPI router modules (`server`, `engine`, `acquisition`, `processing`, `stimulation`, `actuation`, `results`, `config`, `signal_setup`, `plugin_config`, `runtime_config` including `GET /api/v1/runtime/snapshot`, `plugin_packages`, `plugin_market`) return `{success: true, message, data}` or `{success: false, code, message, detail}` ([errors.py](../omnibci/presentation/errors.py)). [scripts/export_openapi.py](../scripts/export_openapi.py) exports both REST and Pydantic `WsMessage` schemas into [docs/openapi.json](openapi.json), from which `npm --workspace web run codegen` generates [web/src/api/rest-types.ts](../web/src/api/rest-types.ts) and [web/src/api/ws-types.ts](../web/src/api/ws-types.ts) (via [generate-ws-types.mjs](../web/scripts/generate-ws-types.mjs), verified by `codegen:check`).
- **WebSocket Stream (`/api/v1/ws/results`) & Runtime State Projection:** App-scoped `app.state.results_broadcaster` ([ResultsBroadcaster](../omnibci/presentation/websockets/results.py)) bridges background threads onto FastAPI's event loop, pushing discriminated JSON messages (`TrialCompleted`, `StimulationAck`, `ActuationFault`, `ActuationState`, `RuntimeStateChanged`, and 15 s `Ping` heartbeats). Service state transitions, admission/quarantine changes, unexpected managed-child exits, and idle external peer connect/disconnect events feed [RuntimeStateProjection](../omnibci/application/services/runtime_state_projection.py), which versions unified snapshots with an `instance_id`-scoped monotonic `revision`. On the client, [useResultsFeed.ts](../web/src/hooks/useResultsFeed.ts) initiates the WebSocket subscription and fetches `GET /api/v1/runtime/snapshot` on mount, then refreshes both `GET /api/v1/runtime/snapshot` and `GET /api/v1/results` once the socket opens (after asynchronous session verification in browser mode), reconciles results by `(generation, trial_number)`, and feeds a single projected runtime flow (`reconcileRuntimeSnapshot`, `useProjectedStatus`, hook-lifetime monotonic sequence allocation via `markRuntimeWriteStart` paired with per-snapshot `runtimeObservationSeq`) into [useAcquisition.ts](../web/src/hooks/useAcquisition.ts), [useRuntimeConfiguration.ts](../web/src/hooks/useRuntimeConfiguration.ts), and [useRuntimeControls.ts](../web/src/hooks/useRuntimeControls.ts) with stale-GET rejection, WS reconnect resync, `instance_id` restart resets, and post-write uncertain-operation reconciliation—retiring both the former server `0.5 s` stimulation status poller and all legacy client runtime polling fallbacks (retaining `usePoll` solely for [ServerLogs.tsx](../web/src/features/settings/ServerLogs.tsx)).
- **Authentication & CSRF/Origin Protection ([security.py](../omnibci/presentation/security.py)):**
  - When `OMNIBCI_API_TOKEN` is set, CLI/node/Desktop clients authenticate via `Authorization: Bearer <token>`.
  - Browser clients exchange the token once at `POST /api/v1/server/session` for an `HttpOnly`, `SameSite=Strict` session cookie (`omnibci_session`; never stored in `localStorage` or URLs). All cookie-authenticated writes and WebSocket handshakes enforce strict `Origin` matching (`same_origin()`).
- **Graceful Write Draining & Reversible Shutdown ([security.py](../omnibci/presentation/security.py), [shutdown_service.py](../omnibci/application/services/shutdown_service.py)):**
  - `RequestGate.prepare()` rejects new mutating HTTP requests (`409 CONFLICT`) and awaits in-flight writes while keeping `GET` status/log endpoints responsive.
  - `ServerShutdownService.prepare()` waits for active configuration tasks, then stops `Stimulation`, `Actuation`, and `NeuroEngine` under `"all"` admission while keeping `IpcRuntime` alive so Desktop users can `resume` if a hardware stop fails. Final lifespan exit calls `AppContainer.stop()`, which always stops `IpcRuntime` and releases both controller root locks once IPC cleanup succeeds and the `neuro-engine` thread finishes (including deferred release via `on_shutdown_complete` / `after_thread_exit` after a shutdown timeout).

### 9.2 React Web Console (`web/`)

```mermaid
flowchart TD
    Shell["Shells & App Chrome (BrowserApp, DesktopApp, App, TopBar, StatusBar, routes)"]
    Features["Feature Workspaces (features/{session,results,plugins,settings}/*)"]
    Hooks["Runtime & Config Hooks (useCurrentConfiguration, useRuntimeConfiguration, useRuntimeControls, useAcquisition, useAcquisitionPreview, useResultsFeed)"]
    Domain["Pure Domain Layer (web/src/domain/* — AST-Verified Zero External Runtime Imports)"]
    UI["Zero-Dep Native UI Primitives, Tokens & Shared Dialogs (web/src/shared/ui/*)"]
    API["REST & WS Clients (web/src/api/*, generated rest-types.ts + ws-types.ts)"]
    Platform["PlatformHost Port (web/src/platform/* — BrowserHost / DesktopHost)"]

    Shell --> Features
    Shell --> Hooks
    Features --> Hooks
    Features --> Domain
    Features --> UI
    Hooks --> Domain
    Hooks --> API
    API --> Platform
    Shell --> Platform
```

- **Four-Workspace Workbench Shell & Legacy Hash Compatibility ([App.tsx](../web/src/App.tsx), [routes.ts](../web/src/app/routes.ts), [TopBar.tsx](../web/src/app/TopBar.tsx), [StatusBar.tsx](../web/src/app/StatusBar.tsx), [WorkspaceChrome.tsx](../web/src/app/WorkspaceChrome.tsx), [ConsoleProvider.tsx](../web/src/app/ConsoleProvider.tsx)):** Consolidates navigation into four top-level spaces—**Session** (`#session`), **Results** (`#results`), **Plugins** (`#plugins`), and **Settings** (`#general`, `#logs`). Legacy module routes (`#acquisition`, `#processing`, `#stimulation`, `#actuation`) open the Session workspace with the matching configuration drawer, while legacy `#run` and unknown hashes resolve to Session with no drawer. Only the 5 entry `.tsx` files (`App.tsx`, `BrowserApp.tsx`, `DesktopApp.tsx`, `main.tsx`, `i18n.tsx`) live at `web/src/` root; workbench shell, platform bindings, feature workspaces, and shared primitives live under `app/`, `platform/`, `features/*`, and `shared/ui/`. `ConsoleProvider` intentionally remains a single context after both live Electron Chromium WebSocket streaming benchmarks (20 Hz across Session, Plugins, Settings, and Results plus a 50 Hz burst with the populated 12-field Processing `ConfigDrawer` and 8-channel `ProcessingInput` open: `16.66–16.67 ms` mean `requestAnimationFrame` interval, `18.6–18.7 ms` max interval, zero `requestAnimationFrame` intervals over `20 ms`, and zero Chromium `longtask` entries) and synthetic Node `React.Profiler` / production-mode reconciliation benchmarks (`0.88–2.64 ms/trial` JS reconciliation wall-clock average over 200 synchronous updates, excluding browser layout/paint) confirmed no frame-pacing bottleneck warranting splitting `useResultsFeed` and `ConsoleProvider`.
- **Unified Session Workspace ([web/src/features/session/](../web/src/features/session/)):**
  - **v2 Pipeline Board ([SessionPage.tsx](../web/src/features/session/SessionPage.tsx), [PipelineBoard.tsx](../web/src/features/session/PipelineBoard.tsx), [PipelineNodeCard.tsx](../web/src/features/session/PipelineNodeCard.tsx)):** Mirrors backend process topology directly—an `Engine` container enclosing `Acquisition -> Signal Processing` (with live channel-mapping summary) bridged via trial-sync and command lines to parallel independent `Stimulation` and optional `Actuation` nodes (`Waiting for Engine` when active before Engine start, with live Actuation fault/recovery notices surfaced on the Actuation card from `ActuationFault`/`ActuationState` telemetry and `last_fault`/`last_state` status).
  - **Slide-Over Configuration Drawer ([ConfigDrawer.tsx](../web/src/features/session/ConfigDrawer.tsx), [useDrawerCatalog.ts](../web/src/features/session/useDrawerCatalog.ts), [PresetBar.tsx](../web/src/features/session/PresetBar.tsx), [DrawerFilterChain.tsx](../web/src/features/session/DrawerFilterChain.tsx), [DrawerAdvancedSettings.tsx](../web/src/features/session/DrawerAdvancedSettings.tsx)):** Unifies plugin selection, saved profile CRUD, schema-driven forms ([SchemaForm.tsx](../web/src/shared/ui/SchemaForm.tsx)), ordered filter-chain authoring (new draft, add, reorder, remove), decoder channel mapping ([ProcessingInput.tsx](../web/src/features/session/ProcessingInput.tsx), refreshed on Acquisition/Processing accepted/applied revisions, projected `signal.source_revision` changes, and window focus), host/timing settings (preserving empty numeric inputs for validation), multi-client conflict recovery (`loadAccepted`), and inline module controls ([ModuleRuntime.tsx](../web/src/features/session/ModuleRuntime.tsx)).
  - **One-Click Session Orchestration, Preflight, Reconnect Gate & Signal Inspection ([useSessionRunner.ts](../web/src/features/session/useSessionRunner.ts), [PreflightPopover.tsx](../web/src/features/session/PreflightPopover.tsx), [TrialPanel.tsx](../web/src/features/session/TrialPanel.tsx), [SignalPreviewCard.tsx](../web/src/features/session/SignalPreviewCard.tsx), [useAcquisitionPreview.ts](../web/src/hooks/useAcquisitionPreview.ts)):** Cross-module `Start session` / `Stop session` macro-orchestration intentionally resides in the frontend pure state machine ([session-runner.ts](../web/src/domain/session-runner.ts)) for single active operator control rather than a server-side `/api/v1/session/*` meta-state-machine. For joint acquisition and decoding, the Engine chain runs `Engine -> Processing -> Connect -> Verify input -> Read` in parallel with independent outputs, reconciling final state via tracked-operation lookup plus one coherent `GET /api/v1/runtime/snapshot`. Reading requires a ready input receipt (`signalReadinessMatches` in [module-state.ts](../web/src/domain/module-state.ts)) matching the Engine generation, source connection, and both module revisions. Acquisition-only sessions can still read independently. Similarly, `restartModule("acquisition")` in [useRuntimeControls.ts](../web/src/hooks/useRuntimeControls.ts) captures pre-disconnect Processing activity directly from the pre-disconnect snapshot, secures a fresh post-connect snapshot matching the new `connection_id`, and gates automatic joint resume on `signalReadinessMatches`—staying connected and paused with a connection-/generation-scoped reason if Processing stopped or input is unready, while keeping acquisition-only reconnects and manual **Start reading** permissive. The runner enforces multi-client conflict checks consistently across Preflight, Start, and Retry, and on `Stop session` drains in-flight starts before rechecking and stopping any subsystem that became active during cancellation. Collapsible panels house the discrete single-chunk waveform preview alongside the reducer-backed, fully bilingual (`en`/`zh`) exact matrix inspector ([AcquisitionPreview.tsx](../web/src/features/session/AcquisitionPreview.tsx), collapsed by default so `usePreviewPoll` runs one active status loop—`1.5 s` in the card or `250 ms` in the inspector—stopping when idle or once `last_enqueued_sequence` and its waveform arrive, while `usePreviewWaveform` shares in-flight chunk reads across the sparkline, matrix detail, and retained-window search), epoch log, and stimulation acknowledgements.
- **Consolidated Results, Plugins & Settings Views:** [ResultsPage.tsx](../web/src/features/results/ResultsPage.tsx) combines [TrialResults.tsx](../web/src/features/results/TrialResults.tsx), paginated [EpochProcessing.tsx](../web/src/features/results/EpochProcessing.tsx), and acknowledgements; **Plugins** ([web/src/features/plugins/](../web/src/features/plugins/)) hosts [PluginMarket.tsx](../web/src/features/plugins/PluginMarket.tsx) (backed by reducer hook [usePluginMarket.ts](../web/src/features/plugins/usePluginMarket.ts)) and [DecoderDeveloperGuide.tsx](../web/src/features/plugins/DecoderDeveloperGuide.tsx); **Settings** ([web/src/features/settings/](../web/src/features/settings/)) hosts [ConfigCard.tsx](../web/src/features/settings/ConfigCard.tsx) and [ServerLogs.tsx](../web/src/features/settings/ServerLogs.tsx).
- **Pure Domain Layer & Zero-Dependency Native UI ([web/src/domain/](../web/src/domain/), [web/src/shared/ui/](../web/src/shared/ui/)):**
  - Pure TypeScript modules—[acquisition-preview.ts](../web/src/domain/acquisition-preview.ts), [module-state.ts](../web/src/domain/module-state.ts), [pipeline.ts](../web/src/domain/pipeline.ts), [preflight.ts](../web/src/domain/preflight.ts), [processing-input.ts](../web/src/domain/processing-input.ts), [schema-validation.ts](../web/src/domain/schema-validation.ts), [session-runner.ts](../web/src/domain/session-runner.ts), [target-mapping.ts](../web/src/domain/target-mapping.ts), and [trial-plan.ts](../web/src/domain/trial-plan.ts)—own state derivation, session orchestration, preview selection/value-key matching, and schema/channel/target-mapping validation with explicit translator injection. AST checks in [domain-purity.test.mjs](../web/tests/domain-purity.test.mjs) enforce zero runtime external imports in `web/src/domain/*.ts` and preserve the 5-entry `web/src/` root layout.
  - [tokens.css](../web/src/shared/ui/tokens.css), [primitives.css](../web/src/shared/ui/primitives.css), [index.tsx](../web/src/shared/ui/index.tsx), [ConfigDialog.tsx](../web/src/shared/ui/ConfigDialog.tsx), [SchemaForm.tsx](../web/src/shared/ui/SchemaForm.tsx), and [WorkbenchIcon.tsx](../web/src/shared/ui/WorkbenchIcon.tsx) implement semantic design tokens (`light-dark()`, `prefers-reduced-motion`, `prefers-contrast: more`), accessible native primitives (`StatusRing`, `Popover`, `Drawer`, `Disclosure`), and shared UI components with zero third-party UI runtime dependencies beyond `react` and `react-dom`.
- **Dual-Host Platform Boundary ([web/src/platform/](../web/src/platform/), [transport.ts](../web/src/api/transport.ts), [results-socket.ts](../web/src/api/results-socket.ts)):** Isolates REST, WebSocket, request-cancellation guards ([request-guard.ts](../web/src/platform/request-guard.ts)), dirty-state, language, and file-picker capabilities behind a single typed `PlatformHost` contract ([contracts.ts](../web/src/platform/contracts.ts)), routing over browser `fetch`/`WebSocket` in web mode ([BrowserApp.tsx](../web/src/BrowserApp.tsx), [browser-host.ts](../web/src/platform/browser-host.ts)) or through Electron's `app://omnibci` scheme and IPC subscription bridge in desktop mode ([DesktopApp.tsx](../web/src/DesktopApp.tsx), [desktop-host.ts](../web/src/platform/desktop-host.ts)). Both shells inject their server-connection pill into the shared `TopBar` and share 100% of UI components, domain logic, hooks, and full `en`/`zh` locales.

### 9.3 Electron Desktop & Relocatable Python Runtime (`desktop/`)

```mermaid
sequenceDiagram
    participant R as Renderer (React UI, app://omnibci)
    participant M as Electron Main (ServerConnection + LocalServer)
    participant P as Bundled CPython (server.py --desktop)

    R->>M: IPC connection:connect({kind: "owned"})
    M->>P: spawn python -I -B -u -m omnibci.presentation.server --desktop
    M->>P: stdin JSONL {"op": "bootstrap", "token": "<random>", "launch_id": "..."}
    P->>P: dup stdout -> redirect fd 1 to stderr -> bind 127.0.0.1:0 + Win32 Job
    P-->>M: stdout JSONL {"event": "ready", "url": "http://127.0.0.1:<port>", "instance_id": "..."}
    M->>P: GET /api/v1/server/info (Bearer token, verify instance_id & desktop_api_version == 1)
    M-->>R: connection:changed (status = "ready")
    R->>M: fetch("app://omnibci/api/v1/...") + IPC results:subscribe
    M->>P: Forward HTTP + WS with Bearer token (credentials never enter renderer)
    Note over R,P: On Window Close / Disconnect
    M->>P: stdin JSONL {"op": "prepare_shutdown", "id": "..."}
    P-->>M: {"event": "shutdown_progress", "phase": "..."} -> {"event": "result", "ok": true}
    M->>P: stdin JSONL {"op": "shutdown", "id": "..."}
```

- **Renderer Isolation ([main.ts](../desktop/src/main.ts), [preload.ts](../desktop/src/preload.ts)):** Runs with `contextIsolation: true`, `sandbox: true`, `nodeIntegration: false`, all browser permissions denied, navigation/popups blocked, and a strict `Content-Security-Policy` served via the custom `app://omnibci` protocol handler. Owned-server tokens are generated and held in the Electron main process (`LocalServer` and `ServerConnection`) and never enter the renderer; existing-server tokens entered in the connection form are submitted once over IPC to `ServerConnection` and immediately cleared from renderer state.
- **FD-Isolated Sidecar Protocol ([server.py](../omnibci/presentation/server.py)):** Immediately on `--desktop` startup, Python duplicates the inherited `stdout` descriptor for JSONL control messages and redirects file descriptor `1` (`stdout`) to `stderr` via `os.dup2`, ensuring stray `print()` calls or C-library output from native EEG/OpenGL drivers can never corrupt the control stream.
- **Reproducible Bundled Runtime ([desktop/README.md](../desktop/README.md)):** Packages a real, relocatable `python-build-standalone` CPython 3.14.8 interpreter outside `app.asar` (preserving `sys.executable` and `multiprocessing` `spawn` semantics across `win32-x64`, `darwin-arm64`, `darwin-x64`, and `linux-x64`), verified against hash-locked wheels (`desktop/runtime/locks/`), Mach-O/GLIBC baseline audits, post-build [verify-runtime.py](../desktop/scripts/verify-runtime.py), and end-to-end Electron [smoke.mjs](../desktop/scripts/smoke.mjs).

---

## 10. Documentation Map

| Topic | Document |
| --- | --- |
| Plugin API v1 (`omnibci.sdk`) contracts, `manifest.toml` v1 & schemas | [plugin-api-v1.md](plugin-api-v1.md) |
| Plugin authoring workflow (`validate`, `package`, `develop`) & Decoder guide | [plugin-development.md](plugin-development.md) |
| Machine-readable REST & WebSocket contract | [openapi.json](openapi.json) |
| Electron desktop packaging & runtime verification | [desktop/README.md](../desktop/README.md) |
