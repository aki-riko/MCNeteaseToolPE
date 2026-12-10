# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""性能诊断后端、官方工具桥接与 QML 页面的回归测试。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, Signal

from src.performance_backend import (
    _sample_process_task,
    CPU_PROFILE_SNIPPET,
    MAX_HISTORY_SAMPLES,
    MEMORY_PROFILE_SNIPPET,
    PerformanceBackend,
)
from src.performance_monitor import (
    MCSTUDIO_ROOT_ENV,
    PerformanceToolLocator,
    ProcessDescriptor,
    ProcessSample,
    is_minecraft_process,
    mcstudio_root_candidates,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN = REPO_ROOT / "main.py"
PAGE = REPO_ROOT / "qml" / "PerformancePage.qml"
TRACY_CARD = REPO_ROOT / "qml" / "TracyAnalysisCard.qml"
DETAILS_PANEL = REPO_ROOT / "qml" / "PerformanceDetailsPanel.qml"
DETAIL_COMPONENTS = (
    DETAILS_PANEL,
    REPO_ROOT / "qml" / "PerformanceHotspotDetailsCard.qml",
    REPO_ROOT / "qml" / "PerformanceReportDetailsCard.qml",
    REPO_ROOT / "qml" / "PerformanceChartsCard.qml",
    REPO_ROOT / "qml" / "PerformanceThresholdCard.qml",
)


class _FakeLocator:
    def __init__(self, root: Path, available: bool = True) -> None:
        self._root = root
        self._available = available

    def discover(self) -> dict[str, object]:
        tools = {
            "tracy": {
                "available": self._available,
                "path": str(self._root / "tracy" / "tracy-profiler.exe"),
            },
            "airperf": {
                "available": self._available,
                "path": str(self._root / "airperf" / "airperf.exe"),
            },
        }
        return {"root": str(self._root), "configured": True, "tools": tools}


class _FakeSampler:
    def __init__(self) -> None:
        self.processes = [ProcessDescriptor(42, "Minecraft.Windows.exe")]
        self.samples: list[ProcessSample] = [ProcessSample(42, 12.5, 640.0, 700.0)]
        self.reset_calls: list[int] = []
        self.list_error: OSError | None = None
        self.sample_error: OSError | None = None

    def list_candidates(self) -> list[ProcessDescriptor]:
        if self.list_error is not None:
            raise self.list_error
        return list(self.processes)

    def reset(self, pid: int) -> None:
        self.reset_calls.append(pid)

    def sample(self, _pid: int) -> ProcessSample:
        if self.sample_error is not None:
            raise self.sample_error
        if self.samples:
            return self.samples.pop(0)
        return ProcessSample(42, 25.0, 650.0, 710.0)


class _FakeTaskHandle(QObject):
    succeeded = Signal(object)
    failed = Signal(object)


class _FakePoolCall:
    """一次 run_in_pool 提交记录，由测试显式驱动结果。"""

    def __init__(
        self,
        operation,
        arguments: tuple[object, ...],
        keyword_arguments: dict[str, object],
    ) -> None:
        self.operation = operation
        self.arguments = arguments
        self.keyword_arguments = keyword_arguments
        self.handle = _FakeTaskHandle()


class _FakePool:
    """确定性线程池替身：只记录提交，不启动真实线程。"""

    def __init__(self) -> None:
        self.calls: list[_FakePoolCall] = []

    def __call__(self, operation, *arguments, **keyword_arguments):
        call = _FakePoolCall(operation, arguments, keyword_arguments)
        self.calls.append(call)
        return call.handle

    @property
    def sample_calls(self) -> list[_FakePoolCall]:
        return [call for call in self.calls if call.operation is _sample_process_task]

    @property
    def non_sample_calls(self) -> list[_FakePoolCall]:
        return [call for call in self.calls if call.operation is not _sample_process_task]


def _complete_sample_call(call: _FakePoolCall) -> None:
    """执行一次采样池任务并显式回传结果，不依赖真实线程池时序。"""

    try:
        result = call.operation(*call.arguments, **call.keyword_arguments)
    except Exception as error:  # noqa: BLE001 - 测试显式回传失败
        call.handle.failed.emit(error)
        return
    call.handle.succeeded.emit(result)


class _FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class _FakeAirPerfMonitor:
    def __init__(self) -> None:
        self.start_calls: list[tuple[Path, int, str]] = []
        self.stop_calls = 0
        self._active = False

    @property
    def state(self) -> dict[str, object]:
        return {
            "active": self._active,
            "status": "monitoring" if self._active else "complete",
            "sampleCount": 2,
            "metrics": [
                {"label": "AirPerf 采样", "value": "2"},
                {"label": "原生 GPU 峰值", "value": "75.0%"},
            ],
        }

    def start(self, root: Path, pid: int, name: str) -> bool:
        self.start_calls.append((root, pid, name))
        self._active = True
        return True

    def stop(self) -> None:
        self.stop_calls += 1
        self._active = False


def _reachable_tracy_probe() -> dict[str, object]:
    return {
        "address": "127.0.0.1",
        "port": 8086,
        "reachable": True,
        "binAvailable": True,
        "binDir": "tracy_bin",
        "tools": {},
    }


def _tracy_capture_payload(*, seconds: int = 10) -> dict[str, object]:
    row = {
        "name": "tick @ Demo.Server.Main",
        "selfMs": 12.0,
        "totalMs": 18.0,
        "calls": 60,
    }
    return {
        "seconds": seconds,
        "frames": 600,
        "zones": 900,
        "averageFps": 60.0,
        "filter": "",
        "uniqueFunctions": 1,
        "matchedFunctions": 1,
        "totalSelfMs": 12.0,
        "totalTotalMs": 18.0,
        "rows": [row],
        "top": [row],
    }


def _application() -> QCoreApplication:
    return QCoreApplication.instance() or QCoreApplication([])


def _create_tool_tree(root: Path) -> None:
    tracy = root / "tracy" / "tracy-profiler.exe"
    airperf = root / "airperf" / "airperf.exe"
    tracy.parent.mkdir(parents=True)
    airperf.parent.mkdir(parents=True)
    tracy.write_bytes(b"tracy")
    airperf.write_bytes(b"airperf")


def test_minecraft_process_filter_excludes_studio_and_accepts_modpc() -> None:
    assert is_minecraft_process("Minecraft.Windows.exe") is True
    assert is_minecraft_process("CustomModPC.exe") is True
    assert is_minecraft_process("MCStudio.exe") is False
    assert is_minecraft_process("MinecraftLauncher.exe") is False
    assert is_minecraft_process("explorer.exe") is False


def test_mcstudio_root_override_and_tool_discovery(tmp_path: Path) -> None:
    root = tmp_path / "MCStudio"
    _create_tool_tree(root)
    environment = {
        MCSTUDIO_ROOT_ENV: str(root),
        "PROGRAMFILES(X86)": str(tmp_path / "Program Files x86"),
    }

    candidates = mcstudio_root_candidates(environment)
    discovery = PerformanceToolLocator(environment=environment).discover()

    assert candidates[0] == root
    assert discovery["root"] == str(root)
    assert discovery["tools"]["tracy"]["available"] is True
    assert discovery["tools"]["airperf"]["available"] is True
    assert discovery["configured"] is True


def test_mcstudio_candidates_use_only_injected_path(monkeypatch, tmp_path: Path) -> None:
    injected_path = str(tmp_path / "isolated-bin")
    calls: list[tuple[str, str]] = []

    def fake_which(command: str, *, path: str) -> None:
        calls.append((command, path))
        return None

    monkeypatch.setattr("src.performance_monitor.shutil.which", fake_which)

    mcstudio_root_candidates({"PATH": injected_path})

    assert calls == [("MCStudio.exe", injected_path)]


def test_explicit_mcstudio_root_is_authoritative_when_incomplete(tmp_path: Path) -> None:
    configured_root = tmp_path / "configured"
    configured_root.mkdir()
    complete_root = tmp_path / "Program Files x86" / "Netease" / "MCStudio"
    _create_tool_tree(complete_root)
    environment = {
        MCSTUDIO_ROOT_ENV: str(configured_root),
        "PATH": "",
        "PROGRAMFILES(X86)": str(tmp_path / "Program Files x86"),
    }

    discovery = PerformanceToolLocator(environment=environment).discover()

    assert discovery["root"] == str(configured_root)
    assert discovery["configured"] is True
    assert discovery["tools"]["tracy"]["available"] is False
    assert discovery["tools"]["airperf"]["available"] is False


def test_auto_discovery_prefers_candidate_with_all_tools(tmp_path: Path) -> None:
    incomplete_root = tmp_path / "incomplete"
    incomplete_root.mkdir()
    complete_root = tmp_path / "complete"
    _create_tool_tree(complete_root)

    discovery = PerformanceToolLocator(
        lambda: [incomplete_root, complete_root],
        environment={},
    ).discover()

    assert discovery["root"] == str(complete_root)
    assert discovery["tools"]["tracy"]["available"] is True
    assert discovery["tools"]["airperf"]["available"] is True


def test_backend_samples_process_and_caps_history(monkeypatch, tmp_path: Path) -> None:
    _application()
    root = tmp_path / "MCStudio"
    _create_tool_tree(root)
    sampler = _FakeSampler()
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    backend = PerformanceBackend(locator=_FakeLocator(root), sampler=sampler)

    backend.refresh()
    backend.startMonitoring()
    # 首次 reset/sample 必须作为同一个池任务提交，并由测试显式回传。
    first_sample = pool.sample_calls[0]
    assert first_sample.arguments[1] == 42
    assert first_sample.arguments[3] is True
    _complete_sample_call(first_sample)
    for _index in range(MAX_HISTORY_SAMPLES + 5):
        backend._sample_selected_process()

    state = backend.state
    backend.stopMonitoring()

    assert sampler.reset_calls == [42]
    assert state["selectedPid"] == 42
    assert state["cpuPercent"] == 25.0
    assert state["workingSetMb"] == 650.0
    assert state["peakWorkingSetMb"] == 710.0
    assert len(state["cpuHistory"]) == MAX_HISTORY_SAMPLES
    assert len(state["memoryHistory"]) == MAX_HISTORY_SAMPLES


def test_backend_refresh_target_auto_selects_late_modpc_process(tmp_path: Path) -> None:
    _application()
    sampler = _FakeSampler()
    sampler.processes = []
    probe_calls: list[bool] = []

    def tracy_probe() -> dict[str, object]:
        probe_calls.append(True)
        return {
            "address": "127.0.0.1",
            "port": 8086,
            "reachable": False,
            "binAvailable": True,
            "binDir": "tracy_bin",
            "tools": {},
        }

    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=sampler,
        tracy_probe=tracy_probe,
    )
    backend.refresh()
    assert backend.state["selectedPid"] == 0

    sampler.processes = [ProcessDescriptor(84, "ModPC.exe")]
    backend.refreshPerformanceTarget()

    assert backend.state["selectedPid"] == 84
    assert backend.state["processes"][0]["name"] == "ModPC.exe"
    assert len(probe_calls) == 2


def test_unified_monitoring_stops_after_current_window_and_combines_system_metrics(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=_FakeSampler(),
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
    )
    backend.refresh()

    backend.startUnifiedMonitoring()
    assert pool.sample_calls[0].arguments[3] is True
    _complete_sample_call(pool.sample_calls[0])
    active = backend.state
    assert active["unifiedMonitoring"] is True
    assert active["monitoring"] is True
    assert active["tracy"]["continuousActive"] is True
    assert active["tracy"]["report"]["kind"] == "session"

    backend.stopUnifiedMonitoring()
    stopping = backend.state
    assert stopping["monitoring"] is False
    assert stopping["unifiedMonitoring"] is True
    assert stopping["tracy"]["stopRequested"] is True
    assert len(pool.non_sample_calls) == 1
    pool.non_sample_calls[0].handle.succeeded.emit(_tracy_capture_payload())

    state = backend.state
    metrics = {
        item["label"]: item["value"] for item in state["tracy"]["report"]["metrics"]
    }
    assert state["unifiedMonitoring"] is False
    assert state["tracy"]["report"]["verdict"] == "监测完成"
    assert metrics["进程 CPU 平均"] == "12.5%"
    assert metrics["进程 CPU 峰值"] == "12.5%"
    assert metrics["进程工作集峰值"] == "640.0 MB"
    assert metrics["进程采样"] == "1（0.10 Hz）"


def test_unified_monitoring_aggregates_direct_airperf_lifecycle_and_report(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    airperf = _FakeAirPerfMonitor()
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=_FakeSampler(),
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        airperf_monitor=airperf,
    )
    backend.refresh()

    backend.startUnifiedMonitoring()
    assert airperf.start_calls == [(tmp_path, 42, "Minecraft.Windows.exe")]
    assert backend.state["airperf"]["active"] is True

    backend.stopUnifiedMonitoring()
    assert len(pool.non_sample_calls) == 1
    pool.non_sample_calls[0].handle.succeeded.emit(_tracy_capture_payload())
    metrics = {
        item["label"]: item["value"]
        for item in backend.state["tracy"]["report"]["metrics"]
    }
    assert airperf.stop_calls == 1
    assert metrics["AirPerf 采样"] == "2（0.20 Hz）"
    assert metrics["原生 GPU 峰值"] == "75.0%"


def test_default_auto_monitoring_waits_for_new_process_after_manual_stop(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    sampler = _FakeSampler()
    sampler.processes = []
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=sampler,
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        automatic_stability_ms=0,
    )
    backend.refresh()
    assert backend.state["autoMonitoring"] is True

    sampler.processes = [ProcessDescriptor(84, "ModPC.exe")]
    backend.refreshPerformanceTarget()
    assert backend.state["unifiedMonitoring"] is True
    assert [call.arguments for call in pool.non_sample_calls] == [(10, "", 25)]
    assert pool.sample_calls[0].arguments[3] is True
    _complete_sample_call(pool.sample_calls[0])

    backend.stopUnifiedMonitoring()
    pool.non_sample_calls[0].handle.succeeded.emit(_tracy_capture_payload())
    backend.refreshPerformanceTarget()
    assert backend.state["unifiedMonitoring"] is False
    assert len(pool.non_sample_calls) == 1

    sampler.processes = []
    backend.refreshPerformanceTarget()
    sampler.processes = [ProcessDescriptor(85, "Minecraft.Windows.exe")]
    backend.refreshPerformanceTarget()
    assert backend.state["selectedPid"] == 85
    assert backend.state["unifiedMonitoring"] is True
    assert len(pool.non_sample_calls) == 2

    sampler.processes = []
    sampler.sample_error = ProcessLookupError("进程已退出")
    backend._sample_selected_process()
    assert backend.state["monitoring"] is False
    assert backend.state["tracy"]["stopRequested"] is True
    pool.non_sample_calls[1].handle.succeeded.emit(_tracy_capture_payload())
    assert backend.state["unifiedMonitoring"] is False


def test_auto_monitoring_delays_professional_collectors_until_target_is_stable(
    monkeypatch, tmp_path: Path
) -> None:
    """回归 05:51：MC/Tracy 刚出现时不得立即启动 aphost 或 Tracy 抓取。"""
    _application()
    pool = _FakePool()
    clock = _FakeClock()
    airperf = _FakeAirPerfMonitor()

    monkeypatch.setattr("prismqml.run_in_pool", pool)
    sampler = _FakeSampler()
    sampler.processes = []
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=sampler,
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        airperf_monitor=airperf,
        monotonic=clock,
        automatic_stability_ms=20_000,
    )
    backend.refresh()

    sampler.processes = [ProcessDescriptor(84, "ModPC.exe")]
    backend.refreshPerformanceTarget()
    assert backend.state["monitoring"] is False
    assert backend.state["tracy"]["continuousActive"] is False
    assert airperf.start_calls == []
    assert pool.calls == []

    clock.value = 19.9
    backend.refreshPerformanceTarget()
    assert backend.state["tracy"]["continuousActive"] is False
    assert airperf.start_calls == []
    assert pool.calls == []

    clock.value = 20.0
    backend.refreshPerformanceTarget()
    assert backend.state["tracy"]["continuousActive"] is True
    assert airperf.start_calls == [(tmp_path, 84, "ModPC.exe")]
    assert [call.arguments for call in pool.non_sample_calls] == [(10, "", 25)]
    assert pool.sample_calls[0].arguments[3] is True


def test_auto_monitoring_discovers_airperf_without_opening_performance_page(
    monkeypatch, tmp_path: Path
) -> None:
    """回归真实世界：未打开性能页时也必须自动定位并启动 aphost。"""

    _application()
    pool = _FakePool()
    airperf = _FakeAirPerfMonitor()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=_FakeSampler(),
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        airperf_monitor=airperf,
        automatic_stability_ms=0,
    )

    backend.refreshPerformanceTarget()

    assert backend.state["mcStudioRoot"] == str(tmp_path)
    assert backend.state["unifiedMonitoring"] is True
    assert airperf.start_calls == [(tmp_path, 42, "Minecraft.Windows.exe")]


def test_auto_monitoring_restarts_stability_window_after_tracy_disconnect(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    pool = _FakePool()
    clock = _FakeClock()
    reachable = True

    def tracy_probe() -> dict[str, object]:
        return {**_reachable_tracy_probe(), "reachable": reachable}

    monkeypatch.setattr("prismqml.run_in_pool", pool)
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=_FakeSampler(),
        tracy_probe=tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        monotonic=clock,
        automatic_stability_ms=20_000,
    )
    backend.refresh()
    backend.refreshPerformanceTarget()

    clock.value = 19.0
    reachable = False
    backend.refreshPerformanceTarget()
    clock.value = 20.0
    reachable = True
    backend.refreshPerformanceTarget()
    clock.value = 39.9
    backend.refreshPerformanceTarget()
    assert backend.state["unifiedMonitoring"] is False
    assert pool.calls == []

    clock.value = 40.0
    backend.refreshPerformanceTarget()
    assert backend.state["unifiedMonitoring"] is True
    assert [call.arguments for call in pool.non_sample_calls] == [(10, "", 25)]
    assert pool.sample_calls[0].arguments[3] is True


def test_auto_monitoring_stops_all_collectors_and_blocks_pid_after_tracy_failure(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    pool = _FakePool()
    airperf = _FakeAirPerfMonitor()

    monkeypatch.setattr("prismqml.run_in_pool", pool)
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=_FakeSampler(),
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        airperf_monitor=airperf,
        automatic_stability_ms=0,
    )
    backend.refresh()
    backend.refreshPerformanceTarget()
    assert backend.state["unifiedMonitoring"] is True
    assert pool.sample_calls[0].arguments[3] is True

    pool.non_sample_calls[0].handle.failed.emit(RuntimeError("Instrumentation failure"))
    backend.refreshPerformanceTarget()

    assert backend.state["unifiedMonitoring"] is False
    assert backend.state["monitoring"] is False
    assert backend.state["airperf"]["active"] is False
    assert len(pool.non_sample_calls) == 1


def test_backend_launches_only_discovered_official_tools(tmp_path: Path) -> None:
    _application()
    root = tmp_path / "MCStudio"
    _create_tool_tree(root)
    launched: list[Path] = []
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(
        locator=_FakeLocator(root),
        sampler=_FakeSampler(),
        launcher=lambda path: launched.append(path) is None,
    )
    backend.result.connect(lambda result: results.append(result))

    backend.refresh()
    backend.launchTracy()
    backend.launchAirPerf()

    assert launched == [
        root / "tracy" / "tracy-profiler.exe",
        root / "airperf" / "airperf.exe",
    ]
    assert all(result["success"] is True for result in results)


def test_backend_does_not_launch_missing_tool(tmp_path: Path) -> None:
    _application()
    launched: list[Path] = []
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path, available=False),
        sampler=_FakeSampler(),
        launcher=lambda path: launched.append(path) is None,
    )
    backend.result.connect(results.append)

    backend.refresh()
    backend.launchTracy()

    assert launched == []
    assert results[-1]["success"] is False
    assert "未找到" in str(results[-1]["message"])


def test_backend_reports_launcher_false_and_oserror(tmp_path: Path) -> None:
    _application()
    root = tmp_path / "MCStudio"
    _create_tool_tree(root)
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(
        locator=_FakeLocator(root),
        sampler=_FakeSampler(),
        launcher=lambda _path: False,
    )
    backend.result.connect(results.append)
    backend.refresh()

    backend.launchTracy()
    assert results[-1]["success"] is False
    assert results[-1]["message"] == "启动 方块探针（Tracy） 失败"

    def raise_launch_error(_path: Path) -> bool:
        raise OSError("拒绝访问")

    backend._launcher = raise_launch_error
    backend.launchAirPerf()
    assert results[-1]["success"] is False
    assert "拒绝访问" in str(results[-1]["message"])


def test_backend_requires_a_selected_process_before_monitoring(tmp_path: Path) -> None:
    _application()
    sampler = _FakeSampler()
    sampler.processes = []
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(locator=_FakeLocator(tmp_path), sampler=sampler)
    backend.result.connect(results.append)

    backend.refresh()
    backend.startMonitoring()

    assert backend.state["monitoring"] is False
    assert backend._timer.isActive() is False
    assert results[-1]["success"] is False
    assert "请先启动并选择" in str(results[-1]["message"])


def test_sampling_process_exit_stops_timer_and_refreshes_processes(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    sampler = _FakeSampler()
    sampler.sample_error = ProcessLookupError("进程已退出")
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(locator=_FakeLocator(tmp_path), sampler=sampler)
    backend.result.connect(results.append)
    backend.refresh()
    sampler.processes = []

    backend.startMonitoring()
    assert pool.sample_calls[0].arguments[3] is True
    _complete_sample_call(pool.sample_calls[0])

    assert backend.state["monitoring"] is False
    assert backend.state["selectedPid"] == 0
    assert backend.state["processes"] == []
    assert backend._timer.isActive() is False
    assert results[-1]["success"] is True
    assert "目标进程已退出" in str(results[-1]["message"])


def test_refresh_process_exit_stops_monitoring_as_success(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    sampler = _FakeSampler()
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(locator=_FakeLocator(tmp_path), sampler=sampler)
    backend.result.connect(results.append)
    backend.refresh()
    backend.startMonitoring()
    assert pool.sample_calls[0].arguments[3] is True
    sampler.processes = []

    backend.refresh()

    assert backend.state["monitoring"] is False
    assert backend.state["selectedPid"] == 0
    assert backend._timer.isActive() is False
    assert results[-1]["success"] is True
    assert "目标进程已退出" in str(results[-1]["message"])


def test_sampling_error_for_live_process_remains_failure(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    sampler = _FakeSampler()
    sampler.sample_error = OSError("拒绝访问")
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(locator=_FakeLocator(tmp_path), sampler=sampler)
    backend.result.connect(results.append)
    backend.refresh()

    backend.startMonitoring()
    assert pool.sample_calls[0].arguments[3] is True
    _complete_sample_call(pool.sample_calls[0])

    assert backend.state["monitoring"] is False
    assert backend.state["selectedPid"] == 42
    assert results[-1]["success"] is False
    assert "目标进程不可用" in str(results[-1]["message"])


def test_automatic_refresh_detects_process_exit_while_monitoring(
    monkeypatch, tmp_path: Path
) -> None:
    """回归真实世界：进程退出后不得因正在采样而跳过进程清单校验。"""

    _application()
    pool = _FakePool()
    sampler = _FakeSampler()
    airperf = _FakeAirPerfMonitor()
    results: list[dict[str, object]] = []
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path),
        sampler=sampler,
        tracy_probe=_reachable_tracy_probe,
        tracy_capture_runner=lambda _seconds, _filter, _top: {},
        airperf_monitor=airperf,
        automatic_stability_ms=0,
    )
    backend.result.connect(results.append)
    backend.refreshPerformanceTarget()
    assert backend.state["unifiedMonitoring"] is True
    assert pool.sample_calls[0].arguments[3] is True

    sampler.processes = []
    backend.refreshPerformanceTarget()

    stopping = backend.state
    assert stopping["monitoring"] is False
    assert stopping["tracy"]["stopRequested"] is True
    assert stopping["airperf"]["active"] is False
    assert results[-1]["success"] is True
    assert "目标进程已退出" in str(results[-1]["message"])
    pool.non_sample_calls[0].handle.succeeded.emit(_tracy_capture_payload())
    finished = backend.state
    assert finished["selectedPid"] == 0
    assert finished["unifiedMonitoring"] is False
    assert finished["tracy"]["report"]["verdict"] == "监测完成"
    assert finished["tracy"]["report"]["tone"] == "info"


def test_refresh_enumeration_error_preserves_active_target(
    monkeypatch, tmp_path: Path
) -> None:
    _application()
    sampler = _FakeSampler()
    pool = _FakePool()
    monkeypatch.setattr("prismqml.run_in_pool", pool)
    results: list[dict[str, object]] = []
    backend = PerformanceBackend(locator=_FakeLocator(tmp_path), sampler=sampler)
    backend.result.connect(results.append)
    backend.refresh()
    backend.startMonitoring()
    assert pool.sample_calls[0].arguments[3] is True
    sampler.list_error = OSError("快照失败")

    backend.refresh()
    state = backend.state
    backend.stopMonitoring()

    assert state["monitoring"] is True
    assert state["selectedPid"] == 42
    assert len(state["processes"]) == 1
    assert results[-2]["success"] is False
    assert "快照失败" in str(results[-2]["message"])


def test_profile_snippets_use_only_documented_modapi_and_copy(tmp_path: Path) -> None:
    _application()
    copied: list[str] = []
    backend = PerformanceBackend(
        locator=_FakeLocator(tmp_path, available=False),
        sampler=_FakeSampler(),
        clipboard_setter=copied.append,
    )

    backend.copyProfileSnippet("cpu")
    backend.copyProfileSnippet("memory")

    assert copied == [CPU_PROFILE_SNIPPET, MEMORY_PROFILE_SNIPPET]
    assert "serverApi.StartProfile()" in CPU_PROFILE_SNIPPET
    assert "serverApi.StopProfile(fileName)" in CPU_PROFILE_SNIPPET
    assert "serverApi.StartMemProfile()" in MEMORY_PROFILE_SNIPPET
    assert "serverApi.StopMemProfile(fileName)" in MEMORY_PROFILE_SNIPPET
    assert "gameComp.AddTimer" in CPU_PROFILE_SNIPPET


def test_performance_page_is_registered_and_declares_fidelity_boundary() -> None:
    main_source = MAIN.read_text(encoding="utf-8")
    page_source = PAGE.read_text(encoding="utf-8")
    tracy_source = TRACY_CARD.read_text(encoding="utf-8")
    details_source = "\n".join(
        path.read_text(encoding="utf-8") for path in DETAIL_COMPONENTS
    )

    assert "performance_backend = PerformanceBackend()" in main_source
    assert '_page_factory("PerformancePage.qml", performance_backend)' in main_source
    assert '"性能诊断"' in main_source
    for contract in (
        'objectName: "performancePage"',
        'objectName: "performanceProcessCard"',
        'objectName: "performanceMainScrollArea"',
        'objectName: "performanceDetailsButton"',
        'objectName: "performanceDetailsDrawer"',
        "TracyAnalysisCard",
        "PerformanceDetailsPanel",
        "Enums.drawer.mode_outside",
        "WindowHelper.availableScreenGeometryAt",
        "进入 MC 自动开始",
        "由上方持续监测统一控制",
    ):
        assert contract in page_source
    for contract in (
        'objectName: "tracyAnalysisCard"',
        'objectName: "performanceUnifiedMonitorButton"',
        'objectName: "performanceAutoMonitoringButton"',
        'qsTr("开始持续监测")',
        'qsTr("停止并生成报告")',
        'qsTr("正在停止并生成报告…")',
        'qsTr("等待 ModPC 启动…")',
        "结果用于本机优化，不等于网易机审成绩",
        "backend.startUnifiedMonitoring()",
        "backend.stopUnifiedMonitoring()",
        "backend.setAutoMonitoring(!root.autoMonitoring)",
        "Enums.statusLevel.success",
        'objectName: "tracyReportSection"',
        'objectName: "tracyReportTitle"',
        'objectName: "tracyReportConclusion"',
        'qsTr("优先关注")',
        'objectName: "tracyOpenDetailsButton"',
        "reportHighlightsModel.set",
    ):
        assert contract in tracy_source
    for contract in (
        'objectName: "performanceDetailsPanel"',
        'objectName: "performanceDetailsScrollArea"',
        'objectName: "performanceThresholdCard"',
        'objectName: "performanceCpuChart"',
        'objectName: "performanceMemoryChart"',
        'objectName: "performanceHotspotList"',
        'objectName: "performanceReportMetricsList"',
        'objectName: "performanceDiffList"',
        'qsTr("下一步建议")',
        'qsTr("新增")',
        'qsTr("消失")',
        "bounceEnabled: false",
        "reportMetricsModel.set",
        "hotspotModel.set",
        "不等于网易手机集群机审成绩",
        "官方未公开采样窗口",
    ):
        assert contract in details_source
    for removed_control in (
        'objectName: "performanceOfficialToolsCard"',
        'objectName: "performanceProfileCard"',
        'objectName: "performanceMonitorButton"',
        'objectName: "tracyQuickCaptureButton"',
        'objectName: "tracyDurationSpinBox"',
        'objectName: "tracyFilterInput"',
        'objectName: "tracyRefreshButton"',
        'objectName: "tracyResetButton"',
    ):
        assert removed_control not in page_source + tracy_source + details_source
