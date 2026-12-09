# Plugin packages and contributions

This guide specifies the implemented **Plugin API v1** manifest, JSON Schema subset, static validation, cross-OS admission, and packaging rules. Use the [developer workflow](plugin-development.md) to validate, package, and run a project, and the [API reference](plugin-api-v1.md) for Python role signatures.

A **Package** is the installation unit. A **Contribution** declares one selectable capability. An **Instance** is an object created by its owning module host. Plugin Management owns package files and enablement; Configuration owns parameter bindings; module hosts own execution and cleanup. Static discovery, validation, installation, enablement, and Profile editing never import or execute plugin Python.

## Manifest version 1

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

## Parameter schemas and `"format": "path"`

Schemas use the [supported closed JSON Schema subset](../omnibci/application/plugin_management/schema.py): object root, `additionalProperties: false` on every object, finite numbers, bounded nesting/size, and no `$ref` or unknown keywords. Legacy `"x-widget"` is rejected.

- String fields representing filesystem paths declare `"format": "path"` (supported in configuration schemas only; rejected in `trial_schema`; unknown `format` values are rejected).
- Empty string `""` is permitted when `minLength` allows it and remains empty; whitespace-only path strings are rejected.
- Saved Profiles, module snapshots, node projections, and binding digests retain the original portable string. Before constructing the plugin on the executing node, the host recursively resolves non-empty relative `"format": "path"` strings against the node's active configuration directory (or the `--configuration` file's directory during `omnibci-plugin develop`).
- Constructor `parameters` receive schema defaults and an independent validated copy; `trial_schema` validates trial payloads without inserting defaults.

## Static AST validation and cross-OS admission

Static checks (`omnibci-plugin validate`, `package`, controller `install`, `enable`, and Profile editing) never execute plugin code:

1. **AST import check**: Parses original source bytes (`ast.parse(path.read_bytes())`) for every `.py` file in the package. Under `omnibci`, only `omnibci.sdk` (and `from omnibci import sdk`) is permitted; private host imports and relative imports escaping the package root are rejected.
2. **Cross-OS static admission**: Installing, enabling, and creating Profiles for packages targeting another OS (e.g. managing a `win32` plugin from macOS) succeed statically. Execution checks (`platforms`, `package.engines.omnibci`, `[package.requires]`) run on the **executing node** before importing plugin code.
3. **Host and dependency specifiers**: Optional `package.engines.omnibci` and `[package.requires]` require explicit comma-separated comparison operators (`>=`, `>`, `<=`, `<`, `==`, such as `">=1.0,<2"` or `"==1.0.0"`). Bare unprefixed versions are rejected. Eight host-internal distribution names (`omnibci`, `fastapi`, `uvicorn`, `starlette`, `pydantic`, `websockets`, `tomlkit`, `platformdirs`, matched case-insensitively with PEP 503 normalization) are **reserved** and rejected in `[package.requires]` during static validation (host constraints belong in `package.engines.omnibci`). `numpy` and `scipy` are the guaranteed baseline distributions and may still declare version bounds in `[package.requires]` alongside any other allowed Python distribution. On the executing node before import, declared constraints are matched against installed metadata via `importlib.metadata` and `packaging` PEP 440 semantics (supporting tags such as `2.6.0+cu124`); the host never installs dependencies automatically.
4. **Cross-node content pinning and readable logs**: Controller node projections pin per-slot expected `content_sha256` digests; external nodes verify local package bytes before import and report their receipt digests during peer handshake (`PeerIdentity.accepts()`). Executing-node logs format internal `_omnibci_plugin_<sha256>` module loggers with readable `package_id@version` labels alongside the owning module host.

## Packaging, installation, and legacy cleanup

- Use `omnibci-plugin validate PROJECT` and `omnibci-plugin package PROJECT --output ARCHIVE.zip`. Output archives must be outside `PROJECT`. Archives have deterministic order, timestamps, and permissions; VCS directories, virtual environments, caches, and `.omnibci-dev` are excluded; symlinks and vendored `omnibci` namespaces are rejected.
- Marketplace packages carry signed metadata without a `domain` field; installation verifies SHA-256 and archive rules identically to local ZIP upload.
- Installing an archive never enables or executes it. Changed bytes require a new `package.version`.
- Pre-v1 incompatible state cleanup is explicit and safe by default: running `omnibci-plugin clean-legacy` (optional `--plugin-dir` / `--config-dir`) **only inspects** legacy enablements, packages, profiles, and module files, printing JSON with `"applied": false` without modifying disk state. Running `omnibci-plugin clean-legacy --apply` disables legacy enablements and moves affected legacy packages, profiles, and module files into `legacy-backup/<timestamp>/` under the corresponding plugin/config root while preserving valid v1 entries. Re-run `omnibci-plugin clean-legacy` without `--apply` to confirm no legacy entries remain.
