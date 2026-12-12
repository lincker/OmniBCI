<!--
 * @Author: lincker
 * @Date: 2025-04-28 14:21:21
 * @LastEditors: lincker haolin.d.wu@gmail.com
 * @LastEditTime: 2025-12-23 09:42:20
 * @FilePath: /OmniBCI/Readme.md
 * @Description: 
 * 
 * Copyright (c) 2025 by lincker, All Rights Reserved. 
-->
# OmniBCI

OmniBCI is a cross-platform brain-computer interface (BCI) framework for EEG
acquisition, real-time signal processing, visual stimulation, external-device
actuation, and unified Web and Electron desktop operation. Data sources, epoch
detectors, preprocessing filters, decoders, stimulation paradigms, triggers, and
effectors can be extended through Plugin API v1 packages. The system runs on
Windows, macOS, and Linux.

## Features

- File playback and multiple EEG acquisition devices.
- Pluggable epoch boundary detection, preprocessing filters, and decoding algorithms.
- Visual stimulation in an independent OpenGL process or remote display node.
- External-device actuation through serialized effector plugins.
- A FastAPI REST + WebSocket server shared by a React web console (`web/`) and an
  Electron desktop app (`desktop/`).
- Managed single-machine subprocesses or distributed stimulation and actuation
  across multiple machines.

## System Architecture

### Subsystem View

```text
+-------------------------------+   REST / WebSocket    +-------------------------------+
| Web Console / Electron App    | <-------------------> | FastAPI Presentation Layer    |
+-------------------------------+                       +---------------+---------------+
                                                                        |
                                   +------------------------------------+--------------------+
                                   |                                                         |
                         data-plane orchestration                                  output sessions (IpcRuntime)
                                   |                                                         |
                                   v                                                         v
+---------------+  EEG  +--------------------+  chunks  +--------------------+    +--------------------+
| Signal Source | ----> | AcquisitionWorker  | -------> | SignalProcessing   |    | Framed TCP Peers   |
| device / file |       | connect / preview  |          | epoch/filter/decode|    +---------+----------+
+---------------+       +--------------------+          +---------+----------+              |
                                                                  |             +-----------+-----------+
                                                            TrialCompleted      |                       |
                                                          (closed-loop link)    v                       v
                                                                  +---> +---------------+       +---------------+
                                                                        | Stimulation   |       | Actuation     |
                                                                        | paradigm / GL |       | effector host |
                                                                        +---------------+       +-------+-------+
                                                                                                        |
                                                                                                        v
                                                                                                +---------------+
                                                                                                | Target Device |
                                                                                                +---------------+

+-------------------------------------------------------------------------------------------------------+
| Plugin API v1 (`omnibci.sdk`): static manifest/schema catalog -> SHA-256 verified loader             |
| SignalSource: Acquisition    | EpochDetector / Filter / Decoder: Processing                          |
| Paradigm / Trigger: Stimulation | Effector: Actuation                                                 |
+-------------------------------------------------------------------------------------------------------+
```

### Code Layers

The project follows domain-driven design and Clean Architecture. Dependencies
point inward:

| Layer | Directory | Responsibility |
| --- | --- | --- |
| Presentation | `omnibci/presentation` | FastAPI routes, request/response schemas, authentication middleware, `--desktop` sidecar control, and WebSocket endpoints |
| Application | `omnibci/application` | Use-case orchestration, commands, queries, runtime admission, configuration models, plugin package services, and outbound ports |
| Domain | `omnibci/domain` | Signal layout, channel mapping, classification results, and core plugin/renderer ports |
| Public SDK | `omnibci/sdk` | Canonical 13-symbol Plugin API v1 facade over domain contracts |
| Infrastructure | `omnibci/infrastructure` | Acquisition, signal processing, `NeuroEngine`, `IpcRuntime`, process management, plugin loader/store, TOML persistence, and built-in plugins |
| Shared kernel | `omnibci/shared` | Cross-process event contracts with zero internal package dependencies |
| Composition root | `omnibci/bootstrap.py` | Wires concrete infrastructure implementations into application services |
| Web console | `web/` | Shared React + TypeScript workbench (`@omnibci/web`: **Session**, **Results**, **Plugins**, **Settings**) |
| Desktop app | `desktop/` | Electron main/preload shell (`omnibci-desktop`) and relocatable CPython 3.14 runtime packaging |

The Application layer does not depend on Infrastructure. Infrastructure implements
ports defined by Domain and Application, while concrete bindings are centralized in
`omnibci/bootstrap.py`. Seventeen `import-linter` contracts in `pyproject.toml`
(paired with an AST SDK-import check across all built-in plugin files in
`tests/infrastructure/test_plugin_sdk.py`) continuously enforce these boundaries.

### Plugins

Built-in plugins live in `omnibci/infrastructure/plugins`. The plugin catalog
reads each plugin's `manifest.toml` and JSON Schemas without importing Python code.
Concrete implementations are SHA-256 verified and loaded on demand inside the
owning module process.

To write a third-party Decoder, open **Plugins → Decoder developer guide**
in the app, or read [the authoring guide](docs/plugin-development.md#writing-a-decoder-plugin).
The [executable starter](examples/decoder_plugin/) includes a commented manifest,
Python implementation and parameter schema.

Use `omnibci-plugin validate`, `package` and `develop` for source projects; see
[Develop an OmniBCI plugin](docs/plugin-development.md). Ordinary discovery uses
enabled managed packages and built-ins. Development uses isolated fixed snapshots
and normal module hosts.

Configure the user plugin directory with the `OMNIBCI_PLUGIN_DIR` environment
variable or `PLUGINS.user_dir` in the user configuration directory's
`settings.toml`. When unset, the directory defaults to
`~/Library/Application Support/OmniBCI/plugins` on macOS,
`~/.local/share/OmniBCI/plugins` on Linux, and `%LOCALAPPDATA%\OmniBCI\plugins`
on Windows (automatically preserving legacy `%LOCALAPPDATA%\OmniBCI\OmniBCI\plugins`
installations on upgrade when only the legacy directory has installed plugin state,
and failing explicitly if both contain installed plugins). Restart the server after
changing this deployment setting.

## Getting Started

### Requirements

- Python 3.14 or later.
- Node.js 22.12 or later, with npm.
- An OpenGL-capable graphical environment for visual stimulation.

### 1. Install the Server

Run the following commands from the repository root:

```bash
python3.14 -m venv venv
source venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

On Windows, create and activate the virtual environment with PowerShell:

```powershell
py -3.14 -m venv venv
venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Install the core runtime without visual-stimulation or development extras with:

```bash
python -m pip install -e .
```

Install the visual-stimulation dependencies without development tools with:

```bash
python -m pip install -e ".[stim]"
```

### 2. Install Workspace Dependencies

```bash
npm ci
```

### 3. Configure Modules and Settings

After starting the server and console below, open the **Session** workspace and
click any node on the pipeline board (**Acquisition**, **Signal Processing**,
**Stimulation**, or **Actuation**) to open its slide-over configuration drawer.
Scan45, Curry8, and File Reader can each have multiple saved Profiles. For File
Reader, set `data_file_path` to an EEG file available on the server machine (use
an absolute path for external recordings; relative paths resolve against the active
configuration directory rather than the process working directory).
Saving a reusable Profile is optional; module Connect/Start actions apply the
current values directly.

Shared controls are edited in **Settings → General** and use one server user
`settings.toml`. Engine current values go directly to Review and Apply; successful
application stores them in `[engine]`. Server startup settings are saved separately
on the page and take effect after restarting the server. The page distinguishes
saved and active startup values. The four modules keep independent accepted files
in `activation/`, alongside separate per-plugin Profiles and module history.

The user directory defaults to `~/Library/Application Support/OmniBCI` on macOS,
`~/.config/OmniBCI` on Linux (honoring `XDG_CONFIG_HOME`), and
`%LOCALAPPDATA%/OmniBCI` on Windows. `OMNIBCI_CONFIG_DIR` can select an absolute
directory. Defaults are defined in `omnibci/application/configuration/definitions.py`;
there is no separate default settings file or configuration overlay.

### 4. Start the Server

Open a terminal, activate the virtual environment, and run this command from the
repository root:

```bash
uvicorn omnibci.presentation.main:app --host 127.0.0.1 --port 8000
```

Useful endpoints:

- Health check: <http://127.0.0.1:8000/healthz>
- API documentation: <http://127.0.0.1:8000/docs>
- OpenAPI schema: <http://127.0.0.1:8000/openapi.json>

Append `--reload` during API development if automatic reloads are useful.
Starting the API process initializes HTTP, WebSocket, and `IpcRuntime` services
without starting `NeuroEngine` or binding output ports.

### 5. Start the Web Console

Open another terminal at the **repository root** (where the root `package.json`
lives — not inside `web/` or any legacy `frontend/` directory):

```bash
npm --workspace web run dev
```

(`npm run dev` from the repository root is a shorthand for the same command; to
launch the Electron desktop shell instead, run `npm --workspace desktop run dev`
after building, or see [desktop/README.md](desktop/README.md).)

Open <http://localhost:5173> and operate the **Session** workspace:

1. Open the **Acquisition** and **Signal Processing** drawers on the pipeline board
   to review or edit current parameters and channel mapping. Saving Profiles is optional.
2. Choose **Start session**. With Acquisition and Processing configured, the console
   starts the Engine, starts Processing, connects Acquisition, and checks that the
   decoder input is ready for this connection before reading.
3. If using individual controls, follow the same order and select **Start reading**
   last. Triggered epochs are decoded and published live to **Session** and
   **Results** (`#results`).
4. Stop reading to drain queued samples cleanly, or let file playback reach EOF.

Stimulation and Actuation have independent start/stop controls on `IpcRuntime` and
do not require `NeuroEngine`, Acquisition, or Processing to run. Source-only reading
and waveform preview work with Processing stopped. Stopping the Engine stops
Acquisition and Processing while leaving independent Stimulation and Actuation
sessions running.

**Session** and **Results** show the latest 200 decoded trials (plus up to the
latest 2,000 paginated closed-epoch summaries) in memory for the current Engine
generation. Restarting the Engine clears that in-memory view. Persistent raw EEG
recording and historical result export are not part of the minimal runtime.

Open **Settings → Logs** (`#logs`) to view recent application logs from the
connected server. The page refreshes every five seconds while visible, offers a
manual refresh button, and reads up to 200 lines from the trailing 64 KiB of the
current server process's log file.

Vite proxies `/api` and WebSocket traffic to `http://127.0.0.1:8000` by default.
To use a server on another machine:

```bash
# macOS / Linux
VITE_SERVER=http://192.168.1.10:8000 npm --workspace web run dev
```

```powershell
# Windows (PowerShell)
$env:VITE_SERVER = "http://192.168.1.10:8000"
npm --workspace web run dev
```

The desktop app can connect to this same Server: choose **Connect to existing
service** and enter its base address. Closing either client does not stop an
independently started Server. When `OMNIBCI_API_TOKEN` is set, enter that token in
either client; the Web console exchanges it for a browser session cookie for
subsequent API and WebSocket requests. A local loopback Server without
authentication needs no token. See
[desktop and shared Server setup](desktop/README.md#share-one-server-between-web-and-desktop).

### Distributed Stimulation and Actuation

External output nodes use `OMNIBCI_PLUGIN_DIR` for a custom local plugin directory,
or the platform default when unset. They receive role-scoped runtime configuration
from the Server (`/api/v1/config/nodes/{role}`) and do not load local `settings.toml`,
Activation, or Profile files.

To run stimulation on another machine, open the **Stimulation** configuration drawer
in **Session**, disable `STIMULATION.auto_spawn` (external mode), and set
`STIMULATION.server_ip` / `STIMULATION.server_port` to the server machine's
reachable listener address (default port 8765). Install and enable the pinned
Paradigm and Trigger packages on the stimulation node. Start Stimulation in the
console (which prepares the external TCP listener without requiring `NeuroEngine` to
start), then run on the display machine:

```bash
python scripts/run_stimulation.py --server http://192.168.1.10:8000
```

For Actuation, open the **Actuation** configuration drawer, disable
`ACTUATION.auto_spawn`, and set `ACTUATION.server_ip` / `ACTUATION.server_port`
(default port 8001). Install and enable the pinned Effector package on the device
machine, start Actuation in the console to prepare its listener, then run:

```bash
python scripts/run_actuation.py --server http://192.168.1.10:8000
```

`OMNIBCI_SERVER_URL` can supply the server URL instead (default
`http://127.0.0.1:8000`); when authentication is enabled on the server, set
`OMNIBCI_API_TOKEN` on the node as well. Nodes poll `/api/v1/config/nodes/{role}`
until that output role is prepared, validate only their own local plugins and
platform compatibility, initialize local display/device resources, and complete a
`PeerHello` / `PeerAccepted` TCP handshake carrying their `PluginExecutionReceipt`
(pinned session `generation`, `operation_id`, module revision, and verified artifact
digests). Start Stimulation or Actuation again once connected to activate trial/command
admission; `NeuroEngine` can be started, stopped, or reconfigured independently
without disconnecting external output nodes.

The HTTP address and configured TCP listener ports must be reachable from the
respective nodes. Use the server's LAN IP as the node destination (`127.0.0.1` is
loopback-only; `0.0.0.0` is a bind address, not a client destination). On
disconnection the node tears down, clears triggers or settles outputs, and polls for
prepared configuration again only after cleanup succeeds; hardware, settlement, or
cleanup errors stop the script for inspection. Saving a Profile does not alter a
running node. See [system architecture](docs/architecture.md) for output-session
lifecycles and recovery rules.

## Verification

Run local automated checks from the repository root with Python 3.14 and Node 22+:

```bash
python -m pytest -m "not gui and not hardware and not integration"
python -m pytest -m "integration and not gui and not hardware"
lint-imports
python scripts/export_openapi.py
npm run codegen:check
npm run typecheck
npm test
npm run build
```

Headless and simulated-device tests do not verify physical EEG amplifier connectivity, hardware trigger jitter, display refresh/VSync timing, or physical actuator stopping behavior; validate those properties directly on target hardware and displays (`gui` and `hardware` tests are excluded from headless CI).

## Documentation

| Document | Topic |
| --- | --- |
| [System architecture](docs/architecture.md) | End-to-end backend, IPC, configuration, plugin, REST/WS/auth, Web, and Desktop architecture |
| [OpenAPI contract](docs/openapi.json) | Machine-readable REST and WebSocket schemas |
| [Plugin API v1](docs/plugin-api-v1.md) | Canonical 13-name `omnibci.sdk` contracts, role lifecycles, `manifest.toml` v1, and schemas |
| [Develop a plugin](docs/plugin-development.md) | Authoring workflow (`validate`, `package`, `develop`) and Decoder plugin guide |
| [Desktop app](desktop/README.md) | Electron packaging, bundled CPython runtime, and local/remote server modes |
