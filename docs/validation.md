# Validation

This document describes the current verification checks and their scope. Test counts
and pass/fail outcomes belong to the commit being reviewed, not to a static
specification.

## Automated checks

Three GitHub Actions workflows guard repository changes:

- **[tests.yml](../.github/workflows/tests.yml)** runs four check groups:
  - `headless` (`ubuntu-latest`, `macos-latest`, `windows-latest`, Python 3.14):
    executes the unit and headless suite (`not gui and not hardware and not integration`),
    builds a release wheel, force-reinstalls it over the editable checkout, and runs
    [check_installed_wheel.py](../.github/scripts/check_installed_wheel.py) under
    `python -I`. That isolated smoke check requires all 13 built-in Plugin API v1
    contributions across all seven kinds, the canonical `omnibci.sdk` exports defined in
    [plugin-api-v1.md](plugin-api-v1.md#2-public-export-inventory),
    PEP 561 `py.typed`, isolated `omnibci.sdk` import without server/device/render
    modules, type-hint resolution on the 7 role ABCs, external `mypy` static type
    checking on a copied [decoder.py](../examples/decoder_plugin/decoder.py) outside
    the checkout, full isolated `pytest` replay of the self-contained 7-role 1.0
    compatibility fixture
    ([test_sdk_v1_compatibility_fixture.py](../tests/infrastructure/test_sdk_v1_compatibility_fixture.py))
    using the archived ZIP and original 1.0 Profile files, the `omnibci-plugin` entry
    point (`validate` and deterministic `package` against
    [examples/decoder_plugin](../examples/decoder_plugin)), Engine and module settings
    defaults, all 321 Classic40 SSVEP frame-pack entries, 11 Command10 SSVEP label
    textures, and 10 synthetic Command10 FBCCA target predictions. Build release wheels
    from a clean checkout so stale `build/lib` trees cannot leak deleted files.
  - `integration` (`ubuntu-latest`, `macos-latest`, `windows-latest`, Python 3.14):
    exercises real spawned workers, loopback TCP IPC, private desktop control pipes,
    isolated `omnibci-plugin develop` hosts, and checked-in CNT fixtures
    (`integration and not gui and not hardware`).
  - `frontend` (`ubuntu-latest`, Node 22): verifies `web/src/api/rest-types.ts` stays in
    sync with [openapi.json](openapi.json), runs `@omnibci/web` tests, and builds the
    web console.
  - `architecture` (`ubuntu-latest`, Python 3.14): enforces Clean Architecture and DDD
    layering contracts with `lint-imports`.
- **[contract.yml](../.github/workflows/contract.yml)** re-exports the FastAPI schema on
  Python 3.14 (`python scripts/export_openapi.py docs/openapi.json`) and fails if
  [openapi.json](openapi.json) differs from the committed specification. Presentation
  route or schema changes must update [openapi.json](openapi.json) and
  `web/src/api/rest-types.ts` together.
- **[desktop.yml](../.github/workflows/desktop.yml)** validates the Electron desktop
  workspace and standalone Python runtime packaging:
  - `desktop contracts` runs on push, pull request, and manual dispatch to check
    `@omnibci/web` tests and build, `omnibci-desktop` typecheck and unit tests, and
    [test_packaging.py](../desktop/runtime/test_packaging.py) (lockfile, manifest, and
    build-isolation contracts).
  - `package` (`win32-x64`, `darwin-arm64`, `darwin-x64`, `linux-x64` on pull requests
    and `workflow_dispatch`) stages the locked standalone Python 3.14 runtime, builds
    the unpacked Electron app, verifies relocated Python imports, copies the bundle to a
    read-only path containing spaces and Unicode, runs packaged end-to-end smoke checks
    via [smoke.mjs](../desktop/scripts/smoke.mjs), and optionally builds and verifies
    native installers.

A configured CI matrix does not prove that every platform passed; inspect the workflow
run for the commit under review. Local runs establish behavior only on the machine and
operating system where they executed.

## Local commands

Run from the repository root with the project's Python 3.14 and Node 22+ environments
active:

```sh
python -m pytest -m "not gui and not hardware and not integration"
python -m pytest -m "integration and not gui and not hardware"
lint-imports
python scripts/export_openapi.py
npm run codegen
npm run codegen:check
npm test
npm run typecheck
npm run build
python -B desktop/runtime/test_packaging.py
```

Tests use isolated temporary configuration, plugin, and log directories, and never read
real user configuration files as fixtures. Local IPC, plugin-development host, and
desktop connection tests bind loopback TCP ports.

## Runtime and configuration coverage

The automated suites verify the following contracts:

- **Configuration and settings ownership**: independent module and Profile storage with
  history and optimistic revision checks; Engine and Server settings sharing one locked
  `settings.toml` with atomic writes and rollback on failure; direct application of
  current module configurations without requiring saved Profiles; and explicit runtime
  snapshots isolated from subsequent disk edits or pending restart-only Server settings.
- **Plugin API v1, 1.0 compatibility fixture, and cross-OS/peer execution**: one unified
  catalog across all seven contribution kinds (`acquisition`, `decoder`, `filter`,
  `epoch_detector`, `paradigm`, `trigger`, `effector`); static ZIP validation, AST import
  checking, and deterministic source packaging without executing plugin code; cross-OS
  static install/enable/Profile workflows with pre-import `platforms`, `engines.omnibci`,
  and PEP 440 `[package.requires]` checks on the executing node; recursive `"format": "path"`
  resolution and readable `package_id@version` execution logs; controller-pinned
  `content_sha256` verification before import and at peer handshake; the archived
  hardware-free 7-role 1.0 compatibility fixture
  ([compat-kit-1.0.0.zip](../tests/fixture/plugin_sdk_v1/compat-kit-1.0.0.zip) and
  [test_sdk_v1_compatibility_fixture.py](../tests/infrastructure/test_sdk_v1_compatibility_fixture.py))
  exercising waiting, `Prediction`, early `Abstention`, mapped `Effector.execute(action_id, confidence)` delivery, and
  `omnibci >=1.1,<2` pre-import rejection; and isolated `omnibci-plugin develop` hosts
  that defer console interrupt signals in managed children to host shutdown, remove clean
  run directories, and retain artifacts only when shutdown is unconfirmed.
- **Engine, IPC, and module lifecycles**: independent Acquisition, Processing,
  Stimulation, and Actuation start/stop transitions; lifespan dual-root OS
  controller/worker locks (`config_root` and `plugin_root`) with post-crash
  (`SIGKILL`) worker-exit grace probing and deferred lock release on slow teardown;
  strict versioned peer framing, handshake receipts, accepted-message liveness, and
  classified `ActuationFault` fail-closed quarantine/settlement recovery; bounded
  signal and output queues with explicit FIFO drain recovery when Processing detaches
  or overflows; versioned binary Acquisition preview frames (`preview_codec.py`, zero
  `pickle`) with `last_enqueued_sequence` tracking and deduplicated single-owner
  frontend preview polling; and end-to-end File Reader → Decoder → Logger pipelines
  preserving generation, revision, and trial identities through clean teardown.
- **Web, desktop, and server boundaries**: unified error envelopes and rejection of
  retired routes or unsupported protocol versions; Bearer token and `SameSite=Strict`
  browser-cookie authentication with same-origin enforcement; bounded asynchronous
  server file logging (`GET /api/v1/server/logs` reading at most 64 KiB / 200 lines from
  the current server log across LF and CRLF line endings); private `--desktop` JSONL
  control lifecycle and Windows Job Object process-tree ownership; and frontend draft
  preservation, conflict handling, and connection-switch isolation.

Authoritative specifications live in [architecture.md](architecture.md),
[plugin-api-v1.md](plugin-api-v1.md), [plugin-manifest.md](plugin-manifest.md),
[plugin-development.md](plugin-development.md),
[frontend-separation.md](frontend-separation.md), and [desktop.md](desktop.md).

## 1.x release replay and evidence checklist

For `1.0` and every subsequent `1.x` release, verify and record the following before tagging:

1. **Automated CI matrix (`ubuntu-latest`, `macos-latest`, `windows-latest`)**: Confirm `headless` (including installed-wheel `check_installed_wheel.py` with external `mypy` and isolated 7-role 1.0 fixture replay against the unchanged [compat-kit-1.0.0.zip](../tests/fixture/plugin_sdk_v1/compat-kit-1.0.0.zip) and archived 1.0 Profile files in [profiles/](../tests/fixture/plugin_sdk_v1/profiles/)), `integration`, `frontend`, `architecture`, `contract.yml`, and `desktop.yml` all pass on the target commit.
2. **Release evidence to record**: Commit SHA / host build version, tested OS/architecture for each run, the verified wheel and `compat-kit-1.0.0.zip` SHA-256 digests, and any cross-node execution check results.
3. **Physical hardware and display observations**: Record the tested EEG amplifier, trigger interface, actuator device, monitor model, and nominal display refresh mode separately. Any timing or physical onset claim requires independent optical or electrical measurement; keep unavailable platform or hardware observations visibly pending rather than inferred from headless runs.

## Performance and physical-device checks

`python scripts/benchmark_epoch_buffer.py` compares the processing epoch buffer against
repeated NumPy append operations for output/dtype equality, wall time, and memory
allocation. It is a local microbenchmark isolating buffering from decoding and IPC, not
an end-to-end latency guarantee.

Headless and simulated-device suites do not establish physical EEG amplifier
connectivity, parallel-port hardware trigger jitter, display refresh/VSync timing, or
physical actuator stopping behavior. Validate those properties directly on the target
hardware and display. Tests marked `gui` or `hardware` are excluded from the automated
`headless` and `integration` CI jobs.
