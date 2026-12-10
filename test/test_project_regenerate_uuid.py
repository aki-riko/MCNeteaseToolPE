# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""工程处理页“更换 UUID”入口的静态契约。"""

from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PAGE = REPO_ROOT / "qml" / "ProjectPage.qml"


def _source() -> str:
    return PAGE.read_text(encoding="utf-8")


def test_regenerate_uuid_button_sits_next_to_one_click_run() -> None:
    source = _source()

    assert 'objectName: "oneClickRunButton"' in source
    assert 'objectName: "regenerateUuidsButton"' in source
    assert 'text: qsTr("更换 UUID")' in source
    assert "onClicked: uuidConfirmDialog.open()" not in source
    assert "page.uuidOnlyRequested = true" in source
    # 一键流程进行中或 UUID 任务执行中不再显示独立入口。
    assert "visible: !page.busy && !page.uuidBusy" in source


def test_regenerate_uuid_runs_immediately_without_confirmation() -> None:
    source = _source()

    assert "uuidConfirmDialog" not in source
    assert "ConfirmDialog {" not in source
    assert "page.uuidOnlyRequested = true" in source
    assert "backend.uuidBackend.generate(page.projectDir)" in source


def test_regenerate_uuid_result_uses_titled_toast_top_right() -> None:
    source = _source()

    assert "target: page.backend && page.backend.uuidBackend" in source
    assert "if (!page.uuidOnlyRequested) return" in source
    assert 'uuidToast.title = success ? qsTr("UUID 已更换") : qsTr("UUID 更换失败")' in source
    assert "uuidToast.message = message" in source
    assert "position: Enums.notification.posTopRight" in source
    assert 'uuidToast.show(message, success ? "success" : "error")' in source
    # 独立操作不得复用审核结果状态。
    assert "page.hasResult = true" not in source.split("function onFinished(success, _changed, message)")[1]
