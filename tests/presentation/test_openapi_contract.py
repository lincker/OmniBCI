"""
REST contract freeze.

Pins the OpenAPI surface so an unintended change to an endpoint or a response
DTO fails CI rather than silently breaking the frontend (which generates its
TypeScript types from this spec).

If a change here is *intentional*, update the expectations in the same commit —
that's the signal that the published contract changed.
"""
from __future__ import annotations

import pytest

from omnibci.presentation.main import create_app


@pytest.fixture(scope="module")
def spec():
    return create_app().openapi()


# ---------------------------------------------------------------------------
# Frozen set of (path, method) — the published REST surface.
# ---------------------------------------------------------------------------

EXPECTED_OPERATIONS = {
    ("/healthz", "get"),
    ("/api/v1/server/info", "get"),
    ("/api/v1/server/session", "post"),
    ("/api/v1/server/session", "delete"),
    ("/api/v1/server/logs", "get"),
    # engine
    ("/api/v1/engine/start", "post"),
    ("/api/v1/engine/stop", "post"),
    ("/api/v1/engine/status", "get"),
    # acquisition
    ("/api/v1/acquisition/connect", "post"),
    ("/api/v1/acquisition/disconnect", "post"),
    ("/api/v1/acquisition/stream/start", "post"),
    ("/api/v1/acquisition/stream/stop", "post"),
    ("/api/v1/acquisition/status", "get"),
    ("/api/v1/acquisition/metadata", "get"),
    ("/api/v1/acquisition/metadata/refresh", "post"),
    ("/api/v1/acquisition/preview/start", "post"),
    ("/api/v1/acquisition/preview", "get"),
    ("/api/v1/acquisition/preview/chunks/{sequence_id}", "get"),
    # processing
    ("/api/v1/processing/start", "post"),
    ("/api/v1/processing/stop", "post"),
    # stimulation
    ("/api/v1/stimulation/status", "get"),
    ("/api/v1/stimulation/start", "post"),
    ("/api/v1/stimulation/prepare", "post"),
    ("/api/v1/stimulation/stop", "post"),
    ("/api/v1/stimulation/trial/start", "post"),
    # actuation
    ("/api/v1/actuation/status", "get"),
    ("/api/v1/actuation/start", "post"),
    ("/api/v1/actuation/prepare", "post"),
    ("/api/v1/actuation/stop", "post"),
    # Current decoded results
    ("/api/v1/results", "get"),
    ("/api/v1/results/epochs", "get"),
    # Host configuration.
    ("/api/v1/config", "get"),
    ("/api/v1/config", "patch"),
    ("/api/v1/config/signal", "get"),
    ("/api/v1/config/signal/preview", "post"),
    # Plugin profiles and accepted activation.
    ("/api/v1/config/plugin-catalog/{kind}", "get"),
    ("/api/v1/config/plugin-profiles", "get"),
    ("/api/v1/config/plugin-profiles", "post"),
    ("/api/v1/config/plugin-profiles/{profile_id}", "put"),
    ("/api/v1/config/plugin-profiles/{profile_id}", "delete"),
    ("/api/v1/config/modules/{module}", "get"),
    ("/api/v1/config/modules/{module}/history", "get"),
    ("/api/v1/config/modules/{module}/history/{entry_id}", "get"),
    ("/api/v1/config/modules/{module}/revert-plan", "post"),
    ("/api/v1/config/engine", "get"),
    ("/api/v1/config/plugin-profiles/{profile_id}/history", "get"),
    ("/api/v1/config/plugin-profiles/{profile_id}/revert", "post"),
    ("/api/v1/config/runtime", "get"),
    ("/api/v1/runtime/snapshot", "get"),
    ("/api/v1/config/nodes/{role}", "get"),
    ("/api/v1/config/apply-plan", "post"),
    ("/api/v1/config/apply", "post"),
    ("/api/v1/config/operations/{operation_id}", "get"),
    ("/api/v1/plugin-packages", "get"),
    ("/api/v1/plugin-packages/install", "post"),
    ("/api/v1/plugin-packages/{package_id}/{version}/enabled", "put"),
    ("/api/v1/plugin-packages/{package_id}/{version}", "delete"),
    ("/api/v1/plugin-packages/profile-version-proposals", "post"),
    ("/api/v1/plugin-packages/version-profiles", "post"),
    ("/api/v1/market/catalog", "get"),
    ("/api/v1/market/install", "post"),
}


def _operations(spec) -> set:
    ops = set()
    for path, methods in spec["paths"].items():
        for method in methods:
            if method in {"get", "post", "put", "patch", "delete"}:
                ops.add((path, method))
    return ops


class TestOperationSurface:
    def test_healthz_returns_200(self, api_client):
        resp = api_client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_exact_operation_set(self, spec):
        assert _operations(spec) == EXPECTED_OPERATIONS

    def test_api_version_prefix(self, spec):
        api_paths = [p for p in spec["paths"] if p.startswith("/api/")]
        assert api_paths and all(p.startswith("/api/v1/") for p in api_paths)

    @pytest.mark.parametrize(
        "path",
        [
            "/api/v1/acquisition/connect",
            "/api/v1/acquisition/disconnect",
            "/api/v1/acquisition/stream/start",
            "/api/v1/acquisition/stream/stop",
        ],
    )
    def test_acquisition_commands_return_only_after_execution_confirmation(self, spec, path):
        responses = spec["paths"][path]["post"]["responses"]
        assert "200" in responses
        assert "202" not in responses
        assert "504" in responses

    def test_read_only_endpoint_does_not_advertise_command_timeout(self, spec):
        responses = spec["paths"]["/api/v1/acquisition/status"]["get"]["responses"]
        assert "504" not in responses


# ---------------------------------------------------------------------------
# Response DTO freeze — field names + required-ness.
# ---------------------------------------------------------------------------

def _schema(spec, name):
    schemas = spec["components"]["schemas"]
    assert name in schemas, f"missing component schema: {name}"
    return schemas[name]


class TestResponseDtos:
    def test_server_logs_contract(self, spec):
        schema = _schema(spec, "ServerLogsResponse")
        assert set(schema["properties"]) == {"filename", "lines", "truncated"}
        assert set(schema["required"]) == {"filename", "lines", "truncated"}
        operation = spec["paths"]["/api/v1/server/logs"]["get"]
        assert not operation.get("parameters")
        assert "503" in operation["responses"]

    def test_desktop_handshake_contract(self, spec):
        props = _schema(spec, "ServerInfoResponse")["properties"]
        assert set(props) == {
            "app_version", "desktop_api_version", "instance_id", "auth_enabled",
        }
        assert props["desktop_api_version"]["const"] == 1

    def test_engine_configuration_and_node_identity_contract(self, spec):
        assert "ModulesResponse" not in spec["components"]["schemas"]
        assert set(_schema(spec, "EngineSettingsResponse")["properties"]) == {"revision", "settings"}
        scopes = _schema(spec, "RuntimePlanRequest")["properties"]["module"]["enum"]
        assert set(scopes) == {"acquisition", "processing", "stimulation", "actuation", "engine"}
        node = _schema(spec, "NodeConfigurationResponse")["properties"]
        assert set(node) == {"format_version", "role", "module_revisions", "engine_revision",
                             "generation", "operation_id", "settings", "bindings",
                             "expected_content_sha256"}
        assert node["format_version"]["const"] == 1

    def test_host_configuration_has_no_application_profile_contract(self, spec):
        assert not any(path.startswith("/api/v1/config/profiles") for path in spec["paths"])
        assert set(_schema(spec, "ConfigResponse")["properties"]) == {"entries", "revision"}
        assert set(_schema(spec, "ConfigEntry")["properties"]) == {
            "key", "value", "type", "requires", "description", "active_value", "restart_required",
        }
        request = _schema(spec, "PatchConfigRequest")
        assert set(request["properties"]) == {"updates", "expected_revision"}
        assert set(request["required"]) == {"updates", "expected_revision"}
        assert request["properties"]["expected_revision"]["pattern"] == "^[0-9a-f]{64}$"
        assert request["additionalProperties"] is False
        assert set(_schema(spec, "PatchConfigResponse")["properties"]) == {
            "saved", "server_restart_required", "revision",
        }




    def test_trial_response_fields(self, spec):
        from omnibci.domain.classification import MAX_SAFE_TARGET_ID

        props = _schema(spec, "TrialResponse")["properties"]
        assert set(props) == {
            "generation", "trial_number", "target_id", "event_id", "confidence", "forced", "produced_at",
            "processing_revision", "acquisition_revision",
        }
        assert props["target_id"]["minimum"] == 0 and props["target_id"]["maximum"] == MAX_SAFE_TARGET_ID
        assert props["event_id"]["minimum"] == 1 and props["event_id"]["maximum"] == MAX_SAFE_TARGET_ID

        epoch_schema = _schema(spec, "EpochSummary")
        assert "event_id" in epoch_schema["required"]
        epoch_props = epoch_schema["properties"]
        assert "decoder_abstained" in epoch_props["reason"]["enum"]
        assert "detail" in epoch_props and "error" in epoch_props
        detail_string = next(item for item in epoch_props["detail"]["anyOf"] if item.get("type") == "string")
        assert detail_string["maxLength"] == 256
        epoch_result = _schema(spec, "EpochResult")["properties"]
        assert epoch_result["target_id"]["minimum"] == 0 and epoch_result["target_id"]["maximum"] == MAX_SAFE_TARGET_ID

        req_props = _schema(spec, "DecoderChannelRequirementsResponse")["properties"]
        rate_schema = next(item for item in req_props["min_sample_rate"]["anyOf"] if item.get("type") == "number")
        assert rate_schema["exclusiveMinimum"] == 0

        from omnibci.application.plugin_management.identity import (
            IDENTIFIER_PATTERN, PACKAGE_ID_PATTERN, VERSION_PATTERN,
        )
        selection = _schema(spec, "PluginSelectionResponse")["properties"]
        assert selection["package_id"]["pattern"] == PACKAGE_ID_PATTERN
        assert selection["contribution_id"]["pattern"] == IDENTIFIER_PATTERN
        assert selection["version"]["pattern"] == VERSION_PATTERN
        assert selection["version"]["maxLength"] == 128

        market_req = _schema(spec, "InstallMarketPackageRequest")["properties"]
        assert market_req["package_id"]["pattern"] == PACKAGE_ID_PATTERN
        assert market_req["version"]["pattern"] == VERSION_PATTERN
        version_req = _schema(spec, "ProfileVersionRequest")["properties"]
        assert version_req["target_version"]["pattern"] == VERSION_PATTERN

        assert "domain" not in _schema(spec, "PackageVersionResponse")["properties"]
        assert "domain" not in _schema(spec, "MarketPackageResponse")["properties"]

    def test_runtime_configuration_uses_scoped_operations_and_recovery(self, spec):
        schema = _schema(spec, "RuntimeConfigurationResponse")
        assert set(schema["properties"]) == {
            "running", "recovery", "accepted", "applied", "generation", "operations", "errors",
            "stimulation_state", "stimulation_session", "actuation_state", "actuation_session",
        }
        assert {"operations", "recovery"} <= set(schema["required"])
        operation = _schema(spec, "RuntimeOperationResponse")
        assert {"module", "affected_modules", "operation_id"} <= set(operation["required"])
        assert "/api/v1/stimulation/prepare" in spec["paths"]
        assert "/api/v1/actuation/prepare" in spec["paths"]
        assert "/api/v1/engine/modules/{module}/prepare" not in spec["paths"]
        snapshot = _schema(spec, "RuntimeSnapshotResponse")
        assert set(snapshot["properties"]) == {
            "instance_id", "revision", "engine", "acquisition", "stimulation", "actuation", "runtime", "signal",
        }
        assert {"instance_id", "revision", "engine", "acquisition", "stimulation", "actuation"} <= set(snapshot["required"])

    def test_engine_status_fields(self, spec):
        props = _schema(spec, "EngineStatusResponse")["properties"]
        assert set(props) == {"running", "acquisition_alive", "processor_alive",
                              "stimulation_connected", "actuation_connected"}
        actuation = _schema(spec, "ActuationStatusResponse")["properties"]
        assert set(actuation) == {
            "active", "process_alive", "connected", "engine_linked", "engine_connected",
            "effector", "last_fault", "last_state",
        }
        assert actuation["engine_connected"]["deprecated"] is True
        fault = _schema(spec, "ActuationFaultResponse")["properties"]
        assert set(fault) == {
            "code", "source", "command_id", "target_id", "message", "quarantined", "session", "received_at",
        }

    def test_acquisition_status_fields(self, spec):
        props = _schema(spec, "AcquisitionStatusResponse")["properties"]
        assert set(props) == {
            "connected", "streaming", "source", "sample_rate", "channel_count",
            "metadata_available", "metadata_provenance",
            "connection_id",
        }

    def test_acquisition_metadata_exposes_raw_fields_and_normalized_descriptor(self, spec):
        props = _schema(spec, "AcquisitionMetadataResponse")["properties"]
        assert set(props) == {"source_id", "connection_id", "metadata", "descriptor", "comparison"}
        assert props["metadata"]["type"] == "string"
        comparison = _schema(spec, "SourceExpectationsModel")["properties"]
        assert set(comparison) == {"status", "sample_rate", "channel_count"}
        assert set(comparison["status"]["enum"]) == {"unconfirmed", "matched", "mismatched", "unverified"}
        rate_cmp = _schema(spec, "SampleRateComparisonModel")["properties"]
        assert rate_cmp["actual"]["type"] == "number"
        assert {item["type"] for item in rate_cmp["expected"]["anyOf"]} == {"number", "null"}
        count_cmp = _schema(spec, "ChannelCountComparisonModel")["properties"]
        assert count_cmp["actual"]["type"] == "integer"
        assert {item["type"] for item in count_cmp["expected"]["anyOf"]} == {"integer", "null"}
        refresh = spec["paths"]["/api/v1/acquisition/metadata/refresh"]["post"]
        assert all(parameter["name"] != "profile_id" for parameter in refresh.get("parameters", []))

    def test_processing_contract_has_only_mapping_and_type_declarations(self, spec):
        props = _schema(spec, "ProcessingInputModel")["properties"]
        assert set(props) == {"schema_version", "outputs"}
        assert props["schema_version"]["const"] == 2
        props = _schema(spec, "ChannelBindingModel")["properties"]
        assert set(props) == {"source_channel_id", "source_channel_index", "name", "signal_type"}
        props = _schema(spec, "SignalSetupResponse")["properties"]
        assert "acquisition_descriptor" in props
        assert not {"setup", "legacy_setup", "accepted_setup", "active_setup", "source_metadata"} & props.keys()
        props = _schema(spec, "ChannelDescriptorModel")["properties"]
        assert set(props) == {"channel_id", "index", "name", "signal_type", "unit", "name_provenance"}


# ---------------------------------------------------------------------------
# Unified error envelope is published.
# ---------------------------------------------------------------------------

class TestErrorContract:
    def test_error_response_schema_present(self, spec):
        props = _schema(spec, "ErrorResponse")["properties"]
        assert {"success", "code", "message", "detail"} <= set(props)

    def test_error_code_enum_values(self, spec):
        # ErrorCode is referenced by ErrorResponse.code; its enum must be stable.
        code = _schema(spec, "ErrorCode")
        assert set(code["enum"]) == {
            # generic
            "BAD_REQUEST", "UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND", "CONFLICT",
            "VALIDATION_ERROR", "SERVICE_UNAVAILABLE", "GATEWAY_TIMEOUT",
            "INTERNAL_ERROR", "ERROR",
            # domain-specific
            "ENGINE_NOT_READY",
            "COMMAND_REJECTED", "COMMAND_EXECUTION_FAILED", "COMMAND_TIMEOUT",
            "PEER_DELIVERY_FAILED",
            # Host configuration and Plugin Profiles.
            "CONFIG_KEY_NOT_ALLOWED", "CONFIG_PROFILE_NOT_FOUND",
        }

    def test_endpoints_document_error_responses(self, spec):
        # A representative endpoint advertises the unified error envelope.
        responses = spec["paths"]["/api/v1/acquisition/stream/start"]["post"]["responses"]
        assert "503" in responses


class TestWebSocketContract:
    def test_exported_spec_includes_ws_message_schemas_and_matches_committed_file(self):
        import json
        from pathlib import Path
        from scripts.export_openapi import build_spec

        exported = build_spec()
        schemas = exported["components"]["schemas"]
        assert "WsMessage" in schemas
        refs = {entry["$ref"] for entry in schemas["WsMessage"]["anyOf"]}
        expected_members = {
            "RuntimeStateChangedMessage",
            "TrialCompletedMessage",
            "StimulationAckMessage",
            "ActuationFaultMessage",
            "ActuationStateMessage",
            "PingMessage",
        }
        assert refs == {f"#/components/schemas/{name}" for name in expected_members}
        for name in expected_members:
            member = schemas[name]
            assert "event" in member["required"]
            assert isinstance(member["properties"]["event"]["const"], str)

        committed = json.loads(
            (Path(__file__).resolve().parents[2] / "docs" / "openapi.json").read_text(encoding="utf-8")
        )
        assert committed == exported
