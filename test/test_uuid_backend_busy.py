# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""UUID 独立执行的忙碌状态与调度失败回归测试。"""

from __future__ import annotations

import prismqml
from PySide6.QtCore import QObject, Signal

from src.uuid_backend import UuidBackend


class _FakeHandle(QObject):
    succeeded = Signal(object)
    failed = Signal(object)


def _install_pool(monkeypatch) -> tuple[list[tuple[object, ...]], list[_FakeHandle]]:
    calls: list[tuple[object, ...]] = []
    handles: list[_FakeHandle] = []

    def fake_run_in_pool(operation, *arguments):
        handle = _FakeHandle()
        calls.append((operation, *arguments))
        handles.append(handle)
        return handle

    monkeypatch.setattr(prismqml, "run_in_pool", fake_run_in_pool)
    return calls, handles


def test_generate_marks_busy_and_rejects_reentry(monkeypatch) -> None:
    calls, handles = _install_pool(monkeypatch)
    backend = UuidBackend()
    levels: list[str] = []
    results: list[tuple[object, ...]] = []
    backend.logMessage.connect(lambda _text, level: levels.append(level))
    backend.finished.connect(lambda *args: results.append(args))

    backend.generate("C:/project")
    assert backend.busy is True
    assert len(calls) == 1

    # 独立执行期间再次点击不得提交第二个任务。
    backend.generate("C:/project")
    assert len(calls) == 1
    assert levels[-1] == "warn"
    assert results == []

    handles[0].succeeded.emit((True, 2, "完成,共重写 2 个 manifest 的 UUID", []))
    assert backend.busy is False
    assert results[-1] == (True, 2, "完成,共重写 2 个 manifest 的 UUID")


def test_generate_finishes_when_pool_rejects_task(monkeypatch) -> None:
    def reject(_operation, *_arguments):
        raise RuntimeError("线程池已关闭")

    monkeypatch.setattr(prismqml, "run_in_pool", reject)
    backend = UuidBackend()
    results: list[tuple[object, ...]] = []
    backend.finished.connect(lambda *args: results.append(args))

    backend.generate("C:/project")

    assert backend.busy is False
    assert len(results) == 1
    assert results[0][0] is False
    assert "线程池已关闭" in str(results[0][2])


def test_analyze_clears_busy_after_completion(monkeypatch) -> None:
    calls, handles = _install_pool(monkeypatch)
    backend = UuidBackend()
    analyzed: list[tuple[object, ...]] = []
    backend.analyzed.connect(lambda *args: analyzed.append(args))

    backend.analyze("C:/project")
    assert backend.busy is True

    handles[0].succeeded.emit(("addons", ["资源包"], [("info", "预览完成")]))
    assert backend.busy is False
    assert analyzed == [("addons", ["资源包"])]
    assert len(calls) == 1


def test_task_failure_clears_busy(monkeypatch) -> None:
    _calls, handles = _install_pool(monkeypatch)
    backend = UuidBackend()
    results: list[tuple[object, ...]] = []
    backend.finished.connect(lambda *args: results.append(args))

    backend.generate("C:/project")
    handles[0].failed.emit(RuntimeError("读取失败"))

    assert backend.busy is False
    assert results[-1][0] is False
    assert "读取失败" in str(results[-1][2])
