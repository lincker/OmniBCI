"""Preparation pins local bytes and environment without importing plugin code."""
from dataclasses import replace
import json
import shutil

import pytest

from omnibci.application.configuration.models import ProfileBinding
from omnibci.application.plugin_management.packages import PluginPackageError
from omnibci.infrastructure.plugin_management.loader import PluginLoadError
from omnibci.infrastructure.plugin_management.installer import PackageInstallError
from omnibci.infrastructure.plugin_management.store import ManagedPluginPackageStore
from tests.infrastructure.test_package_store import package_archive
from tests.plugin_configuration_helpers import builtin_selection


@pytest.fixture
def installed(tmp_path):
    store = ManagedPluginPackageStore(tmp_path / 'plugins')
    archive = package_archive(tmp_path)
    package = store.install_archive(archive).package
    store.set_enabled(package.package_id, package.version, True)
    binding = ProfileBinding('actuation.effector', 'effector', None,
                             package.contributions[0].selection, {'gain': 1.0})
    return store, binding, archive


def prepare(store, binding):
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer
    return PluginArtifactPreparer(store).prepare(binding)


def read(binding, record):
    from omnibci.infrastructure.plugin_management.preparation import read_prepared_plugin
    return read_prepared_plugin(binding, record)


def test_execution_receipt_exports_only_owned_pins_without_local_paths(installed):
    from omnibci.infrastructure.plugin_management.preparation import execution_receipt
    from omnibci.application.plugin_management.execution import bindings_fingerprint

    store, binding, _ = installed
    record = prepare(store, binding)
    snapshot = {"PLUGINS.bindings": [binding.to_dict()], "PLUGINS.artifacts": {binding.slot: record},
                "CONFIG.generation": "run-1", "CONFIG.module_revisions": {"actuation": "a" * 64},
                "CONFIG.engine_revision": "b" * 64}
    receipt = execution_receipt(snapshot, "actuation", "prepare-1")
    assert receipt.artifacts[binding.slot]["content_sha256"] == record["content_sha256"]
    assert receipt.environment_sha256 == record["environment_sha256"]
    assert receipt.bindings_sha256 == bindings_fingerprint(snapshot["PLUGINS.bindings"], "actuation")
    assert "location" not in json.dumps(receipt.to_dict())
    assert str(store.plugin_dir) not in json.dumps(receipt.to_dict())


def test_managed_preparation_and_json_handoff_are_static_and_offline(installed, monkeypatch):
    from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
    store, binding, _ = installed
    record = prepare(store, binding)
    monkeypatch.setattr(PluginCatalog, 'resolve_selection', lambda *a, **k: pytest.fail('No second catalog search'))
    descriptor = read(binding, json.loads(json.dumps(record)))
    assert descriptor.selection == binding.selection
    assert descriptor.location == store.packages_dir / 'acme.device/1.0.0'
    assert record['origin'] == 'local' and record['verified_repository'] is None
    assert len(record['content_sha256']) == len(record['environment_sha256']) == 64
    assert record['entrypoint'] == 'driver:Driver'
    assert not list(descriptor.location.rglob('*.pyc'))


def test_identical_content_has_same_identity_in_different_stores(installed, tmp_path):
    store, binding, archive = installed
    other = ManagedPluginPackageStore(tmp_path / 'other')
    other.install_archive(archive)
    other.set_enabled(binding.selection.package_id, binding.selection.version, True)
    first, second = prepare(store, binding), prepare(other, binding)
    assert first['location'] != second['location']
    assert first['content_sha256'] == second['content_sha256']
    assert first['environment_sha256'] == second['environment_sha256']


def test_builtin_preparation_uses_distribution_content_without_upload_receipt(tmp_path):
    store = ManagedPluginPackageStore(tmp_path / 'plugins')
    binding = ProfileBinding('actuation.effector', 'effector', None,
                             builtin_selection('effector', 'logger'), {})
    record = prepare(store, binding)
    assert record['origin'] == 'builtin' and record['plugin_dir'] is None
    assert read(binding, record).source == 'builtin'
    assert not store.plugin_dir.exists()


@pytest.mark.parametrize('change', ['code', 'resource', 'schema', 'manifest', 'missing', 'extra'])
def test_changed_artifact_is_rejected_before_import(installed, change):
    store, binding, _ = installed
    record = prepare(store, binding)
    root = store.packages_dir / 'acme.device/1.0.0'
    if change == 'missing':
        (root / 'driver.py').unlink()
    else:
        path = {'code': 'driver.py', 'resource': 'model.bin', 'schema': 'configuration.schema.json',
                'manifest': 'manifest.toml', 'extra': 'injected.py'}[change]
        (root / path).write_text('changed')
    with pytest.raises(PluginLoadError, match='content|inventory'):
        read(binding, record)


@pytest.mark.parametrize('stage', ['prepare', 'consume'])
def test_disabled_package_cannot_be_prepared_or_consumed(installed, stage):
    store, binding, _ = installed
    record = prepare(store, binding) if stage == 'consume' else None
    store.set_enabled(binding.selection.package_id, binding.selection.version, False)
    with pytest.raises(PluginLoadError, match='enabled|Unknown'):
        read(binding, record) if stage == 'consume' else prepare(store, binding)


def test_prepared_binding_cannot_be_reused_after_parameter_or_identity_edit(installed):
    store, binding, _ = installed
    record = prepare(store, binding)
    with pytest.raises(PluginLoadError, match='binding'):
        read(replace(binding, parameters={'gain': 2.0}), record)
    with pytest.raises(PluginLoadError, match='binding'):
        read(replace(binding, selection=replace(binding.selection, version='2.0.0')), record)


@pytest.mark.parametrize('field', ['environment_sha256', 'node_id', 'target'])
def test_prepared_record_rejects_another_execution_environment(installed, field):
    store, binding, _ = installed
    record = prepare(store, binding)
    record[field] = '0' * 64 if field.endswith('sha256') else 'different'
    with pytest.raises(PluginLoadError, match='environment|node|target'):
        read(binding, record)


@pytest.mark.parametrize('edit', ['extra', 'missing', 'relative', 'bad_hash', 'source_claim'])
def test_prepared_record_has_a_closed_private_codec(installed, edit):
    store, binding, _ = installed
    record = prepare(store, binding)
    if edit == 'extra':
        record['context'] = {}
    elif edit == 'missing':
        record.pop('content_sha256')
    elif edit == 'relative':
        record['location'] = '../plugin'
    elif edit == 'bad_hash':
        record['content_sha256'] = True
    else:
        record['origin'] = 'builtin'
    with pytest.raises(PluginLoadError):
        read(binding, record)


@pytest.mark.parametrize('path', ['helper.py', 'resources/model.bin', '__pycache__/link.pyc'])
def test_symlinks_are_rejected_even_in_ignored_cache_paths(installed, tmp_path, path):
    store, binding, _ = installed
    record = prepare(store, binding)
    target = tmp_path / 'outside'
    target.write_text('outside')
    link = store.packages_dir / 'acme.device/1.0.0' / path
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    with pytest.raises(PluginLoadError, match='symlink'):
        read(binding, record)


def test_receipt_metadata_and_inert_bytecode_do_not_change_content_identity(installed):
    store, binding, _ = installed
    first = prepare(store, binding)
    root = store.packages_dir / 'acme.device/1.0.0'
    receipt = root / '.omnibci-install.json'
    receipt.write_text(json.dumps(json.loads(receipt.read_text()), indent=4))
    (root / '__pycache__').mkdir()
    (root / '__pycache__/driver.pyc').write_bytes(b'inert')
    assert prepare(store, binding)['content_sha256'] == first['content_sha256']
    assert read(binding, first).selection == binding.selection


def test_preparation_rechecks_declared_dependencies_in_the_actual_environment(tmp_path):
    from omnibci.infrastructure.plugin_management.installer import PluginPackageInstaller
    from tests.infrastructure.test_package_installer import _archive, _manifest
    directory = tmp_path / 'plugins'
    installer = PluginPackageInstaller(directory / 'packages', host_dependencies={'numpy': '0.0.0'})
    store = ManagedPluginPackageStore(directory, installer=installer)
    package = store.install_archive(_archive(tmp_path, manifest=_manifest(requires={'numpy': '==0.0.0'}))).package
    store.set_enabled(package.package_id, package.version, True)
    binding = ProfileBinding('acquisition.source', 'acquisition', None,
                             package.contributions[0].selection, {})
    with pytest.raises(PluginLoadError, match='dependency'):
        prepare(store, binding)


def test_preparation_checks_platform_before_any_plugin_import(installed, monkeypatch):
    store, binding, _ = installed
    descriptor = store.catalog.resolve_selection(binding.kind, binding.selection)
    monkeypatch.setattr(store.catalog, 'resolve_selection', lambda *a: replace(descriptor, platforms=('unsupported',)))
    with pytest.raises(PluginLoadError, match='platform|supported'):
        prepare(store, binding)


def test_unmanaged_source_is_not_admitted_as_an_installed_artifact(installed, tmp_path, monkeypatch):
    store, binding, _ = installed
    descriptor = store.catalog.resolve_selection(binding.kind, binding.selection)
    root = tmp_path / 'source'
    shutil.copytree(descriptor.location, root)
    descriptor = replace(descriptor, package=replace(descriptor.package, location=root))
    monkeypatch.setattr(store.catalog, 'resolve_selection', lambda *a: descriptor)
    with pytest.raises(PluginLoadError, match='managed|snapshot'):
        prepare(store, binding)


@pytest.mark.parametrize('operation', ['enable', 'verify', 'reinstall'])
def test_extra_unrecorded_payload_cannot_pass_installation_integrity(installed, operation):
    store, binding, archive = installed
    (store.packages_dir / 'acme.device/1.0.0/injected.py').write_text('raise AssertionError')
    with pytest.raises(PluginPackageError, match='inventory|content'):
        if operation == 'enable':
            store.set_enabled(binding.selection.package_id, binding.selection.version, True)
        elif operation == 'verify':
            store.verify_integrity(binding.selection.package_id, binding.selection.version)
        else:
            store.install_archive(archive)


@pytest.mark.parametrize('name', ['driver.pyc', '__pycache__/driver.cpython.pyc'])
def test_installation_rejects_packaged_bytecode(installed, tmp_path, name):
    from tests.infrastructure.test_package_installer import _archive
    store, _, _ = installed
    archive = _archive(tmp_path, entries=[(name, b'bytecode')])
    with pytest.raises(PackageInstallError, match='bytecode|cache'):
        store.installer.install(archive)


def test_environment_drift_is_detected_after_preparation(installed, monkeypatch):
    from omnibci.infrastructure.plugin_management import preparation
    store, binding, _ = installed
    record = prepare(store, binding)
    libraries = preparation.installed_host_libraries()
    monkeypatch.setattr(preparation, 'installed_host_libraries', lambda: {**libraries, 'numpy': '0.0.0'})
    with pytest.raises(PluginLoadError, match='environment changed'):
        read(binding, record)


def test_edit_during_static_declaration_read_does_not_escape_verification(installed, monkeypatch):
    from omnibci.infrastructure.plugin_management import preparation
    store, binding, _ = installed
    record = prepare(store, binding)
    parse = preparation.parse_manifest
    def edit(*args, **kwargs):
        descriptors = parse(*args, **kwargs)
        (descriptors[0].location / 'driver.py').write_text('changed during preparation')
        return descriptors
    monkeypatch.setattr(preparation, 'parse_manifest', edit)
    with pytest.raises(PluginLoadError, match='content changed'):
        read(binding, record)


def test_accepted_market_evidence_is_retained_without_refreshing_at_preparation(installed):
    from omnibci.application.plugin_management.packages import MarketVerification
    store, binding, _ = installed
    path = store.packages_dir / 'acme.device/1.0.0/.omnibci-install.json'
    receipt = json.loads(path.read_text())
    receipt.update(origin='market', market_verification=MarketVerification(
        'example.plugins', 'test-key', 'a' * 64, '2025-01-01T00:00:00+00:00', b'expired accepted index',
    ).to_dict())
    path.write_text(json.dumps(receipt))
    record = prepare(store, binding)
    assert record['origin'] == 'market' and record['verified_repository'] == 'example.plugins'
    assert read(binding, record).selection == binding.selection
    assert path.read_text() == json.dumps(receipt)


def test_prepare_and_load_bundle_hash_artifact_once_per_stage(tmp_path, monkeypatch):
    from omnibci.domain.ports.effector import Effector
    from omnibci.infrastructure.plugin_management import inventory as inventory_mod
    from omnibci.infrastructure.plugin_management import loader as loader_mod
    from omnibci.infrastructure.plugin_management import preparation
    from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin_bundle

    store = ManagedPluginPackageStore(tmp_path / 'plugins')
    code = """from omnibci.sdk import Effector
class Driver(Effector):
    def __init__(self, *, parameters, resource_root):
        self.parameters = parameters
    def setup(self): pass
    def execute(self, command): pass
    def quiesce(self): pass
    def teardown(self): pass
"""
    package = store.install_archive(package_archive(tmp_path, code=code)).package
    store.set_enabled(package.package_id, package.version, True)
    binding = ProfileBinding('actuation.effector', 'effector', None,
                             package.contributions[0].selection, {'gain': 1.0})
    calls = 0
    original_with_stats = inventory_mod.artifact_inventory_with_stats
    original_inventory = inventory_mod.artifact_inventory

    def count_with_stats(location):
        nonlocal calls
        calls += 1
        return original_with_stats(location)

    def count_inventory(location):
        nonlocal calls
        calls += 1
        return original_inventory(location)

    monkeypatch.setattr(preparation, 'artifact_inventory_with_stats', count_with_stats)
    monkeypatch.setattr(loader_mod, 'artifact_inventory', count_inventory)

    record = prepare(store, binding)
    assert calls == 1

    calls = 0
    snapshot = {
        'PLUGINS.bindings': [binding.to_dict()],
        'PLUGINS.artifacts': {binding.slot: record},
    }
    loaded = load_configured_plugin_bundle(snapshot, binding.slot, 'effector', Effector)
    assert calls == 1
    assert isinstance(loaded.instance, Effector)
    assert loaded.trial_schema is None
    assert loaded.descriptor.actions


def _rt_snapshot(binding):
    return {"PLUGINS.bindings": [binding.to_dict()], "CONFIG.generation": "run",
            "CONFIG.module_revisions": {"actuation": "revision"}}


def _pinned(store, binding):
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer

    result = _rt_snapshot(binding)
    result["PLUGINS.artifacts"] = {binding.slot: PluginArtifactPreparer(store).prepare(binding)}
    return result


def test_host_consumes_prepared_json_without_global_catalog_search(installed, monkeypatch):
    from unittest.mock import Mock
    from omnibci.domain.ports.effector import Effector
    from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
    from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin

    store, binding, _ = installed
    prepared = _pinned(store, binding)
    monkeypatch.setattr(PluginCatalog, "resolve_selection", lambda *a: pytest.fail("Global rediscovery"))
    loader = Mock()
    load_configured_plugin(json.loads(json.dumps(prepared)), binding.slot, binding.kind, Effector, loader=loader)
    descriptor = loader.instantiate.call_args.args[0]
    assert descriptor.location == store.packages_dir / "acme.device/1.0.0"
    assert loader.instantiate.call_args.kwargs == {"parameters": {"gain": 1.0}}


def test_runtime_rejects_unprepared_binding_even_when_the_builtin_is_installed():
    from unittest.mock import Mock
    from omnibci.domain.ports.effector import Effector
    from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin

    binding = ProfileBinding("actuation.effector", "effector", None, builtin_selection("effector", "logger"), {})
    loader = Mock()
    with pytest.raises(PluginLoadError, match="prepared artifact"):
        load_configured_plugin(_rt_snapshot(binding), binding.slot, binding.kind, Effector, loader=loader)
    loader.instantiate.assert_not_called()


@pytest.mark.parametrize("change", ["code", "parameters", "removed_pin"])
def test_stale_preparation_never_reaches_constructor(installed, monkeypatch, change):
    from unittest.mock import Mock
    from omnibci.domain.ports.effector import Effector
    from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin

    store, binding, _ = installed
    prepared = _pinned(store, binding)
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(store.plugin_dir))
    if change == "code":
        (store.packages_dir / "acme.device/1.0.0/driver.py").write_text("changed")
    elif change == "parameters":
        prepared["PLUGINS.bindings"][0]["parameters"]["gain"] = 2.0
    else:
        prepared["PLUGINS.artifacts"].clear()
    loader = Mock()
    with pytest.raises(PluginLoadError):
        load_configured_plugin(prepared, binding.slot, binding.kind, Effector, loader=loader)
    loader.instantiate.assert_not_called()


def test_snapshot_preparation_is_scoped_copied_and_reuses_pins_without_rediscovery(installed, monkeypatch):
    from copy import deepcopy
    from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer

    store, binding, _ = installed
    candidate = _rt_snapshot(binding)
    candidate["PLUGINS.bindings"].append({"slot": "processing.decoder", "invalid": "dormant"})
    original = deepcopy(candidate)
    preparer = PluginArtifactPreparer(store)
    prepared = preparer.prepare_snapshot(candidate, ("actuation",))
    assert candidate == original and "PLUGINS.artifacts" not in candidate
    assert set(prepared["PLUGINS.artifacts"]) == {binding.slot}
    monkeypatch.setattr(PluginCatalog, "resolve_selection", lambda *a: pytest.fail("Repeated resolution"))
    again = preparer.prepare_snapshot(prepared, ("actuation",))
    assert again == prepared and again is not prepared
    again["PLUGINS.bindings"][0]["parameters"]["gain"] = 9
    assert prepared["PLUGINS.bindings"][0]["parameters"]["gain"] == 1


def test_snapshot_preparation_does_not_silently_repin_changed_bytes(installed):
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer

    store, binding, _ = installed
    prepared = _pinned(store, binding)
    (store.packages_dir / "acme.device/1.0.0/driver.py").write_text("changed")
    with pytest.raises(PluginLoadError, match="content"):
        PluginArtifactPreparer(store).prepare_snapshot(prepared, ("actuation",))


@pytest.mark.parametrize("selected_pins", [None, {}, {"processing.decoder": {"pin": "new"}}])
def test_module_merge_replaces_only_its_own_artifact_pins(selected_pins):
    from omnibci.application.configuration.definitions import merge_module_settings

    before = {"PLUGINS.bindings": [], "PLUGINS.artifacts": {
        "acquisition.source": {"pin": "source"}, "processing.decoder": {"pin": "old"},
        "processing.filter.removed": {"pin": "filter"},
    }}
    selected = {"PLUGINS.bindings": []}
    if selected_pins is not None:
        selected["PLUGINS.artifacts"] = selected_pins
    merged = merge_module_settings(before, selected, ("processing",))
    assert merged["PLUGINS.artifacts"] == {"acquisition.source": {"pin": "source"}, **(selected_pins or {})}
    merged["PLUGINS.artifacts"]["acquisition.source"]["pin"] = "edited"
    assert before["PLUGINS.artifacts"]["acquisition.source"]["pin"] == "source"


def test_preparing_empty_foundation_never_resolves_a_contribution(installed, monkeypatch):
    from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer

    store, _, _ = installed
    monkeypatch.setattr(PluginCatalog, "resolve_selection", lambda *a: pytest.fail("No selected contribution"))
    assert PluginArtifactPreparer(store).prepare_snapshot({"PLUGINS.bindings": []}, ()) == {
        "PLUGINS.bindings": [], "PLUGINS.artifacts": {},
    }


def _prepared_helper_package(tmp_path, *, helper=False):
    import zipfile
    from omnibci.infrastructure.plugin_management import preparation

    source = '''from omnibci.sdk import Effector
class Driver(Effector):
    def __init__(self, *, parameters, resource_root): pass
    def setup(self): pass
    def execute(self, command):
        from .helper import VALUE
        self.value = VALUE
    def quiesce(self): pass
    def teardown(self): pass
'''
    archive = package_archive(tmp_path, code=source)
    if helper:
        with zipfile.ZipFile(archive, "a") as writer:
            writer.writestr("helper.py", "VALUE = 1\n")
    store = ManagedPluginPackageStore(tmp_path / "plugins")
    package = store.install_archive(archive).package
    store.set_enabled(package.package_id, package.version, True)
    binding = ProfileBinding("actuation.effector", "effector", None,
                             package.contributions[0].selection, {"gain": 1.0})
    snapshot = preparation.PluginArtifactPreparer(store).prepare_snapshot(
        {"PLUGINS.bindings": [binding.to_dict()]}, ("actuation",),
    )
    return snapshot, store.packages_dir / "acme.device/1.0.0"


def test_code_change_between_handoff_verification_and_import_is_rejected(tmp_path, monkeypatch):
    from omnibci.domain.ports.effector import Effector
    from omnibci.infrastructure.plugin_management import preparation
    from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin

    snapshot, root = _prepared_helper_package(tmp_path)
    marker = tmp_path / "executed"
    orig_read = preparation.read_prepared_plugin

    def change_after_read(*args):
        descriptor = orig_read(*args)
        (root / "driver.py").write_text(f'from pathlib import Path\nPath({str(marker)!r}).write_text("bad")\n')
        return descriptor

    monkeypatch.setattr(preparation, "read_prepared_plugin", change_after_read)
    with pytest.raises(PluginLoadError, match="content.*preparation"):
        load_configured_plugin(snapshot, "actuation.effector", "effector", Effector)
    assert not marker.exists()


@pytest.mark.parametrize("existed", [True, False])
def test_lazy_relative_import_rejects_changed_or_injected_source(tmp_path, existed):
    from omnibci.domain.ports.effector import Effector
    from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin

    snapshot, root = _prepared_helper_package(tmp_path, helper=existed)
    instance = load_configured_plugin(snapshot, "actuation.effector", "effector", Effector)
    (root / "helper.py").write_text("VALUE = 999\n")
    with pytest.raises(PluginLoadError, match="source.*preparation"):
        instance.execute({})
    assert not hasattr(instance, "value")


def test_module_environment_fingerprint_pins_union_of_declared_dependencies(tmp_path, monkeypatch):
    from importlib import metadata as importlib_metadata
    from uuid import uuid4
    from omnibci.infrastructure.plugin_management.installer import PluginPackageInstaller
    from omnibci.infrastructure.plugin_management.preparation import (
        PluginArtifactPreparer, execution_receipt, read_prepared_plugin,
    )
    from tests.infrastructure.test_package_installer import _archive, _manifest

    simulated = {"mne": "1.11.0", "pylsl": "1.16.2"}
    original_version = importlib_metadata.version

    def fake_version(name):
        key = name.lower().replace("_", "-")
        if key in simulated:
            if simulated[key] is None:
                raise importlib_metadata.PackageNotFoundError(name)
            return simulated[key]
        return original_version(name)

    monkeypatch.setattr(importlib_metadata, "version", fake_version)

    plugin_dir = tmp_path / "plugins"
    installer = PluginPackageInstaller(plugin_dir / "packages", host_version="1.0.0")
    store = ManagedPluginPackageStore(plugin_dir, installer=installer)

    decoder_manifest = _manifest(id="dec_pkg", requires={"mne": ">=1.0"})
    decoder_manifest["contributions"] = [{"id": "dec", "kind": "decoder", "entrypoint": "driver:Dec"}]
    filter_manifest = _manifest(id="flt_pkg", requires={"pylsl": ">=1.16"})
    filter_manifest["contributions"] = [{"id": "flt", "kind": "filter", "entrypoint": "driver:Flt"}]

    dec_pkg = store.install_archive(_archive(tmp_path, manifest=decoder_manifest, name="dec.zip")).package
    flt_pkg = store.install_archive(_archive(tmp_path, manifest=filter_manifest, name="flt.zip")).package
    store.set_enabled(dec_pkg.package_id, dec_pkg.version, True)
    store.set_enabled(flt_pkg.package_id, flt_pkg.version, True)

    dec_binding = ProfileBinding("processing.decoder", "decoder", None, dec_pkg.contributions[0].selection, {})
    flt_slot = f"processing.filter.{uuid4()}"
    flt_binding = ProfileBinding(flt_slot, "filter", None, flt_pkg.contributions[0].selection, {})
    snapshot = {
        "PLUGINS.bindings": [dec_binding.to_dict(), flt_binding.to_dict()],
        "CONFIG.generation": "run",
        "CONFIG.module_revisions": {"processing": "a" * 64},
        "CONFIG.engine_revision": "b" * 64,
    }

    preparer = PluginArtifactPreparer(store)
    prepared = preparer.prepare_snapshot(snapshot, ("processing",))
    dec_record = prepared["PLUGINS.artifacts"]["processing.decoder"]
    flt_record = prepared["PLUGINS.artifacts"][flt_slot]

    assert dec_record["dependencies"] == flt_record["dependencies"] == ["mne", "numpy", "pylsl", "scipy"]
    assert dec_record["environment_sha256"] == flt_record["environment_sha256"]
    receipt = execution_receipt(prepared, "processing", "op-1")
    assert receipt.environment_sha256 == dec_record["environment_sha256"]

    # Changing either declared dependency within its allowed range invalidates both records before import.
    simulated["mne"] = "1.12.0"
    for binding, record in ((dec_binding, dec_record), (flt_binding, flt_record)):
        with pytest.raises(PluginLoadError, match="environment changed"):
            read_prepared_plugin(binding, record)

    # Fresh preparation succeeds with a new environment digest.
    reprepared = preparer.prepare_snapshot(snapshot, ("processing",))
    new_digest = reprepared["PLUGINS.artifacts"]["processing.decoder"]["environment_sha256"]
    assert new_digest != dec_record["environment_sha256"]
    assert reprepared["PLUGINS.artifacts"][flt_slot]["environment_sha256"] == new_digest

    # Changing the second slot's dependency also invalidates both records.
    simulated["pylsl"] = "1.17.0"
    with pytest.raises(PluginLoadError, match="environment changed"):
        read_prepared_plugin(dec_binding, reprepared["PLUGINS.artifacts"]["processing.decoder"])

    # Incompatible or missing dependency still fails preparation.
    simulated["mne"] = "0.9.0"
    with pytest.raises(PluginLoadError, match="dependency"):
        preparer.prepare_snapshot(snapshot, ("processing",))
    simulated["mne"] = None
    with pytest.raises(PluginLoadError, match="dependency"):
        preparer.prepare_snapshot(snapshot, ("processing",))


def test_cross_os_workflow_static_on_controller_and_enforced_pre_import_on_executing_node(tmp_path, monkeypatch):
    from omnibci.application.configuration.service import ConfigurationService
    from omnibci.application.node_configuration import (
        NodeConfiguration, materialize_node_configuration, project_node_configuration,
    )
    from omnibci.infrastructure.plugin_management import compatibility, preparation
    from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer, execution_receipt
    from omnibci.infrastructure.plugin_management.project_tools import (
        package_project, validate_project,
    )
    from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
    from tests.infrastructure.test_plugin_contributions import _contribution, _write_package

    sentinel = tmp_path / "effector_imported.flag"
    source_dir = _write_package(
        tmp_path / "win_effector_src",
        publisher="acme",
        version="1.0.0",
        package_fields={
            "id": "win_arm",
            "platforms": ["win32"],
            "engines": {"omnibci": ">=1.0.0,<2.0.0"},
            "requires": {"pywin32": ">=300"},
        },
        contributions=[_contribution("arm", "effector", entrypoint="driver:ArmEffector", configuration={
            "schema": "configuration.schema.json", "schema_version": 1,
        })],
    )
    (source_dir / "configuration.schema.json").write_text(json.dumps({
        "type": "object",
        "additionalProperties": False,
        "properties": {"calibration_path": {"type": "string", "format": "path"}},
        "required": ["calibration_path"],
    }), encoding="utf-8")
    (source_dir / "driver.py").write_text(
        f"from pathlib import Path\n"
        f"Path({str(sentinel)!r}).write_text('imported')\n"
        f"from omnibci.sdk import Effector\n"
        f"class ArmEffector(Effector):\n"
        f"    def __init__(self, *, parameters, resource_root): self.parameters = parameters\n"
        f"    def setup(self): pass\n"
        f"    def execute(self, command): pass\n"
        f"    def quiesce(self): pass\n"
        f"    def teardown(self): pass\n",
        encoding="utf-8",
    )

    # --- Controller on macOS (darwin): validate, package, install, enable, profile, pin external digest ---
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(preparation, "installed_host_version", lambda: "1.0.0")

    summary = validate_project(source_dir)
    assert summary["package_id"] == "acme.win_arm"
    archive = tmp_path / "win_arm.zip"
    package_project(source_dir, archive)

    controller_store = ManagedPluginPackageStore(tmp_path / "controller-plugins")
    installed_pkg = controller_store.install_archive(archive).package
    assert installed_pkg.available is False
    assert installed_pkg.error is None
    enabled_pkg = controller_store.set_enabled("acme.win_arm", "1.0.0", True)
    assert enabled_pkg.enabled is True

    config_service = ConfigurationService(
        TomlConfigurationRepository(tmp_path / "controller-config"),
        CatalogConfigurationAdapter(controller_store.catalog, platform_name="darwin"),
    )
    selection = installed_pkg.contributions[0].selection
    profile = config_service.create("effector", selection, "Win Arm", {"calibration_path": "cal/arm.json"})
    assert profile.parameters == {"calibration_path": "cal/arm.json"}

    binding = ProfileBinding(
        "actuation.effector", "effector", profile.profile_id, selection, dict(profile.parameters),
        profile_revision=profile.revision,
    )
    controller_snapshot = {
        "CONFIG.module_revisions": {"actuation": "a" * 64},
        "CONFIG.engine_revision": None,
        "CONFIG.generation": "gen-win-1",
        "CONFIG.operation_id": "op-win-1",
        "ACTUATION.auto_spawn": False,
        "ACTUATION.server_ip": "127.0.0.1",
        "ACTUATION.server_port": 8001,
        "PLUGINS.bindings": [binding.to_dict()],
    }

    controller_preparer = PluginArtifactPreparer(controller_store)
    # Local Start on macOS fails pre-import on platform check.
    with pytest.raises(PluginLoadError, match="not supported on darwin"):
        controller_preparer.prepare_snapshot(controller_snapshot, ("actuation",))
    assert not sentinel.exists()

    # External preparation pins content_sha256 without requiring Windows or pywin32 on the controller.
    pinned = controller_preparer.pin_external_contents(controller_snapshot, ("actuation",))
    expected_digest = pinned["PLUGINS.expected_content_sha256"]["actuation.effector"]
    assert len(expected_digest) == 64
    dto = project_node_configuration(pinned, "actuation")
    assert dto.expected_content_sha256 == {"actuation.effector": expected_digest}
    assert not sentinel.exists()

    # --- Simulated Windows executing node ---
    monkeypatch.setattr("sys.platform", "win32")
    node_store = ManagedPluginPackageStore(tmp_path / "win-node-plugins")
    node_store.install_archive(archive)
    node_store.set_enabled("acme.win_arm", "1.0.0", True)

    base_libs = compatibility.installed_host_libraries()
    simulated_pywin32 = {"value": None}

    def fake_libraries(extra=()):
        libs = dict(base_libs)
        for name in extra:
            norm = compatibility.normalize_dependency(name)
            if norm == "pywin32" and simulated_pywin32["value"] is not None:
                libs[norm] = simulated_pywin32["value"]
        return libs

    monkeypatch.setattr(preparation, "installed_host_libraries", fake_libraries)
    node_snapshot = materialize_node_configuration(
        NodeConfiguration.from_dict(dto.to_dict()),
        CatalogConfigurationAdapter(node_store.catalog, platform_name="win32"),
    )
    node_preparer = PluginArtifactPreparer(node_store)

    # 1. Missing pywin32 fails pre-import.
    with pytest.raises(PluginLoadError, match="pywin32|dependency"):
        node_preparer.prepare_snapshot(node_snapshot, ("actuation",))
    assert not sentinel.exists()

    # 2. Incompatible engines.omnibci fails pre-import.
    simulated_pywin32["value"] = "306+local1"
    monkeypatch.setattr(preparation, "installed_host_version", lambda: "2.0.0")
    with pytest.raises(PluginLoadError, match="engines|requires OmniBCI"):
        node_preparer.prepare_snapshot(node_snapshot, ("actuation",))
    assert not sentinel.exists()

    # 3. Different package bytes under the same (package_id, version) fails pre-import against controller pin.
    monkeypatch.setattr(preparation, "installed_host_version", lambda: "1.0.0")
    mismatched_snapshot = {**node_snapshot, "PLUGINS.expected_content_sha256": {"actuation.effector": "0" * 64}}
    with pytest.raises(PluginLoadError, match="content_sha256"):
        node_preparer.prepare_snapshot(mismatched_snapshot, ("actuation",))
    assert not sentinel.exists()

    # 4. Matching bytes, compatible host version, and PEP 440 local-tagged dependency succeed pre-import.
    prepared = node_preparer.prepare_snapshot(node_snapshot, ("actuation",))
    receipt = execution_receipt(prepared, "actuation", "op-win-1")
    assert receipt.artifacts["actuation.effector"]["content_sha256"] == expected_digest
    assert not sentinel.exists()


def test_node_prepare_snapshot_fails_closed_without_expected_content_sha256(installed):
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer

    store, binding, _ = installed
    preparer = PluginArtifactPreparer(store)
    prepared_record = preparer.prepare(binding)
    actual_digest = prepared_record["content_sha256"]
    base_snapshot = {
        "CONFIG.node_role": "actuation",
        "PLUGINS.bindings": [binding.to_dict()],
    }

    # Fresh preparation fails closed when expected_content_sha256 is missing, null, partial, or extra.
    for bad in ("missing", None, {}, {"stimulation.paradigm": actual_digest},
                {"actuation.effector": actual_digest, "actuation.extra": "0" * 64}):
        snapshot = dict(base_snapshot)
        if bad != "missing":
            snapshot["PLUGINS.expected_content_sha256"] = bad
        with pytest.raises(PluginLoadError, match="expected content_sha256|expected_content_sha256"):
            preparer.prepare_snapshot(snapshot, ("actuation",))

    # Retained prepared artifacts also fail closed when controller digests are missing or changed.
    with pytest.raises(PluginLoadError, match="expected content_sha256"):
        preparer.prepare_snapshot({**base_snapshot, "PLUGINS.artifacts": {"actuation.effector": prepared_record}},
                                  ("actuation",))
    with pytest.raises(PluginLoadError, match="does not match controller expectation"):
        preparer.prepare_snapshot({
            **base_snapshot,
            "PLUGINS.artifacts": {"actuation.effector": prepared_record},
            "PLUGINS.expected_content_sha256": {"actuation.effector": "0" * 64},
        }, ("actuation",))


def test_execution_diagnostics_distinguish_platform_host_version_and_dependency_failures(tmp_path, monkeypatch):
    from omnibci.application.configuration.models import ModuleActivation
    from omnibci.application.configuration.service import ConfigurationService
    from omnibci.application.node_configuration import NodeConfiguration, materialize_node_configuration
    from omnibci.application.plugin_management.schema import PluginSchemaError
    from omnibci.domain.target_mapping import TargetMapping
    from omnibci.infrastructure.plugin_management import preparation
    from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter, PluginCatalog, PluginRoot
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer
    from omnibci.infrastructure.plugin_management.project_tools import package_project
    from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
    from tests.infrastructure.test_plugin_contributions import _contribution, _write_package

    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(preparation, "installed_host_version", lambda: "1.0.0")

    def build_and_install(name, **package_fields):
        sentinel = tmp_path / f"{name}.imported"
        src = _write_package(
            tmp_path / f"{name}_src",
            publisher="acme",
            package_fields={"id": name, **package_fields},
            contributions=[_contribution("out", "effector", entrypoint="driver:EffectorImpl", configuration={
                "schema": "configuration.schema.json", "schema_version": 1,
            })],
        )
        (src / "configuration.schema.json").write_text(json.dumps({
            "type": "object", "properties": {}, "additionalProperties": False,
        }), encoding="utf-8")
        (src / "driver.py").write_text(
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('imported')\nclass EffectorImpl: pass\n",
            encoding="utf-8",
        )
        archive = tmp_path / f"{name}.zip"
        package_project(src, archive)
        store = ManagedPluginPackageStore(tmp_path / f"{name}_store")
        pkg = store.install_archive(archive).package
        store.set_enabled(pkg.package_id, pkg.version, True)
        catalog = PluginCatalog({"effector": lambda: [PluginRoot(store.packages_dir, "user", 0)]}, host_version="1.0.0")
        adapter = CatalogConfigurationAdapter(catalog, platform_name="linux")
        binding = ProfileBinding("actuation.effector", "effector", None, pkg.contributions[0].selection, {},
                                 target_mapping=TargetMapping())
        return store, adapter, binding, sentinel

    # 1. Unsupported OS reports platform cause and required platform.
    os_store, os_adapter, os_binding, os_sentinel = build_and_install("win_only", platforms=["win32"])
    cfg_os = ConfigurationService(TomlConfigurationRepository(tmp_path / "cfg_os"), os_adapter)
    with pytest.raises(PluginSchemaError, match=r"actuation\.effector:.*platform linux.*win32"):
        cfg_os.validate_module(ModuleActivation("actuation", {}, (os_binding,)), active_kinds={"effector"})
    node_os = NodeConfiguration("actuation", {"actuation": "a" * 64}, None, "g1", {}, (os_binding,),
                                operation_id="op1", expected_content_sha256={"actuation.effector": "e" * 64})
    with pytest.raises(PluginSchemaError, match=r"actuation\.effector:.*platform linux.*win32"):
        materialize_node_configuration(node_os, os_adapter)
    assert not os_sentinel.exists()

    # 2. Incompatible engines.omnibci on supported OS reports engines constraint and host version, not platform.
    eng_store, eng_adapter, eng_binding, eng_sentinel = build_and_install(
        "future_host", platforms=["linux"], engines={"omnibci": ">=9999"},
    )
    cfg_eng = ConfigurationService(TomlConfigurationRepository(tmp_path / "cfg_eng"), eng_adapter)
    with pytest.raises(PluginSchemaError) as exc_local:
        cfg_eng.validate_module(ModuleActivation("actuation", {}, (eng_binding,)), active_kinds={"effector"})
    assert "actuation.effector:" in str(exc_local.value)
    assert ">=9999" in str(exc_local.value) and "1.0.0" in str(exc_local.value)
    assert "on this platform" not in str(exc_local.value)

    node_eng = NodeConfiguration("actuation", {"actuation": "a" * 64}, None, "g1", {}, (eng_binding,),
                                 operation_id="op1", expected_content_sha256={"actuation.effector": "e" * 64})
    with pytest.raises(PluginSchemaError) as exc_node:
        materialize_node_configuration(node_eng, eng_adapter)
    assert "actuation.effector:" in str(exc_node.value)
    assert ">=9999" in str(exc_node.value) and "1.0.0" in str(exc_node.value)
    assert "on this platform" not in str(exc_node.value)
    assert not eng_sentinel.exists()

    # 3. Missing dependency passes static admission/profile edit and fails preparation naming the dependency.
    dep_store, dep_adapter, dep_binding, dep_sentinel = build_and_install(
        "missing_dep", platforms=["linux"], requires={"missing-sensor-sdk": ">=2.0"},
    )
    cfg_dep = ConfigurationService(TomlConfigurationRepository(tmp_path / "cfg_dep"), dep_adapter)
    profile = cfg_dep.create("effector", dep_binding.selection, "Dep Profile", {})
    assert profile.selection == dep_binding.selection
    with pytest.raises(PluginLoadError, match=r"actuation\.effector:.*missing-sensor-sdk.*>=2\.0"):
        PluginArtifactPreparer(dep_store).prepare_snapshot({"PLUGINS.bindings": [dep_binding.to_dict()]}, ("actuation",))
    assert not dep_sentinel.exists()
