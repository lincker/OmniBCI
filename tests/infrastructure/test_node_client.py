"""Standalone configuration retrieval stays outside the application lifetime."""
import io
import json
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from omnibci.application.node_configuration import NodeConfiguration
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.configuration.models import ProfileBinding
from omnibci.infrastructure import node_client


def configuration(*, generation="run-1"):
    return NodeConfiguration(
        "actuation", {'actuation': "a" * 64}, "c" * 64, generation,
        {},
        (ProfileBinding("actuation.effector", "effector", None,
                        PluginSelection("test.effector", "logger", "1.0.0"), {}),),
        operation_id="prepare-1" if generation is not None else None,
        expected_content_sha256={"actuation.effector": "e" * 64} if generation is not None else None,
    )


def install_response(monkeypatch, content):
    if not isinstance(content, bytes):
        content = json.dumps(content).encode()
    opener = Mock(return_value=io.BytesIO(content))
    monkeypatch.setattr(node_client, "urlopen", opener)
    return opener


def response(*, state="running", generation="run-1"):
    return {"success": True, "data": {"state": state,
            "configuration": configuration(generation=generation).to_dict()}}


def test_fetch_running_configuration_is_bounded_and_role_scoped(monkeypatch):
    opener = install_response(monkeypatch, response())
    fetched = node_client.fetch_node_configuration("http://192.0.2.1:8000/", "actuation")
    assert fetched == configuration()
    request = opener.call_args.args[0]
    assert request.full_url == "http://192.0.2.1:8000/api/v1/config/nodes/actuation"
    assert opener.call_args.kwargs["timeout"] == 5.0


def test_fetch_sends_token_only_in_authorization_header(monkeypatch):
    opener = install_response(monkeypatch, response())
    node_client.fetch_node_configuration("http://server", "actuation", "private-token")
    request = opener.call_args.args[0]
    assert request.get_header("Authorization") == "Bearer private-token"
    assert "private-token" not in request.full_url


def test_supervisor_captures_token_once_before_retry(monkeypatch):
    monkeypatch.setenv("OMNIBCI_API_TOKEN", "original-token")
    fetch = Mock(side_effect=[node_client.NodeConfigurationUnavailable("waiting"), RuntimeError("done")])
    monkeypatch.setattr(node_client, "fetch_node_configuration", fetch)
    monkeypatch.setattr(node_client.time, "sleep", lambda _: monkeypatch.setenv("OMNIBCI_API_TOKEN", "changed-token"))
    with pytest.raises(RuntimeError, match="done"):
        node_client.run_configured_node("actuation", Mock(), server_url="http://server")
    assert [call.args[2] for call in fetch.call_args_list] == ["original-token", "original-token"]


@pytest.mark.integration
def test_authenticated_configuration_never_follows_redirect():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/credential-leak")
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with pytest.raises(RuntimeError, match="HTTP 302"):
                node_client.fetch_node_configuration(f"http://127.0.0.1:{server.server_port}", "actuation", "private-token")
            assert paths == ["/api/v1/config/nodes/actuation"]
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_selected_configuration_waits_without_hardware(monkeypatch):
    install_response(monkeypatch, response(state="selected", generation=None))
    with pytest.raises(node_client.NodeConfigurationUnavailable, match="server to prepare actuation"):
        node_client.fetch_node_configuration("http://localhost:8000", "actuation")


@pytest.mark.parametrize("status", [409, 502, 503, 504])
def test_transient_server_status_waits(monkeypatch, status):
    monkeypatch.setattr(node_client, "urlopen", Mock(side_effect=HTTPError("url", status, "wait", {}, None)))
    with pytest.raises(node_client.NodeConfigurationUnavailable):
        node_client.fetch_node_configuration("http://localhost", "actuation")


@pytest.mark.parametrize("error", [URLError("offline"), TimeoutError("timeout")])
def test_offline_server_waits(monkeypatch, error):
    monkeypatch.setattr(node_client, "urlopen", Mock(side_effect=error))
    with pytest.raises(node_client.NodeConfigurationUnavailable):
        node_client.fetch_node_configuration("http://localhost", "actuation")


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_invalid_server_request_is_fatal(monkeypatch, status):
    monkeypatch.setattr(node_client, "urlopen", Mock(side_effect=HTTPError("url", status, "bad", {}, None)))
    with pytest.raises(RuntimeError, match=f"HTTP {status}") as error:
        node_client.fetch_node_configuration("http://localhost", "actuation")
    assert not isinstance(error.value, node_client.NodeConfigurationUnavailable)


@pytest.mark.parametrize("content", [b"not json", [], {"success": False},
    {"success": True, "data": {"state": []}}, response(generation=None),
    pytest.param(b" " * (node_client._MAX_RESPONSE_BYTES + 1), id="oversized-response")])
def test_malformed_or_oversized_configuration_is_fatal(monkeypatch, content):
    install_response(monkeypatch, content)
    with pytest.raises(ValueError):
        node_client.fetch_node_configuration("http://localhost", "actuation")


def test_wrong_role_cannot_be_used(monkeypatch):
    install_response(monkeypatch, response())
    with pytest.raises(ValueError, match="different node role"):
        node_client.fetch_node_configuration("http://localhost", "stimulation")


@pytest.mark.parametrize("url", ["file:///config", "localhost", "http://u:p@localhost", "http://localhost?query=1"])
def test_invalid_server_url_fails_without_request(monkeypatch, url):
    opener = Mock()
    monkeypatch.setattr(node_client, "urlopen", opener)
    with pytest.raises(ValueError):
        node_client.fetch_node_configuration(url, "actuation")
    opener.assert_not_called()


def test_server_cli_flag_overrides_environment(monkeypatch):
    monkeypatch.setenv("OMNIBCI_SERVER_URL", "http://env:8000")
    assert node_client.node_server_argument("actuation", []) == "http://env:8000"
    assert node_client.node_server_argument("actuation", ["--server", "http://cli:9000"]) == "http://cli:9000"


def test_old_cli_flag_is_rejected():
    with pytest.raises(SystemExit) as error:
        node_client.node_server_argument("actuation", ["--backend", "http://old:8000"])
    assert error.value.code == 2


def test_supervisor_retries_before_application_and_refetches_only_after_clean_exit(monkeypatch):
    calls = []
    snapshots = []
    values = iter([node_client.NodeConfigurationUnavailable("offline"), configuration(),
                   configuration(generation="run-2")])

    def fetch(*args):
        calls.append("fetch")
        value = next(values)
        if isinstance(value, Exception):
            raise value
        return value

    def materialize(config, catalog):
        calls.append("validate")
        return {"CONFIG.generation": config.generation}

    def application(**kwargs):
        calls.append("construct")
        snapshots.append(kwargs["settings_snapshot"])

        def run():
            calls.append("run-cleanup")
            return kwargs["settings_snapshot"]["CONFIG.generation"] == "run-1"
        return Mock(run=run)

    monkeypatch.setattr(node_client, "fetch_node_configuration", fetch)
    def prepare(snapshot, modules):
        assert modules == ("actuation",)
        calls.append("prepare")
        return snapshot
    monkeypatch.setattr(node_client, "PluginArtifactPreparer", lambda store: Mock(prepare_snapshot=prepare))
    monkeypatch.setattr(node_client, "materialize_node_configuration", materialize)
    monkeypatch.setattr(node_client, "CatalogConfigurationAdapter", Mock())
    monkeypatch.setattr(node_client.time, "sleep", lambda _: calls.append("wait"))
    node_client.run_configured_node("actuation", application, server_url="http://server")
    assert calls == ["fetch", "wait", "fetch", "validate", "prepare", "construct", "run-cleanup", "wait",
                     "fetch", "validate", "prepare", "construct", "run-cleanup"]
    assert snapshots == [{"CONFIG.generation": "run-1"}, {"CONFIG.generation": "run-2"}]


@pytest.mark.parametrize("stage", ["fetch", "validate", "construct", "run"])
def test_supervisor_never_retries_invalid_configuration_hardware_or_cleanup(monkeypatch, stage):
    error = RuntimeError("invalid config or hardware cleanup")
    fetch = Mock(return_value=configuration())
    validate = Mock(return_value={"PLUGINS.bindings": []})
    application = Mock(return_value=Mock(run=Mock(side_effect=error if stage == "run" else None)))
    if stage == "fetch":
        fetch.side_effect = error
    elif stage == "validate":
        validate.side_effect = error
    elif stage == "construct":
        application.side_effect = error
    monkeypatch.setattr(node_client, "fetch_node_configuration", fetch)
    monkeypatch.setattr(node_client, "materialize_node_configuration", validate)
    monkeypatch.setattr(node_client, "CatalogConfigurationAdapter", Mock())
    sleeper = Mock()
    monkeypatch.setattr(node_client.time, "sleep", sleeper)
    with pytest.raises(RuntimeError, match="invalid config or hardware cleanup"):
        node_client.run_configured_node("actuation", application, server_url="http://server")
    fetch.assert_called_once()
    sleeper.assert_not_called()


@pytest.mark.parametrize("failure", [None, "prepare", "run"])
def test_node_prepares_and_restarts_without_creating_runtime_state_files(monkeypatch, tmp_path, failure):
    root = tmp_path / "plugins"
    monkeypatch.setattr(node_client, "fetch_node_configuration", lambda *args: configuration())
    monkeypatch.setattr(node_client, "materialize_node_configuration", lambda *args: {"PLUGINS.bindings": []})
    should_fail = failure

    def prepare(snapshot, modules):
        if should_fail == "prepare":
            raise RuntimeError("static preparation failed")
        return snapshot

    def construct(**kwargs):
        return Mock(run=Mock(return_value=False, side_effect=RuntimeError("cleanup failed") if should_fail == "run" else None))

    factory = Mock(side_effect=construct)
    monkeypatch.setattr(node_client, "PluginArtifactPreparer", lambda store: Mock(prepare_snapshot=prepare))
    if failure:
        with pytest.raises(RuntimeError, match="failed"):
            node_client.run_configured_node("actuation", factory, server_url="http://server")
    else:
        node_client.run_configured_node("actuation", factory, server_url="http://server")
    if failure == "prepare":
        factory.assert_not_called()
    state_dir = root / "state"
    for forbidden in (".controller.active", ".stimulation.active", ".actuation.active",
                      ".controller.lock", ".stimulation.lock", ".actuation.lock", "controller.json"):
        assert not (state_dir / forbidden).exists()

    # A subsequent run succeeds immediately after any prior failure without deleting files.
    should_fail = None
    node_client.run_configured_node("actuation", factory, server_url="http://server")
    assert factory.call_count == (1 if failure == "prepare" else 2)


@pytest.mark.parametrize("cleanup_confirmed", [True, False])
def test_node_interrupt_propagates_cleanly_or_surfaces_failed_teardown(monkeypatch, tmp_path, cleanup_confirmed):
    monkeypatch.setattr(node_client, "fetch_node_configuration", lambda *args: configuration())
    monkeypatch.setattr(node_client, "materialize_node_configuration", lambda *args: {"PLUGINS.bindings": []})
    monkeypatch.setattr(node_client, "PluginArtifactPreparer", lambda store: Mock(prepare_snapshot=lambda snapshot, modules: snapshot))

    def construct(**kwargs):
        return Mock(cleanup_confirmed=cleanup_confirmed, run=Mock(side_effect=KeyboardInterrupt()))

    expected = KeyboardInterrupt if cleanup_confirmed else RuntimeError
    with pytest.raises(expected):
        node_client.run_configured_node("actuation", construct, server_url="http://server")
    assert not (tmp_path / "plugins" / "state").exists()


def test_supervisor_keeps_its_store_when_a_clean_restart_changes_the_environment(monkeypatch, tmp_path):
    root = tmp_path / "plugins"
    monkeypatch.setattr(node_client, "fetch_node_configuration", lambda *args: configuration())
    monkeypatch.setattr(node_client, "materialize_node_configuration", lambda *args: {"PLUGINS.bindings": []})
    monkeypatch.setattr(node_client.time, "sleep", lambda _: None)
    seen_stores = []
    starts = []

    def preparer(store):
        seen_stores.append(store.plugin_dir)
        return Mock(prepare_snapshot=lambda snapshot, modules: snapshot)

    monkeypatch.setattr(node_client, "PluginArtifactPreparer", preparer)

    def construct(**kwargs):
        starts.append(kwargs["settings_snapshot"])

        def run():
            monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "other-plugins"))
            return len(starts) == 1

        return Mock(run=run)

    node_client.run_configured_node("actuation", construct, server_url="http://server")
    assert len(starts) == 2
    assert seen_stores == [root.resolve(), root.resolve()]


@pytest.mark.parametrize("case", ["missing", "null", "empty", "partial", "extra", "malformed", "mismatched"])
def test_running_node_rejects_missing_or_mismatched_digests_before_import_or_setup(monkeypatch, tmp_path, case):
    from omnibci.application.plugin_management.schema import PluginSchemaError
    from omnibci.infrastructure.plugin_management.loader import PluginLoadError
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer
    from omnibci.infrastructure.plugin_management.project_tools import package_project
    from omnibci.infrastructure.plugin_management.store import ManagedPluginPackageStore
    from tests.infrastructure.test_plugin_contributions import _contribution, _write_package

    sentinel = tmp_path / "imported.flag"
    src = _write_package(
        tmp_path / "src",
        publisher="acme",
        package_fields={"id": "arm"},
        contributions=[_contribution("out", "effector", entrypoint="driver:Arm", configuration={
            "schema": "configuration.schema.json", "schema_version": 1,
        })],
    )
    (src / "configuration.schema.json").write_text(json.dumps({
        "type": "object", "properties": {}, "additionalProperties": False,
    }), encoding="utf-8")
    (src / "driver.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('imported')\n"
        "from omnibci.sdk import Effector\n"
        "class Arm(Effector):\n"
        "    def __init__(self, *, parameters, resource_root): pass\n"
        "    def setup(self): pass\n"
        "    def execute(self, command): pass\n"
        "    def quiesce(self): pass\n"
        "    def teardown(self): pass\n",
        encoding="utf-8",
    )
    archive = tmp_path / "arm.zip"
    package_project(src, archive)
    plugin_dir = tmp_path / "node-plugins"
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_dir))
    store = ManagedPluginPackageStore(plugin_dir)
    pkg = store.install_archive(archive).package
    store.set_enabled(pkg.package_id, pkg.version, True)
    selection = pkg.contributions[0].selection
    binding = ProfileBinding("actuation.effector", "effector", None, selection, {})
    actual_digest = PluginArtifactPreparer(store).prepare(binding)["content_sha256"]

    # Selected configuration without pins keeps the node waiting.
    selected_payload = {
        "success": True,
        "data": {
            "state": "selected",
            "configuration": NodeConfiguration(
                "actuation", {"actuation": "a" * 64}, None, None, {}, (binding,),
                operation_id=None, expected_content_sha256=None,
            ).to_dict(),
        },
    }
    install_response(monkeypatch, selected_payload)
    with pytest.raises(node_client.NodeConfigurationUnavailable):
        node_client.fetch_node_configuration("http://localhost:8000", "actuation")
    assert not sentinel.exists()

    # Running configuration with any bad digest map fails before construct/import/setup.
    running_config = NodeConfiguration(
        "actuation", {"actuation": "a" * 64}, None, "run-1", {}, (binding,),
        operation_id="prepare-1", expected_content_sha256={"actuation.effector": actual_digest},
    ).to_dict()
    if case == "missing":
        running_config.pop("expected_content_sha256")
    elif case == "null":
        running_config["expected_content_sha256"] = None
    elif case == "empty":
        running_config["expected_content_sha256"] = {}
    elif case == "partial":
        running_config["expected_content_sha256"] = {"stimulation.paradigm": actual_digest}
    elif case == "extra":
        running_config["expected_content_sha256"] = {
            "actuation.effector": actual_digest, "stimulation.paradigm": actual_digest,
        }
    elif case == "malformed":
        running_config["expected_content_sha256"] = {"actuation.effector": "not-a-sha"}
    elif case == "mismatched":
        running_config["expected_content_sha256"] = {"actuation.effector": "0" * 64}

    install_response(monkeypatch, {"success": True, "data": {"state": "running", "configuration": running_config}})
    setup_calls = []
    factory = Mock(side_effect=lambda **kw: setup_calls.append(kw))
    with pytest.raises((PluginSchemaError, PluginLoadError, ValueError)):
        node_client.run_configured_node("actuation", factory, server_url="http://localhost:8000")
    factory.assert_not_called()
    assert setup_calls == []
    assert not sentinel.exists()

    # Matching content_sha256 starts cleanly without prior import during preparation.
    good_config = NodeConfiguration(
        "actuation", {"actuation": "a" * 64}, None, "run-1", {}, (binding,),
        operation_id="prepare-1", expected_content_sha256={"actuation.effector": actual_digest},
    ).to_dict()
    install_response(monkeypatch, {"success": True, "data": {"state": "running", "configuration": good_config}})
    started = []
    node_client.run_configured_node(
        "actuation",
        lambda **kw: (started.append(kw["settings_snapshot"]), Mock(run=Mock(return_value=False)))[1],
        server_url="http://localhost:8000",
    )
    assert len(started) == 1
    assert started[0]["PLUGINS.artifacts"]["actuation.effector"]["content_sha256"] == actual_digest
    assert not sentinel.exists()
