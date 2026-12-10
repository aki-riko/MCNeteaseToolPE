# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""性能诊断页面的 Qt/QML 后端。"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import threading
from typing import Callable

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from .airperf_backend import AirPerfMonitor
from .config import PERFORMANCE_AUTO_STABILITY_MS, TRACY_PROBE_INTERVAL_MS
from .performance_monitor import MCSTUDIO_ROOT_ENV, PerformanceToolLocator, ProcessDescriptor
from .performance_monitor import ProcessSample
from .performance_report import combine_session_metrics
from .performance_snippets import (
    CPU_PROFILE_SNIPPET,
    MEMORY_PROFILE_SNIPPET,
    PROFILE_SNIPPETS,
    default_clipboard_setter,
)
from .performance_startup import (
    AutomaticProfessionalStartGate,
    create_default_sampler,
    default_launcher,
    empty_performance_discovery,
    process_payload,
)
from .tracy_backend import MAX_TRACY_CAPTURES, TracyPerformanceController


LOGGER = logging.getLogger(__name__)
SAMPLE_INTERVAL_MS = 1000
MAX_HISTORY_SAMPLES = 120


@dataclass(frozen=True)
class _RefreshSnapshot:
    """Immutable result produced away from the Qt event loop."""

    discovery: dict[str, object]
    processes: list[ProcessDescriptor] | None
    discovery_error: str
    process_error: str
    tracy_status: dict[str, object]


def _discover_snapshot(
    locator: object,
    current: dict[str, object],
    force: bool,
) -> tuple[dict[str, object], str]:
    if not force and str(current.get("root", "")).strip():
        return current, ""
    try:
        discovered = locator.discover()  # type: ignore[attr-defined]
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        LOGGER.warning("后台发现 MCStudio 失败：%s", error)
        return current, str(error)
    if not isinstance(discovered, dict):
        return current, "返回值不是对象"
    return dict(discovered), ""


def _list_process_snapshot(
    sampler: object | None,
    sampler_lock: object,
    include: bool,
) -> tuple[list[ProcessDescriptor] | None, str]:
    if not include:
        return None, ""
    if sampler is None:
        return [], ""
    try:
        with sampler_lock:  # type: ignore[union-attr]
            processes = sampler.list_candidates()  # type: ignore[attr-defined]
        return list(processes), ""
    except OSError as error:
        LOGGER.warning("后台枚举 Minecraft 进程失败：%s", error)
        return None, str(error)


def _refresh_target_task(
    locator: object,
    sampler: object | None,
    probe: Callable[[], dict[str, object]],
    current_discovery: dict[str, object],
    sampler_lock: object,
    *,
    force_discovery: bool,
    include_processes: bool,
) -> _RefreshSnapshot:
    discovery, discovery_error = _discover_snapshot(
        locator,
        current_discovery,
        force_discovery,
    )
    processes, process_error = _list_process_snapshot(
        sampler,
        sampler_lock,
        include_processes,
    )
    return _RefreshSnapshot(
        discovery,
        processes,
        discovery_error,
        process_error,
        dict(probe()),
    )


def _sample_process_task(
    sampler: object,
    pid: int,
    sampler_lock: object,
    reset_first: bool = False,
) -> ProcessSample:
    # reset 与采样必须在同一把锁内串行完成，首次采样也不能回到 GUI 线程。
    with sampler_lock:  # type: ignore[union-attr]
        if reset_first:
            sampler.reset(pid)  # type: ignore[attr-defined]
        return sampler.sample(pid)  # type: ignore[attr-defined]


class PerformanceBackend(QObject):
    """桥接官方工具，并采样本机 ModPC 进程的 CPU 与工作集。"""

    stateChanged = Signal()
    result = Signal("QVariant")

    def __init__(
        self,
        parent: QObject | None = None,
        locator: PerformanceToolLocator | None = None,
        sampler: object | None = None,
        launcher: Callable[[Path], bool] | None = None,
        clipboard_setter: Callable[[str], None] | None = None,
        tracy_probe: Callable[[], dict[str, object]] | None = None,
        tracy_capture_runner: (
            Callable[[int, str, int], dict[str, object]] | None
        ) = None,
        airperf_monitor: object | None = None,
        monotonic: Callable[[], float] | None = None,
        automatic_stability_ms: int = PERFORMANCE_AUTO_STABILITY_MS,
    ) -> None:
        super().__init__(parent)
        self._initialize_state(locator, sampler, launcher, clipboard_setter)
        self._auto_start_gate = AutomaticProfessionalStartGate(
            automatic_stability_ms,
            monotonic,
        )
        self._initialize_monitors(
            tracy_probe,
            tracy_capture_runner,
            airperf_monitor,
            monotonic,
        )

    def _initialize_state(
        self,
        locator: PerformanceToolLocator | None,
        sampler: object | None,
        launcher: Callable[[Path], bool] | None,
        clipboard_setter: Callable[[str], None] | None,
    ) -> None:
        self._locator = locator or PerformanceToolLocator()
        self._sampler = sampler if sampler is not None else create_default_sampler()
        self._launcher = launcher or default_launcher
        self._clipboard_setter = clipboard_setter or default_clipboard_setter
        self._discovery = empty_performance_discovery()
        self._processes: list[ProcessDescriptor] = []
        self._selected_pid = 0
        self._monitoring = False
        self._last_sample: ProcessSample | None = None
        self._cpu_history: list[dict[str, object]] = []
        self._memory_history: list[dict[str, object]] = []
        self._sample_number = 0
        self._auto_monitoring = True
        self._auto_blocked_pid = 0
        self._session_sample_count = 0
        self._session_cpu_total = 0.0
        self._session_cpu_peak = 0.0
        self._session_memory_peak = 0.0
        self._sampler_lock = threading.RLock()
        self._target_refresh_handle: object | None = None
        self._target_refresh_pending = False
        self._target_refresh_pending_auto = False
        self._target_refresh_pending_processes = False
        self._target_refresh_force_discovery = False
        self._target_refresh_auto = False
        self._target_refresh_processes = False
        self._target_refresh_report_errors = False
        self._sample_handle: object | None = None
        self._sample_pending = False
        self._sample_reset_requested = False

    def _initialize_monitors(
        self,
        tracy_probe: Callable[[], dict[str, object]] | None,
        tracy_capture_runner: Callable[[int, str, int], dict[str, object]] | None,
        airperf_monitor: object | None,
        monotonic: Callable[[], float] | None,
    ) -> None:
        self._tracy = TracyPerformanceController(
            self.stateChanged.emit,
            self._emit_result,
            probe=tracy_probe,
            capture_runner=tracy_capture_runner,
            monotonic=monotonic,
            continuous_finished=self._handle_tracy_continuous_finished,
        )
        self._airperf_monitor_injected = airperf_monitor is not None
        self._airperf = airperf_monitor or AirPerfMonitor(self.stateChanged.emit)
        self._timer = QTimer(self)
        self._timer.setInterval(SAMPLE_INTERVAL_MS)
        self._timer.timeout.connect(self._schedule_process_sample)
        self._discovery_timer = QTimer(self)
        self._discovery_timer.setInterval(TRACY_PROBE_INTERVAL_MS)
        self._discovery_timer.timeout.connect(self.refreshPerformanceTargetAsync)
        self._discovery_timer.start()

    def _handle_tracy_continuous_finished(self, success: bool) -> None:
        if success:
            return
        self._auto_start_gate.reset("tracy_capture_failed")
        if self._selected_pid:
            self._auto_blocked_pid = self._selected_pid
        self._stop_monitoring("")
        self._airperf.stop()
        self.stateChanged.emit()

    @Property("QVariantMap", notify=stateChanged)
    def state(self) -> dict[str, object]:
        sample = self._last_sample
        tracy_state = self._tracy_state_with_system_metrics()
        return {
            "mcStudioRoot": self._discovery.get("root", ""),
            "rootConfigured": bool(self._discovery.get("configured", False)),
            "rootEnvironment": MCSTUDIO_ROOT_ENV,
            "tools": self._discovery.get("tools", {}),
            "samplerAvailable": self._sampler is not None,
            "processes": [process_payload(item) for item in self._processes],
            "selectedPid": self._selected_pid,
            "monitoring": self._monitoring,
            "refreshing": self._target_refresh_handle is not None,
            "sampling": self._sample_handle is not None,
            "unifiedMonitoring": (
                self._monitoring
                or self._tracy.continuous_active
                or bool(self._airperf.state.get("active"))
            ),
            "autoMonitoring": self._auto_monitoring,
            "autoStartup": self._auto_start_gate.state,
            "cpuPercent": round(sample.cpu_percent, 1) if sample else 0.0,
            "workingSetMb": round(sample.working_set_mb, 1) if sample else 0.0,
            "peakWorkingSetMb": round(sample.peak_working_set_mb, 1) if sample else 0.0,
            "cpuHistory": list(self._cpu_history),
            "memoryHistory": list(self._memory_history),
            "tracy": tracy_state,
            "airperf": self._airperf.state,
        }

    def _tracy_state_with_system_metrics(self) -> dict[str, object]:
        tracy_state = dict(self._tracy.state)
        report = tracy_state.get("report")
        if not isinstance(report, dict) or report.get("kind") != "session":
            return tracy_state
        airperf_state = self._airperf.state
        tracy_state["report"] = combine_session_metrics(
            report,
            session_seconds=int(tracy_state.get("sessionSeconds", 0)),
            process_sample_count=self._session_sample_count,
            process_cpu_total=self._session_cpu_total,
            process_cpu_peak=self._session_cpu_peak,
            process_memory_peak=self._session_memory_peak,
            airperf_state=airperf_state,
        )
        return tracy_state

    @Slot()
    def refresh(self) -> None:
        self._discovery = self._locator.discover()
        self._refresh_processes()
        self._tracy.refresh_status()
        self.stateChanged.emit()

    @Slot()
    def refreshAsync(self) -> None:
        """Refresh discovery and targets without blocking the Qt thread."""

        self._request_target_refresh(
            auto_start=False,
            force_discovery=True,
            include_processes=True,
            report_errors=True,
        )

    @Slot()
    def refreshTracyStatusAsync(self) -> None:
        """Probe Tracy on the worker pool and publish its snapshot later."""

        self._request_target_refresh(
            auto_start=False,
            force_discovery=False,
            include_processes=False,
            report_errors=True,
        )

    @Slot()
    def refreshPerformanceTargetAsync(self) -> None:
        """Periodic target refresh performed outside the GUI thread."""

        self._request_target_refresh(
            auto_start=True,
            force_discovery=False,
            include_processes=True,
            report_errors=False,
        )

    def _request_target_refresh(
        self,
        *,
        auto_start: bool,
        force_discovery: bool,
        include_processes: bool,
        report_errors: bool,
    ) -> None:
        if self._target_refresh_handle is not None:
            self._target_refresh_pending = True
            self._target_refresh_pending_auto |= auto_start
            self._target_refresh_pending_processes |= include_processes
            self._target_refresh_force_discovery |= force_discovery
            return
        self._start_target_refresh(
            auto_start=auto_start,
            force_discovery=force_discovery,
            include_processes=include_processes,
            report_errors=report_errors,
        )

    def _start_target_refresh(
        self,
        *,
        auto_start: bool,
        force_discovery: bool,
        include_processes: bool,
        report_errors: bool,
    ) -> None:
        from prismqml import run_in_pool

        self._target_refresh_auto = auto_start
        self._target_refresh_force_discovery = force_discovery
        self._target_refresh_processes = include_processes
        self._target_refresh_report_errors = report_errors
        try:
            handle = run_in_pool(
                _refresh_target_task,
                self._locator,
                self._sampler,
                self._tracy.probe_status,
                dict(self._discovery),
                self._sampler_lock,
                force_discovery=force_discovery,
                include_processes=include_processes,
            )
            handle.succeeded.connect(
                lambda result, task=handle: self._on_target_refresh_succeeded(task, result)
            )
            handle.failed.connect(
                lambda failure, task=handle: self._on_target_refresh_failed(task, failure)
            )
        except Exception as error:  # noqa: BLE001 - 调度失败必须恢复监测状态
            LOGGER.exception("后台性能目标刷新启动失败")
            self._target_refresh_auto = False
            self._target_refresh_processes = False
            self._target_refresh_report_errors = False
            if report_errors:
                self._emit_result(False, f"刷新性能目标失败：{error}")
            return
        self._target_refresh_handle = handle
        self.stateChanged.emit()

    def _on_target_refresh_succeeded(self, handle: object, result: object) -> None:
        if handle is not self._target_refresh_handle:
            return
        auto_start = self._target_refresh_auto
        include_processes = self._target_refresh_processes
        report_errors = self._target_refresh_report_errors
        self._target_refresh_handle = None
        if not isinstance(result, _RefreshSnapshot):
            LOGGER.error("后台性能目标刷新返回了无效结果")
            if report_errors:
                self._emit_result(False, "刷新性能目标失败：后台返回值无效")
        else:
            self._apply_target_snapshot(result, include_processes, report_errors)
            if auto_start:
                self._start_automatic_monitoring_if_ready()
        self.stateChanged.emit()
        self._drain_pending_target_refresh()

    def _on_target_refresh_failed(self, handle: object, failure: object) -> None:
        if handle is not self._target_refresh_handle:
            return
        report_errors = self._target_refresh_report_errors
        self._target_refresh_handle = None
        exception = getattr(failure, "exception", failure)
        LOGGER.error("后台性能目标刷新失败：%s", exception, exc_info=True)
        if report_errors:
            self._emit_result(False, f"刷新性能目标失败：{exception}")
        self.stateChanged.emit()
        self._drain_pending_target_refresh()

    def _apply_target_snapshot(
        self,
        snapshot: _RefreshSnapshot,
        include_processes: bool,
        report_errors: bool,
    ) -> None:
        if snapshot.discovery_error and report_errors:
            self._emit_result(False, f"发现 MCStudio 失败：{snapshot.discovery_error}")
        elif not snapshot.discovery_error:
            self._discovery = dict(snapshot.discovery)
        if include_processes and snapshot.processes is not None:
            self._install_processes(snapshot.processes)
        if snapshot.process_error and report_errors:
            self._emit_result(False, f"枚举 Minecraft 进程失败：{snapshot.process_error}")
        self._tracy.apply_probe_status(snapshot.tracy_status)

    def _install_processes(self, processes: list[ProcessDescriptor]) -> None:
        self._processes = list(processes)
        available_pids = {item.pid for item in self._processes}
        self._reconcile_selected_process(available_pids)

    def _drain_pending_target_refresh(self) -> None:
        if not self._target_refresh_pending:
            return
        auto_start = self._target_refresh_pending_auto
        include_processes = self._target_refresh_pending_processes
        force_discovery = self._target_refresh_force_discovery
        self._target_refresh_pending = False
        self._target_refresh_pending_auto = False
        self._target_refresh_pending_processes = False
        self._target_refresh_force_discovery = False
        QTimer.singleShot(
            0,
            lambda: self._start_target_refresh(
                auto_start=auto_start,
                force_discovery=force_discovery,
                include_processes=include_processes,
                report_errors=not auto_start,
            ),
        )

    def _refresh_processes(self, *, report_errors: bool = True) -> None:
        if self._sampler is None:
            self._processes = []
            self._selected_pid = 0
            return
        try:
            with self._sampler_lock:
                processes = self._sampler.list_candidates()
        except OSError as error:
            LOGGER.exception("枚举 Minecraft 进程失败")
            if report_errors:
                self._emit_result(False, f"枚举 Minecraft 进程失败：{error}")
            return
        self._install_processes(list(processes))

    def _reconcile_selected_process(self, available_pids: set[int]) -> None:
        if self._selected_pid in available_pids:
            return
        tracy_state = self._tracy.state
        tracy_needs_stop = (
            self._tracy.continuous_active and not tracy_state.get("stopRequested")
        )
        if self._monitoring or tracy_needs_stop or self._airperf.state.get("active"):
            self._stop_unified_monitoring(
                "目标进程已退出，监测正在结束",
                success=True,
                manual=False,
            )
        self._selected_pid = self._processes[0].pid if self._processes else 0
        self._auto_start_gate.reset("selected_process_changed")
        if self._auto_blocked_pid not in available_pids:
            self._auto_blocked_pid = 0
        self._last_sample = None

    @Slot(int)
    def selectProcess(self, pid: int) -> None:
        target = int(pid)
        if target == self._selected_pid:
            return
        available_pids = {item.pid for item in self._processes}
        if target not in available_pids:
            self._emit_result(False, f"进程 PID {target} 已不存在")
            return
        if self._monitoring or self._tracy.continuous_active or self._airperf.state.get("active"):
            self._stop_unified_monitoring("", manual=True)
        self._selected_pid = target
        self._last_sample = None
        self.clearHistory()

    @Slot()
    def startMonitoring(self) -> None:
        self._start_process_monitoring()

    def _start_process_monitoring(self) -> bool:
        if self._sampler is None:
            self._emit_result(False, "当前系统不支持 Windows 进程性能采样")
            return False
        if not self._selected_pid:
            self._emit_result(False, "请先启动并选择一个 ModPC/Minecraft 进程")
            return False
        self._monitoring = True
        self._timer.start()
        # 主线程只切换状态并提交任务，首次 reset 与采样由池线程完成。
        self._sample_reset_requested = True
        self.stateChanged.emit()
        self._schedule_process_sample()
        return self._monitoring

    @Slot()
    def stopMonitoring(self) -> None:
        self._stop_monitoring("监测已停止")

    @Slot()
    def startUnifiedMonitoring(self) -> None:
        self._start_unified_monitoring(automatic=False)

    def _start_unified_monitoring(self, *, automatic: bool) -> bool:
        if self._monitoring or self._tracy.continuous_active or self._airperf.state.get("active"):
            if not automatic:
                self._emit_result(False, "持续监测已经在运行")
            return False
        if self._sampler is None or not self._selected_pid:
            if not automatic:
                self._start_process_monitoring()
            return False
        self._reset_session_metrics()
        if not self._tracy.start_continuous(refresh=False):
            return False
        if not self._start_process_monitoring():
            self._tracy.stop_continuous()
            return False
        self._start_airperf_monitoring()
        self._auto_blocked_pid = 0
        mode = "自动" if automatic else "手动"
        self._emit_result(True, f"{mode}持续监测已开始，退出游戏或点击停止后生成报告")
        return True

    @Slot()
    def stopUnifiedMonitoring(self) -> None:
        self._stop_unified_monitoring(
            "正在停止并完成当前 Tracy 窗口",
            manual=True,
        )

    def _stop_unified_monitoring(
        self,
        message: str,
        *,
        success: bool = True,
        manual: bool,
    ) -> None:
        self._auto_start_gate.reset("monitoring_stopped")
        if manual and self._selected_pid:
            self._auto_blocked_pid = self._selected_pid
        self._stop_monitoring("")
        self._airperf.stop()
        tracy_stopping = self._tracy.stop_continuous()
        if message:
            suffix = "" if tracy_stopping else "，报告已收口"
            self._emit_result(success, message + suffix)

    @Slot(bool)
    def setAutoMonitoring(self, enabled: bool) -> None:
        value = bool(enabled)
        if self._auto_monitoring == value:
            return
        self._auto_monitoring = value
        if value:
            self._auto_blocked_pid = 0
            self.refreshPerformanceTargetAsync()
        else:
            self.stateChanged.emit()

    def _reset_session_metrics(self) -> None:
        self._session_sample_count = 0
        self._session_cpu_total = 0.0
        self._session_cpu_peak = 0.0
        self._session_memory_peak = 0.0
        self._cpu_history = []
        self._memory_history = []
        self._sample_number = 0

    def _start_airperf_monitoring(self) -> None:
        tools = self._discovery.get("tools", {})
        airperf = tools.get("airperf", {}) if isinstance(tools, dict) else {}
        available = isinstance(airperf, dict) and bool(airperf.get("available"))
        if not self._airperf_monitor_injected and not available:
            self._airperf.mark_unavailable("未找到方块易测 AirPerf 运行组件")
            return
        root_value = str(self._discovery.get("root", "")).strip()
        target = next(
            (item for item in self._processes if item.pid == self._selected_pid),
            None,
        )
        if not root_value or target is None:
            return
        self._airperf.start(Path(root_value), target.pid, target.name)

    def _stop_monitoring(self, message: str, *, success: bool = True) -> None:
        self._timer.stop()
        self._sample_pending = False
        changed = self._monitoring
        self._monitoring = False
        if changed:
            self.stateChanged.emit()
        if message:
            self._emit_result(success, message)

    @Slot()
    def clearHistory(self) -> None:
        self._cpu_history = []
        self._memory_history = []
        self._sample_number = 0
        self.stateChanged.emit()

    def _sample_selected_process(self) -> None:
        """同步采样一次；仅供测试与兼容调用，生产周期采样走池任务。"""
        if not self._monitoring or self._sampler is None or not self._selected_pid:
            return
        try:
            with self._sampler_lock:
                sample = self._sampler.sample(self._selected_pid)
        except (OSError, ProcessLookupError) as error:
            failed_pid = self._selected_pid
            LOGGER.warning("采样进程 PID %s 失败：%s", failed_pid, error)
            self._refresh_processes(report_errors=False)
            available_pids = {item.pid for item in self._processes}
            if failed_pid not in available_pids:
                self.stateChanged.emit()
                return
            if self._tracy.continuous_active:
                self._stop_unified_monitoring(
                    f"目标进程不可用：{error}，监测正在结束",
                    success=False,
                    manual=False,
                )
            else:
                self._stop_monitoring(f"目标进程不可用：{error}", success=False)
            self.stateChanged.emit()
            return
        self._last_sample = sample
        self._append_sample(sample)
        self.stateChanged.emit()

    def _schedule_process_sample(self) -> None:
        """Schedule the periodic Win32 sample outside the Qt event loop."""

        if not self._monitoring or self._sampler is None or not self._selected_pid:
            return
        if self._sample_handle is not None:
            self._sample_pending = True
            return
        submission = self._submit_sample_task()
        if submission is None:
            return
        handle, pid, reset_first = submission
        self._sample_handle = handle
        handle.succeeded.connect(
            lambda result, task=handle, sample_pid=pid: self._on_sample_succeeded(
                task, sample_pid, result
            )
        )
        handle.failed.connect(
            lambda failure, task=handle, sample_pid=pid, initial=reset_first:
                self._on_sample_failed(task, sample_pid, initial, failure)
        )
        self.stateChanged.emit()

    def _submit_sample_task(self) -> tuple[object, int, bool] | None:
        """提交一次池采样任务；调度失败时在主线程结算监测状态。"""

        from prismqml import run_in_pool

        pid = self._selected_pid
        reset_first = self._sample_reset_requested
        try:
            handle = run_in_pool(
                _sample_process_task,
                self._sampler,
                pid,
                self._sampler_lock,
                reset_first,
            )
        except Exception as error:  # noqa: BLE001 - 调度失败必须停止采样
            LOGGER.exception("后台进程采样启动失败")
            self._sample_reset_requested = False
            self._stop_monitoring(f"目标进程不可用：{error}", success=False)
            return None
        self._sample_reset_requested = False
        return handle, pid, reset_first

    def _on_sample_succeeded(self, handle: object, pid: int, result: object) -> None:
        if handle is not self._sample_handle:
            return
        self._sample_handle = None
        if self._monitoring and pid == self._selected_pid and isinstance(result, ProcessSample):
            self._last_sample = result
            self._append_sample(result)
            self.stateChanged.emit()
        self._drain_pending_sample()

    def _on_sample_failed(
        self, handle: object, pid: int, initial: bool, failure: object
    ) -> None:
        if handle is not self._sample_handle:
            return
        self._sample_handle = None
        exception = getattr(failure, "exception", failure)
        LOGGER.warning("采样进程 PID %s 失败：%s", pid, exception)
        if self._monitoring and pid == self._selected_pid:
            if initial:
                self._handle_initial_sample_failure(pid, exception)
            elif self._tracy.continuous_active:
                self._stop_unified_monitoring(
                    f"目标进程不可用：{exception}，监测正在结束",
                    success=False,
                    manual=False,
                )
            else:
                self._stop_monitoring(f"目标进程不可用：{exception}", success=False)
        self.stateChanged.emit()
        self._drain_pending_sample()

    def _handle_initial_sample_failure(self, pid: int, error: object) -> None:
        """首次采样失败沿用原同步分支：先复核进程清单再决定停止方式。"""
        self._refresh_processes(report_errors=False)
        available_pids = {item.pid for item in self._processes}
        if pid not in available_pids:
            return
        if self._tracy.continuous_active:
            self._stop_unified_monitoring(
                f"目标进程不可用：{error}，监测正在结束",
                success=False,
                manual=False,
            )
            return
        self._stop_monitoring(f"目标进程不可用：{error}", success=False)

    def _drain_pending_sample(self) -> None:
        if not self._sample_pending:
            return
        self._sample_pending = False
        QTimer.singleShot(0, self._schedule_process_sample)

    def _append_sample(self, sample: ProcessSample) -> None:
        self._sample_number += 1
        label = str(self._sample_number)
        self._cpu_history.append({"label": label, "value": round(sample.cpu_percent, 2)})
        self._memory_history.append({"label": label, "value": round(sample.working_set_mb, 2)})
        self._cpu_history = self._cpu_history[-MAX_HISTORY_SAMPLES:]
        self._memory_history = self._memory_history[-MAX_HISTORY_SAMPLES:]
        if self._tracy.continuous_active:
            self._session_sample_count += 1
            self._session_cpu_total += sample.cpu_percent
            self._session_cpu_peak = max(self._session_cpu_peak, sample.cpu_percent)
            self._session_memory_peak = max(
                self._session_memory_peak,
                sample.working_set_mb,
            )

    @Slot()
    def refreshTracyStatus(self) -> None:
        self._tracy.refresh_status()
        self.stateChanged.emit()

    @Slot()
    def refreshPerformanceTarget(self) -> None:
        """持续刷新 ModPC 进程和 Tracy 状态，自动跟随晚启动或重启。"""
        if not str(self._discovery.get("root", "")).strip():
            self._discovery = self._locator.discover()
        self._refresh_processes(report_errors=False)
        self._tracy.refresh_status()
        self._start_automatic_monitoring_if_ready()
        self.stateChanged.emit()

    def _start_automatic_monitoring_if_ready(self) -> None:
        if not self._auto_monitoring:
            self._auto_start_gate.reset("automatic_monitoring_disabled")
            return
        available_pids = {item.pid for item in self._processes}
        if self._auto_blocked_pid:
            if self._auto_blocked_pid in available_pids:
                self._auto_start_gate.reset("manual_stop_blocked")
                return
            self._auto_blocked_pid = 0
        if not self._selected_pid:
            self._auto_start_gate.reset("target_missing")
            return
        if self._tracy.continuous_active or self._airperf.state.get("active"):
            return
        tracy_state = self._tracy.state
        target = next(
            (item for item in self._processes if item.pid == self._selected_pid),
            None,
        )
        if target is None:
            self._auto_start_gate.reset("selected_target_missing")
            return
        tracy_ready = bool(
            tracy_state.get("binAvailable") and tracy_state.get("reachable")
        )
        professional_ready = self._auto_start_gate.observe(
            target.pid,
            target.name,
            tracy_ready,
        )
        if not professional_ready:
            return
        if self._start_unified_monitoring(automatic=True):
            self._auto_start_gate.mark_started(bool(self._airperf.state.get("active")))

    @Slot(int, str, str)
    def captureTracy(self, seconds: int, name_contains: str, label: str) -> None:
        self._tracy.capture(seconds, name_contains, label, refresh=False)

    @Slot()
    def captureTracyQuick(self) -> None:
        self._tracy.quick_capture(refresh=False)

    @Slot(str)
    def selectTracyCapture(self, capture_id: str) -> None:
        self._tracy.select_capture(capture_id)

    @Slot(str)
    def selectTracyBaseline(self, capture_id: str) -> None:
        self._tracy.select_baseline(capture_id)

    @Slot(str)
    def selectTracyComparison(self, capture_id: str) -> None:
        self._tracy.select_comparison(capture_id)

    @Slot(str)
    def compareTracyCaptures(self, name_contains: str) -> None:
        self._tracy.compare(name_contains)

    @Slot()
    def clearTracyCaptures(self) -> None:
        self._tracy.clear()

    @Slot()
    def launchTracy(self) -> None:
        self._launch_tool("tracy", "方块探针（Tracy）")

    @Slot()
    def launchAirPerf(self) -> None:
        self._launch_tool("airperf", "方块易测（AirPerf）")

    def _launch_tool(self, key: str, display_name: str) -> None:
        tool = self._discovery.get("tools", {}).get(key, {})
        path = Path(str(tool.get("path", ""))) if tool.get("path") else None
        if not path or not tool.get("available") or not path.is_file():
            self._emit_result(False, f"未找到 {display_name}，请安装 MCStudio 或配置 {MCSTUDIO_ROOT_ENV}")
            return
        try:
            launched = self._launcher(path)
        except OSError as error:
            LOGGER.exception("启动官方性能工具失败：%s", path)
            self._emit_result(False, f"启动 {display_name} 失败：{error}")
            return
        self._emit_result(launched, f"已启动 {display_name}" if launched else f"启动 {display_name} 失败")

    @Slot(str)
    def copyProfileSnippet(self, kind: str) -> None:
        snippet = PROFILE_SNIPPETS.get(kind)
        if snippet is None:
            self._emit_result(False, "未知的性能分析脚本类型")
            return
        try:
            self._clipboard_setter(snippet)
        except (OSError, RuntimeError) as error:
            LOGGER.exception("复制性能分析脚本失败")
            self._emit_result(False, f"复制失败：{error}")
            return
        label = "CPU" if kind == "cpu" else "内存"
        self._emit_result(True, f"已复制服务端 {label} 分析脚本")

    def _emit_result(self, success: bool, message: str) -> None:
        self.result.emit({"success": success, "message": message})
