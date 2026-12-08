"""One processing owner prepares, replaces and releases decoder resources."""
from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omnibci.application.events import CommandFailureKind, CommandRequest
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessor, SignalProcessorCommand
from omnibci.infrastructure.signal_processing.pipeline_configuration import ConfiguredPipeline
from omnibci.infrastructure.signal_processing import configuration_transactions


class Decoder:
    def __init__(self, name, calls, *, fail_setup=False, fail_close=False):
        self.name, self.calls = name, calls
        self.fail_setup, self.fail_close = fail_setup, fail_close

    def setup(self):
        self.calls.append((self.name, "setup"))
        if self.fail_setup:
            raise ValueError("model setup failed")

    def begin_epoch(self):
        self.calls.append((self.name, "begin"))

    def teardown(self):
        self.calls.append((self.name, "close"))
        if self.fail_close:
            raise RuntimeError("model cleanup failed")


def prepared(monkeypatch, *, active=True, fail_setup=False, fail_close=False):
    calls, events = [], []
    old = Decoder("old", calls)
    new = Decoder("new", calls, fail_setup=fail_setup, fail_close=fail_close)
    snapshot = {"CONFIG.generation": "run", "CONFIG.engine_revision": "engine",
                "CONFIG.module_revisions": {"processing": "old", "acquisition": "source"}}
    owner = SignalProcessor(None, old, Queue(), MagicMock(), SimpleNamespace(put_event=events.append),
                            sample_rate=250, settings_snapshot=snapshot)
    candidate = ConfiguredPipeline(new, (), {**snapshot, "CONFIG.module_revisions": {"processing": "new", "acquisition": "source"}})
    monkeypatch.setattr(configuration_transactions, "build_pipeline_update", lambda *args, **kwargs: candidate)
    if active:
        owner.current_epoch = object()
    request = CommandRequest("stage", {"generation": "run", "engine_revision": "engine", "expected_revision": "old",
                                       "boundary": "trial", "settings_snapshot": candidate.settings_snapshot})
    return owner, old, new, calls, events, request


def test_staging_prepares_once_without_replacing_active_epoch(monkeypatch):
    owner, old, new, calls, events, request = prepared(monkeypatch)
    owner._stage_configuration(request)
    owner._stage_configuration(request)
    assert owner._decoder is old and not events
    assert calls == [("old", "setup"), ("new", "setup")]
    owner.transition_to_awaiting()
    assert owner._decoder is new and owner.processing_revision == "new"
    assert calls[-1] == ("old", "close") and events[-1].data.ok


def test_candidate_setup_failure_cleans_partial_resources_and_keeps_active_model(monkeypatch):
    owner, old, _, calls, events, request = prepared(monkeypatch, fail_setup=True)
    owner._stage_configuration(request)
    assert owner._decoder is old and owner.processing_revision == "old"
    assert owner._configuration_transactions.pending is None
    assert calls == [("old", "setup"), ("new", "setup"), ("new", "close")]
    assert not events[-1].data.ok
    owner._stage_configuration(request)
    assert calls.count(("new", "setup")) == 1


def test_cancellation_releases_candidate_and_preserves_old_model(monkeypatch):
    owner, old, _, calls, events, request = prepared(monkeypatch)
    owner._stage_configuration(request)
    cancel = CommandRequest("cancel", {"command_id": "stage", "generation": "run", "engine_revision": "engine"})
    owner._cancel_configuration(cancel)
    owner._cancel_configuration(cancel)
    assert owner._decoder is old and owner.processing_revision == "old"
    assert calls.count(("new", "close")) == 1 and ("old", "close") not in calls
    assert events[-1].data.ok


def test_input_reset_cancels_candidate_before_transition_and_releases_old_binding(monkeypatch):
    owner, _, _, calls, events, request = prepared(monkeypatch)
    owner._stage_configuration(request)
    owner._reset_input(CommandRequest("reset", {"generation": "run", "engine_revision": "engine", "expected_revision": "old"}))
    assert owner.processing_revision == "old" and owner._decoder is None and owner.detector is None
    assert calls.count(("new", "close")) == calls.count(("old", "close")) == 1
    assert all(not event.data.ok for event in events if event.data.command_id == "stage")
    assert events[-1].data.ok


@pytest.mark.asyncio
async def test_stop_releases_candidate_and_active_model_once(monkeypatch):
    owner, _, _, calls, _, request = prepared(monkeypatch)
    owner._stage_configuration(request)
    owner._execute((SignalProcessorCommand.should_stop, None))
    await owner.serve()
    assert calls.count(("old", "close")) == calls.count(("new", "close")) == 1


def test_failed_candidate_cleanup_does_not_report_success_or_allow_another_model(monkeypatch):
    owner, _, _, calls, events, request = prepared(monkeypatch, fail_close=True)
    owner._stage_configuration(request)
    owner._cancel_configuration(CommandRequest("cancel", {"command_id": "stage", "generation": "run", "engine_revision": "engine"}))
    assert not events[-1].data.ok
    owner._stage_configuration(CommandRequest("another", request.payload))
    assert calls.count(("new", "setup")) == 1
    assert not events[-1].data.ok


def test_constructor_setup_failure_releases_partial_model():
    calls = []
    decoder = Decoder("initial", calls, fail_setup=True)
    with pytest.raises(ValueError, match="model setup failed"):
        SignalProcessor(None, decoder, Queue(), MagicMock(), MagicMock())
    assert calls == [("initial", "setup"), ("initial", "close")]


def test_replacement_cleanup_failure_rejects_candidate_and_stops_processing(monkeypatch):
    owner, old, _, calls, events, request = prepared(monkeypatch, active=False)
    old.fail_close = True
    owner._stage_configuration(request)
    assert owner._decoder is old and owner.processing_revision == "old"
    assert owner._should_stop and owner._configuration_transactions.pending is None
    assert calls == [("old", "setup"), ("new", "setup"), ("old", "close"), ("new", "close")]
    assert not events[-1].data.ok
    assert events[-1].data.error_code == "PROCESSING_CLEANUP_FAILED"
    assert events[-1].data.failure_kind is CommandFailureKind.EXECUTION_FAILED


@pytest.mark.asyncio
async def test_exception_exit_cleans_pending_and_active_models(monkeypatch):
    owner, _, _, calls, _, request = prepared(monkeypatch)
    owner._stage_configuration(request)
    async def fail():
        raise ValueError("processing failed")
    owner._current_state = SimpleNamespace(run=fail)
    with pytest.raises(ValueError, match="processing failed"):
        await owner.serve()
    assert calls.count(("old", "close")) == calls.count(("new", "close")) == 1


@pytest.mark.asyncio
async def test_failed_teardown_is_not_retried_and_other_resources_still_close(monkeypatch):
    owner, _, _, calls, events, request = prepared(monkeypatch, fail_close=True)
    owner._stage_configuration(request)
    owner._execute((SignalProcessorCommand.should_stop, CommandRequest("stop")))
    assert not events[-1].data.ok
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await owner.serve()
    assert calls.count(("old", "close")) == calls.count(("new", "close")) == 1


def test_failed_setup_and_cleanup_prevents_new_binding_and_successful_reset(monkeypatch):
    owner, _, _, calls, events, request = prepared(monkeypatch, fail_setup=True, fail_close=True)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        owner._stage_configuration(request)
    assert not events[-1].data.ok and owner._should_stop
    owner._reset_input(CommandRequest("reset", {"generation": "run", "engine_revision": "engine", "expected_revision": "old"}))
    assert not events[-1].data.ok
    owner._stage_configuration(CommandRequest("another", request.payload))
    assert calls.count(("new", "setup")) == 1 and not events[-1].data.ok


class FilterStage:
    def __init__(self, name, calls, *, fail_setup=False, fail_close=False):
        self.name, self.calls = name, calls
        self.fail_setup, self.fail_close = fail_setup, fail_close

    def setup(self):
        self.calls.append((self.name, "setup"))
        if self.fail_setup:
            raise ValueError(f"{self.name} setup failed")

    def apply(self, data, info):
        return data

    def teardown(self):
        self.calls.append((self.name, "close"))
        if self.fail_close:
            raise RuntimeError(f"{self.name} cleanup failed")


@pytest.mark.asyncio
async def test_filter_and_decoder_setup_order_and_reverse_teardown_on_stop():
    calls = []
    f1 = FilterStage("f1", calls)
    f2 = FilterStage("f2", calls)
    dec = Decoder("dec", calls)
    owner = SignalProcessor(None, dec, Queue(), MagicMock(), MagicMock(), sample_rate=250, filters=[f1, f2])
    assert calls == [("f1", "setup"), ("f2", "setup"), ("dec", "setup")]
    owner._execute((SignalProcessorCommand.should_stop, None))
    await owner.serve()
    assert calls == [
        ("f1", "setup"), ("f2", "setup"), ("dec", "setup"),
        ("dec", "close"), ("f2", "close"), ("f1", "close"),
    ]


def test_filter_and_decoder_partial_setup_failure_tears_down_entered_in_reverse():
    calls = []
    f1 = FilterStage("f1", calls)
    f2 = FilterStage("f2", calls, fail_setup=True)
    dec = Decoder("dec", calls)
    with pytest.raises(ValueError, match="f2 setup failed"):
        SignalProcessor(None, dec, Queue(), MagicMock(), MagicMock(), sample_rate=250, filters=[f1, f2])
    assert calls == [("f1", "setup"), ("f2", "setup"), ("f2", "close"), ("f1", "close")]


def test_filter_and_decoder_replacement_prepares_new_then_tears_down_old_in_reverse(monkeypatch):
    calls, events = [], []
    old_f1 = FilterStage("old_f1", calls)
    old_f2 = FilterStage("old_f2", calls)
    old_dec = Decoder("old_dec", calls)
    new_f1 = FilterStage("new_f1", calls)
    new_dec = Decoder("new_dec", calls)
    snapshot = {"CONFIG.generation": "run", "CONFIG.engine_revision": "engine",
                "CONFIG.module_revisions": {"processing": "old", "acquisition": "source"}}
    owner = SignalProcessor(None, old_dec, Queue(), MagicMock(), SimpleNamespace(put_event=events.append),
                            sample_rate=250, filters=[old_f1, old_f2], settings_snapshot=snapshot)
    candidate = ConfiguredPipeline(new_dec, (new_f1,),
                                   {**snapshot, "CONFIG.module_revisions": {"processing": "new", "acquisition": "source"}})
    monkeypatch.setattr(configuration_transactions, "build_pipeline_update", lambda *args, **kwargs: candidate)
    owner._stage_configuration(CommandRequest("stage", {
        "generation": "run", "engine_revision": "engine", "expected_revision": "old",
        "boundary": "trial", "settings_snapshot": candidate.settings_snapshot,
    }))
    assert calls == [
        ("old_f1", "setup"), ("old_f2", "setup"), ("old_dec", "setup"),
        ("new_f1", "setup"), ("new_dec", "setup"),
        ("old_dec", "close"), ("old_f2", "close"), ("old_f1", "close"),
    ]
    assert events[-1].data.ok
    owner._close_pipelines()
    assert calls[-2:] == [("new_dec", "close"), ("new_f1", "close")]


@pytest.mark.parametrize("mode", ["stop", "replacement"])
def test_multi_stage_cleanup_failures_preserve_all_stage_diagnostics(monkeypatch, mode):
    calls, events = [], []

    class NamedFailFilter(FilterStage):
        def __init__(self, name, error_message=None):
            super().__init__(name, calls, fail_close=error_message is not None)
            self._error_message = error_message

        def teardown(self):
            self.calls.append((self.name, "close"))
            if self._error_message is not None:
                raise RuntimeError(self._error_message)

    class NamedFailDecoder(Decoder):
        def __init__(self, name, error_message=None):
            super().__init__(name, calls, fail_close=error_message is not None)
            self._error_message = error_message

        def teardown(self):
            self.calls.append((self.name, "close"))
            if self._error_message is not None:
                raise RuntimeError(self._error_message)

    f0 = NamedFailFilter("f0")
    f1 = NamedFailFilter("f1", "filter release failed")
    dec = NamedFailDecoder("dec", "decoder release failed")
    snapshot = {"CONFIG.generation": "run", "CONFIG.engine_revision": "engine",
                "CONFIG.module_revisions": {"processing": "old", "acquisition": "source"}}
    owner = SignalProcessor(None, dec, Queue(), MagicMock(), SimpleNamespace(put_event=events.append),
                            sample_rate=250, filters=[f0, f1], settings_snapshot=snapshot)

    if mode == "stop":
        owner._execute((SignalProcessorCommand.should_stop, CommandRequest("stop")))
        assert calls == [
            ("f0", "setup"), ("f1", "setup"), ("dec", "setup"),
            ("dec", "close"), ("f1", "close"), ("f0", "close"),
        ]
    else:
        new_dec = NamedFailDecoder("new_dec")
        candidate = ConfiguredPipeline(new_dec, (), {**snapshot, "CONFIG.module_revisions": {"processing": "new", "acquisition": "source"}})
        monkeypatch.setattr(configuration_transactions, "build_pipeline_update", lambda *args, **kwargs: candidate)
        owner._stage_configuration(CommandRequest("stage", {
            "generation": "run", "engine_revision": "engine", "expected_revision": "old",
            "boundary": "trial", "settings_snapshot": candidate.settings_snapshot,
        }))
        assert calls == [
            ("f0", "setup"), ("f1", "setup"), ("dec", "setup"),
            ("new_dec", "setup"),
            ("dec", "close"), ("f1", "close"), ("f0", "close"),
            ("new_dec", "close"),
        ]

    result = events[-1].data
    assert not result.ok
    assert result.error_code == "PROCESSING_CLEANUP_FAILED"
    assert "decoder: decoder release failed" in result.message
    assert "filter[1]: filter release failed" in result.message
    assert owner._should_stop
    with pytest.raises(RuntimeError, match="decoder: decoder release failed"):
        owner._require_healthy_binding()
