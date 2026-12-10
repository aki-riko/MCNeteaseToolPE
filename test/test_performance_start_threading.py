# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""验证首次进程采样与周期采样共用同一条后台线程路径。"""

from __future__ import annotations

import threading

from PySide6.QtCore import QCoreApplication, QObject, Signal

from src.performance_backend import PerformanceBackend
from src.performance_monitor import ProcessDescriptor, ProcessSample


class _FakeLocator:
    def discover(self) -> dict[str, object]:
        return {"root": "", "configured": False, "tools": {}}


class _ThreadRecordingSampler:
    """记录 reset/sample 实际所在的线程，用于证明 GUI 线程没有采样。"""

    def __init__(self) -> None:
        self.processes = [ProcessDescriptor(42, "Minecraft.Windows.exe")]
        self.reset_calls: list[int] = []
        self.sample_calls: list[int] = []
        self.call_threads: list[int] = []
        self.sample_error: Exception | None = None

    def list_candidates(self) -> list[ProcessDescriptor]:
        return list(self.processes)

    def reset(self, pid: int) -> None:
        self.reset_calls.append(pid)
        self.call_threads.append(threading.get_ident())

    def sample(self, pid: int) -> ProcessSample:
        self.sample_calls.append(pid)
        self.call_threads.append(threading.get_ident())
        if self.sample_error is not None:
            raise self.sample_error
        return ProcessSample(pid, 12.5, 640.0, 700.0)


class _FakeHandle(QObject):
    succeeded = Signal(object)
    failed = Signal(object)


class _ScheduledTask:
    """在线程池替身上执行一次操作，结果留给测试手动回传主线程。"""

    def __init__(self, function, args: tuple[object, ...]) -> None:
        self.handle = _FakeHandle()
        self.result: object | None = None
        self.failure: BaseException | None = None
        self.args = args
        self._function = function
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            self.result = self._function(*self.args)
        except BaseException as error:  # noqa: BLE001 - 测试保留原始异常供断言
            self.failure = error


def _install_threaded_pool(monkeypatch) -> list[_ScheduledTask]:
    scheduled: list[_ScheduledTask] = []

    def fake_run_in_pool(function, *args):
        task = _ScheduledTask(function, args)
        scheduled.append(task)
        task.thread.start()
        return task.handle

    monkeypatch.setattr("prismqml.run_in_pool", fake_run_in_pool)
    return scheduled


def _application() -> QCoreApplication:
    return QCoreApplication.instance() or QCoreApplication([])


def _probe() -> dict[str, object]:
    return {
        "address": "127.0.0.1",
        "port": 8086,
        "reachable": False,
        "binAvailable": False,
        "binDir": "",
        "tools": {},
    }


def _make_backend(sampler: _ThreadRecordingSampler) -> PerformanceBackend:
    return PerformanceBackend(
        locator=_FakeLocator(),
        sampler=sampler,
        tracy_probe=_probe,
    )


def test_start_monitoring_runs_first_reset_and_sample_on_pool_thread(
    monkeypatch,
) -> None:
    _application()
    sampler = _ThreadRecordingSampler()
    backend = _make_backend(sampler)
    scheduled = _install_threaded_pool(monkeypatch)
    backend.refresh()
    gui_thread = threading.get_ident()

    backend.startMonitoring()

    # 状态立即切换为 monitoring，首次采样则交给池任务。
    assert backend.state["monitoring"] is True
    assert backend.state["sampling"] is True
    assert len(scheduled) == 1
    task = scheduled[0]
    assert task.args[3] is True  # 首次采样任务携带 reset 标记
    assert all(thread_id != gui_thread for thread_id in sampler.call_threads)

    task.thread.join(5)
    assert not task.thread.is_alive()
    assert task.failure is None
    assert sampler.reset_calls == [42]
    assert sampler.sample_calls == [42]
    assert all(thread_id != gui_thread for thread_id in sampler.call_threads)

    task.handle.succeeded.emit(task.result)

    state = backend.state
    assert state["monitoring"] is True
    assert state["cpuPercent"] == 12.5
    assert len(state["cpuHistory"]) == 1
    backend.stopMonitoring()
    assert backend.state["monitoring"] is False


def test_background_sample_failure_stops_monitoring_on_gui_thread(monkeypatch) -> None:
    _application()
    sampler = _ThreadRecordingSampler()
    sampler.sample_error = ProcessLookupError("进程已退出")
    backend = _make_backend(sampler)
    scheduled = _install_threaded_pool(monkeypatch)
    results: list[dict[str, object]] = []
    backend.result.connect(results.append)
    backend.refresh()

    backend.startMonitoring()
    task = scheduled[0]
    task.thread.join(5)
    assert isinstance(task.failure, ProcessLookupError)
    # 池内异常尚未回主线程时，监测状态仍保持不变。
    assert backend.state["monitoring"] is True

    task.handle.failed.emit(task.failure)

    assert backend.state["monitoring"] is False
    assert results[-1]["success"] is False
    assert "进程已退出" in str(results[-1]["message"])


def test_start_monitoring_stops_when_pool_rejects_task(monkeypatch) -> None:
    _application()
    sampler = _ThreadRecordingSampler()
    backend = _make_backend(sampler)
    results: list[dict[str, object]] = []
    backend.result.connect(results.append)

    def reject(_function, *_args):
        raise RuntimeError("线程池已关闭")

    monkeypatch.setattr("prismqml.run_in_pool", reject)
    backend.refresh()

    backend.startMonitoring()

    assert backend.state["monitoring"] is False
    assert results[-1]["success"] is False
    assert "线程池已关闭" in str(results[-1]["message"])
    assert sampler.reset_calls == []
    assert sampler.sample_calls == []


def test_initial_sample_exit_keeps_success_stop_semantics(monkeypatch) -> None:
    _application()
    sampler = _ThreadRecordingSampler()
    sampler.sample_error = ProcessLookupError("进程已退出")
    backend = _make_backend(sampler)
    scheduled = _install_threaded_pool(monkeypatch)
    results: list[dict[str, object]] = []
    backend.result.connect(results.append)
    backend.refresh()
    sampler.processes = []

    backend.startMonitoring()
    task = scheduled[0]
    task.thread.join(5)
    task.handle.failed.emit(task.failure)

    # 首次采样失败仍走原有的“先复核进程清单”分支：进程确已退出按成功停止。
    assert backend.state["monitoring"] is False
    assert backend.state["selectedPid"] == 0
    assert results[-1]["success"] is True
    assert "目标进程已退出" in str(results[-1]["message"])
