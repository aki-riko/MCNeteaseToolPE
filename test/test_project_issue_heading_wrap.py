# coding: utf-8
# SPDX-License-Identifier: GPL-3.0-or-later
"""工程处理页静态契约：审核问题头部由引擎折行，处理记录有显式上限。

仅做源文本断言，不加载 QML 引擎、不启动窗口。
"""

from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PAGE = REPO_ROOT / "qml" / "ProjectPage.qml"


def _source() -> str:
    return PAGE.read_text(encoding="utf-8")


def _function_body(source: str, signature: str) -> str:
    """取出从 function 签名到下一个顶层 function 之间的文本。"""

    start = source.index(signature)
    end = source.find("\n    function ", start + len(signature))
    return source[start:] if end < 0 else source[start:end]


def test_heading_defers_wrapping_to_engine_not_manual_elision() -> None:
    """标题交给 wrapHeaderText 折行，不再用 FontMetrics 预省略。"""

    source = _source()

    # 引擎 Expander 头部仍开启折行。
    assert "wrapHeaderText: true" in source

    # 标题直接拼接「（合并 N 项）」后缀，不经过 elidedText。
    assert 'group.headingText = group.codeName + " · " + group.title' in source
    assert 'qsTr("（合并 %1 项）").arg(group.count)' in source
    describe_body = _function_body(source, "function describeIssueGroup(group)")
    assert "elidedText" not in describe_body
    assert "issueHeadingMetrics" not in describe_body

    # 标题专属的 FontMetrics 与像素宽度上限已清理，不留死代码。
    assert "issueHeadingMetrics" not in source
    assert "issueHeadingMaxWidth" not in source


def test_summary_defers_wrapping_to_engine_and_keeps_detail_suffix() -> None:
    """摘要同样由 Expander content 折行，不再预省略；聚合后缀保留。"""

    source = _source()

    assert "function summarizedIssueDetail(details)" in source
    summary_body = _function_body(source, "function summarizedIssueDetail(details)")
    assert "elidedText" not in summary_body
    # 「等 N 个取值」聚合说明仍保留，完整差异值随行展示。
    assert 'qsTr(" 等 %1 个取值")' in summary_body

    # 摘要专属的 FontMetrics 与像素宽度上限已清理。
    assert "issueSummaryMetrics" not in source
    assert "issueSummaryMaxWidth" not in source

    # 进度状态仍需要 FontMetrics 省略，确认没有被整体删除。
    assert "progressStatusFontMetrics.elidedText(" in source


def test_log_model_has_explicit_limit_and_trims_oldest_entries() -> None:
    """日志模型有 2000 条上限，append 后从头部裁剪，保持顺序。"""

    source = _source()

    assert "readonly property int logEntryLimit: 2000" in source
    assert 'logModel.append({ "text": text, "level": level })' in source

    # append 路径计算超出量并从头部移除最早记录。
    assert "var excess = logModel.count - page.logEntryLimit" in source
    assert "logModel.remove(0)" in source
    assert source.index("logModel.append") < source.index("logModel.remove(0)")

    # 只保留下限相关的变更：日志卡仍按原有级别配色渲染。
    assert 'model: logModel' in source
    assert 'model.level === "error"' in source
    assert 'model.level === "warn"' in source
    assert 'model.level === "success"' in source
