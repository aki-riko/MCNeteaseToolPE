# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""MCP 进程生命周期回归测试：停止定时器悬空访问与启动超时结算。"""

from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QProcess

import src.mcp_server_backend as mcp_backend_module
from src.mcp_server_backend import McpServerBackend


class _FakeSignal:
    """记录回调的假信号，由测试手动触发。"""

    def __init__(self) -> None:
        self.callbacks: list = []

    def connect(self, callback) -> None:
        self.callbacks.append(callback)

    def emit(self, *args) -> None:
        for callback in list(self.callbacks):
            callback(*args)


class _FakeTimer:
    """替身 QTimer：可手动 fire，并记录 stop/deleteLater。"""

    instances: list["_FakeTimer"] = []

    def __init__(self, parent=None) -> None:
        self.parent = parent
        self.interval = 0
        self.single_shot = False
        self.active = False
        self.deleted = False
        self.timeout = _FakeSignal()
        _FakeTimer.instances.append(self)

    def setSingleShot(self, flag: bool) -> None:
        self.single_shot = flag

    def start(self, interval: int | None = None) -> None:
        if interval is not None:
            self.interval = interval
        self.active = True

    def stop(self) -> None:
        self.active = False

    def deleteLater(self) -> None:
        self.deleted = True
        self.active = False

    def fire(self) -> None:
        self.active = False
        self.timeout.emit()


class _FakeProcess:
    """替身 QProcess：模拟存活/已销毁状态与 kill 次数。"""

    def __init__(self, state=QProcess.ProcessState.Running) -> None:
        self._state = state
        self.finished = _FakeSignal()
        self.state_calls = 0
        self.terminated = 0
        self.killed = 0
        self.deleted = False
        self.guard = False

    def state(self):
        self.state_calls += 1
        if self.guard:
            raise RuntimeError("Internal C++ object already deleted")
        return self._state

    def terminate(self) -> None:
        self.terminated += 1

    def kill(self) -> None:
        self.killed += 1

    def deleteLater(self) -> None:
        self.deleted = True


def _make_backend(monkeypatch, *, valid: bool = True) -> McpServerBackend:
    """构造不自动启动的后端，并让 shiboken6.isValid 可控。"""
    _FakeTimer.instances.clear()
    monkeypatch.setattr(mcp_backend_module, "QTimer", _FakeTimer)
    monkeypatch.setattr(
        mcp_backend_module,
        "shiboken6",
        SimpleNamespace(isValid=lambda _obj: valid),
    )
    return McpServerBackend(auto_start=False)


def test_stop_timer_skips_process_released_before_timeout(monkeypatch) -> None:
    backend = _make_backend(monkeypatch)
    process = _FakeProcess(QProcess.ProcessState.Running)
    backend._process = process
    backend._set_state(starting=False, running=True)

    backend.stop()
    assert process.terminated == 1
    timer = backend._stop_timer
    assert timer is not None and timer.active is True

    # 进程在超时前正常退出，settle 必须取消定时器
    backend._settle_process("MCP 服务器已停止", "info")
    assert backend._process is None
    assert timer.active is False
    assert timer.deleted is True

    # 即使回调仍被触发，也不得再访问已释放的 QProcess
    process.guard = True
    calls_before = process.state_calls
    timer.fire()
    assert process.state_calls == calls_before
    assert process.killed == 0
    assert backend.status == "MCP 服务器已停止"


def test_stop_timer_skips_invalid_shiboken_object(monkeypatch) -> None:
    # shiboken6.isValid(process) 为 False 时也要直接返回
    backend = _make_backend(monkeypatch, valid=False)
    process = _FakeProcess()
    backend._process = process
    backend._set_state(starting=False, running=True)

    backend.stop()
    timer = backend._stop_timer
    assert timer is not None
    calls_before = process.state_calls
    timer.fire()
    assert process.state_calls == calls_before
    assert process.killed == 0


def test_start_timeout_settles_exactly_once(monkeypatch) -> None:
    backend = _make_backend(monkeypatch)
    process = _FakeProcess(QProcess.ProcessState.Running)
    backend._process = process
    backend._set_state(starting=True, running=False)
    backend._set_status("正在启动：test")
    logs: list[tuple[str, str]] = []
    backend.logMessage.connect(lambda text, level: logs.append((text, level)))

    backend._arm_start_timer()
    timer = backend._start_timer
    assert timer is not None
    assert timer.interval == mcp_backend_module.MCP_START_TIMEOUT_MS
    assert timer.single_shot is True
    timer.fire()

    assert process.killed == 1
    assert backend._process is None
    assert backend.starting is False and backend.running is False
    assert logs and logs[-1][1] == "error"
    assert "启动超时" in logs[-1][0]
    settled_status = backend.status

    # 重复触发定时器或迟到的 finished 信号都不得再次结算
    timer.fire()
    backend._on_process_finished(1, QProcess.ExitStatus.CrashExit)
    assert len(logs) == 1
    assert backend.status == settled_status


def test_ready_marker_cancels_start_timer(monkeypatch) -> None:
    backend = _make_backend(monkeypatch)
    process = _FakeProcess()
    backend._process = process
    backend._set_state(starting=True, running=False)
    backend._arm_start_timer()
    timer = backend._start_timer
    assert timer is not None

    backend._handle_stderr_line(
        "INFO:     Uvicorn running on http://127.0.0.1:8765 (Press CTRL+C to quit)"
    )

    assert backend.running is True and backend.starting is False
    assert backend._start_timer is None
    assert timer.active is False and timer.deleted is True

    # 就绪后定时器即使迟到触发，也不得结束正在运行的进程
    process.guard = True
    calls_before = process.state_calls
    timer.fire()
    assert process.state_calls == calls_before
    assert backend.running is True


def test_launch_arms_start_timer_and_stop_cancels_it(monkeypatch) -> None:
    backend = _make_backend(monkeypatch)

    class _FakeLaunchProcess:
        ProcessState = QProcess.ProcessState
        ProcessChannelMode = QProcess.ProcessChannelMode
        created: list["_FakeLaunchProcess"] = []

        def __init__(self, parent=None) -> None:
            self.parent = parent
            self.readyReadStandardOutput = _FakeSignal()
            self.readyReadStandardError = _FakeSignal()
            self.errorOccurred = _FakeSignal()
            self.finished = _FakeSignal()
            self.running = False
            self.terminated = False
            self.deleted = False
            _FakeLaunchProcess.created.append(self)

        def setProgram(self, _program) -> None:
            pass

        def setArguments(self, _arguments) -> None:
            pass

        def setProcessEnvironment(self, _environment) -> None:
            pass

        def setProcessChannelMode(self, _mode) -> None:
            pass

        def start(self) -> None:
            self.running = True

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.running = False

        def state(self):
            if self.running:
                return self.ProcessState.Running
            return self.ProcessState.NotRunning

        def deleteLater(self) -> None:
            self.deleted = True

    monkeypatch.setattr(mcp_backend_module, "QProcess", _FakeLaunchProcess)
    monkeypatch.setattr(
        mcp_backend_module,
        "QProcessEnvironment",
        SimpleNamespace(
            systemEnvironment=lambda: SimpleNamespace(insert=lambda _n, _v: None)
        ),
    )

    assert backend.start() is True
    process = _FakeLaunchProcess.created[0]
    start_timer = backend._start_timer
    assert start_timer is not None
    assert start_timer.interval == mcp_backend_module.MCP_START_TIMEOUT_MS
    assert backend.starting is True

    backend.stop()
    assert backend._stop_timer is not None
    assert start_timer.active is False and start_timer.deleted is True
    assert backend._start_timer is None
    assert process.terminated is True
