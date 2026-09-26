# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
# 手动诊断脚本：用真实工程的审核结果验证工程处理页的同类合并显示。
# 用法：python test/_project_issue_grouping_real_data.py <真实工程目录> [截图路径]
# Manual probe: render the project page with a real audit result (read-only scan).

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

project_dir = sys.argv[1] if len(sys.argv) > 1 else ""
screenshot = sys.argv[2] if len(sys.argv) > 2 else ""

from PySide6.QtCore import Q_ARG, QMetaObject, Q_RETURN_ARG, Qt, QUrl  # noqa: E402
from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent  # noqa: E402
from PySide6.QtQuick import QQuickItem, QQuickWindow  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from prismqml import register_types  # noqa: E402
from prismqml.python.core.engine import EngineManager  # noqa: E402

from src.audit_backend import _prepare_audit  # noqa: E402
from src.pack_scanner import scan  # noqa: E402

if not project_dir or not Path(project_dir).is_dir():
    raise SystemExit(f"需要真实工程目录: {project_dir!r}")

_prepare_audit(project_dir)
issues = [issue.as_dict() for issue in scan(project_dir)]
distinct = {(item["code"], item["severity"], item["title"]) for item in issues}
print(f"真实条目 {len(issues)} 项 → 同类 {len(distinct)} 组")

app = QApplication.instance() or QApplication([])
engine = QQmlApplicationEngine()
EngineManager.set_engine(engine)
register_types(engine)
component = QQmlComponent(engine, QUrl.fromLocalFile(str(REPO_ROOT / "qml" / "ProjectPage.qml")))
assert not component.isError(), [error.toString() for error in component.errors()]
page = component.create()
assert isinstance(page, QQuickItem), [error.toString() for error in component.errors()]
window = QQuickWindow()
window.resize(1000, 1080)
page.setParentItem(window.contentItem())
page.setWidth(1000)
page.setHeight(1080)
window.show()
app.processEvents()


def pump(seconds: float = 0.3) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)


def digest() -> dict:
    result = QMetaObject.invokeMethod(
        page, "issueGroupDigest", Qt.ConnectionType.DirectConnection,
        Q_RETURN_ARG("QVariant"),
    )
    assert result is not None
    return json.loads(str(result))


def set_expanded(key: str, expanded: bool) -> None:
    assert QMetaObject.invokeMethod(
        page, "setIssueGroupExpanded", Qt.ConnectionType.DirectConnection,
        Q_ARG("QVariant", key), Q_ARG("QVariant", expanded),
    )
    pump(0.1)


assert QMetaObject.invokeMethod(
    page, "installIssues", Qt.ConnectionType.DirectConnection, Q_ARG("QVariant", issues)
)
pump()

data = digest()
assert data["total"] == len(issues), data["total"]
assert data["classCount"] == len(distinct), data["classCount"]
assert sum(row["count"] for row in data["rows"]) == len(issues)
for row in data["rows"]:
    assert row["expanded"] is False, row
    assert sum(1 for item in row["rows"] if item["path"] != "") == len(row["rows"]), row
    assert all(item["groupKey"] == row["key"] for item in row["rows"]), row
    assert len({item["path"] for item in row["rows"]}) == len(row["rows"]), row
    print(
        f"  {row['count']:4d} 项 / {len(row['rows']):3d} 行（每行一个源文件）  {row['heading']}"
    )
    if row["summaryText"]:
        print(f"        副标题：{row['summaryText'][:70]}")
    if row["moreText"]:
        print(f"        {row['moreText']}")

# 展开后逐行数据必须完整、与头部计数一致，并能收起复位。
first = data["rows"][0]
set_expanded(first["key"], True)
expanded = digest()["rows"][0]
assert expanded["expanded"] is True, expanded
assert len(expanded["rows"]) == len(first["rows"]), expanded
assert [item["path"] for item in expanded["rows"]] == [item["path"] for item in first["rows"]]
set_expanded(first["key"], False)
assert digest()["rows"][0]["expanded"] is False

if screenshot:
    assert window.grabWindow().save(screenshot), screenshot
    print(f"截图: {screenshot}")
window.close()
print("real data grouping ok")
