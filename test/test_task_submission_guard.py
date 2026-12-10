# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""后台任务提交失败时 busy 必须复位并发出失败信号的回归测试。

这些测试只 monkeypatch 调度入口，不运行真实后台任务。
"""

from __future__ import annotations

import prismqml

from src.cleanup_backend import CleanupBackend
from src.level_dat_backend import LevelDatBackend


def _raise_submission_error(*_args, **_kwargs):
    """模拟线程池拒绝任务（关闭中或线程创建失败）。"""

    raise RuntimeError("任务池已关闭")


def test_cleanup_scan_submission_failure_settles_busy(monkeypatch) -> None:
    monkeypatch.setattr(prismqml, "run_in_pool", _raise_submission_error)
    backend = CleanupBackend()
    levels: list[str] = []
    scans: list[tuple[object, ...]] = []
    backend.logMessage.connect(lambda _text, level: levels.append(level))
    backend.scanned.connect(lambda *args: scans.append(args))

    backend.scan("C:/project")

    assert backend.busy is False
    assert scans == [([], 0)]
    assert levels[-1] == "error"


def test_cleanup_clean_submission_failure_settles_busy(monkeypatch) -> None:
    monkeypatch.setattr(prismqml, "run_in_pool", _raise_submission_error)
    backend = CleanupBackend()
    levels: list[str] = []
    finished: list[tuple[object, ...]] = []
    backend.logMessage.connect(lambda _text, level: levels.append(level))
    backend.finished.connect(lambda *args: finished.append(args))

    backend.clean("C:/project")

    assert backend.busy is False
    assert levels[-1] == "error"
    assert len(finished) == 1
    success, removed, freed, message = finished[0]
    assert success is False
    assert removed == 0
    assert freed == 0
    assert "清理失败" in message


def test_level_dat_load_submission_failure_settles_busy(monkeypatch) -> None:
    monkeypatch.setattr(prismqml, "run_in_pool", _raise_submission_error)
    backend = LevelDatBackend()
    failures: list[str] = []
    backend.failed.connect(failures.append)

    backend.load("C:/world/level.dat")

    assert backend.busy is False
    assert len(failures) == 1
    assert "读取 level.dat 失败" in failures[0]


def test_level_dat_save_submission_failure_settles_busy(monkeypatch) -> None:
    monkeypatch.setattr(prismqml, "run_in_pool", _raise_submission_error)
    backend = LevelDatBackend()
    failures: list[str] = []
    backend.failed.connect(failures.append)

    backend.save("C:/world/level.dat", "fingerprint", [])

    assert backend.busy is False
    assert len(failures) == 1
    assert "保存 level.dat 失败" in failures[0]


def test_level_dat_extra_data_save_submission_failure_settles_busy(monkeypatch) -> None:
    monkeypatch.setattr(prismqml, "run_in_pool", _raise_submission_error)
    backend = LevelDatBackend()
    failures: list[str] = []
    backend.failed.connect(failures.append)

    backend.saveExtraData("C:/world/level.dat", "30", "fingerprint", [])

    assert backend.busy is False
    assert len(failures) == 1
    assert "保存世界数据失败" in failures[0]


def test_level_dat_filter_submission_failure_reports_without_busy_lock(monkeypatch) -> None:
    monkeypatch.setattr(prismqml, "run_in_pool", _raise_submission_error)
    backend = LevelDatBackend()
    failures: list[str] = []
    backend.failed.connect(failures.append)
    backend._filter.rows = [{"path": "LevelName", "value": "原名称"}]

    backend.setFilter("level", [])

    assert backend.busy is False
    assert backend._filter.handle is None
    assert len(failures) == 1
    assert "筛选 level.dat 数据失败" in failures[0]
