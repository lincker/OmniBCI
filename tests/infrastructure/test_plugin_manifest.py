"""Static manifest validation, decoder requirements, and v1 declarations."""
from concurrent.futures import ThreadPoolExecutor
import importlib
import json
from pathlib import Path

import pytest
import tomlkit

from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.infrastructure.plugin_management.catalog import (
    CatalogConfigurationAdapter,
    PluginCatalog,
    PluginRoot,
    vendor_plugins_dir,
)
from omnibci.infrastructure.plugin_management.installer import PackageInstallError, PluginPackageInstaller
from omnibci.infrastructure.plugin_management.manifest import PluginManifestError, parse_manifest
from tests.infrastructure.test_package_installer import _archive, _installer, _manifest
from tests.infrastructure.test_plugin_contributions import _contribution, _selection, _write_package


def _static_package(root):
    (root / "manifest.toml").write_text(tomlkit.dumps({
        "manifest_version": 1,
        "package": {"id": "device", "publisher": "test", "version": "1.0.0",
                    "api_version": "1"},
        "contributions": [
            {"id": "source", "kind": "acquisition", "entrypoint": "driver:Source"},
            {"id": "output", "kind": "trigger", "entrypoint": "driver:Output",
             "configuration": {"schema": "output.json", "schema_version": 1}},
        ],
    }))
    (root / "output.json").write_text(json.dumps({
        "type": "object", "properties": {}, "additionalProperties": False,
    }))
    (root / "driver.py").write_text("raise AssertionError('Static validation imported code')\n")


def test_static_reader_returns_the_same_builtin_descriptors_as_catalog():
    manifest = importlib.import_module("omnibci.infrastructure.plugin_management.manifest")
    root = vendor_plugins_dir()
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(root, "builtin", 100)]})
    descriptors, errors = catalog._scan("acquisition", all_categories=True)
    assert not errors
    for location in {item.location for item in descriptors}:
        expected = tuple(item for item in descriptors if item.location == location)
        assert manifest.parse_manifest(manifest.read_manifest(location), location, source="builtin", precedence=100,
                                       host_version=catalog.host_version) == expected


def test_installation_reads_a_multi_contribution_manifest_once(tmp_path, monkeypatch):
    _static_package(tmp_path)
    original = Path.read_text
    reads = []

    def read(path, *args, **kwargs):
        if path.name == "manifest.toml":
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    installer = PluginPackageInstaller(tmp_path / "installed", host_version="1.0.0")
    descriptors = installer.validate_package(tmp_path)
    assert [item.contribution_id for item in descriptors] == ["source", "output"]
    assert reads == [tmp_path / "manifest.toml"]


def test_invalid_sibling_keeps_identity_for_no_fallback_resolution(tmp_path):
    manifest = importlib.import_module("omnibci.infrastructure.plugin_management.manifest")
    _static_package(tmp_path)
    (tmp_path / "output.json").write_text('{"type":"object"}')
    with pytest.raises(manifest.PluginManifestError) as caught:
        manifest.parse_manifest(manifest.read_manifest(tmp_path), tmp_path, source="user", precedence=0, host_version="1.0.0")
    assert caught.value.package_id == "test.device"
    assert caught.value.version == "1.0.0"


def _req_package(tmp_path, *, kind="decoder", **fields):
    document = {"manifest_version": 1, "package": {
        "id": "example", "publisher": "test", "version": "1", "api_version": "1",
    }, "contributions": [{"id": "default", "kind": kind, "entrypoint": "decoder:Decoder", **fields}]}
    (tmp_path / "manifest.toml").write_text(tomlkit.dumps(document), encoding="utf-8")
    return PluginCatalog({kind: lambda: [PluginRoot(tmp_path, "user", 0)]})


def test_catalog_reads_requirements_without_importing_plugin_code(tmp_path):
    (tmp_path / "decoder.py").write_text("raise RuntimeError('Do not execute')\n", encoding="utf-8")
    catalog = _req_package(tmp_path, channel_requirements={
        "signal_type": "eeg", "min_count": 2, "required_names": ["Oz"], "default_names": ["O2", "Oz"],
    })
    selected = PluginSelection("test.example", "default", "1")
    descriptor = catalog.resolve_selection("decoder", selected)
    adapted = CatalogConfigurationAdapter(catalog).get("decoder", selected)
    assert adapted.channel_requirements == descriptor.channel_requirements
    assert adapted.channel_requirements.default_names == ("O2", "Oz")


@pytest.mark.parametrize("fields", [
    {"signal_input_contract": 1, "channel_requirements": {}},
    {"signal_input_contract": 2, "channel_requirements": {}},
    {"signal_input_contract": True, "channel_requirements": {}},
    {"channel_requirements": []},
    {"channel_requirements": {"unknown": 1}},
    {"channel_requirements": {"min_count": True}},
    {"channel_requirements": {"min_count": 2, "default_names": ["Oz"]}},
    {"channel_requirements": {"required_names": ["Oz", "Oz"]}},
    {"channel_requirements": {"min_sample_rate": True}},
    {"channel_requirements": {"min_sample_rate": 0}},
    {"channel_requirements": {"min_sample_rate": -10}},
    {"channel_requirements": {"min_sample_rate": float("nan")}},
    {"channel_requirements": {"min_sample_rate": float("inf")}},
])
def test_invalid_or_retired_declarations_reject_package(tmp_path, fields):
    catalog = _req_package(tmp_path, **fields)
    with pytest.raises(PluginManifestError, match="channel_requirements|signal_input_contract|min_sample_rate"):
        catalog.resolve_selection("decoder", PluginSelection("test.example", "default", "1"))


@pytest.mark.parametrize("kind", ["acquisition", "filter", "epoch_detector", "effector"])
def test_requirements_are_decoder_only(tmp_path, kind):
    catalog = _req_package(tmp_path, kind=kind, channel_requirements={})
    with pytest.raises(PluginManifestError, match="channel_requirements"):
        catalog.resolve_selection(kind, PluginSelection("test.example", "default", "1"))


def test_decoder_without_requirements_is_accepted_and_min_sample_rate_is_normalized(tmp_path):
    catalog = _req_package(tmp_path)
    descriptor = catalog.resolve_selection("decoder", PluginSelection("test.example", "default", "1"))
    assert descriptor.channel_requirements is None

    rated_dir = tmp_path / "rated"
    rated_dir.mkdir()
    rated = _req_package(rated_dir, channel_requirements={"min_sample_rate": 200})
    rated_descriptor = rated.resolve_selection("decoder", PluginSelection("test.example", "default", "1"))
    assert rated_descriptor.channel_requirements is not None
    assert type(rated_descriptor.channel_requirements.min_sample_rate) is float
    assert rated_descriptor.channel_requirements.min_sample_rate == 200.0


def test_omitted_configuration_defaults_to_closed_empty_object_version_1(tmp_path):
    catalog = _req_package(tmp_path)
    descriptor = catalog.resolve_selection("decoder", PluginSelection("test.example", "default", "1"))
    assert descriptor.configuration_version == 1
    assert descriptor.configuration_schema == {
        "type": "object", "properties": {}, "additionalProperties": False,
    }


def _parse(document, root):
    return parse_manifest(document, root, source="user", precedence=0, host_version="1.0.0")


def test_one_package_can_declare_roles_from_different_hosts_without_import(tmp_path):
    document = _manifest()
    document["contributions"].append({"id": "filter", "kind": "filter", "entrypoint": "driver:Filter"})
    (tmp_path / "driver.py").write_text("raise AssertionError('Static validation imported code')\n")
    descriptors = _parse(document, tmp_path)
    assert {item.category for item in descriptors} == {"acquisition", "filter"}
    installed = _installer(tmp_path).install(_archive(tmp_path, manifest=document))
    assert {item.category for item in installed.contributions} == {"acquisition", "filter"}
    assert not list(installed.location.rglob("__pycache__"))


@pytest.mark.parametrize("kind", ["decoder", "filter", "epoch_detector"])
def test_processing_has_one_contract_and_optional_decoder_requirements(tmp_path, kind):
    document = _manifest()
    document["contributions"][0]["kind"] = kind
    if kind == "decoder":
        document["contributions"][0]["channel_requirements"] = {"min_count": 1}
    descriptor, = _parse(document, tmp_path)
    assert not hasattr(descriptor, "signal_input_contract")
    assert (descriptor.channel_requirements is not None) == (kind == "decoder")


@pytest.mark.parametrize("boundary", ["catalog", "installer"])
@pytest.mark.parametrize("section,field,value", [
    ("root", "unrecognized", "value"),
    ("package", "source", "builtin"),
    ("package", "location", "/outside"),
    ("contribution", "context", {}),
    ("contribution", "signal_input_contract", 1),
])
def test_discovery_and_installation_reject_undeclared_manifest_fields(tmp_path, section, field, value, boundary):
    document = _manifest()
    target = document if section == "root" else document["package"] if section == "package" else document["contributions"][0]
    target[field] = value
    with pytest.raises((PluginManifestError, PackageInstallError), match=field):
        if boundary == "catalog":
            _parse(document, tmp_path)
        else:
            _installer(tmp_path).install(_archive(tmp_path, manifest=document))


def test_market_lists_contribution_kinds_independently_of_package_domain(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from tests.infrastructure.test_market_repository import (
        StaticMarketRepository,
        _NOW,
        _Opener,
        _URL,
        _index,
        _package_bytes,
        _signed,
    )

    key = Ed25519PrivateKey.generate()
    index = _index(_package_bytes())
    index["packages"][0]["contributions"].append({"id": "filter", "kind": "filter"})
    client = StaticMarketRepository(_URL, {"test-key": key.public_key()}, tmp_path / "cache",
                                    expected_repository_id="example.plugins", clock=lambda: _NOW)
    opener = _Opener({_URL: _signed(index, key)})
    client._opener = opener
    package, = client.list_packages()
    assert not hasattr(package, "domain")
    assert {item.kind for item in package.contributions} == {"acquisition", "filter"}
    assert len(opener.requests) == 1


def test_entrypoint_does_not_translate_a_source_filename_into_a_module(tmp_path):
    document = _manifest()
    document["contributions"][0]["entrypoint"] = "driver.py:Driver"
    with pytest.raises(PackageInstallError, match="Entrypoint"):
        _installer(tmp_path).install(_archive(tmp_path, manifest=document))


@pytest.mark.parametrize("domain", ["acquisition", "", "engine", "unknown", 1])
def test_manifest_rejects_retired_package_domain(tmp_path, domain):
    location = _write_package(tmp_path)
    manifest = tomlkit.loads((location / "manifest.toml").read_text())
    manifest["package"]["domain"] = domain
    (location / "manifest.toml").write_text(tomlkit.dumps(manifest))
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(tmp_path, "user", 0)]})
    with pytest.raises(PluginManifestError, match="domain"):
        catalog.resolve_selection("acquisition", _selection())


def test_acquisition_package_trigger_is_still_a_stimulation_contribution(tmp_path):
    _write_package(tmp_path, contributions=[_contribution(), _contribution("trigger", "trigger")])
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(tmp_path, "user", 0)]})
    trigger = catalog.resolve_selection("trigger", _selection("trigger"))
    assert trigger.category == "trigger"
    assert catalog.resolve_selection("acquisition", _selection()).category == "acquisition"


@pytest.mark.parametrize("requirement", [">=1,<2", "==1.0", ">0.9,<=1.0.0", ">=1.0.0"])
def test_engine_ranges_match_in_installer_and_catalog(tmp_path, requirement):
    installer = _installer(tmp_path)
    installed = installer.install(_archive(tmp_path, manifest=_manifest(engines={"omnibci": requirement})))
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(installed.location, "user", 0)]}, host_version="1.0.0")
    assert catalog.resolve_selection("acquisition", _selection()).package.engines == {"omnibci": requirement}


@pytest.mark.parametrize("requirement", ["^1", "~1", "1.*", "1.0.0", ">=1 || <2", ">=1,", ""])
def test_unsupported_engines_syntax_is_rejected_consistently(tmp_path, requirement):
    with pytest.raises(PackageInstallError, match="engines"):
        _installer(tmp_path).install(_archive(tmp_path, manifest=_manifest(engines={"omnibci": requirement})))
    _write_package(tmp_path / "catalog", package_fields={"engines": {"omnibci": requirement}})
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(tmp_path / "catalog", "user", 0)]}, host_version="1.0.0")
    with pytest.raises(PluginManifestError, match="engines"):
        catalog.resolve_selection("acquisition", _selection())


@pytest.mark.parametrize("requirement", [">1", ">=2", "<1", "<=0.9", "==2", ">=1.1,<2"])
def test_mismatched_engines_are_admitted_statically_and_blocked_before_import(tmp_path, monkeypatch, requirement):
    from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter
    from omnibci.infrastructure.plugin_management.loader import PluginLoadError, PluginLoader

    sentinel = tmp_path / "imported.flag"
    source = _write_package(tmp_path / "src", package_fields={"engines": {"omnibci": requirement}})
    (source / "driver.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('imported')\nclass Driver: pass\n",
        encoding="utf-8",
    )
    from omnibci.infrastructure.plugin_management.project_tools import package_project
    archive = tmp_path / "pkg.zip"
    package_project(source, archive)
    installed = _installer(tmp_path).install(archive)
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(installed.location, "user", 0)]}, host_version="1.0.0")
    descriptor = catalog.resolve_selection("acquisition", _selection())
    assert descriptor.package.engines == {"omnibci": requirement}
    adapter = CatalogConfigurationAdapter(catalog, platform_name="linux")
    assert adapter.get("acquisition", _selection()).available is False

    monkeypatch.setattr("omnibci.infrastructure.plugin_management.loader.installed_host_version", lambda: "1.0.0")
    monkeypatch.setattr("sys.platform", "linux")
    with pytest.raises(PluginLoadError, match="engines|requires OmniBCI"):
        PluginLoader.load_entrypoint(descriptor, object)
    assert not sentinel.exists()


def test_catalog_adapter_rechecks_host_compatibility_after_host_changes(tmp_path):
    from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter

    installed = _installer(tmp_path).install(_archive(tmp_path, manifest=_manifest(engines={"omnibci": ">=1,<2"})))
    catalog_v1 = PluginCatalog({"acquisition": lambda: [PluginRoot(installed.location, "user", 0)]}, host_version="1.0.0")
    catalog_v2 = PluginCatalog({"acquisition": lambda: [PluginRoot(installed.location, "user", 0)]}, host_version="2.0.0")
    assert catalog_v2.resolve_selection("acquisition", _selection()).package.engines == {"omnibci": ">=1,<2"}
    assert CatalogConfigurationAdapter(catalog_v1, platform_name="linux").get("acquisition", _selection()).available is True
    assert CatalogConfigurationAdapter(catalog_v2, platform_name="linux").get("acquisition", _selection()).available is False


def test_installed_and_concurrent_versions_may_have_different_contributions(tmp_path):
    first = _archive(tmp_path, name="first.zip")
    manifest = _manifest(version="2.0.0")
    manifest["contributions"][0]["kind"] = "effector"
    second = _archive(tmp_path, manifest=manifest, name="second.zip")

    def install(archive):
        try:
            return _installer(tmp_path).install(archive)
        except PackageInstallError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(install, [first, second]))
    assert not any(isinstance(result, PackageInstallError) for result in results)
    assert {result.contributions[0].category for result in results} == {"acquisition", "effector"}
    assert len(list((tmp_path / "installed" / "acme.device").iterdir())) == 2


def test_signed_contributions_must_match_archive_without_domain(tmp_path):
    installed = _installer(tmp_path).install(
        _archive(tmp_path), expected_package_id="acme.device", expected_version="1.0.0",
        expected_contributions={"reader": "acquisition"},
    )
    assert installed.package_id == "acme.device"
    with pytest.raises(PackageInstallError, match="signed repository|do not match"):
        _installer(tmp_path).install(
            _archive(tmp_path, manifest=_manifest(version="1.0.1"), name="other.zip"),
            expected_contributions={"reader": "filter"},
        )


@pytest.mark.parametrize("field,value", [("api_version", "2"), ("version", ">=1"), ("version", "*")])
def test_catalog_rejects_legacy_api_and_non_exact_version(tmp_path, field, value):
    _write_package(tmp_path, package_fields={field: value})
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(tmp_path, "user", 0)]})
    assert catalog.list_contributions("acquisition") == ()


def test_omitted_configuration_supports_profile_creation_and_rejects_extra_keys(tmp_path):
    from omnibci.application.configuration.service import ConfigurationService
    from omnibci.application.plugin_management.schema import PluginSchemaError
    from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository

    plugin_root = tmp_path / "plugins"
    _write_package(plugin_root)
    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(plugin_root, "user", 0)]})
    service = ConfigurationService(
        TomlConfigurationRepository(tmp_path / "config"),
        CatalogConfigurationAdapter(catalog),
    )
    created = service.create("acquisition", _selection(), "Empty config", {})
    assert created.configuration_version == 1
    assert created.parameters == {}
    updated = service.update(created.profile_id, name="Still empty", parameters={}, expected_revision=created.revision)
    assert updated.parameters == {}
    with pytest.raises(PluginSchemaError, match="unexpected"):
        service.create("acquisition", _selection(), "Extra key", {"unexpected": 1})


def test_decoder_min_sample_rate_is_enforced_in_domain_preview_and_loader(tmp_path):
    from types import SimpleNamespace
    from omnibci.application.services.signal_setup_service import SignalSetupService
    from omnibci.domain.decoder_input import DecoderChannelRequirements
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
    from omnibci.infrastructure.plugin_management.loader import PluginLoadError, PluginLoader
    from omnibci.sdk import Decoder

    reqs = DecoderChannelRequirements(min_sample_rate=200)
    assert type(reqs.min_sample_rate) is float
    with pytest.raises(ValueError, match="sample rate"):
        reqs.validate_sample_rate(199.5)
    reqs.validate_sample_rate(200.0)

    catalog = _req_package(tmp_path, channel_requirements={"min_sample_rate": 200})
    (tmp_path / "decoder.py").write_text(
        "from omnibci.sdk import Decoder\n"
        "class Decoder(Decoder):\n"
        "    def __init__(self, *, parameters, resource_root, input_signal): pass\n"
        "    def setup(self): pass\n"
        "    def teardown(self): pass\n"
        "    def begin_epoch(self): pass\n"
        "    def should_decode(self, data): return False\n"
        "    def decode(self, data, *, latest_raw_segment): return None\n",
        encoding="utf-8",
    )
    selection = PluginSelection("test.example", "default", "1")
    descriptor = catalog.resolve_selection("decoder", selection)
    channels = (ChannelDescriptor(0, "Oz", channel_id="ch-0", signal_type="eeg", unit="uV"),)
    with pytest.raises(PluginLoadError, match="sample rate"):
        PluginLoader.instantiate(descriptor, Decoder, parameters={}, input_signal=SignalInfo(199, channels))
    instance = PluginLoader.instantiate(descriptor, Decoder, parameters={}, input_signal=SignalInfo(200, channels))
    assert isinstance(instance, Decoder)

    adapter = CatalogConfigurationAdapter(catalog)
    setup_svc = SignalSetupService(
        SimpleNamespace(get_plugin_configuration=adapter.get),
        SimpleNamespace(admission=None),
        None,
        None,
    )
    with pytest.raises(ValueError, match="sample rate"):
        setup_svc._validate_decoder_channels(
            selection.to_dict(),
            SimpleNamespace(output_channels=channels, source=SimpleNamespace(sample_rate=199.5)),
        )
    setup_svc._validate_decoder_channels(
        selection.to_dict(),
        SimpleNamespace(output_channels=channels, source=SimpleNamespace(sample_rate=200.0)),
    )


def test_identity_validation_is_consistent_across_manifest_selection_and_market(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from omnibci.infrastructure.plugin_management.market import MarketRepositoryError, StaticMarketRepository
    from tests.infrastructure.test_market_repository import _NOW, _URL, _index, _package_bytes

    key = Ed25519PrivateKey.generate()
    repo = StaticMarketRepository(_URL, {"test-key": key.public_key()}, tmp_path / "cache",
                                  expected_repository_id="example.plugins", clock=lambda: _NOW)
    archive = _package_bytes()

    # Valid maximum lengths (64-char components, 128-char numeric version) pass all three boundaries.
    max_pub, max_name, max_contrib, max_ver = "a" * 64, "d" * 64, "c" * 64, "1" * 128
    max_pkg_id = f"{max_pub}.{max_name}"
    doc = _manifest(publisher=max_pub, id=max_name, version=max_ver)
    doc["contributions"][0]["id"] = max_contrib
    descriptor, = _parse(doc, tmp_path)
    assert descriptor.selection == PluginSelection(max_pkg_id, max_contrib, max_ver)
    market_item = _index(archive)["packages"][0]
    market_item.update(package_id=max_pkg_id, version=max_ver,
                       contributions=[{"id": max_contrib, "kind": "acquisition"}])
    parsed_market = repo._package(market_item, "example.plugins")
    assert parsed_market.contributions[0].selection == descriptor.selection

    # Surrounding whitespace, uppercase, >64-char components, malformed qualified IDs, and bad versions fail everywhere.
    bad_cases = [
        (" acme", "device", "reader", "1.0.0"),
        ("acme", "device ", "reader", "1.0.0"),
        ("acme", "device", " reader", "1.0.0"),
        ("acme", "device", "reader", "1.0.0 "),
        ("Acme", "device", "reader", "1.0.0"),
        ("acme", "Device", "reader", "1.0.0"),
        ("acme", "device", "Reader", "1.0.0"),
        ("a" * 65, "device", "reader", "1.0.0"),
        ("acme", "d" * 65, "reader", "1.0.0"),
        ("acme", "device", "r" * 65, "1.0.0"),
        ("acme", "device", "reader", "1" * 129),
        ("acme", "device", "reader", "1.0.0-rc1"),
        ("acme", "device", "reader", ">=1.0.0"),
    ]
    for pub, name, contrib, ver in bad_cases:
        bad_doc = _manifest(publisher=pub, id=name, version=ver)
        bad_doc["contributions"][0]["id"] = contrib
        with pytest.raises(PluginManifestError):
            _parse(bad_doc, tmp_path)
        with pytest.raises(ValueError):
            PluginSelection.from_dict({"package_id": f"{pub}.{name}", "contribution_id": contrib, "version": ver})
        bad_market = _index(archive)["packages"][0]
        bad_market.update(package_id=f"{pub}.{name}", version=ver,
                          contributions=[{"id": contrib, "kind": "acquisition"}])
        with pytest.raises(MarketRepositoryError):
            repo._package(bad_market, "example.plugins")

    for bad_pkg_id in ("unqualified", "a.b.c", " acme.device", "acme.device ", "Acme.device"):
        with pytest.raises(ValueError):
            PluginSelection(bad_pkg_id, "reader", "1.0.0")
        bad_market = _index(archive)["packages"][0]
        bad_market["package_id"] = bad_pkg_id
        with pytest.raises(MarketRepositoryError):
            repo._package(bad_market, "example.plugins")


def test_oversized_min_sample_rate_is_handled_cleanly_in_domain_cli_and_http_install(tmp_path, monkeypatch):
    import zipfile
    from fastapi.testclient import TestClient
    from omnibci.application.plugin_management.package_service import PluginPackageService
    from omnibci.domain.decoder_input import DecoderChannelRequirements
    from omnibci.infrastructure.plugin_management.project_tools import validate_project
    from omnibci.infrastructure.plugin_management.store import ManagedPluginPackageStore
    from omnibci.presentation.dependencies import get_plugin_package_service
    from omnibci.presentation.main import create_app

    huge = 10 ** 400
    for bad in (0, -1, -0.5, True, False, float("nan"), float("inf"), float("-inf"), huge):
        with pytest.raises(ValueError, match="min_sample_rate"):
            DecoderChannelRequirements(min_sample_rate=bad)
    reqs = DecoderChannelRequirements(min_sample_rate=250.5)
    assert type(reqs.min_sample_rate) is float and reqs.min_sample_rate == 250.5
    reqs.validate_sample_rate(250.5)
    with pytest.raises(ValueError, match="sample_rate"):
        reqs.validate_sample_rate(huge)

    manifest_text = (
        'manifest_version = 1\n'
        '[package]\n'
        'id = "huge_rate"\n'
        'publisher = "acme"\n'
        'version = "1.0.0"\n'
        'api_version = "1"\n'
        '[[contributions]]\n'
        'id = "default"\n'
        'kind = "decoder"\n'
        'entrypoint = "decoder:Dec"\n'
        f'channel_requirements = {{ min_sample_rate = {huge} }}\n'
    )
    project = tmp_path / "project"
    project.mkdir()
    (project / "manifest.toml").write_text(manifest_text, encoding="utf-8")
    (project / "decoder.py").write_text("pass\n", encoding="utf-8")

    with pytest.raises(PackageInstallError, match="min_sample_rate"):
        validate_project(project)

    archive = tmp_path / "huge.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("manifest.toml", manifest_text)
        writer.writestr("decoder.py", "pass\n")

    plugin_dir = tmp_path / "plugins"
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_dir))
    store = ManagedPluginPackageStore(plugin_dir)
    service = PluginPackageService(store)
    app = create_app()
    app.dependency_overrides[get_plugin_package_service] = lambda: service
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/plugin-packages/install",
            content=archive.read_bytes(),
            headers={"content-type": "application/zip"},
        )
    assert response.status_code == 422
    assert "min_sample_rate" in response.text
    assert store.list_packages() == []
