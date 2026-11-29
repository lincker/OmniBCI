"""Plugin store lifecycle: zero persistent runtime state files and in-process serialization."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from omnibci.application.configuration.errors import PluginProfileValidationError
from omnibci.application.plugin_management.packages import PluginPackageConflictError
from omnibci.application.plugin_management.schema import PluginSchemaError
from omnibci.bootstrap import build_container
from tests.infrastructure.test_package_store import package_archive


_FORBIDDEN_RUNTIME_FILES = (
    ".controller.active",
    ".stimulation.active",
    ".actuation.active",
    ".controller.lock",
    ".stimulation.lock",
    ".actuation.lock",
    "controller.json",
)


@pytest.fixture
def isolated_plugin_store(tmp_path, monkeypatch):
    config_root = tmp_path / "configuration"
    plugin_root = tmp_path / "plugins"
    config_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_root))
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_root))
    return config_root, plugin_root


def _assert_no_runtime_state_files(plugin_root) -> None:
    state_dir = plugin_root / "state"
    for name in _FORBIDDEN_RUNTIME_FILES:
        assert not (state_dir / name).exists(), f"Unexpected runtime state file: {name}"


@pytest.mark.asyncio
async def test_container_package_lifecycle_creates_no_runtime_state_files(
    tmp_path, isolated_plugin_store
):
    _, plugin_root = isolated_plugin_store
    archive = package_archive(tmp_path)

    container = await build_container()
    try:
        packages = container.plugin_package_service
        _assert_no_runtime_state_files(plugin_root)
        installed = packages.install(archive).package
        _assert_no_runtime_state_files(plugin_root)
        packages.set_enabled(installed.package_id, installed.version, True)
        _assert_no_runtime_state_files(plugin_root)
        packages.set_enabled(installed.package_id, installed.version, False)
        _assert_no_runtime_state_files(plugin_root)
        packages.remove(installed.package_id, installed.version)
        _assert_no_runtime_state_files(plugin_root)
    finally:
        await container.engine_service.shutdown()
    _assert_no_runtime_state_files(plugin_root)


@pytest.mark.asyncio
async def test_legacy_runtime_state_markers_do_not_block_startup_or_mutations(
    tmp_path, isolated_plugin_store
):
    _, plugin_root = isolated_plugin_store
    state_dir = plugin_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    for name in (".controller.active", ".stimulation.active", ".actuation.active"):
        (state_dir / name).write_text("stale legacy marker\n", encoding="utf-8")
    (state_dir / "controller.json").write_text(
        json.dumps({"configuration_root": str(tmp_path / "other-config")}),
        encoding="utf-8",
    )

    archive = package_archive(tmp_path)
    container = await build_container()
    try:
        packages = container.plugin_package_service
        installed = packages.install(archive).package
        packages.set_enabled(installed.package_id, installed.version, True)
        packages.set_enabled(installed.package_id, installed.version, False)
        packages.remove(installed.package_id, installed.version)
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_shared_in_process_lock_serializes_profile_creation_and_package_disable(
    tmp_path, isolated_plugin_store
):
    _, plugin_root = isolated_plugin_store
    archive = package_archive(tmp_path)
    container = await build_container()
    try:
        packages = container.plugin_package_service
        profiles = container.configuration_service
        guard = profiles.change_guard()
        assert isinstance(guard, type(threading.RLock()))
        assert container.runtime_configuration.reference_guard() is guard
        assert packages.admission_guard() is guard

        installed = packages.install(archive).package
        packages.set_enabled(installed.package_id, installed.version, True)
        selection = installed.contributions[0].selection

        # Race profile creation against package disable: the shared RLock must
        # guarantee that no saved profile ever points at a disabled package.
        barrier = threading.Barrier(2)

        def create_profile():
            barrier.wait(timeout=5)
            try:
                return ("created", profiles.create("effector", selection, "Raced profile", {}))
            except (PluginProfileValidationError, PluginSchemaError) as exc:
                return ("rejected", exc)

        def disable_package():
            barrier.wait(timeout=5)
            try:
                packages.set_enabled(installed.package_id, installed.version, False)
                return ("disabled", None)
            except PluginPackageConflictError as exc:
                return ("conflict", exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            create_future = pool.submit(create_profile)
            disable_future = pool.submit(disable_package)
            create_outcome, profile_or_err = create_future.result(timeout=5)
            disable_outcome, _ = disable_future.result(timeout=5)

        if create_outcome == "created":
            assert disable_outcome == "conflict"
            assert any(
                item.package_id == installed.package_id and item.enabled
                for item in packages.list()
            )
            profiles.delete(profile_or_err.profile_id, expected_revision=profile_or_err.revision)
            packages.set_enabled(installed.package_id, installed.version, False)
        else:
            assert create_outcome == "rejected"
            assert disable_outcome == "disabled"
            assert profiles.repository.list_profiles() == []

        # Additive install/enable remain unblocked while RuntimeAdmission holds a transition.
        entered, release = threading.Event(), threading.Event()

        def hold_transition():
            with container.engine_service.admission.transition("processing"):
                entered.set()
                assert release.wait(timeout=5)

        with ThreadPoolExecutor(max_workers=1) as pool:
            holder = pool.submit(hold_transition)
            try:
                assert entered.wait(timeout=2)
                packages.install(archive)
                packages.set_enabled(installed.package_id, installed.version, True)
            finally:
                release.set()
            holder.result(timeout=2)

        _assert_no_runtime_state_files(plugin_root)
    finally:
        await container.engine_service.shutdown()


def _hold_controller_roots_in_subprocess(config_dir: str, plugin_dir: str, ready_conn, stop_event) -> None:
    from pathlib import Path
    from omnibci.infrastructure.storage import acquire_controller_locks

    locks = acquire_controller_locks((Path(config_dir), Path(plugin_dir)))
    try:
        ready_conn.send("locked")
        stop_event.wait(timeout=15.0)
    finally:
        locks.close()
        ready_conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "share_config,share_plugins,should_reject",
    [
        (False, True, True),   # share only plugin_root
        (True, False, True),   # share only config_root
        (False, False, False), # both roots distinct
    ],
)
async def test_lifespan_controller_locks_protect_both_config_and_plugin_roots_across_processes(
    tmp_path, monkeypatch, share_config, share_plugins, should_reject
):
    import multiprocessing as mp
    from omnibci.infrastructure.storage import ControllerOwnershipError

    ctx = mp.get_context("spawn")
    config_a = tmp_path / "config-a"
    plugin_a = tmp_path / "plugins-a"
    config_b = config_a if share_config else (tmp_path / "config-b")
    plugin_b = plugin_a if share_plugins else (tmp_path / "plugins-b")

    recv_conn, send_conn = ctx.Pipe(duplex=False)
    stop_event = ctx.Event()
    holder = ctx.Process(
        target=_hold_controller_roots_in_subprocess,
        args=(str(config_a), str(plugin_a), send_conn, stop_event),
    )
    holder.start()
    send_conn.close()
    try:
        assert recv_conn.poll(10.0)
        assert recv_conn.recv() == "locked"

        monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_b))
        monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_b))
        second = await build_container()
        try:
            if should_reject:
                with pytest.raises(ControllerOwnershipError, match="Another OmniBCI server already owns"):
                    second.start()
                assert not (plugin_b / "packages").exists()
            else:
                second.start()
                await second.stop()
        finally:
            await second.engine_service.shutdown()
            await second.stop()
    finally:
        stop_event.set()
        recv_conn.close()
        holder.join(timeout=5.0)
        if holder.is_alive():
            holder.kill()
            holder.join(timeout=2.0)


def _fake_managed_worker_main(stop_event, startup_conn, *, settings_snapshot, controller_roots):
    from pathlib import Path
    import time
    from omnibci.infrastructure.process_lifecycle import run_managed_child

    marker = Path(settings_snapshot["MARKER_FILE"])

    class FakeApp:
        cleanup_confirmed = False

        def __init__(self, *, stop_event=None, startup_reporter=None, settings_snapshot):
            self.stop_event = stop_event
            self.reporter = startup_reporter

        def run(self):
            marker.write_text("held", encoding="utf-8")
            try:
                if self.reporter is not None:
                    self.reporter.ready()
                assert self.stop_event.wait(timeout=15.0)
                marker.write_text("settling", encoding="utf-8")
                deadline = time.monotonic() + 10
                while not marker.with_suffix(".release").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                marker.write_text("released", encoding="utf-8")
                self.cleanup_confirmed = True

    run_managed_child(
        FakeApp,
        component="Actuation",
        module="actuation",
        stop_event=stop_event,
        startup_connection=startup_conn,
        settings_snapshot=settings_snapshot,
        controller_roots=controller_roots,
    )


@pytest.mark.parametrize("module", ["acquisition", "processing"])
def test_engine_workers_acquire_their_root_locks_before_plugin_startup(isolated_plugin_store, module):
    from unittest.mock import Mock
    from omnibci.infrastructure.acquisition.worker import AcquisitionWorker
    from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
    from omnibci.infrastructure.signal_processing.worker import SignalProcessingWorker
    from omnibci.infrastructure.storage import ControllerOwnershipError, worker_root_locks

    if module == "acquisition":
        worker = AcquisitionWorker(None, settings_snapshot={}, controller_roots=isolated_plugin_store)
        worker._load_data_source = start_plugin = Mock()
    else:
        worker = SignalProcessingWorker(None, settings_snapshot={}, controller_roots=isolated_plugin_store)
        worker._run_processor = start_plugin = Mock()
    repository = TomlConfigurationRepository(isolated_plugin_store[0], lock_timeout_s=0.1)
    with worker_root_locks(isolated_plugin_store, module):
        assert repository.get_module(module) is None
        with pytest.raises(ControllerOwnershipError):
            worker.run()
    start_plugin.assert_not_called()


def test_controller_and_worker_claims_fail_immediately_on_contention(isolated_plugin_store, monkeypatch):
    import time
    from types import SimpleNamespace
    from omnibci.infrastructure import storage

    roots = isolated_plugin_store
    clock = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: pytest.fail("Unexpected ownership wait"))
    with storage.acquire_controller_locks(roots), storage.worker_root_locks(roots, "actuation"):
        monkeypatch.setattr(storage, "time", clock)
        with pytest.raises(storage.ControllerOwnershipError, match="Another OmniBCI server"):
            with storage.acquire_controller_locks(roots):
                pass
        with pytest.raises(storage.ControllerOwnershipError, match="managed actuation worker"):
            with storage.worker_root_locks(roots, "actuation"):
                pass


def test_worker_probe_timeout_is_shared_and_releases_both_controller_locks(isolated_plugin_store, monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace
    from omnibci.infrastructure import storage

    config_root, plugin_root = isolated_plugin_store
    elapsed = 0.0
    with (
        ExitStack() as acquisition,
        ExitStack() as processing,
        storage.worker_root_locks([plugin_root], "processing"),
    ):
        acquisition.enter_context(storage.worker_root_locks([config_root], "acquisition"))
        processing.enter_context(storage.worker_root_locks([config_root], "processing"))

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds
            if elapsed >= 1.0:
                acquisition.close()
            if elapsed >= 2.0:
                processing.close()

        monkeypatch.setattr(storage, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
        with pytest.raises(storage.ControllerOwnershipError) as error:
            with storage.acquire_controller_locks(isolated_plugin_store):
                pass

        assert str(error.value) == f"A managed processing worker still owns {plugin_root}"
        assert elapsed == pytest.approx(3.0, abs=0.011)
        for root in isolated_plugin_store:
            with storage.file_lock(root / "locks" / "controller.lock", timeout_s=0):
                pass


def _crashing_controller_main(config_dir: str, plugin_dir: str, marker_path: str, desktop: bool, report_conn) -> None:
    import multiprocessing as mp
    from pathlib import Path
    from omnibci.infrastructure.process_lifecycle import wait_for_startup_report
    from omnibci.infrastructure.storage import acquire_controller_locks

    locks = acquire_controller_locks((Path(config_dir), Path(plugin_dir)))
    assert locks is not None
    ctx = mp.get_context("spawn")
    stop_event = ctx.Event()
    recv_conn, send_conn = ctx.Pipe(duplex=False)
    snapshot = {
        "CONFIG.module_revisions": {"actuation": "a" * 64},
        "CONFIG.engine_revision": None,
        "CONFIG.generation": "crash-gen",
        "MARKER_FILE": marker_path,
    }
    worker = ctx.Process(
        target=_fake_managed_worker_main,
        args=(stop_event, send_conn),
        kwargs={"settings_snapshot": snapshot, "controller_roots": (Path(config_dir), Path(plugin_dir))},
        daemon=not desktop,
    )
    worker.start()
    send_conn.close()
    wait_for_startup_report(
        recv_conn,
        worker,
        component="Actuation",
        timeout_s=10.0,
        expected_module_revisions={"actuation": "a" * 64},
        expected_engine_revision=None,
        expected_generation="crash-gen",
        expected_execution=None,
    )
    recv_conn.close()
    report_conn.send(worker.pid)
    report_conn.close()
    # Sleep until parent kills this controller abruptly (SIGKILL / TerminateProcess).
    stop_event.wait(timeout=30.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("desktop", [False, True], ids=["standalone", "desktop"])
async def test_abrupt_controller_crash_releases_locks_and_managed_worker_resources(
    tmp_path, isolated_plugin_store, monkeypatch, desktop
):
    import asyncio
    import multiprocessing as mp
    import time
    from types import SimpleNamespace
    from omnibci.infrastructure import storage
    from omnibci.presentation.main import create_app

    config_dir, plugin_dir = isolated_plugin_store
    marker = tmp_path / f"device-{'desktop' if desktop else 'standalone'}.state"
    ctx = mp.get_context("spawn")
    recv_conn, send_conn = ctx.Pipe(duplex=False)
    controller = ctx.Process(
        target=_crashing_controller_main,
        args=(str(config_dir), str(plugin_dir), str(marker), desktop, send_conn),
    )
    controller.start()
    send_conn.close()
    try:
        assert recv_conn.poll(10.0)
        worker_pid = recv_conn.recv()
        assert worker_pid > 0
        assert marker.read_text(encoding="utf-8") == "held"

        # Abruptly kill controller (SIGKILL on POSIX / TerminateProcess on Windows).
        controller.kill()
        controller.join(timeout=5.0)
        assert not controller.is_alive()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and marker.read_text(encoding="utf-8") != "settling":
            time.sleep(0.01)
        assert marker.read_text(encoding="utf-8") == "settling"
        release = marker.with_suffix(".release")
        loop = asyncio.get_running_loop()

        def finish_cleanup_during_wait(delay):
            if not release.exists():
                for root in (config_dir, plugin_dir):
                    controller_lock = root / "locks" / "controller.lock"
                    with pytest.raises(TimeoutError), storage.file_lock(controller_lock, timeout_s=0):
                        pass
                loop.call_soon_threadsafe(release.touch)
            time.sleep(delay)

        # The server loop can release the simulated device once startup encounters the held lock.
        clock = SimpleNamespace(monotonic=time.monotonic, sleep=finish_cleanup_during_wait)
        monkeypatch.setattr(storage, "time", clock)
        replacement = create_app(desktop=desktop)
        async with replacement.router.lifespan_context(replacement):
            assert replacement.state.container.ipc_runtime.is_ready
            assert marker.read_text(encoding="utf-8") == "released"
            _assert_no_runtime_state_files(plugin_dir)
    finally:
        marker.with_suffix(".release").touch()
        recv_conn.close()
        if controller.is_alive():
            controller.kill()
            controller.join(timeout=2.0)
