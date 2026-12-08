"""Simulated CURRY TCP data reaches the real CCA pipeline without a session."""
from tests.plugin_configuration_helpers import builtin_selection

import asyncio
import json
from queue import Queue
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from tests.processing_helpers import make_processor
from omnibci.application.events import CommandRequest, ProcessingInputStart, SignalPreparationReceipt
from omnibci.application.configuration.models import ProfileBinding
from omnibci.domain.channel_mapping import ChannelBinding, ProcessingInput, compile_processing_plan
from omnibci.domain.ports.acquisition import SignalSource
from omnibci.domain.signal import SignalChunk
from omnibci.application.source_metadata import descriptor_layout, source_fingerprint
from omnibci.infrastructure.acquisition.acquisition import AcquisitionCommand, AcquisitionRuntime
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.shared.events import EventType


_HEADER = struct.Struct(">4sHHIII")


def _packet(code, request, body, *, start_sample=0):
    return _HEADER.pack(b"DATA", code, request, start_sample, len(body), 0) + body


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("trigger_high_bits", [0, 0xFF00])
async def test_simulated_curry_decodes_selected_eeg_without_lifecycle_commands(monkeypatch, trigger_high_bits):
    sample_rate = 500
    labels = ("Fz", "O1", "Oz", "O2", "VEOG", "Trigger")
    times = np.arange(700) / sample_rate
    raw = np.asarray([
        20 * np.sin(2 * np.pi * 14 * times),
        15 * np.sin(2 * np.pi * 8 * times),
        18 * np.sin(2 * np.pi * 8 * times + 0.3),
        12 * np.sin(2 * np.pi * 8 * times + 0.6),
        np.linspace(-100, 100, len(times)),
        np.zeros(len(times)),
    ], dtype="<f4")
    raw[-1, 25:30] = 1
    blocks = np.split(raw, [27, 300], axis=1)
    expected = raw.copy()
    expected[-1, 26:30] = 0
    normalized_blocks = np.split(expected, [27, 300], axis=1)
    requests = []
    server_done = asyncio.get_running_loop().create_future()

    async def handle_client(reader, writer):
        try:
            while True:
                identifier, code, request, _, body_size, _ = _HEADER.unpack(
                    await reader.readexactly(_HEADER.size))
                assert (identifier, code, body_size) == (b"CTRL", 2, 0)
                requests.append(request)
                if request == 1:
                    writer.write(_packet(1, 1, struct.pack("<i", 803)))
                elif request == 6:
                    writer.write(_packet(1, 2, struct.pack("<IiiiII", 24, len(labels), sample_rate, 4, 0, 0)))
                elif request == 3:
                    records = []
                    for index, label in enumerate(labels):
                        record = bytearray(144)
                        struct.pack_into("<i", record, 0, index)
                        encoded = label.encode("utf-16-le")
                        record[4:4 + len(encoded)] = encoded
                        records.append(record)
                    writer.write(_packet(1, 4, b"".join(records)))
                elif request == 8:
                    start_sample = 1000
                    for block in blocks:
                        wire_block = block.copy()
                        wire_block[-1] += trigger_high_bits
                        writer.write(_packet(2, 1, wire_block.T.tobytes(), start_sample=start_sample))
                        start_sample += block.shape[1]
                elif request == 9:
                    break
                else:
                    raise AssertionError(f"Unexpected simulated CURRY request: {request}")
                await writer.drain()
        except BaseException as exc:
            server_done.set_exception(exc)
        else:
            server_done.set_result(None)
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    parameters = {"DATA_PROVIDER_IP": "127.0.0.1", "DATA_PROVIDER_PORT": server.sockets[0].getsockname()[1],
                  "channel_labels": [f"Saved row {index}" for index in range(len(labels))]}
    catalog = PluginCatalog()
    inputs = ProcessingInput(outputs=(
        ChannelBinding("O2", "channel-3", "eeg"),
        ChannelBinding("O1", "channel-1", "eeg"),
        ChannelBinding("Oz", "channel-2", "eeg"),
    ))
    snapshot = {
        "CONFIG.module_revisions": {"acquisition": "curry-revision", "processing": "curry-revision", "stimulation": "curry-revision", "actuation": "curry-revision"}, "CONFIG.engine_revision": "engine",
        "ACQUISITION.signal_source": "neuroscan_curry8_reader",
        "PLUGINS.bindings": [
            ProfileBinding("acquisition.source", "acquisition", None,
                           builtin_selection("acquisition", "neuroscan_curry8_reader"),
                           parameters).to_dict(),
            ProfileBinding("processing.decoder", "decoder", None,
                           builtin_selection("decoder", "THUBCI_SSVEP_classic40CCA"),
                           {"window_duration": 1.0, "offset_time": 0}, processing_input=inputs).to_dict(),
            ProfileBinding("processing.epoch_detector", "epoch_detector", None,
                           builtin_selection("epoch_detector", "DEFAULT_EPOCH_DETECTOR"),
                           {}).to_dict(),
        ],
    }
    from tests.plugin_configuration_helpers import prepared_snapshot
    snapshot = prepared_snapshot(snapshot)
    source = load_configured_plugin(snapshot, "acquisition.source", "acquisition", SignalSource)
    events = []
    bus = SimpleNamespace(put_event=events.append)
    data = DataManager(Queue())
    received = []
    put_data = data.put_data

    def capture(chunk):
        if isinstance(chunk, SignalChunk):
            received.append(chunk)
        return put_data(chunk)

    monkeypatch.setattr(data, "put_data", capture)
    acquisition = AcquisitionRuntime(
        source, Queue(), data, bus, source_id="neuroscan_curry8_reader",
        generation="curry-generation", acquisition_revision="curry-revision", engine_revision="engine",
    )
    processor = make_processor(
        None, None, Queue(), data, bus,
        generation="curry-generation", processing_revision="curry-revision", acquisition_revision="curry-revision", engine_revision="engine", settings_snapshot=snapshot,
    )

    def result(command_id):
        value = next(event.data for event in reversed(events)
                     if event.type is EventType.CommandResult and event.data.command_id == command_id)
        assert value.ok, value.message
        return value.data

    async def acquisition_command(command, command_id, payload=None):
        await acquisition.execute((command, CommandRequest(command_id, payload)))
        return result(command_id)

    def processing_command(command, command_id, payload):
        processor._execute((command, CommandRequest(command_id, payload)))
        return result(command_id)

    try:
        await acquisition_command(AcquisitionCommand.connect, "connect")
        metadata = await acquisition_command(AcquisitionCommand.get_metadata, "metadata")
        descriptor = descriptor_layout(metadata["descriptor"])
        assert descriptor.sample_rate == sample_rate
        assert descriptor.signal_channel_count == len(labels) - 1
        assert [channel.name for channel in descriptor.channels] == list(labels[:-1])
        assert all(channel.signal_type == "unknown" for channel in descriptor.channels)
        assert json.loads(metadata["metadata"])["channel_labels"] == list(labels)
        assert "channel_types" not in json.loads(metadata["metadata"])
        plan = compile_processing_plan(descriptor, inputs, acquisition_revision="curry-revision")
        receipt = {
            "generation": "curry-generation", "acquisition_revision": "curry-revision", "processing_revision": "curry-revision", "engine_revision": "engine",
            "connection_id": metadata["connection_id"],
            "source_fingerprint": source_fingerprint(metadata["descriptor"]), "plan_fingerprint": plan.fingerprint, "input_id": "test-input",
        }
        processing_command(SignalProcessorCommand.prepare_signal, "prepare", {
            "plan": plan.to_dict(), "receipt": receipt,
        })
        processor._on_input_start(ProcessingInputStart("attach", SignalPreparationReceipt.from_value(receipt), -1))
        await acquisition_command(AcquisitionCommand.start_stream, "stream")
        async with asyncio.timeout(5):
            while processor._last_sequence < len(blocks) - 1:
                await processor._current_state.run()

        trials = [event.data for event in events if event.type is EventType.TrialCompleted]
        assert len(trials) == 1
        assert trials[0].generation == "curry-generation"
        assert trials[0].trial_number == 1
        assert trials[0].classification.target_id == 1
        assert trials[0].classification.event_id == 1
        assert processor._epoch_number == 1
        epochs = [event.data for event in events if event.type is EventType.EpochProcessed]
        assert len(epochs) == 1
        assert epochs[0].status == "decoded"
        assert epochs[0].reason == "prediction"
        assert processor._signal_plan.source_indices == (3, 1, 2)
        assert [channel.signal_type for channel in processor._signal_plan.output_channels] == ["eeg"] * 3

        await acquisition.execute((AcquisitionCommand.stop_and_drain, CommandRequest("stop")))
        await processor._current_state.run()
        result("stop")
        assert [chunk.sequence_id for chunk in received] == list(range(len(blocks)))
        for chunk, expected in zip(received, normalized_blocks, strict=True):
            np.testing.assert_array_equal(chunk.samples, expected[:-1])
            np.testing.assert_array_equal(chunk.events, expected[-1].astype(np.int64))
            assert chunk.samples.dtype == expected.dtype
            assert chunk.events.dtype == np.int64
        assert data.empty()
        await asyncio.wait_for(server_done, timeout=2)
        assert requests == [1, 6, 3, 8, 9]
    finally:
        await acquisition.shutdown()
        server.close()
        await server.wait_closed()
