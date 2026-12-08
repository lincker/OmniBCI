"""End-to-end target mapping: manifest declarations, config/REST, Actuator, and Actuation loop."""
import asyncio
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from omnibci.application.configuration.models import ProfileBinding
from omnibci.application.configuration.service import ConfigurationService
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.plugin_management.schema import PluginSchemaError
from omnibci.application.services.actuation_service import ActuationAppService
from omnibci.domain.ports.effector import ActionCommand, Effector
from omnibci.domain.target_mapping import TargetBinding, TargetMapping
from omnibci.infrastructure.actuation.actuator import Actuator
from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter, PluginCatalog
from omnibci.infrastructure.plugin_management.manifest import PluginManifestError, parse_manifest
from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
from omnibci.presentation.dependencies import get_configuration_service
from omnibci.presentation.main import create_app
from omnibci.shared.events import Event, EventType
from tests.actuation.test_application import _app, _typed
from tests.actuation_helpers import actuation_payload
from tests.infrastructure.test_package_installer import _manifest
from tests.plugin_configuration_helpers import builtin_selection, prepared_snapshot


# ── Manifest declarations & catalog projection ──────────────────────────


def test_builtin_command10_decoder_and_logger_effector_declare_targets_and_actions():
    catalog = CatalogConfigurationAdapter()
    decoder = catalog.get("decoder", PluginSelection("omnibci.command10_fbcca", "default", "0.1.0"))
    assert [(t.target_id, t.label) for t in decoder.targets] == [
        (1, "Up"), (2, "Down"), (3, "Left"), (4, "Right"),
        (5, "A"), (6, "X"), (7, "B"), (8, "Y"), (9, "C"), (10, "Z"),
    ]
    assert decoder.actions == ()

    effector = catalog.get("effector", PluginSelection("omnibci.logger", "default", "0.1.0"))
    assert [a.action_id for a in effector.actions] == [
        "move_up", "move_down", "move_left", "move_right", "confirm", "cancel",
    ]
    assert effector.targets == ()


def test_manifest_enforces_owner_and_uniqueness_for_targets_and_actions(tmp_path):
    # Effector without actions is rejected.
    doc = _manifest()
    doc["contributions"][0].update(kind="effector")
    with pytest.raises(PluginManifestError, match="actions"):
        parse_manifest(doc, tmp_path, source="user", precedence=0, host_version="1.0.0")

    # Effector with empty actions is rejected.
    doc["contributions"][0]["actions"] = []
    with pytest.raises(PluginManifestError, match="empty"):
        parse_manifest(doc, tmp_path, source="user", precedence=0, host_version="1.0.0")

    # Duplicate action_id is rejected.
    doc["contributions"][0]["actions"] = [
        {"action_id": "go", "label": "Go"},
        {"action_id": "go", "label": "Go again"},
    ]
    with pytest.raises(PluginManifestError, match="unique action_id"):
        parse_manifest(doc, tmp_path, source="user", precedence=0, host_version="1.0.0")

    # Actions on a decoder are rejected.
    decoder_doc = _manifest()
    decoder_doc["contributions"][0].update(
        kind="decoder", channel_requirements={}, actions=[{"action_id": "go", "label": "Go"}],
    )
    with pytest.raises(PluginManifestError, match="only valid for a effector"):
        parse_manifest(decoder_doc, tmp_path, source="user", precedence=0, host_version="1.0.0")

    # Targets on an effector are rejected.
    doc["contributions"][0]["actions"] = [{"action_id": "go", "label": "Go"}]
    doc["contributions"][0]["targets"] = [{"target_id": 1, "label": "Up"}]
    with pytest.raises(PluginManifestError, match="only valid for a decoder"):
        parse_manifest(doc, tmp_path, source="user", precedence=0, host_version="1.0.0")

    # Duplicate target_id on a decoder is rejected.
    decoder_doc = _manifest()
    decoder_doc["contributions"][0].update(
        kind="decoder", channel_requirements={},
        targets=[{"target_id": 1, "label": "Up"}, {"target_id": 1, "label": "Other"}],
    )
    with pytest.raises(PluginManifestError, match="unique target_id"):
        parse_manifest(decoder_doc, tmp_path, source="user", precedence=0, host_version="1.0.0")


# ── Configuration service, persistence, and REST contract ───────────────


def test_configuration_service_persists_and_validates_target_mapping(tmp_path):
    repo = TomlConfigurationRepository(tmp_path / "config")
    service = ConfigurationService(repo, CatalogConfigurationAdapter())
    effector = service.catalog.get("effector", builtin_selection("effector", "logger"))

    # Default mapping on effector profile creation is empty TargetMapping.
    created = service.create("effector", effector.selection, "Default logger", {})
    assert created.target_mapping == TargetMapping()

    # Unknown action is rejected on create and update.
    with pytest.raises(PluginSchemaError, match="fly"):
        service.create(
            "effector", effector.selection, "Bad", {},
            target_mapping=TargetMapping(bindings=(TargetBinding(1, "fly"),)),
        )

    mapping = TargetMapping(bindings=(TargetBinding(1, "move_up"), TargetBinding(5, "confirm")))
    updated = service.update(
        created.profile_id, name="Mapped logger", parameters={},
        expected_revision=created.revision, target_mapping=mapping,
    )
    assert repo.get_profile(created.profile_id).target_mapping == mapping

    # Actuation activation validates independently without any processing module configured.
    activation = service.propose(
        "actuation",
        [{"slot": "actuation.effector", "profile_id": updated.profile_id}],
        settings=service.default_module_settings("actuation"),
    )
    service.validate_module(activation, active_kinds={"effector"})
    saved = repo.save_module(activation, expected_revision=None)
    assert repo.get_module("actuation").bindings[0].target_mapping == mapping
    assert saved.revision == repo.get_module("actuation").revision

    # Draft binding rejects undeclared action and rejects target_mapping on non-effector slots.
    with pytest.raises(PluginSchemaError, match="warp"):
        service.propose(
            "actuation",
            [{
                "slot": "actuation.effector",
                "selection": effector.selection.to_dict(),
                "parameters": {},
                "target_mapping": {"schema_version": 1, "bindings": [{"target_id": 1, "action_id": "warp"}]},
            }],
            settings=service.default_module_settings("actuation"),
        )


def test_rest_catalog_and_profiles_round_trip_target_mapping(tmp_path):
    service = ConfigurationService(TomlConfigurationRepository(tmp_path / "config"), CatalogConfigurationAdapter())
    app = create_app()
    app.dependency_overrides[get_configuration_service] = lambda: service
    client = TestClient(app)

    decoders = client.get("/api/v1/config/plugin-catalog/decoder").json()["data"]
    cmd10 = next(d for d in decoders if d["selection"]["package_id"] == "omnibci.command10_fbcca")
    assert len(cmd10["targets"]) == 10 and cmd10["targets"][0] == {"target_id": 1, "label": "Up"}

    effectors = client.get("/api/v1/config/plugin-catalog/effector").json()["data"]
    logger_def = next(e for e in effectors if e["selection"]["package_id"] == "omnibci.logger")
    assert any(a["action_id"] == "move_up" for a in logger_def["actions"])

    mapping = {"schema_version": 1, "bindings": [{"target_id": 1, "action_id": "move_up"}]}
    created = client.post("/api/v1/config/plugin-profiles", json={
        "kind": "effector",
        "selection": logger_def["selection"],
        "name": "Mapped",
        "parameters": {},
        "target_mapping": mapping,
    })
    assert created.status_code == 201
    profile = created.json()["data"]
    assert profile["target_mapping"] == mapping

    updated_mapping = {"schema_version": 1, "bindings": [
        {"target_id": 1, "action_id": "move_up"},
        {"target_id": 2, "action_id": "move_down"},
    ]}
    updated = client.put(f"/api/v1/config/plugin-profiles/{profile['profile_id']}", json={
        "name": "Mapped",
        "parameters": {},
        "expected_revision": profile["revision"],
        "target_mapping": updated_mapping,
    })
    assert updated.status_code == 200
    assert updated.json()["data"]["target_mapping"] == updated_mapping

    bad = client.post("/api/v1/config/plugin-profiles", json={
        "kind": "effector",
        "selection": logger_def["selection"],
        "name": "Invalid action",
        "parameters": {},
        "target_mapping": {"schema_version": 1, "bindings": [{"target_id": 1, "action_id": "nonexistent"}]},
    })
    assert bad.status_code == 422


# ── Actuator & Actuation node runtime translation ───────────────────────


class _SpyEffector(Effector):
    def __init__(self):
        self.commands = []

    def setup(self): pass
    def teardown(self): pass
    def quiesce(self): pass

    def execute(self, command):
        self.commands.append(command)


def test_actuator_and_actuation_node_map_targets_and_ack_unmapped():
    descriptor = PluginCatalog().resolve_selection("effector", builtin_selection("effector", "logger"))
    binding = ProfileBinding(
        "actuation.effector", "effector", None, descriptor.selection, {},
        target_mapping=TargetMapping(bindings=(TargetBinding(1, "move_up"), TargetBinding(3, "move_left"))),
    )
    actuator = Actuator(settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [binding.to_dict()]}))
    actuator.setup()
    spy = _SpyEffector()
    actuator.effector = spy

    app = _app()
    app.actuator = actuator
    app._outputs_settled = True

    # Unbound target -> acked as "unmapped", effector never called, outputs stay settled, no fault.
    app._enqueue_command(Event(EventType.ActuationCommand, actuation_payload(
        {"target_id": 9, "event_id": 9, "confidence": 0.95}, command_id="cmd-unbound",
    )))
    asyncio.run(app.execute_command())
    assert spy.commands == []
    assert app._outputs_settled is True
    assert app._paused is False
    assert _typed(app.event_bus, EventType.ActuationFault) == []
    unmapped_acks = _typed(app.event_bus, EventType.ActuationAck)
    assert len(unmapped_acks) == 1
    assert unmapped_acks[0].data["status"] == "unmapped"
    assert unmapped_acks[0].data["command_id"] == "cmd-unbound"
    assert unmapped_acks[0].data["target_id"] == 9

    # Bound target with confidence -> translated to ActionCommand without target_id/event_id.
    app._enqueue_command(Event(EventType.ActuationCommand, actuation_payload(
        {"target_id": 1, "event_id": 1, "confidence": 0.85}, command_id="cmd-up",
    )))
    asyncio.run(app.execute_command())
    assert spy.commands == [ActionCommand(action_id="move_up", confidence=0.85)]
    assert _typed(app.event_bus, EventType.ActuationAck)[-1].data["status"] == "ok"

    # Bound target without confidence -> ActionCommand carries confidence=None.
    app._enqueue_command(Event(EventType.ActuationCommand, actuation_payload(
        {"target_id": 3}, command_id="cmd-left",
    )))
    asyncio.run(app.execute_command())
    assert spy.commands[-1] == ActionCommand(action_id="move_left", confidence=None)
    assert _typed(app.event_bus, EventType.ActuationAck)[-1].data["status"] == "ok"

    # Queue superseding happens before mapping: a newer unbound command supersedes
    # the older pending bound command and then acks itself as unmapped.
    app._enqueue_command(Event(EventType.ActuationCommand, actuation_payload(
        {"target_id": 1, "confidence": 0.9}, command_id="cmd-superseded",
    )))
    app._enqueue_command(Event(EventType.ActuationCommand, actuation_payload(
        {"target_id": 99}, command_id="cmd-newer-unmapped",
    )))
    asyncio.run(app.execute_command())
    recent_acks = [(a.data["command_id"], a.data["status"]) for a in _typed(app.event_bus, EventType.ActuationAck)[-2:]]
    assert recent_acks == [("cmd-superseded", "superseded"), ("cmd-newer-unmapped", "unmapped")]
    assert len(spy.commands) == 2

    actuator.teardown()


def test_actuator_setup_rejects_missing_or_undeclared_target_mapping():
    descriptor = PluginCatalog().resolve_selection("effector", builtin_selection("effector", "logger"))
    missing = ProfileBinding("actuation.effector", "effector", None, descriptor.selection, {})
    with pytest.raises(RuntimeError, match="target_mapping"):
        Actuator(settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [missing.to_dict()]})).setup()

    undeclared = ProfileBinding(
        "actuation.effector", "effector", None, descriptor.selection, {},
        target_mapping=TargetMapping(bindings=(TargetBinding(1, "unknown_action"),)),
    )
    with pytest.raises(ValueError, match="unknown_action"):
        Actuator(settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [undeclared.to_dict()]})).setup()


def test_actuation_service_accepts_unmapped_ack_without_fault_or_quarantine(caplog):
    service = ActuationAppService(Mock(), Mock(), Mock(), Mock())
    with caplog.at_level("INFO"):
        service.on_actuation_ack(Event(EventType.ActuationAck, {
            "peer": "actuation",
            "command_id": "cmd-9",
            "target_id": 9,
            "status": "unmapped",
            "message": "No action is bound to target_id 9",
        }))
    assert service.last_fault is None
    assert "status=unmapped" in caplog.text


def test_runtime_configuration_and_node_projection_track_target_mapping_changes(tmp_path):
    from omnibci.application.node_configuration import materialize_node_configuration, project_node_configuration
    from omnibci.application.services.runtime_configuration_service import RuntimeConfigurationService

    repo = TomlConfigurationRepository(tmp_path / "config")
    service = ConfigurationService(repo, CatalogConfigurationAdapter())
    effector = service.catalog.get("effector", builtin_selection("effector", "logger"))
    first = service.propose(
        "actuation",
        [{
            "slot": "actuation.effector",
            "selection": effector.selection.to_dict(),
            "parameters": {},
            "target_mapping": {"schema_version": 1, "bindings": [{"target_id": 1, "action_id": "move_up"}]},
        }],
        settings=service.default_module_settings("actuation"),
    )
    second = service.propose(
        "actuation",
        [{
            "slot": "actuation.effector",
            "selection": effector.selection.to_dict(),
            "parameters": {},
            "target_mapping": {"schema_version": 1, "bindings": [{"target_id": 1, "action_id": "move_down"}]},
        }],
        settings=service.default_module_settings("actuation"),
    )
    assert first.revision != second.revision
    assert (RuntimeConfigurationService._binding_values(first.bindings[0])
            != RuntimeConfigurationService._binding_values(second.bindings[0]))

    repo.save_module(first, expected_revision=None)
    snapshot = {
        **service.materialize(service.selected_configuration(("actuation",))),
        "CONFIG.generation": "gen-1",
        "CONFIG.operation_id": "op-1",
        "CONFIG.module_revisions": {"actuation": first.revision},
        "CONFIG.engine_revision": None,
        "PLUGINS.expected_content_sha256": {"actuation.effector": "e" * 64},
    }
    projected = project_node_configuration(snapshot, "actuation")
    restored = materialize_node_configuration(projected, catalog=service.catalog)
    assert restored["PLUGINS.bindings"][0]["target_mapping"] == {
        "schema_version": 1,
        "bindings": [{"target_id": 1, "action_id": "move_up"}],
    }


def test_version_proposal_preserves_valid_target_mapping_and_rejects_removed_action(tmp_path, monkeypatch):
    import json
    import zipfile
    import tomlkit
    from omnibci.infrastructure.plugin_management.store import ManagedPluginPackageStore

    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    store = ManagedPluginPackageStore()

    def build_effector_archive(version, actions):
        manifest = {
            "manifest_version": 1,
            "package": {"id": "arm", "publisher": "acme", "version": version, "api_version": "1"},
            "contributions": [{
                "id": "output", "kind": "effector", "entrypoint": "driver:Driver",
                "display_name": "Arm",
                "actions": actions,
                "configuration": {"schema": "cfg.json", "schema_version": 1},
            }],
        }
        dest = tmp_path / f"arm-{version}.zip"
        with zipfile.ZipFile(dest, "w") as archive:
            archive.writestr("manifest.toml", tomlkit.dumps(manifest))
            archive.writestr("cfg.json", json.dumps({"type": "object", "properties": {}, "additionalProperties": False}))
            archive.writestr("driver.py", "pass\n")
        return dest

    store.install_archive(build_effector_archive("1.0.0", [
        {"action_id": "grip", "label": "Grip"}, {"action_id": "release", "label": "Release"},
    ]))
    store.install_archive(build_effector_archive("2.0.0", [
        {"action_id": "grip", "label": "Grip"}, {"action_id": "release", "label": "Release"},
    ]))
    store.install_archive(build_effector_archive("3.0.0", [
        {"action_id": "grip", "label": "Grip"},
    ]))
    store.set_enabled("acme.arm", "1.0.0", True)
    store.set_enabled("acme.arm", "2.0.0", True)

    profiles = ConfigurationService(
        TomlConfigurationRepository(tmp_path / "config"),
        CatalogConfigurationAdapter(),
        profile_versions=store,
    )
    mapping = TargetMapping(bindings=(TargetBinding(1, "grip"), TargetBinding(2, "release")))
    v1 = profiles.create("effector", PluginSelection("acme.arm", "output", "1.0.0"), "Arm v1", {}, target_mapping=mapping)

    proposal = profiles.propose_profile(v1.profile_id, "2.0.0")
    assert proposal.target_mapping == mapping
    v2 = profiles.create_version_profile(v1.profile_id, "2.0.0", expected_source_revision=v1.revision)
    assert v2.target_mapping == mapping

    with pytest.raises(PluginSchemaError, match="release"):
        profiles.propose_profile(v1.profile_id, "3.0.0")


def test_legacy_effector_missing_target_mapping_defaults_on_retain_revert_and_update(tmp_path):
    from uuid import uuid4
    from omnibci.application.configuration.models import ModuleActivation, PluginProfile
    from omnibci.application.services.runtime_configuration_service import RuntimeConfigurationService

    repo = TomlConfigurationRepository(tmp_path / "config")
    service = ConfigurationService(repo, CatalogConfigurationAdapter())
    effector = service.catalog.get("effector", builtin_selection("effector", "logger"))
    settings = service.default_module_settings("actuation")

    # Persist a legacy effector profile and activation snapshot without target_mapping.
    legacy_profile = repo.save_profile(
        PluginProfile(str(uuid4()), "Legacy logger", "effector", effector.selection, {}, target_mapping=None),
        expected_revision=None,
    )
    legacy_binding = ProfileBinding(
        "actuation.effector", "effector", legacy_profile.profile_id, effector.selection, {},
        configuration_version=legacy_profile.configuration_version,
        profile_revision=legacy_profile.revision,
        target_mapping=None,
    )
    legacy_activation = ModuleActivation("actuation", settings, (legacy_binding,))
    saved_legacy = repo.save_module(legacy_activation, expected_revision=None)
    recorded = repo.record_module_history(saved_legacy, str(uuid4()))
    history = repo.list_module_history("actuation")
    assert len(history) == 1 and history[0].entry_id == recorded.entry_id
    assert history[0].revision == saved_legacy.revision

    # Original stored entry remains verifiable as-is.
    reloaded = repo.get_module("actuation")
    assert reloaded.revision == saved_legacy.revision
    assert reloaded.bindings[0].target_mapping is None

    # 1) Fresh profile selection supplies empty TargetMapping().
    fresh = service.propose(
        "actuation",
        [{"slot": "actuation.effector", "profile_id": legacy_profile.profile_id}],
        settings=settings,
        refresh_slots=["actuation.effector"],
    )
    service.validate_module(fresh, active_kinds={"effector"})
    assert fresh.bindings[0].target_mapping == TargetMapping()

    # 2) Settings-only retained binding (refresh_slots=[]) preserves pinned profile_revision and fills TargetMapping().
    retained = service.propose(
        "actuation",
        [{"slot": "actuation.effector", "profile_id": legacy_profile.profile_id}],
        settings={**settings, "ACTUATION.watchdog_timeout_s": 5.0},
        refresh_slots=[],
    )
    service.validate_module(retained, active_kinds={"effector"})
    assert retained.bindings[0].profile_revision == legacy_profile.revision
    assert retained.bindings[0].target_mapping == TargetMapping()

    # 3) Reverting to the legacy history entry produces a valid candidate while preserving history digest.
    engine = Mock()
    engine.is_module_running.return_value = False
    actuation = Mock()
    actuation.owner_identity.return_value = ("stopped", None, None)
    runtime = RuntimeConfigurationService(service, engine, actuation=actuation)
    plan = runtime.revert_plan("actuation", history[0].entry_id)
    assert plan.errors == ()
    assert service.module_history_entry("actuation", history[0].entry_id).revision == saved_legacy.revision

    # 4) Updating a legacy profile with target_mapping omitted assigns empty TargetMapping();
    #    updating an already-mapped profile with target_mapping omitted preserves its bindings.
    migrated = service.update(
        legacy_profile.profile_id, name="Legacy renamed", parameters={}, expected_revision=legacy_profile.revision,
    )
    assert migrated.target_mapping == TargetMapping()
    mapped_bindings = TargetMapping(bindings=(TargetBinding(1, "move_up"),))
    mapped = service.update(
        migrated.profile_id, name="Mapped", parameters={}, expected_revision=migrated.revision,
        target_mapping=mapped_bindings,
    )
    preserved = service.update(
        mapped.profile_id, name="Mapped renamed", parameters={}, expected_revision=mapped.revision,
    )
    assert preserved.target_mapping == mapped_bindings


def test_reordered_target_mapping_is_no_change_and_legacy_unsorted_snapshot_verifies(tmp_path):
    from omnibci.application.configuration.errors import PluginProfileValidationError
    from omnibci.application.configuration.models import ModuleActivation, _activation_revision
    from omnibci.application.node_configuration import project_node_configuration
    from omnibci.application.services.runtime_configuration_service import RuntimeConfigurationService

    repo = TomlConfigurationRepository(tmp_path / "config")
    service = ConfigurationService(repo, CatalogConfigurationAdapter())
    effector = service.catalog.get("effector", builtin_selection("effector", "logger"))
    settings = service.default_module_settings("actuation")

    forward = service.propose(
        "actuation",
        [{
            "slot": "actuation.effector",
            "selection": effector.selection.to_dict(),
            "parameters": {},
            "target_mapping": {"schema_version": 1, "bindings": [
                {"target_id": 1, "action_id": "move_up"},
                {"target_id": 2, "action_id": "move_down"},
            ]},
        }],
        settings=settings,
    )
    reversed_order = service.propose(
        "actuation",
        [{
            "slot": "actuation.effector",
            "selection": effector.selection.to_dict(),
            "parameters": {},
            "target_mapping": {"schema_version": 1, "bindings": [
                {"target_id": 2, "action_id": "move_down"},
                {"target_id": 1, "action_id": "move_up"},
            ]},
        }],
        settings=settings,
    )
    assert forward.revision == reversed_order.revision
    repo.save_module(forward, expected_revision=None)

    base = {
        "CONFIG.generation": "gen-1",
        "CONFIG.operation_id": "op-1",
        "CONFIG.module_revisions": {"actuation": forward.revision},
        "CONFIG.engine_revision": None,
        "PLUGINS.expected_content_sha256": {"actuation.effector": "e" * 64},
    }
    proj_a = project_node_configuration({**service.materialize(service.selected_configuration(("actuation",))), **base}, "actuation")
    assert proj_a.to_dict()["bindings"][0]["target_mapping"]["bindings"] == [
        {"target_id": 1, "action_id": "move_up"},
        {"target_id": 2, "action_id": "move_down"},
    ]

    # Connected active external node gets strategy == "no_change" for reversed equivalent bindings.
    engine = Mock()
    engine.is_module_running.return_value = False
    actuation = Mock()
    actuation.owner_identity.return_value = ("active", "sess-1", forward.revision)
    runtime = RuntimeConfigurationService(service, engine, actuation=actuation)
    plan = runtime.plan(
        "actuation",
        [{
            "slot": "actuation.effector",
            "selection": effector.selection.to_dict(),
            "parameters": {},
            "target_mapping": {"schema_version": 1, "bindings": [
                {"target_id": 2, "action_id": "move_down"},
                {"target_id": 1, "action_id": "move_up"},
            ]},
        }],
        settings=settings,
        expected_revision=forward.revision,
    )
    assert plan.strategy == "no_change" and plan.changed_slots == () and plan.errors == ()

    # Changing one action still marks actuation.effector as changed.
    changed_plan = runtime.plan(
        "actuation",
        [{
            "slot": "actuation.effector",
            "selection": effector.selection.to_dict(),
            "parameters": {},
            "target_mapping": {"schema_version": 1, "bindings": [
                {"target_id": 2, "action_id": "confirm"},
                {"target_id": 1, "action_id": "move_up"},
            ]},
        }],
        settings=settings,
        expected_revision=forward.revision,
    )
    assert changed_plan.strategy == "module" and changed_plan.changed_slots == ("actuation.effector",)

    # Legacy unsorted persisted snapshot still passes its original revision digest; tampering fails.
    unsorted_doc = forward.to_dict()
    unsorted_doc["bindings"][0]["target_mapping"]["bindings"] = [
        {"target_id": 2, "action_id": "move_down"},
        {"target_id": 1, "action_id": "move_up"},
    ]
    legacy_rev = _activation_revision("actuation", unsorted_doc["settings"], unsorted_doc["bindings"])
    assert legacy_rev != forward.revision
    unsorted_doc["revision"] = legacy_rev
    loaded = ModuleActivation.from_dict(unsorted_doc)
    assert loaded.revision == legacy_rev
    assert [b.target_id for b in loaded.bindings[0].target_mapping.bindings] == [1, 2]

    tampered = {**unsorted_doc, "bindings": [{
        **unsorted_doc["bindings"][0],
        "target_mapping": {"schema_version": 1, "bindings": [
            {"target_id": 2, "action_id": "confirm"},
            {"target_id": 1, "action_id": "move_up"},
        ]},
    }]}
    with pytest.raises(PluginProfileValidationError, match="revision"):
        ModuleActivation.from_dict(tampered)


def test_rest_enforces_safe_target_id_and_strict_schema_version(tmp_path, monkeypatch):
    from omnibci.domain.classification import MAX_SAFE_TARGET_ID

    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(tmp_path / "config"))
    with TestClient(create_app()) as client:
        effectors = client.get("/api/v1/config/plugin-catalog/effector").json()["data"]
        logger_sel = next(e for e in effectors if e["selection"]["package_id"] == "omnibci.logger")["selection"]

        # Valid boundary IDs (0 and 2**53 - 1) and omitted schema_version succeed.
        ok = client.post("/api/v1/config/plugin-profiles", json={
            "kind": "effector",
            "selection": logger_sel,
            "name": "Boundaries",
            "parameters": {},
            "target_mapping": {"bindings": [
                {"target_id": MAX_SAFE_TARGET_ID, "action_id": "confirm"},
                {"target_id": 0, "action_id": "move_up"},
            ]},
        })
        assert ok.status_code == 201, ok.text
        profile = ok.json()["data"]
        assert profile["target_mapping"] == {
            "schema_version": 1,
            "bindings": [
                {"target_id": 0, "action_id": "move_up"},
                {"target_id": MAX_SAFE_TARGET_ID, "action_id": "confirm"},
            ],
        }

        bad_mappings = [
            {"schema_version": True, "bindings": []},
            {"schema_version": 1.0, "bindings": []},
            {"schema_version": "1", "bindings": []},
            {"schema_version": 2, "bindings": []},
            {"schema_version": 1, "bindings": [{"target_id": -1, "action_id": "move_up"}]},
            {"schema_version": 1, "bindings": [{"target_id": True, "action_id": "move_up"}]},
            {"schema_version": 1, "bindings": [{"target_id": 1.5, "action_id": "move_up"}]},
            {"schema_version": 1, "bindings": [{"target_id": MAX_SAFE_TARGET_ID + 1, "action_id": "move_up"}]},
            {"schema_version": 1, "bindings": [{"target_id": MAX_SAFE_TARGET_ID + 2, "action_id": "move_up"}]},
        ]
        for bad in bad_mappings:
            assert client.post("/api/v1/config/plugin-profiles", json={
                "kind": "effector", "selection": logger_sel, "name": "Bad",
                "parameters": {}, "target_mapping": bad,
            }).status_code == 422, bad
            assert client.put(f"/api/v1/config/plugin-profiles/{profile['profile_id']}", json={
                "name": "Bad", "parameters": {}, "expected_revision": profile["revision"],
                "target_mapping": bad,
            }).status_code == 422, bad
            assert client.post("/api/v1/config/apply-plan", json={
                "module": "actuation",
                "expected_revision": None,
                "settings": {},
                "bindings": [{
                    "slot": "actuation.effector", "selection": logger_sel,
                    "parameters": {}, "target_mapping": bad,
                }],
            }).status_code == 422, bad

        # Rejected updates leave the saved profile revision intact.
        profiles = client.get("/api/v1/config/plugin-profiles").json()["data"]
        after = next(item for item in profiles if item["profile_id"] == profile["profile_id"])
        assert after["revision"] == profile["revision"]


def test_empty_target_mapping_returns_unmapped_with_zero_driver_calls_and_preserves_settlement():
    spy = Mock(spec=Effector)
    spy.setup.return_value = None
    spy.execute.return_value = None
    spy.quiesce.return_value = None
    spy.teardown.return_value = None

    class SpyLoader:
        @staticmethod
        def instantiate(*args, **kwargs):
            return spy

    descriptor = PluginCatalog().resolve_selection("effector", builtin_selection("effector", "logger"))
    binding = ProfileBinding("actuation.effector", "effector", None, descriptor.selection, {}, target_mapping=TargetMapping())
    actuator = Actuator(
        plugin_loader=SpyLoader,
        settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [binding.to_dict()]}),
    )
    app = _app()
    app.actuator = actuator
    actuator.setup()
    for initial_settled in (True, False):
        app._outputs_settled = initial_settled
        app._enqueue_command(Event(EventType.ActuationCommand, actuation_payload({"target_id": 1}, command_id=f"c-{initial_settled}")))
        asyncio.run(app.execute_command())
        assert app._outputs_settled is initial_settled
    assert spy.execute.call_count == 0
    acks = _typed(app.event_bus, EventType.ActuationAck)
    assert [ack.data["status"] for ack in acks] == ["unmapped", "unmapped"]
    actuator.teardown()

