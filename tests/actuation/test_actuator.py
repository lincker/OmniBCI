"""Actuator descriptor loading, lifecycle and error propagation."""
from textwrap import dedent
from pathlib import Path
import json

import pytest

from omnibci.domain.ports.effector import ActionCommand, Effector
from omnibci.infrastructure.actuation.actuator import Actuator


DECLARED_ACTIONS = frozenset({"move_up", "move_down", "move_left", "move_right", "confirm", "cancel"})


class _FakeEffector(Effector):
    plugin_type = "fake_for_actuator_test"

    def __init__(self):
        self.calls = []

    def setup(self):
        self.calls.append("setup")

    def teardown(self):
        self.calls.append("teardown")

    def execute(self, action_id, confidence=None):
        self.calls.append(("execute", action_id, confidence))

    def quiesce(self):
        self.calls.append("quiesce")


class _ExplodingEffector(Effector):
    plugin_type = "exploding_for_actuator_test"

    def __init__(self):
        pass

    def setup(self):
        pass

    def teardown(self):
        pass

    def execute(self, action_id, confidence=None):
        raise RuntimeError("device jam")

    def quiesce(self):
        pass


def _actuator_with(effector) -> Actuator:
    a = Actuator(settings_snapshot={})
    a.effector = effector
    a._declared_actions = DECLARED_ACTIONS
    return a


@pytest.mark.parametrize("operation", ["setup", "execute", "quiesce", "teardown"])
def test_void_lifecycle_results_do_not_accept_false_as_success(monkeypatch, operation):
    effector = _FakeEffector()
    monkeypatch.setattr(effector, operation, lambda *args: False)
    actuator = Actuator(settings_snapshot={})
    actuator._declared_actions = DECLARED_ACTIONS
    monkeypatch.setattr(actuator, "_load_effector", lambda: effector)
    if operation != "setup":
        actuator.setup()
    arguments = (ActionCommand(action_id="move_up"),) if operation == "execute" else ()
    with pytest.raises(TypeError, match=operation):
        getattr(actuator, operation)(*arguments)


class TestExecute:
    def test_execute_passes_command_through(self):
        eff = _FakeEffector()
        a = _actuator_with(eff)
        cmd = ActionCommand(action_id="move_left", confidence=0.9)
        a.execute(cmd)
        assert ("execute", "move_left", 0.9) in eff.calls

    def test_execute_before_setup_raises(self):
        with pytest.raises(RuntimeError):
            Actuator(settings_snapshot={}).execute(ActionCommand(action_id="move_up"))

    def test_execute_exception_propagates(self):
        a = _actuator_with(_ExplodingEffector())
        with pytest.raises(RuntimeError, match="device jam"):
            a.execute(ActionCommand(action_id="move_up"))


class TestLifecycle:
    def test_user_effector_descriptor_drives_full_lifecycle(self, monkeypatch, tmp_path):
        plugin_root = tmp_path / "plugins"
        package_dir = tmp_path / "user-device"
        package_dir.mkdir(parents=True)
        (package_dir / "manifest.toml").write_text(
            dedent(
                """
                manifest_version = 1
                [package]
                id = "user-device"
                publisher = "alice"
                version = "1.0.0"
                api_version = "1"
                [[contributions]]
                id = "default"
                kind = "effector"
                entrypoint = "driver:UserDevice"
                display_name = "User Device"
                [[contributions.actions]]
                action_id = "grip"
                label = "Grip"
                [contributions.configuration]
                schema = "schema.json"
                schema_version = 1
                """
            ),
            encoding="utf-8",
        )
        (package_dir / "schema.json").write_text('{"type":"object","properties":{},"additionalProperties":false}')
        (package_dir / "driver.py").write_text(
            dedent(
                """
                from omnibci.sdk import Effector

                class UserDevice(Effector):
                    def __init__(self, *, parameters, resource_root):
                        super().__init__(parameters=parameters, resource_root=resource_root)
                        self.calls = []

                    def setup(self):
                        self.calls.append("setup")

                    def execute(self, action_id, confidence=None):
                        self.calls.append(("execute", action_id, confidence))

                    def quiesce(self):
                        self.calls.append("quiesce")

                    def teardown(self):
                        self.calls.append("teardown")
                """
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_root))
        from tests.plugin_configuration_helpers import install_package_root, prepared_snapshot
        install_package_root(package_dir)
        from omnibci.application.configuration.models import ProfileBinding
        from omnibci.application.plugin_management.identity import PluginSelection
        from omnibci.domain.target_mapping import TargetBinding, TargetMapping
        from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
        descriptor = PluginCatalog().resolve_selection("effector", PluginSelection("alice.user-device", "default", "1.0.0"))
        binding = ProfileBinding(
            "actuation.effector", "effector", None, descriptor.selection, {},
            target_mapping=TargetMapping(bindings=(TargetBinding(7, "grip"),)),
        )
        actuator = Actuator(settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [binding.to_dict()]}))
        actuator.setup()
        loaded = actuator.effector
        device_cmd = actuator.device_command({"target_id": 7, "event_id": 7, "confidence": 0.9})
        assert device_cmd == ActionCommand(action_id="grip", confidence=0.9)
        assert actuator.device_command({"target_id": 8}) is None
        actuator.execute(device_cmd)
        actuator.teardown()

        assert loaded is not None
        assert loaded.calls == ["setup", ("execute", "grip", 0.9), "teardown"]
        assert actuator.effector is None

    def test_setup_without_configured_effector_raises(self, monkeypatch):
        a = Actuator(settings_snapshot={})
        monkeypatch.setattr(a, "_load_effector", lambda: None)
        with pytest.raises(RuntimeError, match="No Effector plugin"):
            a.setup()

    def test_setup_calls_effector_setup(self, monkeypatch):
        eff = _FakeEffector()
        a = Actuator(settings_snapshot={})
        monkeypatch.setattr(a, "_load_effector", lambda: eff)
        a.setup()
        assert eff.calls == ["setup"]

    def test_failed_setup_rolls_back_and_clears_effector(self, monkeypatch):
        class _PartiallyInitialisedEffector(_FakeEffector):
            plugin_type = "partial_setup_for_actuator_test"

            def setup(self):
                self.calls.append("setup")
                raise RuntimeError("device acquisition failed")

        eff = _PartiallyInitialisedEffector()
        a = Actuator(settings_snapshot={})
        monkeypatch.setattr(a, "_load_effector", lambda: eff)

        with pytest.raises(RuntimeError, match="device acquisition failed"):
            a.setup()

        assert eff.calls == ["setup", "teardown"]
        assert a.effector is None

    def test_failed_setup_preserves_original_error_when_rollback_fails(
        self, monkeypatch
    ):
        class _BrokenRollbackEffector(_FakeEffector):
            plugin_type = "broken_setup_rollback_for_actuator_test"

            def setup(self):
                raise RuntimeError("original setup failure")

            def teardown(self):
                raise ValueError("secondary teardown failure")

        a = Actuator(settings_snapshot={})
        effector = _BrokenRollbackEffector()
        monkeypatch.setattr(a, "_load_effector", lambda: effector)

        with pytest.raises(RuntimeError, match="original setup failure") as raised:
            a.setup()

        assert isinstance(raised.value.__cause__, ValueError)
        assert a.effector is effector

    def test_teardown_releases_and_clears(self):
        eff = _FakeEffector()
        a = _actuator_with(eff)
        a.teardown()
        assert "teardown" in eff.calls and a.effector is None

    def test_failed_teardown_retains_ownership_until_success(self):
        class _BadTeardown(_FakeEffector):
            plugin_type = "bad_teardown_for_actuator_test"

            def teardown(self):
                self.calls.append("teardown")
                if len(self.calls) == 1:
                    raise RuntimeError("stuck valve")

        effector = _BadTeardown()
        a = _actuator_with(effector)
        with pytest.raises(RuntimeError, match="stuck valve"):
            a.teardown()
        assert a.effector is effector
        with pytest.raises(RuntimeError, match="still owns resources"):
            a.setup()
        a.teardown()
        assert a.effector is None


@pytest.mark.parametrize("command", [
    ActionCommand(action_id="move_up"),
    ActionCommand(action_id="move_up", confidence=0.0),
    ActionCommand(action_id="move_up", confidence=0.7),
    ActionCommand(action_id="move_up", confidence=1.0),
])
def test_actuator_executes_declared_actions_with_optional_confidence(command):
    eff = _FakeEffector()
    a = _actuator_with(eff)
    a.execute(command)
    assert eff.calls == [("execute", command.action_id, command.confidence)]


@pytest.mark.parametrize("bad_payload", [
    ActionCommand(action_id="undeclared"),
    {"action": "move_up"},
    "move_up",
    None,
])
def test_actuator_rejects_undeclared_actions_and_non_action_commands(bad_payload):
    eff = _FakeEffector()
    a = _actuator_with(eff)
    with pytest.raises((TypeError, ValueError)):
        a.execute(bad_payload)
    assert eff.calls == []


@pytest.mark.parametrize("bad_confidence", [-0.1, 1.1, float("nan"), float("inf"), True, "0.5"])
def test_action_command_rejects_invalid_confidence(bad_confidence):
    with pytest.raises((TypeError, ValueError)):
        ActionCommand(action_id="move_up", confidence=bad_confidence)
