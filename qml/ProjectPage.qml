// SPDX-License-Identifier: GPL-3.0-or-later
// One-click project workflow 统一工程一键处理页面
// Cleanup -> read-only audit -> UUID rewrite -> automatic ZIP packaging.
// 垃圾清理 → 只读打包审核 → UUID 重写 → 自动输出 ZIP。
import QtQuick
import QtQuick.Layouts
import QtQuick.Dialogs
import PrismQML

Item {
    id: page

    property var backend: null
    property string projectDir: ""
    property string projectKind: ""
    property bool hasResult: false
    property bool passed: false
    property bool processingFailed: false
    property int errorCount: 0
    property int warningCount: 0
    property string resultMessage: ""
    property var pendingIssues: []
    property int pendingIssueIndex: 0
    property int totalIssueCount: 0
    // 已展开全部源文件的同类问题分组键(默认折叠，只列出前若干条)。
    property var expandedIssueKeys: ({})
    readonly property int issueBatchSize: 24
    // 折叠时每个分组最多直接列出的源文件条数。
    readonly property int collapsedIssuePathLimit: 8
    readonly property bool busy: backend ? backend.busy : false

    FontMetrics {
        id: progressStatusFontMetrics
        font.family: Enums.fontFamily
        font.pixelSize: Enums.typography.body
    }

    function urlToPath(url) {
        var path = url.toString()
        path = path.replace(/^file:\/\/\//, "")
        return decodeURIComponent(path)
    }

    function formatProgress(value) {
        var numeric = Number(value)
        if (!isFinite(numeric)) numeric = 0
        var fixed = numeric.toFixed(2)
        return fixed.replace(/\.00$/, "").replace(/(\.\d)0$/, "$1") + "%"
    }

    function elideProgressStatus(value, availableWidth) {
        var status = value === null || value === undefined ? "" : String(value)
        return progressStatusFontMetrics.elidedText(
                    status, Text.ElideRight, Math.max(0, Number(availableWidth)))
    }

    // 同类问题分组键：同一错误码下的同一类问题合并为一项，与具体文件无关。
    function issueGroupKey(issue) {
        return [issue.code, issue.severity, issue.title].join("\u001f")
    }

    function joinUnique(existing, value) {
        if (value === "" || existing.indexOf(value) >= 0) return existing
        return existing === "" ? value : existing + "\n" + value
    }

    // 把逐文件的问题列表合并为“错误码 + 问题类型”分组，组内保留全部源文件与差异说明。
    // 行文本用 "\n" 分隔的字符串保存：ListModel 会把数组角色包装成嵌套模型，
    // 无法再调用 join/slice；显示文本直接在数据层生成，展示不依赖角色类型。
    // 折叠时只直接列出前 collapsedIssuePathLimit 条源文件。
    function groupedIssues(issues) {
        var groups = []
        var indexes = ({})
        var source = issues || []
        for (var i = 0; i < source.length; ++i) {
            var issue = source[i]
            var key = issueGroupKey(issue)
            var index = indexes[key]
            var path = issue.path === undefined || issue.path === null ? "" : String(issue.path)
            var detail = issue.detail === undefined || issue.detail === null ? "" : String(issue.detail)
            if (index === undefined) {
                indexes[key] = groups.length
                groups.push({
                    "key": key,
                    "code": issue.code,
                    "codeName": issue.codeName,
                    "severity": issue.severity,
                    "title": issue.title,
                    "count": 1,
                    "details": detail,
                    "paths": path
                })
                continue
            }
            var group = groups[index]
            group.count += 1
            group.paths = joinUnique(group.paths, path)
            group.details = joinUnique(group.details, detail)
        }
        for (var j = 0; j < groups.length; ++j)
            groups[j] = describeIssueGroup(groups[j])
        return groups
    }

    // 把分组补全为可直接渲染的展示文本，避免委托里再做一次数据整理。
    function describeIssueGroup(group) {
        var allPaths = group.paths === "" ? [] : group.paths.split("\n")
        var limit = collapsedIssuePathLimit
        var collapsedPaths = allPaths.slice(0, Math.min(allPaths.length, limit))
        group.pathCount = allPaths.length
        group.collapsedPaths = collapsedPaths.join("\n")
        group.policyText = group.details === "" ? "" : group.details.split("\n").join("、")
        group.toggleHint = allPaths.length > limit
                             ? qsTr("展开其余 %1 项源文件").arg(allPaths.length - limit) : ""
        group.expandHint = allPaths.length > limit ? qsTr("收起源文件列表") : ""
        return group
    }

    // 某个分组是否已展开全部源文件。
    function issueGroupExpanded(key) {
        return expandedIssueKeys[key] === true
    }

    // 只读摘要：按当前折叠状态给出每组的实际展示文本，供离屏回归测试断言语义。
    function issueGroupDigest() {
        var rows = []
        for (var i = 0; i < issueModel.count; ++i) {
            var row = issueModel.get(i)
            var expanded = issueGroupExpanded(row.key)
            rows.push({
                "key": row.key,
                "code": row.code,
                "codeName": row.codeName,
                "severity": row.severity,
                "title": row.title,
                "count": row.count,
                "heading": row.codeName + " · " + row.title
                           + (row.count > 1 ? qsTr("（合并 %1 项）").arg(row.count) : ""),
                "policyText": row.policyText,
                "pathsText": expanded ? row.paths : row.collapsedPaths,
                "pathCount": row.pathCount,
                "toggleHint": row.toggleHint,
                "expandHint": row.expandHint,
                "expanded": expanded
            })
        }
        return JSON.stringify({
            "rows": rows,
            "classCount": issueModel.count,
            "total": totalIssueCount
        })
    }

    function toggleIssueGroup(key) {
        var next = {}
        for (var existing in expandedIssueKeys)
            next[existing] = expandedIssueKeys[existing]
        next[key] = next[key] !== true
        expandedIssueKeys = next
    }

    function clearResult() {
        clearIssueQueue()
        logModel.clear()
        hasResult = false
        passed = false
        processingFailed = false
        errorCount = 0
        warningCount = 0
        resultMessage = ""
    }

    function clearIssueQueue() {
        issueAppendTimer.stop()
        pendingIssues = []
        pendingIssueIndex = 0
        totalIssueCount = 0
        expandedIssueKeys = ({})
        issueModel.clear()
    }

    function installIssues(issues) {
        clearIssueQueue()
        totalIssueCount = (issues || []).length
        pendingIssues = groupedIssues(issues)
        if (pendingIssues.length > 0) issueAppendTimer.start()
    }

    function appendIssueBatch() {
        var source = pendingIssues || []
        var end = Math.min(source.length, pendingIssueIndex + issueBatchSize)
        for (var i = pendingIssueIndex; i < end; ++i) {
            issueModel.append({
                "key": source[i].key,
                "code": source[i].code,
                "codeName": source[i].codeName,
                "severity": source[i].severity,
                "title": source[i].title,
                "count": source[i].count,
                "details": source[i].details,
                "paths": source[i].paths,
                "collapsedPaths": source[i].collapsedPaths,
                "pathCount": source[i].pathCount,
                "policyText": source[i].policyText,
                "toggleHint": source[i].toggleHint,
                "expandHint": source[i].expandHint
            })
        }
        pendingIssueIndex = end
        if (pendingIssueIndex >= source.length) {
            issueAppendTimer.stop()
            pendingIssues = []
            pendingIssueIndex = 0
        }
    }

    function refreshProjectKind() {
        projectKind = backend && projectDir !== ""
                      ? backend.classifyProject(projectDir) : ""
    }

    function restoreRecentProjectDir() {
        if (!backend || projectDir !== "") return
        var recentPath = String(backend.recentProjectPath || "")
        if (recentPath !== "") projectDir = recentPath
    }

    function projectPathMenuItems() {
        var paths = backend ? (backend.savedProjectPaths || []) : []
        var items = []
        for (var index = 0; index < paths.length; ++index)
            items.push({ "text": String(paths[index]), "icon": "FolderOpen" })
        return items
    }

    function selectSavedProjectPath(index) {
        var paths = backend ? (backend.savedProjectPaths || []) : []
        if (index < 0 || index >= paths.length) return
        page.projectDir = String(paths[index])
    }

    onProjectDirChanged: {
        clearResult()
        if (backend && projectDir !== "") backend.rememberProjectPath(projectDir)
        if (backend) backend.reset()
        refreshProjectKind()
    }
    onBackendChanged: {
        restoreRecentProjectDir()
        refreshProjectKind()
    }

    Component.onCompleted: restoreRecentProjectDir()

    FolderDialog {
        id: folderDialog
        title: qsTr("选择网易 MC 工程目录")
        onAccepted: page.projectDir = page.urlToPath(selectedFolder)
    }

    ScrollArea {
        anchors.fill: parent
        padding: Enums.spacing.xxxl

        Column {
            width: parent ? parent.width : 0
            spacing: Enums.spacing.xxl

            Column {
                width: parent ? parent.width : 0
                spacing: Enums.spacing.xs

                Row {
                    spacing: Enums.spacing.s
                    Label {
                        text: qsTr("工程处理")
                        color: Enums.textColor.primary
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.displayLarge
                        font.bold: true
                    }
                    HintIcon {
                        anchors.verticalCenter: parent.verticalCenter
                        iconSize: Enums.iconSize.m
                        toolTipText: qsTr("一键依次清理垃圾、执行只读打包审核；审核通过后重写 UUID 并自动输出 ZIP。任一步失败都会停止。")
                    }
                }

                Label {
                    width: parent ? parent.width : 0
                    text: qsTr("选择工程后只需点击一次，工具会自动清理、审核、重写 UUID，并在审核通过后输出 ZIP。")
                    color: Enums.textColor.secondary
                    font.family: Enums.fontFamily
                    font.pixelSize: Enums.typography.caption
                    wrapMode: Text.WordWrap
                }
            }

            Card {
                width: parent ? parent.width : 0
                autoHeight: true

                Column {
                    width: parent ? parent.width : 0
                    spacing: Enums.spacing.m

                    Row {
                        width: parent ? parent.width : 0
                        spacing: Enums.spacing.s

                        Label {
                            objectName: "projectTitle"
                            text: qsTr("当前工程")
                            color: Enums.textColor.primary
                            font.family: Enums.fontFamily
                            font.pixelSize: Enums.typography.subtitle
                            font.bold: true
                        }

                        Tag {
                            objectName: "projectTypeTag"
                            visible: page.projectKind !== ""
                            text: page.projectKind === "map" ? qsTr("地图") : qsTr("Add-ons")
                            status: page.projectKind === "map"
                                    ? Enums.statusLevel.info : Enums.statusLevel.success
                        }
                    }

                    RowLayout {
                        width: parent ? parent.width : 0
                        spacing: Enums.spacing.m

                        LineEdit {
                            Layout.fillWidth: true
                            text: page.projectDir
                            placeholderText: qsTr("请选择网易 MC 工程目录")
                            readOnly: true
                        }

                        Button {
                            objectName: "projectPathBrowseButton"
                            text: page.projectDir === "" ? qsTr("选择目录") : qsTr("更换目录")
                            style: page.projectDir === "" ? Enums.button.style_primary : Enums.button.style_default
                            feature: Enums.button.feature_split
                            menuItems: page.projectPathMenuItems()
                            enabled: !page.busy
                            onClicked: folderDialog.open()
                            onMenuItemClicked: (index, _text) => page.selectSavedProjectPath(index)
                        }
                    }
                }
            }

            Card {
                width: parent ? parent.width : 0
                autoHeight: true

                Column {
                    width: parent ? parent.width : 0
                    spacing: Enums.spacing.l

                    Label {
                        text: qsTr("一键处理并审核")
                        color: Enums.textColor.primary
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.subtitle
                        font.bold: true
                    }

                    Label {
                        width: parent ? parent.width : 0
                        text: qsTr("1  垃圾清理   →   2  打包审核   →   3  UUID 重写   →   4  自动输出 ZIP")
                        color: Enums.textColor.secondary
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.bodySmall
                        wrapMode: Text.WordWrap
                    }

                    Button {
                        objectName: "oneClickRunButton"
                        width: page.busy && parent ? parent.width : implicitWidth
                        clip: true
                        contentAlignment: Enums.button.align_left
                        text: qsTr("一键处理并审核")
                        loading: page.busy
                        loadingText: page.elideProgressStatus(
                                         backend ? backend.status : "",
                                         width - iconSize - Enums.spacing.s
                                         - Enums.spacing.m * 2)
                        style: Enums.button.style_primary
                        enabled: page.projectDir !== "" && backend !== null
                        onClicked: {
                            page.clearResult()
                            backend.run(page.projectDir)
                        }
                    }
                }
            }

            Card {
                width: parent ? parent.width : 0
                autoHeight: true
                visible: page.busy || (backend && backend.progress > 0) || logModel.count > 0

                Column {
                    width: parent ? parent.width : 0
                    spacing: Enums.spacing.m

                    RowLayout {
                        width: parent ? parent.width : 0

                        Label {
                            objectName: "pipelineStatusText"
                            Layout.fillWidth: true
                            visible: !backend || backend.archivePath === ""
                            type: Enums.label.type_body_strong
                            text: backend ? backend.status : qsTr("准备开始")
                            customTextColor: backend && backend.phase === "failed"
                                             ? Enums.statusLevel.errorColor
                                             : Enums.textColor.primary
                            wrapMode: Text.NoWrap
                            elide: Text.ElideRight
                            maximumLineCount: 1
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            visible: backend && backend.archivePath !== ""
                            spacing: Enums.spacing.xxs

                            Label {
                                type: Enums.label.type_body_strong
                                text: qsTr("全部完成：审核通过，ZIP 已输出到")
                            }

                            Label {
                                objectName: "pipelineArchiveLink"
                                Layout.fillWidth: true
                                type: Enums.label.type_hyperlink
                                text: backend ? backend.archivePath : ""
                                wrapMode: Text.WrapAnywhere
                                onClicked: backend.revealArchive()
                            }
                        }

                        Label {
                            objectName: "pipelineProgressText"
                            text: page.formatProgress(backend ? backend.progress : 0)
                            color: Enums.textColor.secondary
                            font.family: Enums.fontFamily
                            font.pixelSize: Enums.typography.caption
                        }
                    }

                    ProgressBar {
                        objectName: "pipelineProgress"
                        width: parent ? parent.width : 0
                        from: 0
                        to: 100
                        value: backend ? backend.progress : 0
                        error: backend ? backend.phase === "failed" : false
                    }
                }
            }

            Card {
                width: parent ? parent.width : 0
                autoHeight: true
                visible: page.hasResult

                Column {
                    width: parent ? parent.width : 0
                    spacing: Enums.spacing.m

                    Label {
                        text: page.processingFailed ? qsTr("处理失败")
                              : page.passed ? qsTr("审核通过") : qsTr("审核未通过")
                        color: page.passed ? Enums.statusLevel.successColor : Enums.statusLevel.errorColor
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.titleLarge
                        font.bold: true
                    }
                    Label {
                        objectName: "resultMessageText"
                        width: parent ? parent.width : 0
                        visible: !backend || backend.archivePath === ""
                        type: Enums.label.type_body_small
                        text: page.resultMessage
                        customTextColor: Enums.textColor.secondary
                        wrapMode: Text.WordWrap
                    }

                    RowLayout {
                        width: parent ? parent.width : 0
                        visible: backend && backend.archivePath !== ""
                        spacing: Enums.spacing.xxs

                        Label {
                            type: Enums.label.type_body_small
                            text: qsTr("全部完成：审核通过，ZIP 已输出到")
                        }

                        Label {
                            objectName: "resultArchiveLink"
                            Layout.fillWidth: true
                            type: Enums.label.type_hyperlink
                            text: backend ? backend.archivePath : ""
                            wrapMode: Text.WrapAnywhere
                            onClicked: backend.revealArchive()
                        }
                    }
                    Label {
                        visible: !page.processingFailed
                        text: qsTr("错误 %1 · 警告 %2").arg(page.errorCount).arg(page.warningCount)
                        color: Enums.textColor.secondary
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.caption
                    }
                }
            }

            Card {
                width: parent ? parent.width : 0
                autoHeight: true
                visible: issueModel.count > 0

                Column {
                    width: parent ? parent.width : 0
                    spacing: Enums.spacing.m

                    Label {
                        text: qsTr("审核问题（%1 类，共 %2 项）").arg(issueModel.count).arg(page.totalIssueCount)
                        color: Enums.textColor.primary
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.subtitle
                        font.bold: true
                    }

                    Repeater {
                        model: issueModel
                        delegate: Column {
                            id: issueRow

                            readonly property bool expandedPaths: page.issueGroupExpanded(key)

                            width: parent ? parent.width : 0
                            spacing: Enums.spacing.xs
                            Label {
                                width: parent ? parent.width : 0
                                text: codeName + " · " + title
                                      + (count > 1 ? qsTr("（合并 %1 项）").arg(count) : "")
                                color: severity === "error" ? Enums.statusLevel.errorColor
                                       : severity === "warning" ? Enums.statusLevel.warningColor
                                       : Enums.textColor.primary
                                font.family: Enums.fontFamily
                                font.pixelSize: Enums.typography.body
                                font.bold: true
                                wrapMode: Text.WordWrap
                            }
                            Label {
                                width: parent ? parent.width : 0
                                visible: text !== ""
                                text: policyText
                                color: Enums.textColor.secondary
                                font.family: Enums.fontFamily
                                font.pixelSize: Enums.typography.caption
                                wrapMode: Text.WrapAnywhere
                            }
                            Label {
                                width: parent ? parent.width : 0
                                visible: text !== ""
                                text: expandedPaths ? paths : collapsedPaths
                                color: Enums.textColor.secondary
                                font.family: Enums.fontFamily
                                font.pixelSize: Enums.typography.caption
                                wrapMode: Text.NoWrap
                                elide: Text.ElideMiddle
                            }
                            Label {
                                width: parent ? parent.width : 0
                                visible: expandedPaths ? expandHint !== "" : toggleHint !== ""
                                text: expandedPaths ? expandHint : toggleHint
                                color: Enums.textColor.secondary
                                font.family: Enums.fontFamily
                                font.pixelSize: Enums.typography.caption
                                font.underline: true
                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: page.toggleIssueGroup(key)
                                }
                            }
                        }
                    }
                }
            }

            Card {
                width: parent ? parent.width : 0
                autoHeight: true
                visible: logModel.count > 0

                Column {
                    width: parent ? parent.width : 0
                    spacing: Enums.spacing.s
                    Label {
                        text: qsTr("处理记录")
                        color: Enums.textColor.primary
                        font.family: Enums.fontFamily
                        font.pixelSize: Enums.typography.subtitle
                        font.bold: true
                    }
                    Repeater {
                        model: logModel
                        delegate: Label {
                            width: parent ? parent.width : 0
                            text: model.text
                            color: model.level === "error" ? Enums.statusLevel.errorColor
                                   : model.level === "warn" ? Enums.statusLevel.warningColor
                                   : model.level === "success" ? Enums.statusLevel.successColor
                                   : Enums.textColor.secondary
                            font.family: Enums.fontFamily
                            font.pixelSize: Enums.typography.caption
                            wrapMode: Text.WrapAnywhere
                        }
                    }
                }
            }
        }
    }

    Connections {
        target: page.backend
        function onLogMessage(text, level) {
            logModel.append({ "text": text, "level": level })
        }
        function onFinished(passed, errors, warnings, issues, message) {
            page.hasResult = true
            page.passed = passed
            page.processingFailed = backend.phase === "failed"
            page.errorCount = errors
            page.warningCount = warnings
            page.resultMessage = message
            page.installIssues(issues)
        }
    }

    Timer {
        id: issueAppendTimer
        interval: 1
        repeat: true
        onTriggered: page.appendIssueBatch()
    }

    ListModel { id: issueModel }
    ListModel { id: logModel }
}
