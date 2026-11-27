# Web and Desktop UI/UX Design

This document describes the visual and interaction design of the shared React
workbench in `web/` (`@omnibci/web`), used by both Web browsers and the Electron
desktop application (`desktop/`). For data flow, transport adapters, and server
contracts, see [web and server contracts](frontend-separation.md).

## Information Architecture & Layout

The console uses a streamlined 4-space workbench layout without nested secondary
explorer sidebars:

| Region | Purpose |
| --- | --- |
| **Top bar** | Brand wordmark, unified server connection pill (URL, status, switch/disconnect, desktop logs), **Preflight readiness chip**, and the primary **Start session / Stop session** button. |
| **Activity rail (left)** | Switches between **Session** (`#session`, default), **Results** (`#results`), **Plugins** (`#plugins`), and **Settings** (`#general` / `#logs` at the bottom). |
| **Workspace viewport** | Displays the active space. Legacy bookmarks (`#acquisition`, `#processing`, `#stimulation`, `#actuation`, `#run`) redirect into **Session** (automatically opening the matching module drawer for module hashes). |
| **Status bar (bottom)** | Live result-stream socket status, engine state, and active stream sample rate / channel count. |

## Core Spaces

### 1. Session (`#session`) — Unified Configuration & Execution

Session combines configuration and operation in one place so users never jump
between separate Setup and Run screens:

1. **Pipeline Board (dependency-accurate topology)**:
   - **Engine group (left)**: Contains **Acquisition** and **Signal Processing**,
     which execute inside `NeuroEngine` and require the Engine to start first.
     The group header exposes an explicit **Start engine / Stop engine** control.
     Stopping the Engine stops Acquisition and Processing while leaving
     independent output processes running.
   - **Independent processes (right)**: **Stimulation** (bidirectional trial
     sync) and **Actuation** (optional control output) run in separate processes
     and may launch before or independently of the Engine. When active before the
     Engine starts, they report `Running · Waiting for Engine` and link
     automatically once the Engine starts.
   - **Node cards**: Each card displays the friendly plugin name, concise
     metadata, live status ring, inline primary module action, and an inline
     `Parameters modified · Restart to apply` banner whenever edited parameters
     differ from the running revision.
2. **Slide-over Configuration Drawer (`ConfigDrawer`)**:
   - Clicking any pipeline card opens a right-side drawer over the workspace.
   - Multi-slot modules (`Signal Processing` and `Stimulation`) expose a compact
     tab bar at the top of the drawer (`Decoder`, `Epoch boundary detector`,
     `Filters`; `Paradigm`, `Trigger`).
   - **Preset bar**: Unified preset selector, `Modified` indicator, and `Save` /
     `Save as…` / `Reset` / `Delete` actions (`Ctrl/⌘+S` saves directly).
   - **Parameters & disclosures**: Renders `SchemaForm`, `AcquisitionMetadata`
     (for Acquisition), `ProcessingInput` channel mapping (for Decoder),
     collapsible `Advanced & host settings` (managed vs. external node, renderer,
     listen address/port, history), and inline single-module runtime controls.
3. **One-click Start / Stop & Preflight Popover**:
   - **Preflight chip**: Summarizes required module readiness (`Ready` or `Ready
     X/Y`). Clicking opens a checklist where any incomplete item offers a direct
     `Configure →` button that opens the exact module and slot in `ConfigDrawer`.
   - **Start session**: Orchestrates the sequential Engine chain (`Start engine →
     Connect → Start reading → Start processing`) in parallel with configured
     independent processes (`Stimulation` and `Actuation`). Partial failures are
     isolated per dependency chain; **Retry failed** starts only the remaining
     unstarted steps. **Stop session** stops all active subsystems.
4. **Trial Panel & Collapsible Diagnostics**:
   - When a Stimulation paradigm is configured, the **Trial Panel** appears
     directly beneath the Pipeline Board for sequence/count entry and triggering.
   - **Signal chunk preview** (bounded discrete chunk matrix inspector plus a
     lightweight single-chunk Canvas waveform preview), **Epoch processing**, and
     **Acknowledgements** sit in collapsible disclosures below.
5. **Live Results (sticky right column)**:
   - Displays the latest decoded target, confidence, and the 10 most recent
     trials alongside a shortcut to the full **Results** space.

### 2. Results (`#results`)

Displays the latest 200 retained decoded trials (searchable and filterable by
forced output), full-run paginated **Epoch processing** records, and recent
stimulation command acknowledgements.

### 3. Plugins (`#plugins`)

Manages installed Plugin Packages, local ZIP installation, verified signed
repositories, and the offline **Decoder developer guide**.

### 4. Settings (`#general`, `#logs`)

Provides interface preferences (English / Chinese language with 100% translation
parity, system / light / dark theme), reviewed Engine settings, Server startup
settings, and auto-refreshing Server diagnostics logs.

## Architecture & Source Layout

All components stay platform-agnostic by consuming the `PlatformHost` port
(`web/src/platform/contracts.ts`), implemented by `BrowserHostAdapter` and
`DesktopHostAdapter`:

| Directory | Responsibility |
| --- | --- |
| `web/src/platform/` | Shared Web/Electron `PlatformHost` contracts, browser cookie/WS adapter, and Electron preload/proxy adapter |
| `web/src/domain/` | Pure TypeScript derivation functions (zero React dependencies): `module-state.ts`, `pipeline.ts`, `preflight.ts`, `session-runner.ts`, `trial-plan.ts` |
| `web/src/app/` | `TopBar`, `StatusBar`, `ConsoleProvider`, and backward-compatible hash `routes.ts` |
| `web/src/features/session/` | `SessionPage`, `PipelineBoard`, `PipelineNodeCard`, `ConfigDrawer`, `PresetBar`, `TrialPanel`, `SignalPreviewCard`, `PreflightPopover`, `useSessionRunner` |
| `web/src/features/results/` | `ResultsPage` consolidating trials, epochs, and acknowledgements |
| `web/src/shared/ui/` | Zero-dependency native UI primitives (`Drawer`, `Popover`, `Disclosure`, `StatusRing`, `Badge`) and `light-dark()` tokens |
| `web/src/locales/` | English (`en`) and Chinese (`zh`) catalogs verified for 100% translation parity |
