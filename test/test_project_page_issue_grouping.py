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


def set_expanded(key, expanded):
    assert QMetaObject.invokeMethod(
        page, "setIssueGroupExpanded", Qt.ConnectionType.DirectConnection,
        Q_ARG("QVariant", key), Q_ARG("QVariant", expanded),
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
issues.append({
    "code": 41,
    "codeName": "PerformanceRiskWarning 性能风险警告（非拒审判据）",
    "severity": "warning",
    "title": "Python UI 性能风险警告",
    "detail": "OnUiInitFinished（第 741 行）调用高成本操作：CreateUI, RegisterUI。"
              "这是静态风险提示，需用 Tracy/AirPerf 在真实玩法中确认。",
    "path": "behavior_pack/Script_NeteaseMod/ModSetupServer.py",
})

install(issues)
assert page.property("totalIssueCount") == 14, page.property("totalIssueCount")

data = snapshot()
assert data["classCount"] == 3, data
assert data["total"] == 14, data
rows = data["rows"]
assert [row["title"] for row in rows] == [
    "OGG 音效码率超过128kbps",
    "音效不是 OGG 格式",
    "Python UI 性能风险警告",
], rows
assert rows[0]["count"] == 11, rows[0]
assert rows[0]["heading"].endswith("（合并 11 项）"), rows[0]
assert rows[0]["heading"].startswith("AudioReviewError 音效审核"), rows[0]
assert len(rows[0]["rows"]) == 10, rows[0]
assert [item["path"] for item in rows[0]["rows"]][:2] == [
    "resource_pack/sounds/ep0.ogg",
    "resource_pack/sounds/ep1.ogg",
], rows[0]
# 组内每个源文件携带自身差异值与严重级别（同一文件重复出现只保留一次）。
assert len({item["path"] for item in rows[0]["rows"]}) == 10, rows[0]
assert rows[0]["rows"][0]["detail"] == "320000", rows[0]["rows"][0]
assert all(item["severity"] == "error" for item in rows[0]["rows"]), rows[0]
assert rows[0]["expanded"] is False, rows[0]
assert rows[1]["count"] == 1 and len(rows[1]["rows"]) == 1, rows[1]
assert rows[1]["heading"].startswith("AudioReviewError 音效审核"), rows[1]
assert rows[1]["heading"].endswith("（合并 1 项）") is False, rows[1]
assert rows[1]["rows"][0]["detail"] == "", rows[1]["rows"][0]
assert rows[1]["rows"][0]["path"] == "resource_pack/sounds/legacy.wav", rows[1]["rows"][0]
assert rows[2]["severity"] == "warning" and rows[2]["count"] == 2, rows[2]
assert rows[0]["key"] != rows[1]["key"], rows
assert rows[2]["rows"][0]["severity"] == "warning", rows[2]["rows"][0]
# 头部摘要：短摘要原样，超长策略说明按 maxIssueSummaryChars 兜底截断，
# 完整差异值随行保留。
assert len(rows[0]["summaryText"]) < 40, rows[0]
assert rows[0]["summaryText"].startswith("320000"), rows[0]
assert len(rows[2]["summaryText"]) <= 80, rows[2]
assert any(item["detail"].endswith("真实玩法中确认。") for item in rows[2]["rows"]), rows[2]

key = rows[0]["key"]
set_expanded(key, True)
expanded = snapshot()["rows"][0]
assert expanded["expanded"] is True, expanded
assert len(expanded["rows"]) == 10, expanded

set_expanded(key, False)
assert snapshot()["rows"][0]["expanded"] is False

# 换一次结果后展开状态必须复位。
install(issues)
assert page.property("expandedIssueKeys").toVariant() == {}
assert snapshot()["rows"][0]["expanded"] is False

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
        # 展示数据在数据层生成：一行一个源文件，附自身差异值与严重级别。
        "function describeIssueGroup(group)",
        '"path": allPaths[i],',
        '"detail": showRowDetail && i < allDetails.length ? allDetails[i] : "",',
        '"severity": group.severity,',
        "group.rows = rows",
        "function issueRowsOf(key)",
        "issueRowIndex = index",
        "function issueGroupDigest()",
        # 每个分组一个 Expander，展开内容逐行列出并用 Separator 分隔。
        "delegate: Expander {",
        "expanded: page.issueGroupExpanded(model.key)",
        "contentPadding: Enums.spacing.m",
        "onToggled: function (isExpanded) {",
        "page.setIssueGroupExpanded(model.key, isExpanded)",
        "model: issueGroupExpander.groupRows",
        "text: modelData.path",
        "text: modelData.detail",
        "Separator {",
        "type: Enums.separator.horizontal",
        # 展开区排版：行内容与分隔线之间留白，尾部提示用引擎封装的超链接样式。
        "spacing: Enums.spacing.xs",
        'objectName: "issueGroupMoreLink"',
        "type: Enums.label.type_hyperlink",
        "underlineOnHover: false",
        "topPadding: Enums.spacing.s",
        "onClicked: page.setIssueGroupExpanded(model.key, false)",
        # 头部标题/副标题折行显示。
        "wrapHeaderText: true",
        # 委托里必须用 model.xxx 访问与 Expander 属性同名的角色，否则会自引用。
        "title: model.headingText",
        "content: model.summaryText",
        # 分隔线只画在两项之间，最后一项后面不留线。
        "visible: index < issueGroupExpander.groupRows.length - 1",
        # 头部标题/摘要按像素宽度省略：引擎头部的两个 Label 都没有宽度约束。
        "readonly property int issueHeadingMaxWidth: 380",
        "readonly property int issueSummaryMaxWidth: 440",
        "issueHeadingMetrics.elidedText(",
        "issueSummaryMetrics.elidedText(text, Text.ElideRight, issueSummaryMaxWidth)",
        "function summarizedIssueDetail(details)",
        # 合并后仍保留原始条目总数，错误/警告计数不因合并而改变。
        "totalIssueCount = (issues || []).length",
        'qsTr("审核问题（%1 类，共 %2 项）")',
        'qsTr("（合并 %1 项）").arg(group.count)',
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
