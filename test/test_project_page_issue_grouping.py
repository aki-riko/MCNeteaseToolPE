# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""工程处理页审核问题的同类合并显示契约与离屏渲染回归测试。"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[1]
PAGE = REPO_ROOT / "qml" / "ProjectPage.qml"

# 离屏渲染探针：不经过 f-string，避免与 QML 的 JS 花括号互相转义。
OFFSCREEN_SCRIPT = r'''
import json
import os
import sys
import time

sys.path.insert(0, r"__REPO_ROOT__")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Q_ARG, QMetaObject, QObject, Q_RETURN_ARG, Qt, QUrl
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
from PySide6.QtQuick import QQuickItem, QQuickWindow
from PySide6.QtWidgets import QApplication
from prismqml import register_types
from prismqml.python.core.engine import EngineManager

app = QApplication.instance() or QApplication([])
engine = QQmlApplicationEngine()
EngineManager.set_engine(engine)
register_types(engine)
component = QQmlComponent(engine, QUrl.fromLocalFile(r"__PAGE__"))
assert not component.isError(), [error.toString() for error in component.errors()]
page = component.create()
assert isinstance(page, QQuickItem), [error.toString() for error in component.errors()]
window = QQuickWindow()
window.resize(1000, 720)
page.setParentItem(window.contentItem())
page.setWidth(1000)
page.setHeight(720)
window.show()
app.processEvents()


def pump(rounds=400):
    # issueAppendTimer 有真实时间间隔，必须让事件循环走够时间才能装完分组。
    deadline = time.monotonic() + 0.25
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)
    for _ in range(rounds):
        app.processEvents()


def install(payload):
    assert QMetaObject.invokeMethod(
        page, "installIssues", Qt.ConnectionType.DirectConnection, Q_ARG("QVariant", payload)
    )
    pump()


def toggle(key):
    assert QMetaObject.invokeMethod(
        page, "toggleIssueGroup", Qt.ConnectionType.DirectConnection, Q_ARG("QVariant", key)
    )
    pump(60)


def snapshot():
    result = QMetaObject.invokeMethod(
        page,
        "issueGroupDigest",
        Qt.ConnectionType.DirectConnection,
        Q_RETURN_ARG("QVariant"),
    )
    assert result is not None
    return json.loads(str(result))


issues = []
for index in range(10):
    issues.append({
        "code": 33,
        "codeName": "AudioReviewError 音效审核",
        "severity": "error",
        "title": "OGG 音效码率超过128kbps",
        "detail": str(320000 - index * 8000),
        "path": "resource_pack/sounds/ep" + str(index) + ".ogg",
    })
issues.append({
    "code": 33,
    "codeName": "AudioReviewError 音效审核",
    "severity": "error",
    "title": "音效不是 OGG 格式",
    "detail": ".wav",
    "path": "resource_pack/sounds/legacy.wav",
})
issues.append({
    "code": 33,
    "codeName": "AudioReviewError 音效审核",
    "severity": "error",
    "title": "OGG 音效码率超过128kbps",
    "detail": "192000",
    "path": "resource_pack/sounds/ep0.ogg",
})
issues.append({
    "code": 41,
    "codeName": "PerformanceRiskWarning 性能风险警告（非拒审判据）",
    "severity": "warning",
    "title": "Python UI 性能风险警告",
    "detail": "onUpdate 每帧调用",
    "path": "behavior_pack/Script_NeteaseMod/ModMain.py",
})

install(issues)
assert page.property("totalIssueCount") == 13, page.property("totalIssueCount")

data = snapshot()
assert data["classCount"] == 3, data
assert data["total"] == 13, data
rows = data["rows"]
assert [row["title"] for row in rows] == [
    "OGG 音效码率超过128kbps",
    "音效不是 OGG 格式",
    "Python UI 性能风险警告",
], rows
assert rows[0]["count"] == 11, rows[0]
assert rows[0]["pathCount"] == 10, rows[0]
assert rows[0]["heading"].endswith("（合并 11 项）"), rows[0]
assert rows[0]["policyText"].count("、") == 10, rows[0]
assert rows[1]["count"] == 1 and rows[1]["pathCount"] == 1, rows[1]
assert rows[1]["heading"].endswith("音效不是 OGG 格式"), rows[1]
assert rows[2]["severity"] == "warning" and rows[2]["count"] == 1, rows[2]
assert rows[0]["key"] != rows[1]["key"], rows
# 折叠时只直接列出前 8 条源文件，并提示其余条数。
assert rows[0]["expanded"] is False
assert len(rows[0]["pathsText"].split("\n")) == 8, rows[0]
assert rows[0]["toggleHint"] == "展开其余 2 项源文件", rows[0]
assert rows[0]["expandHint"] == "收起源文件列表", rows[0]
assert rows[1]["pathsText"] == "resource_pack/sounds/legacy.wav", rows[1]
assert rows[1]["toggleHint"] == "", rows[1]

key = rows[0]["key"]
toggle(key)
expanded = snapshot()["rows"][0]
assert expanded["expanded"] is True, expanded
assert len(expanded["pathsText"].split("\n")) == 10, expanded

toggle(key)
collapsed = snapshot()["rows"][0]
assert collapsed["expanded"] is False, collapsed
assert len(collapsed["pathsText"].split("\n")) == 8, collapsed

# 换一次结果后折叠状态必须复位，重新按 8 条折叠。
install(issues)
assert page.property("expandedIssueKeys").toVariant() == {}
assert len(snapshot()["rows"][0]["pathsText"].split("\n")) == 8

image = window.grabWindow()
assert not image.isNull()
window.close()
print("project page grouped issues ok")
'''


def test_project_page_merges_same_kind_issues() -> None:
    """分组键、合并字段与折叠交互必须同时存在于页面源码中。"""

    source = PAGE.read_text(encoding="utf-8")

    for contract in (
        # 分组键只取错误码/严重级别/问题标题：同类问题的不同详情与文件合并进同一项。
        'return [issue.code, issue.severity, issue.title].join("\\u001f")',
        '"details": detail,',
        '"paths": path',
        "function joinUnique(existing, value)",
        "group.paths = joinUnique(group.paths, path)",
        "group.details = joinUnique(group.details, detail)",
        # 数组角色会被 ListModel 包装成嵌套模型，展示文本因此在数据层生成。
        "function describeIssueGroup(group)",
        "group.collapsedPaths = collapsedPaths.join(\"\\n\")",
        'group.details === "" ? "" : group.details.split("\\n").join("、")',
        'qsTr("展开其余 %1 项源文件").arg(allPaths.length - limit)',
        'qsTr("收起源文件列表")',
        "function issueGroupDigest()",
        # 合并后仍保留原始条目总数，错误/警告计数不因合并而改变。
        "totalIssueCount = (issues || []).length",
        'qsTr("审核问题（%1 类，共 %2 项）")',
        'qsTr("（合并 %1 项）").arg(count)',
        # 委托按折叠状态渲染数据层给出的展示文本。
        "text: expandedPaths ? paths : collapsedPaths",
        "text: expandedPaths ? expandHint : toggleHint",
        "visible: expandedPaths ? expandHint !== \"\" : toggleHint !== \"\"",
        "readonly property bool expandedPaths: page.issueGroupExpanded(key)",
        "onClicked: page.toggleIssueGroup(key)",
        "property var expandedIssueKeys: ({})",
        "function toggleIssueGroup(key)",
    ):
        assert contract in source, contract


def test_project_page_renders_grouped_issues_offscreen() -> None:
    """在离屏窗口验证合并结果、折叠上限与展开/收起行为。"""

    script = (
        OFFSCREEN_SCRIPT.replace("__REPO_ROOT__", str(REPO_ROOT))
        .replace("__PAGE__", str(PAGE))
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
        check=False,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    assert "project page grouped issues ok" in result.stdout
