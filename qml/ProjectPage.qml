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
    property bool uuidOnlyRequested: false
    readonly property bool uuidBusy: backend !== null && backend.uuidBackend !== null
                                     && backend.uuidBackend.busy
    property bool processingFailed: false
    property int errorCount: 0
    property int warningCount: 0
    property string resultMessage: ""
    property var pendingIssues: []
    property int pendingIssueIndex: 0
    property int totalIssueCount: 0
    // 分组键 → 逐项数据（Expander 展开区按 index 取用）。
    property var issueRowIndex: ({})
    // 已展开的分组键（默认全部收起，点击 Expander 头部展开）。
    property var expandedIssueKeys: ({})
    readonly property int issueBatchSize: 24
    // 处理记录最多保留条数：超出后丢弃最早记录，避免长任务日志无限增长。
    readonly property int logEntryLimit: 2000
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
    // 无法再调用 join/slice；展示文本直接在数据层生成，展示不依赖角色类型。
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

    // 把分组补全为可直接渲染的展示数据：一行一个源文件，行间由 Separator 分隔。
    function describeIssueGroup(group) {
        var allPaths = group.paths === "" ? [] : group.paths.split("\n")
        var allDetails = group.details === "" ? [] : group.details.split("\n")
        // 只有差异值本身才有信息量时才逐行重复显示（如码率、风险位置）。
        var showRowDetail = allDetails.length > 1
        var rows = []
        for (var i = 0; i < allPaths.length; ++i) {
            rows.push({
                "path": allPaths[i],
                "detail": showRowDetail && i < allDetails.length ? allDetails[i] : "",
                "severity": group.severity,
                "groupKey": group.key
            })
        }
        group.rows = rows
        group.pathCount = allPaths.length
        group.moreText = group.count > allPaths.length
                          ? qsTr("展开可见全部 %1 项").arg(group.count) : ""
        // 头部标题与副标题不做预省略：Expander 的 wrapHeaderText 会把两者折行显示，
        // 长文本不再被提前截断。完整差异值随每一行显示，不丢信息。
        group.headingText = group.codeName + " · " + group.title
                           + (group.count > 1
                              ? qsTr("（合并 %1 项）").arg(group.count) : "")
        group.summaryText = summarizedIssueDetail(allDetails)
        return group
    }

    // 摘要交给 Expander 头部折行，但保留字符上限，避免超长聚合把头部撑得过高。
    // 完整差异值随每一行显示，不因头部摘要截断而丢信息。
    readonly property int maxIssueSummaryChars: 160

    function summarizedIssueDetail(details) {
        if (details.length === 0) return ""
        var text = details.length === 1 ? details[0] : details.slice(0, 3).join("、")
        if (details.length > 3) text += qsTr(" 等 %1 个取值").arg(details.length)
        if (text.length > page.maxIssueSummaryChars)
            text = text.substring(0, page.maxIssueSummaryChars) + "…"
        return text
    }

    // 某个分组是否已展开。
    function issueGroupExpanded(key) {
        return expandedIssueKeys[key] === true
    }

    // Expander 头部交互：同步展开状态，切换审核结果后由 clearIssueQueue 复位。
    function setIssueGroupExpanded(key, expanded) {
        var next = {}
        for (var existing in expandedIssueKeys)
            next[existing] = expandedIssueKeys[existing]
        next[key] = expanded === true
        expandedIssueKeys = next
    }

    // 只读摘要：给出每组实际展示的头部与行数据，供离屏回归测试断言语义。
    function issueGroupDigest() {
        var rows = []
        for (var i = 0; i < issueModel.count; ++i) {
            var row = issueModel.get(i)
            rows.push({
                "key": row.key,
                "code": row.code,
                "codeName": row.codeName,
                "severity": row.severity,
                "title": row.title,
                "count": row.count,
                "heading": row.headingText,
                "summaryText": row.summaryText,
                "groupCount": row.count,
                "moreText": row.moreText,
                "rows": issueRowsOf(row.key),
                "expanded": issueGroupExpanded(row.key)
            })
        }
        return JSON.stringify({
            "rows": rows,
            "classCount": issueModel.count,
            "total": totalIssueCount
        })
    }

    // Expander 内的逐项展示数据：委托按 index 取用，不依赖模型角色注入。
    function issueRowsOf(key) {
        var rows = issueRowIndex[key]
        return rows === undefined ? [] : rows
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
        issueRowIndex = ({})
        issueModel.clear()
    }

    function installIssues(issues) {
        clearIssueQueue()
        totalIssueCount = (issues || []).length
        var groups = groupedIssues(issues)
        var index = {}
        for (var i = 0; i < groups.length; ++i)
            index[groups[i].key] = groups[i].rows
        issueRowIndex = index
        pendingIssues = groups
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
                "pathCount": source[i].pathCount,
                "moreText": source[i].moreText,
                "headingText": source[i].headingText,
                "summaryText": source[i].summaryText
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

                    // 一键处理与“更换 UUID”并排；一键执行时只显示原按钮，保持原宽度语义。
                    Row {
                        width: parent ? parent.width : 0
                        spacing: Enums.spacing.m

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

                        // 独立更换 UUID：不跑清理与审核，直接重写现有 manifest 的 UUID。
                        Button {
                            objectName: "regenerateUuidsButton"
                            text: qsTr("更换 UUID")
                            visible: !page.busy && !page.uuidBusy
                            enabled: page.projectDir !== "" && backend !== null
                            onClicked: uuidConfirmDialog.open()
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

                    // 每个同类问题一个 Expander：收起时只有标题行，展开后一行一个源文件，
                    // 行与行之间用 Separator 分隔。
                    // 注意：Expander 自身有 title/content 属性，委托里必须用 model.xxx
                    // 访问同名角色，否则会绑成自引用并触发 Binding loop。
                    Repeater {
                        model: issueModel
                        delegate: Expander {
                            id: issueGroupExpander

                            readonly property var groupRows: page.issueRowsOf(model.key)

                            width: parent ? parent.width : 0
                            // 展开区上下留白由 contentPadding 提供，逐行列表自身间距为 0。
                            contentPadding: Enums.spacing.m
                            // 头部标题/副标题长文本折行显示，不再被单行省略截断。
                            wrapHeaderText: true
                            title: model.headingText
                            content: model.summaryText
                            expanded: page.issueGroupExpanded(model.key)
                            onToggled: function (isExpanded) {
                                page.setIssueGroupExpanded(model.key, isExpanded)
                            }

                            Column {
                                width: parent ? parent.width : 0
                                spacing: 0

                                Repeater {
                                    model: issueGroupExpander.groupRows
                                    delegate: Column {
                                        id: issueRowItem

                                        width: parent ? parent.width : 0
                                        // 内容与分隔线之间各留一份间距，避免行内容贴着线。
                                        spacing: Enums.spacing.xs

                                        Label {
                                            width: parent ? parent.width : 0
                                            text: modelData.path
                                            color: modelData.severity === "error"
                                                   ? Enums.statusLevel.errorColor
                                                   : modelData.severity === "warning"
                                                     ? Enums.statusLevel.warningColor
                                                     : Enums.textColor.primary
                                            font.family: Enums.fontFamily
                                            font.pixelSize: Enums.typography.caption
                                            wrapMode: Text.NoWrap
                                            elide: Text.ElideMiddle
                                        }
                                        Label {
                                            width: parent ? parent.width : 0
                                            visible: text !== ""
                                            text: modelData.detail
                                            color: Enums.textColor.secondary
                                            font.family: Enums.fontFamily
                                            font.pixelSize: Enums.typography.caption
                                            wrapMode: Text.WrapAnywhere
                                        }
                                        // 分隔线只画在两项之间，最后一项后面不留线。
                                        Separator {
                                            width: parent ? parent.width : 0
                                            type: Enums.separator.horizontal
                                            visible: index < issueGroupExpander.groupRows.length - 1
                                        }
                                    }
                                }
                                Label {
                                    objectName: "issueGroupMoreLink"
                                    width: parent ? parent.width : 0
                                    topPadding: Enums.spacing.s
                                    visible: text !== ""
                                    text: model.moreText
                                    // 引擎封装的超链接样式：强调色、手型光标、可点击、悬停下划线。
                                    type: Enums.label.type_hyperlink
                                    underlineOnHover: false
                                    onClicked: page.setIssueGroupExpanded(model.key, false)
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
            // 超出上限时从头部移除最早记录，保持日志时间顺序与外观不变。
            var excess = logModel.count - page.logEntryLimit
            for (var i = 0; i < excess; ++i)
                logModel.remove(0)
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

    ConfirmDialog {
        id: uuidConfirmDialog
        parent: page
        objectName: "regenerateUuidsConfirmDialog"
        level: Enums.statusLevel.warning
        title: qsTr("更换 UUID")
        message: qsTr("将重新生成工程内所有资源包/行为包的 UUID，并同步依赖引用与地图绑定。\n"
                      + "此操作直接覆盖现有 manifest，无法撤销，请确认工程已备份。")
        confirmText: qsTr("更换")
        cancelText: qsTr("取消")
        onConfirmed: {
            page.uuidOnlyRequested = true
            backend.uuidBackend.generate(page.projectDir)
        }
    }

    Toast {
        id: uuidToast
        parent: page
        severity: "info"
        closable: false
        duration: 4000
        position: Enums.notification.posBottom
        z: 99
    }

    Connections {
        target: page.backend && page.backend.uuidBackend
                ? page.backend.uuidBackend : null
        function onFinished(success, _changed, message) {
            // 只有独立按钮发起的操作才用 Toast 提示；一键流程沿用原有日志与结果卡。
            if (!page.uuidOnlyRequested) return
            page.uuidOnlyRequested = false
            uuidToast.show(message, success ? "success" : "error")
        }
    }

    ListModel { id: issueModel }
    ListModel { id: logModel }
}
