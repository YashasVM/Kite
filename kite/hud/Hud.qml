pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls as QQC
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root

    property var event: ({type: "state", revision: 0, state: "idle"})
    property var activeJobs: []
    property int revision: 0
    property real audioLevel: 0
    property var audioBands: [0, 0, 0, 0, 0, 0, 0, 0, 0]
    property bool justCopied: false
    property bool runningVisible: false
    property bool inputOpen: false

    readonly property string accent: event.accent || ""
    readonly property var chips: Array.isArray(event.chips) ? event.chips : []

    readonly property string phase: event.state || "idle"
    readonly property string kind: event.kind || ""
    readonly property int captureId: Number(event.capture_id || 0)
    readonly property string confirmId: event.confirm_id || ""
    readonly property bool handsfree: Boolean(event.handsfree)
    readonly property bool listening: phase === "listening"
    readonly property bool thinking: phase === "thinking"
    readonly property bool acting: phase === "acting"
    readonly property bool busy: thinking || acting
    readonly property bool isCommand: acting && (kind === "command" || activeCommand.length > 0)
    readonly property bool isConfirm: kind === "confirm"
    readonly property bool finished: phase === "done" || phase === "error"
    readonly property string reply: finished ? (event.summary || "").trim() : ""
    readonly property string transcript: (event.transcript || "").trim()
    readonly property string activeCommand: (event.command || "").trim()
    readonly property string statusSummary: (event.summary || "").trim()
    readonly property real progress: (event.progress !== undefined && event.progress !== null) ? Number(event.progress) : -1

    readonly property bool briefSuccess: phase === "done" && !isConfirm && chips.length === 0 && reply.length > 0 && reply.length <= 28 && !reply.includes("\n")
    readonly property bool expandedCard: finished && !briefSuccess

    readonly property string visualMode: {
        if (inputOpen) return "input"
        if (listening) return "listening"
        if (acting && kind === "cruise") return "cruise"
        if (acting && runningVisible) return "running"
        if (thinking || acting) return "thinking"
        if (isConfirm) return "confirm"
        if (briefSuccess) return "brief"
        if (expandedCard) return "answer"
        return "idle"
    }

    readonly property var waveEnvelope: [0.60, 0.78, 0.90, 0.97, 1.0, 0.97, 0.90, 0.78, 0.60]

    function bandEnergy(idx: int): real {
        if (audioBands && audioBands.length > idx) {
            const v = Number(audioBands[idx])
            if (!isNaN(v)) return Math.max(0, Math.min(1, v))
        }
        return 0
    }

    function send(payload) {
        if (!socket.connected) return
        socket.write(JSON.stringify(payload) + "\n")
        socket.flush()
    }

    function openInput() {
        if (isConfirm) return
        inputOpen = true
        Qt.callLater(() => {
            if (!root.inputOpen) return
            inputField.forceActiveFocus()
            if (inputField.Window.window) inputField.Window.window.requestActivate()
        })
    }

    onInputOpenChanged: {
        if (!inputOpen) {
            inputField.focus = false
            inputField.clear()
        }
    }

    function dismiss() {
        collapse.stop()
        root.event = {type: "state", revision: root.revision, state: "idle", handsfree: root.handsfree}
    }

    onActingChanged: {
        if (acting) {
            // Delay expanding into running pill by 140ms so instantaneous tasks never flash.
            if (visualMode === "thinking" || visualMode === "running") {
                runningVisible = true
            } else {
                runningDelay.restart()
            }
        } else {
            runningDelay.stop()
            runningVisible = false
        }
    }

    onListeningChanged: {
        if (!listening) {
            audioLevel = 0
            audioBands = [0, 0, 0, 0, 0, 0, 0, 0, 0]
        }
    }

    Timer {
        id: runningDelay
        interval: 140
        onTriggered: if (root.acting) root.runningVisible = true
    }

    Timer {
        id: copiedReset
        interval: 1400
        onTriggered: root.justCopied = false
    }

    Timer {
        id: collapse
        interval: {
            if (root.briefSuccess) return 900
            if (root.phase === "error") return 8000
            return 15000
        }
        onTriggered: root.dismiss()
    }

    Timer {
        interval: 1200
        repeat: true
        running: !socket.connected
        onTriggered: socket.connected = true
    }

    Socket {
        id: socket
        path: Quickshell.env("XDG_RUNTIME_DIR") + "/kite/hud.sock"
        connected: true
        onConnectedChanged: {
            if (!connected) {
                collapse.stop()
                root.inputOpen = false
                root.activeJobs = []
                root.revision = 0
                root.event = {type: "state", revision: 0, state: "idle"}
            } else {
                root.revision = 0
            }
        }
        parser: SplitParser {
            splitMarker: "\n"
            onRead: data => {
                let next
                try { next = JSON.parse(data) } catch (error) { return }
                if (!next) return

                if (next.type === "jobs") {
                    root.activeJobs = Array.isArray(next.jobs) ? next.jobs : []
                    return
                }
                if (next.type === "cue") {
                    overlay.showCue(next)
                    return
                }
                if (next.type === "ui") {
                    if (next.cmd === "open_input") root.openInput()
                    return
                }

                // Independent audio frames never change phase or dismissal timers.
                if (next.type === "audio") {
                    if (root.listening && Number(next.capture_id || 0) === root.captureId) {
                        root.audioLevel = Math.max(0, Math.min(1, Number(next.level || 0)))
                        if (Array.isArray(next.bands) && next.bands.length === 9) {
                            root.audioBands = next.bands
                        }
                    }
                    return
                }

                if (!next.state) return
                const nextRev = Number(next.revision || 0)
                // Accept monotonic revisions, or reset on a new daemon session.
                if (nextRev > 0 && root.revision > 0 && nextRev < root.revision && nextRev > 2) {
                    return
                }
                if (nextRev > 0) root.revision = nextRev

                collapse.stop()
                if (next.kind === "confirm" || next.state === "listening" || next.state === "acting" || next.state === "thinking")
                    root.inputOpen = false
                root.event = next
                if (root.finished && !hover.hovered && !root.isConfirm) {
                    collapse.restart()
                }
            }
        }
    }

    // Smooth staggered content container: fades out fast (70ms), fades in after 85ms (135ms)
    component IslandLayer: Item {
        id: layer
        required property bool active
        property real targetOpacity: active ? 1.0 : 0.0
        opacity: 0
        visible: opacity > 0.01
        enabled: active

        SequentialAnimation {
            id: showAnim
            PauseAnimation { duration: 85 }
            NumberAnimation {
                target: layer
                property: "opacity"
                to: 1.0
                duration: 135
                easing.type: Easing.OutCubic
            }
        }

        NumberAnimation {
            id: hideAnim
            target: layer
            property: "opacity"
            to: 0.0
            duration: 70
            easing.type: Easing.OutQuad
        }

        onActiveChanged: {
            if (active) {
                hideAnim.stop()
                showAnim.restart()
            } else {
                showAnim.stop()
                hideAnim.restart()
            }
        }

        Component.onCompleted: {
            if (active) opacity = 1.0
        }
    }

    component PillButton: Rectangle {
        id: button
        required property string label
        property color tint: "#D4EFFC"
        property int textSize: 12
        signal clicked()

        implicitWidth: Math.min(144, caption.implicitWidth + 20)
        implicitHeight: 24
        radius: height / 2
        color: Qt.alpha(tint, hit.pressed ? 0.28 : hit.containsMouse ? 0.19 : 0.10)
        Behavior on color { ColorAnimation { duration: 90 } }

        Text {
            id: caption
            anchors.centerIn: parent
            width: parent.width - 8
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            text: button.label
            textFormat: Text.PlainText
            font.family: "Adwaita Sans"
            font.pixelSize: button.textSize
            font.weight: Font.DemiBold
            color: button.tint
        }
        MouseArea {
            id: hit
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: button.clicked()
        }
    }

    component JobPill: Rectangle {
        id: job
        required property var modelData
        signal cancel()
        readonly property string status: modelData.status || ""
        readonly property bool running: status === "running"
        readonly property real progress: modelData.progress >= 0 ? Math.min(1, modelData.progress) : -1

        width: 268
        radius: 19
        color: "#000000"
        border.width: 1
        border.color: {
            if (running) return "#5038BDF8"
            if (status === "done") return "#8034D399"
            if (status === "error") return "#75FF453A"
            return "#338E8E93"
        }
        antialiasing: true
        layer.enabled: true
        layer.samples: 4
        layer.smooth: true
        clip: true
        NumberAnimation on height { from: 0; to: 38; duration: 240; easing.type: Easing.OutCubic }
        NumberAnimation on opacity { from: 0; to: 1; duration: 180; easing.type: Easing.OutQuad }

        Item {
            id: jobIcon
            anchors.left: parent.left
            anchors.leftMargin: 10
            anchors.verticalCenter: parent.verticalCenter
            width: 22
            height: 22

            Canvas {
                id: jobRing
                anchors.fill: parent
                visible: job.running
                readonly property real fraction: job.progress
                onFractionChanged: requestPaint()
                RotationAnimator on rotation {
                    from: 0
                    to: 360
                    duration: 850
                    loops: Animation.Infinite
                    running: job.running && job.progress < 0
                    onStopped: jobRing.rotation = 0
                }
                onPaint: {
                    const ctx = getContext("2d")
                    const start = -Math.PI / 2
                    const sweep = fraction < 0 ? 0.32 : fraction
                    ctx.clearRect(0, 0, width, height)
                    ctx.lineWidth = 2
                    ctx.lineCap = "round"
                    ctx.strokeStyle = "#29292B"
                    ctx.beginPath()
                    ctx.arc(11, 11, 9, 0, 2 * Math.PI)
                    ctx.stroke()
                    if (sweep > 0) {
                        ctx.strokeStyle = "#38BDF8"
                        ctx.beginPath()
                        ctx.arc(11, 11, 9, start, start + 2 * Math.PI * sweep)
                        ctx.stroke()
                    }
                }
            }
            Rectangle {
                anchors.centerIn: parent
                visible: job.running && job.progress >= 0
                width: 4
                height: 4
                radius: 2
                color: "#38BDF8"
            }
            Text {
                anchors.centerIn: parent
                visible: !job.running
                text: job.status === "done" ? "✓" : job.status === "error" ? "!" : "×"
                color: job.status === "done" ? "#34D399" : job.status === "error" ? "#FF453A" : "#8E8E93"
                font.pixelSize: 16
                font.weight: Font.Bold
            }
        }

        Column {
            anchors.left: jobIcon.right
            anchors.leftMargin: 8
            anchors.right: parent.right
            anchors.rightMargin: job.running ? 36 : 14
            anchors.verticalCenter: parent.verticalCenter
            anchors.verticalCenterOffset: job.running ? -1 : 0

            Item {
                width: parent.width
                height: 15
                Text {
                    anchors.left: parent.left
                    anchors.right: metric.left
                    anchors.rightMargin: 6
                    anchors.verticalCenter: parent.verticalCenter
                    text: job.modelData.title || ""
                    textFormat: Text.PlainText
                    maximumLineCount: 1
                    elide: Text.ElideRight
                    font.family: "Adwaita Sans"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    color: "#F5F5F7"
                }
                Text {
                    id: metric
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    text: job.progress >= 0 ? Math.round(job.progress * 100) + "%"
                                            : Math.floor(job.modelData.elapsed_s || 0) + "s"
                    color: job.progress >= 0 ? "#38BDF8" : "#8E8E93"
                    font.family: "Adwaita Mono"
                    font.pixelSize: 11
                }
            }
            Text {
                width: parent.width
                visible: text.length > 0
                text: job.modelData.detail || ""
                textFormat: Text.PlainText
                maximumLineCount: 1
                elide: Text.ElideRight
                font.family: "Adwaita Mono"
                font.pixelSize: 10
                color: "#A1A1A6"
            }
        }

        Rectangle {
            id: jobTrack
            visible: job.running
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 3
            width: parent.width - 72
            height: 2
            radius: 1
            color: "#1F2937"
            clip: true

            Rectangle {
                visible: job.progress >= 0
                width: parent.width * Math.max(0, job.progress)
                height: parent.height
                color: "#38BDF8"
                Behavior on width { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } }
            }
            Rectangle {
                id: jobSweep
                visible: job.progress < 0
                width: parent.width * 0.28
                height: parent.height
                color: "#38BDF8"
                XAnimator on x {
                    from: -jobSweep.width
                    to: jobTrack.width
                    duration: 1150
                    easing.type: Easing.InOutCubic
                    running: job.running && job.progress < 0
                    loops: Animation.Infinite
                }
            }
        }

        Rectangle {
            visible: job.running
            anchors.right: parent.right
            anchors.rightMargin: 8
            anchors.verticalCenter: parent.verticalCenter
            width: 20
            height: 20
            radius: 10
            color: cancelArea.containsMouse ? "#1C1C1E" : "transparent"
            Text {
                anchors.centerIn: parent
                text: "×"
                font.pixelSize: 16
                color: cancelArea.containsMouse ? "#FF453A" : "#8E8E93"
            }
            MouseArea {
                id: cancelArea
                property string pressedJobId
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                // A snapshot can move another job into this slot during a click.
                onPressed: pressedJobId = job.modelData.id
                onClicked: if (job.running && pressedJobId === job.modelData.id) job.cancel()
            }
        }
    }

    PanelWindow {
        id: island
        anchors.top: true
        margins.top: 8
        implicitWidth: 460
        implicitHeight: 470
        color: "transparent"

        exclusionMode: ExclusionMode.Normal
        exclusiveZone: 0

        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: root.inputOpen ? WlrKeyboardFocus.OnDemand : WlrKeyboardFocus.None
        WlrLayershell.namespace: "kite"

        mask: Region { item: islandCluster }

        // On-demand surfaces normally need a click. Also request Hyprland
        // focus for keyboard-triggered input, releasing it as soon as we close.
        LazyLoader {
            active: root.inputOpen && !!Quickshell.env("HYPRLAND_INSTANCE_SIGNATURE")
            HyprlandFocusGrab {
                windows: [island]
                active: true
                onCleared: root.inputOpen = false
            }
        }

        Column {
            id: islandCluster
            anchors.top: parent.top
            anchors.horizontalCenter: parent.horizontalCenter
            spacing: 7

            // Pure matte jet-black Apple Dynamic Island capsule anchored top-center, expanding downward.
            Rectangle {
                id: shell
                anchors.horizontalCenter: parent.horizontalCenter

                readonly property int morphDuration: {
                    if (root.visualMode === "input" || root.visualMode === "cruise" || root.visualMode === "brief") return 200
                    if (root.visualMode === "idle") return 240
                    if (root.visualMode === "listening") return 260
                    if (root.visualMode === "thinking" || root.visualMode === "running") return 220
                    return 320
                }

                readonly property int morphEasing: root.visualMode === "idle" ? Easing.InOutCubic : Easing.OutQuart

                width: {
                    if (root.visualMode === "idle") return 138
                    if (root.visualMode === "listening") return 248
                    if (root.visualMode === "thinking") return 232
                    if (root.visualMode === "running") return 312
                    if (root.visualMode === "input") return 368
                    if (root.visualMode === "cruise") return 268
                    if (root.visualMode === "brief") return Math.min(276, Math.max(156, briefRow.implicitWidth + 32))
                    if (root.visualMode === "confirm") return 408
                    return 392
                }

                height: {
                    if (root.visualMode === "idle") return 34
                    if (root.visualMode === "listening") return 42
                    if (root.visualMode === "thinking") return 44
                    if (root.visualMode === "running") return 54
                    if (root.visualMode === "input") return 46
                    if (root.visualMode === "cruise") return 44
                    if (root.visualMode === "brief") return 36
                    if (root.visualMode === "confirm") {
                        return Math.max(148, Math.min(280, 108 + confirmCmdText.implicitHeight))
                    }
                    return Math.max(96, Math.min(280, 68 + answerViewport.height))
                }

                radius: Math.min(height / 2, 26)
                color: "#000000"
                border.color: {
                    if (root.phase === "error" || root.accent === "error") return "#66FF453A"
                    if (root.listening) return "#55FF9F0A"
                    if (root.accent === "cruise" || root.kind === "cruise") return "#6638BDF8"
                    if (root.accent === "vision" || root.accent === "brain" || root.thinking || root.inputOpen) return "#5538BDF8"
                    if (root.accent === "local" || root.briefSuccess) return "#7734D399"
                    return root.handsfree ? "#2830D158" : "#1CFFFFFF"
                }
                Behavior on border.color { ColorAnimation { duration: 180 } }
                border.width: 1
                antialiasing: true
                smooth: true
                layer.enabled: true
                layer.smooth: true
                layer.samples: 4
                clip: true

                Behavior on width {
                    NumberAnimation { duration: shell.morphDuration; easing.type: shell.morphEasing }
                }
                Behavior on height {
                    NumberAnimation { duration: shell.morphDuration; easing.type: shell.morphEasing }
                }

                HoverHandler {
                    id: hover
                    onHoveredChanged: {
                        if (hovered) collapse.stop()
                        else if (root.finished && !root.isConfirm) collapse.restart()
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 1. IDLE / ARMED COMPACT PILL (138 x 34)
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "idle"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 138
                    height: 34

                    MouseArea {
                        id: idleMouse
                        anchors.top: parent.top
                        anchors.bottom: parent.bottom
                        anchors.left: parent.left
                        anchors.right: quitBtn.left
                        hoverEnabled: true
                        acceptedButtons: Qt.LeftButton | Qt.RightButton
                        cursorShape: Qt.PointingHandCursor
                        onClicked: mouse => {
                            if (mouse.button === Qt.RightButton) root.send({cmd: "toggle_ptt"})
                            else handsfreeTap.restart()
                        }
                        onDoubleClicked: mouse => {
                            if (mouse.button !== Qt.LeftButton) {
                                mouse.accepted = false
                                return
                            }
                            handsfreeTap.stop()
                            root.openInput()
                        }

                        // Qt delivers the first click before it can recognize a double-click.
                        Timer {
                            id: handsfreeTap
                            interval: Qt.styleHints.mouseDoubleClickInterval
                            onTriggered: if (root.visualMode === "idle") root.send({cmd: "toggle_handsfree"})
                        }

                        QQC.ToolTip.text: root.handsfree
                            ? "Listening · Click to turn off · Double-click to type"
                            : "Click to start listening · Double-click to type"
                        QQC.ToolTip.visible: containsMouse && root.visualMode === "idle"
                        QQC.ToolTip.delay: 500
                    }

                    Row {
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.left: parent.left
                        anchors.leftMargin: 14
                        spacing: 8

                        // Apple-style active green dot when ON, muted mic glyph when OFF
                        Rectangle {
                            visible: root.handsfree
                            anchors.verticalCenter: parent.verticalCenter
                            width: 6
                            height: 6
                            radius: 3
                            antialiasing: true
                            color: "#30D158"
                        }

                        Canvas {
                            id: idleMic
                            visible: !root.handsfree
                            anchors.verticalCenter: parent.verticalCenter
                            width: 14
                            height: 14
                            onPaint: {
                                const ctx = getContext("2d")
                                ctx.clearRect(0, 0, width, height)
                                ctx.strokeStyle = "#8E8E93"
                                ctx.lineWidth = 1.4
                                ctx.lineCap = "round"
                                ctx.beginPath()
                                ctx.roundedRect(4.8, 1.5, 4.4, 7.0, 2.2, 2.2)
                                ctx.moveTo(2.8, 6.8)
                                ctx.arc(7.0, 6.8, 4.2, Math.PI, 0, true)
                                ctx.moveTo(7.0, 11.0)
                                ctx.lineTo(7.0, 13.0)
                                ctx.stroke()
                            }
                        }

                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            text: root.handsfree ? "Listening" : "Kite"
                            font.family: "Adwaita Sans"
                            font.pixelSize: 12
                            font.weight: Font.Medium
                            color: root.handsfree ? "#F5F5F7" : "#A1A1A6"
                        }
                    }

                    // Minimal monochrome power/quit button on right end of idle pill
                    Rectangle {
                        id: quitBtn
                        anchors.right: parent.right
                        anchors.rightMargin: 5
                        anchors.verticalCenter: parent.verticalCenter
                        width: 24
                        height: 24
                        radius: 12
                        antialiasing: true
                        color: quitArea.pressed ? "#3A3A3C" : quitArea.containsMouse ? "#1C1C1E" : "transparent"
                        Behavior on color { ColorAnimation { duration: 90 } }

                        Canvas {
                            id: quitIcon
                            anchors.centerIn: parent
                            width: 13
                            height: 13
                            property bool hovered: quitArea.containsMouse
                            onHoveredChanged: requestPaint()
                            onPaint: {
                                const ctx = getContext("2d")
                                ctx.clearRect(0, 0, width, height)
                                ctx.strokeStyle = hovered ? "#FF453A" : "#8E8E93"
                                ctx.lineWidth = 1.4
                                ctx.lineCap = "round"
                                ctx.beginPath()
                                ctx.arc(6.5, 7.0, 4.2, -0.85, Math.PI + 0.85)
                                ctx.moveTo(6.5, 1.8)
                                ctx.lineTo(6.5, 5.8)
                                ctx.stroke()
                            }
                        }

                        MouseArea {
                            id: quitArea
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.send({cmd: "quit"})
                            QQC.ToolTip.text: "Quit Kite"
                            QQC.ToolTip.visible: containsMouse && root.visualMode === "idle"
                            QQC.ToolTip.delay: 450
                        }
                    }
                }

                IslandLayer {
                    active: root.visualMode === "input"
                    visible: active || opacity > 0.01
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 368
                    height: 46

                    Text {
                        anchors.left: parent.left
                        anchors.leftMargin: 18
                        anchors.verticalCenter: parent.verticalCenter
                        text: "✦"
                        color: "#38BDF8"
                        font.pixelSize: 16
                    }

                    TextInput {
                        id: inputField
                        anchors.left: parent.left
                        anchors.leftMargin: 42
                        anchors.right: parent.right
                        anchors.rightMargin: 44
                        anchors.verticalCenter: parent.verticalCenter
                        height: 32
                        verticalAlignment: TextInput.AlignVCenter
                        font.family: "Adwaita Sans"
                        font.pixelSize: 15
                        color: "#F5F5F7"
                        selectionColor: "#286A91"
                        selectByMouse: true
                        maximumLength: 1000
                        clip: true
                        onAccepted: {
                            if (!text.trim()) return
                            root.send({cmd: "submit_text", text: inputField.text})
                            root.inputOpen = false
                        }
                        Keys.onEscapePressed: root.inputOpen = false
                    }

                    Text {
                        anchors.left: inputField.left
                        anchors.verticalCenter: inputField.verticalCenter
                        visible: inputField.displayText.length === 0
                        text: "Ask Kite anything…"
                        font: inputField.font
                        color: "#8E8E93"
                    }

                    PillButton {
                        anchors.right: parent.right
                        anchors.rightMargin: 12
                        anchors.verticalCenter: parent.verticalCenter
                        width: 24
                        label: "×"
                        textSize: 16
                        tint: "#A1A1A6"
                        onClicked: root.inputOpen = false
                    }
                }

                IslandLayer {
                    active: root.visualMode === "cruise"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 268
                    height: 44

                    Text {
                        anchors.left: parent.left
                        anchors.leftMargin: 16
                        anchors.right: cruiseControls.left
                        anchors.rightMargin: 8
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.event.badge || root.statusSummary || "Scroll"
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.family: "Adwaita Sans"
                        font.pixelSize: 13
                        font.weight: Font.DemiBold
                        color: "#BAE6FD"
                    }

                    Row {
                        id: cruiseControls
                        anchors.right: parent.right
                        anchors.rightMargin: 9
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: 5

                        Repeater {
                            model: [
                                {label: "−", delta: "slower"},
                                {label: "+", delta: "faster"},
                                {label: "⇅", delta: "flip"}
                            ]
                            PillButton {
                                required property var modelData
                                label: modelData.label
                                textSize: 16
                                width: 28
                                height: 28
                                onClicked: root.send({cmd: "cruise", delta: modelData.delta})
                            }
                        }
                        PillButton {
                            height: 28
                            label: "Stop"
                            tint: "#FF453A"
                            onClicked: root.send({cmd: "stop"})
                        }
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 2. LISTENING PILL (248 x 42) — REAL 9-BAND SILVER WAVEFORM
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "listening"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 248
                    height: 42

                    MouseArea {
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.send({cmd: "toggle_ptt"})
                    }

                    // Apple 5px orange microphone capture dot
                    Rectangle {
                        id: micDot
                        anchors.left: parent.left
                        anchors.leftMargin: 16
                        anchors.verticalCenter: parent.verticalCenter
                        width: 5
                        height: 5
                        radius: 2.5
                        color: "#FF9F0A"
                    }

                    // 9-bar silver FFT waveform (3px wide, 3px gaps = 51px total)
                    Row {
                        id: waveform
                        anchors.left: micDot.right
                        anchors.leftMargin: 8
                        anchors.verticalCenter: parent.verticalCenter
                        height: 22
                        spacing: 3

                        Repeater {
                            model: 9
                            Rectangle {
                                required property int index
                                readonly property real amp: Math.min(1.0, 0.72 * root.bandEnergy(index) + 0.28 * root.audioLevel)

                                anchors.verticalCenter: parent.verticalCenter
                                width: 3
                                height: 3 + 19 * root.waveEnvelope[index] * Math.pow(amp, 0.85)
                                radius: 1.5
                                color: "#E5E5EA"

                                Behavior on height {
                                    NumberAnimation { duration: 36; easing.type: Easing.Linear }
                                }
                            }
                        }
                    }

                    // One-line live transcript
                    Text {
                        anchors.left: waveform.right
                        anchors.leftMargin: 12
                        anchors.right: parent.right
                        anchors.rightMargin: 16
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.transcript || "Listening"
                        maximumLineCount: 1
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        font.family: "Adwaita Sans"
                        font.pixelSize: 13
                        font.weight: root.transcript ? Font.Medium : Font.Normal
                        color: root.transcript ? "#F5F5F7" : "#A1A1A6"
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 3. THINKING PILL (232 x 44)
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "thinking"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 232
                    height: 44

                    Item {
                        id: thinkSpinner
                        anchors.left: parent.left
                        anchors.leftMargin: 16
                        anchors.verticalCenter: parent.verticalCenter
                        width: 14
                        height: 14
                        RotationAnimator on rotation {
                            from: 0
                            to: 360
                            duration: 900
                            loops: Animation.Infinite
                            running: root.visualMode === "thinking"
                        }
                        Canvas {
                            anchors.fill: parent
                            onPaint: {
                                const ctx = getContext("2d")
                                ctx.clearRect(0, 0, width, height)
                                ctx.strokeStyle = "#A1A1A6"
                                ctx.lineWidth = 1.6
                                ctx.lineCap = "round"
                                ctx.beginPath()
                                ctx.arc(7, 7, 5.2, -Math.PI * 0.4, Math.PI * 0.85)
                                ctx.stroke()
                            }
                        }
                    }

                    Text {
                        anchors.left: thinkSpinner.right
                        anchors.leftMargin: 10
                        anchors.right: thinkStop.left
                        anchors.rightMargin: 8
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.statusSummary || root.transcript || "Thinking"
                        maximumLineCount: 1
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        font.family: "Adwaita Sans"
                        font.pixelSize: 13
                        font.weight: Font.Medium
                        color: "#F5F5F7"
                    }

                    Item {
                        id: thinkStop
                        anchors.right: parent.right
                        anchors.rightMargin: 12
                        anchors.verticalCenter: parent.verticalCenter
                        width: 24
                        height: 24

                        Rectangle {
                            anchors.centerIn: parent
                            width: 9
                            height: 9
                            radius: 2
                            color: "#FF453A"
                            opacity: thinkStopArea.pressed ? 0.6 : thinkStopArea.containsMouse ? 1.0 : 0.85
                            Behavior on opacity { NumberAnimation { duration: 90; easing.type: Easing.OutQuad } }
                        }
                        MouseArea {
                            id: thinkStopArea
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.send({cmd: "stop"})
                        }
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 4. RUNNING COMMAND / TASK PILL (312 x 54)
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "running"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 312
                    height: 54

                    // Top row: glyph + command/action + stop
                    Item {
                        anchors.top: parent.top
                        anchors.topMargin: 10
                        anchors.left: parent.left
                        anchors.right: parent.right
                        height: 22

                        Text {
                            id: cmdGlyph
                            visible: root.isCommand
                            anchors.left: parent.left
                            anchors.leftMargin: 16
                            anchors.verticalCenter: parent.verticalCenter
                            text: ">_"
                            font.family: "Adwaita Mono"
                            font.pixelSize: 12
                            font.weight: Font.Medium
                            color: "#A1A1A6"
                        }

                        Item {
                            id: actSpinner
                            visible: !root.isCommand
                            anchors.left: parent.left
                            anchors.leftMargin: 16
                            anchors.verticalCenter: parent.verticalCenter
                            width: 14
                            height: 14
                            RotationAnimator on rotation {
                                from: 0
                                to: 360
                                duration: 900
                                loops: Animation.Infinite
                                running: root.visualMode === "running" && !root.isCommand
                            }
                            Canvas {
                                anchors.fill: parent
                                onPaint: {
                                    const ctx = getContext("2d")
                                    ctx.clearRect(0, 0, width, height)
                                    ctx.strokeStyle = "#A1A1A6"
                                    ctx.lineWidth = 1.6
                                    ctx.lineCap = "round"
                                    ctx.beginPath()
                                    ctx.arc(7, 7, 5.2, -Math.PI * 0.4, Math.PI * 0.85)
                                    ctx.stroke()
                                }
                            }
                        }

                        Text {
                            anchors.left: root.isCommand ? cmdGlyph.right : actSpinner.right
                            anchors.leftMargin: 10
                            anchors.right: runStop.left
                            anchors.rightMargin: 8
                            anchors.verticalCenter: parent.verticalCenter
                            text: root.activeCommand || root.statusSummary || "Running"
                            maximumLineCount: 1
                            elide: Text.ElideRight
                            textFormat: Text.PlainText
                            font.family: root.isCommand ? "Adwaita Mono" : "Adwaita Sans"
                            font.pixelSize: root.isCommand ? 12 : 14
                            font.weight: root.isCommand ? Font.Normal : Font.Medium
                            color: "#F5F5F7"
                        }

                        Item {
                            id: runStop
                            anchors.right: parent.right
                            anchors.rightMargin: 12
                            anchors.verticalCenter: parent.verticalCenter
                            width: 24
                            height: 24

                            Rectangle {
                                anchors.centerIn: parent
                                width: 9
                                height: 9
                                radius: 2
                                color: "#FF453A"
                                opacity: runStopArea.pressed ? 0.6 : runStopArea.containsMouse ? 1.0 : 0.85
                                Behavior on opacity { NumberAnimation { duration: 90; easing.type: Easing.OutQuad } }
                            }
                            MouseArea {
                                id: runStopArea
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: root.send({cmd: "stop"})
                            }
                        }
                    }

                    // Thin 2px monochrome Apple progress track
                    Rectangle {
                        id: progressTrack
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: parent.bottom
                        anchors.leftMargin: 16
                        anchors.rightMargin: 16
                        anchors.bottomMargin: 12
                        height: 2
                        radius: 1
                        color: "#29292B"
                        clip: true

                        // Determinate fill when known
                        Rectangle {
                            visible: root.progress >= 0
                            anchors.left: parent.left
                            anchors.top: parent.top
                            anchors.bottom: parent.bottom
                            width: parent.width * Math.max(0.04, Math.min(1.0, root.progress))
                            radius: 1
                            color: "#F2F2F7"
                            Behavior on width {
                                NumberAnimation { duration: 180; easing.type: Easing.OutCubic }
                            }
                        }

                        // Indeterminate 28% silver sweep every 1,150ms
                        Rectangle {
                            id: sweepBar
                            visible: root.progress < 0
                            y: 0
                            height: parent.height
                            width: parent.width * 0.28
                            radius: 1
                            color: "#F2F2F7"

                            SequentialAnimation on x {
                                running: root.visualMode === "running" && root.progress < 0
                                loops: Animation.Infinite
                                NumberAnimation {
                                    from: -sweepBar.width
                                    to: progressTrack.width
                                    duration: 1150
                                    easing.type: Easing.InOutCubic
                                }
                            }
                        }
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 5. BRIEF SUCCESS PILL (156..276 x 36)
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "brief"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: shell.width
                    height: 36

                    Row {
                        id: briefRow
                        anchors.centerIn: parent
                        spacing: 7

                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            text: "✓"
                            font.family: "Adwaita Sans"
                            font.pixelSize: 13
                            font.weight: Font.DemiBold
                            color: "#F5F5F7"
                        }

                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            width: Math.min(implicitWidth, 220 - (speedBadge.visible ? speedBadge.width + briefRow.spacing : 0))
                            text: root.reply
                            maximumLineCount: 1
                            elide: Text.ElideRight
                            textFormat: Text.PlainText
                            font.family: "Adwaita Sans"
                            font.pixelSize: 13
                            font.weight: Font.Medium
                            color: "#F5F5F7"
                        }

                        Rectangle {
                            id: speedBadge
                            anchors.verticalCenter: parent.verticalCenter
                            visible: !!root.event.badge
                            width: badgeText.width + 14
                            height: 20
                            radius: 10
                            color: root.accent === "local" ? "#2034D399" : "#1CFFFFFF"

                            Text {
                                id: badgeText
                                anchors.centerIn: parent
                                width: Math.min(implicitWidth, 92)
                                elide: Text.ElideRight
                                text: root.event.badge || ""
                                textFormat: Text.PlainText
                                font.family: "Adwaita Mono"
                                font.pixelSize: 11
                                font.weight: Font.Medium
                                color: root.accent === "local" ? "#34D399" : "#E5E5EA"
                            }
                        }
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 6. EXPANDED ANSWER / ERROR CARD (392 x 96..280)
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "answer"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 392
                    height: shell.height

                    Flickable {
                        id: answerViewport
                        anchors.top: parent.top
                        anchors.topMargin: 18
                        anchors.left: parent.left
                        anchors.leftMargin: 20
                        width: 352
                        height: Math.min(200, contentHeight)
                        contentWidth: width
                        contentHeight: answerText.implicitHeight
                        clip: true
                        boundsBehavior: Flickable.StopAtBounds
                        flickableDirection: Flickable.VerticalFlick
                        QQC.ScrollIndicator.vertical: QQC.ScrollIndicator {}

                        Text {
                            id: answerText
                            width: answerViewport.width
                            text: root.reply || (root.phase === "error" ? "Something went wrong." : "")
                            onTextChanged: {
                                answerViewport.cancelFlick()
                                answerViewport.contentY = 0
                            }
                            textFormat: Text.PlainText
                            wrapMode: Text.Wrap
                            font.family: "Adwaita Sans"
                            font.pixelSize: 15
                            lineHeightMode: Text.FixedHeight
                            lineHeight: 21
                            color: root.phase === "error" ? "#FF453A" : "#F5F5F7"
                        }
                    }

                    // Restrained single-row footer
                    Item {
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: parent.bottom
                        anchors.leftMargin: 20
                        anchors.rightMargin: 20
                        anchors.bottomMargin: 14
                        height: 24

                        Text {
                            anchors.left: parent.left
                            anchors.right: footerActions.left
                            anchors.rightMargin: 12
                            anchors.verticalCenter: parent.verticalCenter
                            text: root.transcript
                            maximumLineCount: 1
                            elide: Text.ElideRight
                            textFormat: Text.PlainText
                            font.family: "Adwaita Sans"
                            font.pixelSize: 12
                            color: "#A1A1A6"
                        }

                        Row {
                            id: footerActions
                            anchors.right: parent.right
                            anchors.verticalCenter: parent.verticalCenter
                            spacing: 14

                            Flickable {
                                visible: root.chips.length > 0
                                width: Math.min(208, chipRow.implicitWidth)
                                height: 24
                                contentWidth: chipRow.implicitWidth
                                contentHeight: height
                                flickableDirection: Flickable.HorizontalFlick
                                boundsBehavior: Flickable.StopAtBounds
                                clip: true

                                Row {
                                    id: chipRow
                                    spacing: 6
                                    Repeater {
                                        model: root.chips
                                        PillButton {
                                            required property string modelData
                                            label: modelData
                                            tint: "#7DD3FC"
                                            onClicked: root.send({cmd: "chip", action: modelData})
                                        }
                                    }
                                }
                            }

                            Text {
                                visible: root.reply.length > 0
                                anchors.verticalCenter: parent.verticalCenter
                                text: root.justCopied ? "Copied" : "Copy"
                                font.family: "Adwaita Sans"
                                font.pixelSize: 12
                                font.weight: Font.Medium
                                color: copyArea.containsMouse || root.justCopied ? "#F5F5F7" : "#A1A1A6"
                                Behavior on color { ColorAnimation { duration: 90 } }

                                MouseArea {
                                    id: copyArea
                                    anchors.fill: parent
                                    anchors.margins: -4
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: {
                                        Quickshell.clipboardText = root.reply
                                        root.justCopied = true
                                        copiedReset.restart()
                                    }
                                }
                            }

                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                text: "Dismiss"
                                font.family: "Adwaita Sans"
                                font.pixelSize: 12
                                font.weight: Font.Medium
                                color: dismissArea.containsMouse ? "#F5F5F7" : "#A1A1A6"
                                Behavior on color { ColorAnimation { duration: 90 } }

                                MouseArea {
                                    id: dismissArea
                                    anchors.fill: parent
                                    anchors.margins: -4
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.dismiss()
                                }
                            }
                        }
                    }
                }

                // ═══════════════════════════════════════════════════════════════
                // 7. DESTRUCTIVE COMMAND CONFIRMATION CARD (408 x 148..280)
                // ═══════════════════════════════════════════════════════════════
                IslandLayer {
                    active: root.visualMode === "confirm"
                    anchors.top: parent.top
                    anchors.horizontalCenter: parent.horizontalCenter
                    width: 408
                    height: shell.height

                    Text {
                        id: confirmQuestion
                        anchors.top: parent.top
                        anchors.topMargin: 18
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.leftMargin: 20
                        anchors.rightMargin: 20
                        text: "Run this command?"
                        font.family: "Adwaita Sans"
                        font.pixelSize: 16
                        font.weight: Font.DemiBold
                        color: "#F5F5F7"
                    }

                    Flickable {
                        anchors.top: confirmQuestion.bottom
                        anchors.topMargin: 8
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: confirmButtons.top
                        anchors.leftMargin: 20
                        anchors.rightMargin: 20
                        anchors.bottomMargin: 12
                        contentWidth: width
                        contentHeight: confirmCmdText.implicitHeight
                        clip: true
                        boundsBehavior: Flickable.StopAtBounds

                        // Complete, never-truncated command in plain text monospace
                        Text {
                            id: confirmCmdText
                            width: parent.width
                            text: root.activeCommand
                            textFormat: Text.PlainText
                            wrapMode: Text.WrapAnywhere
                            font.family: "Adwaita Mono"
                            font.pixelSize: 13
                            lineHeightMode: Text.FixedHeight
                            lineHeight: 18
                            color: "#A1A1A6"
                        }
                    }

                    Row {
                        id: confirmButtons
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: parent.bottom
                        anchors.leftMargin: 20
                        anchors.rightMargin: 20
                        anchors.bottomMargin: 16
                        spacing: 10

                        // Safe default: Cancel
                        Rectangle {
                            width: (parent.width - 10) / 2
                            height: 36
                            radius: 18
                            color: cancelBtnArea.pressed ? "#3A3A3C" : cancelBtnArea.containsMouse ? "#2C2C2E" : "#1C1C1E"
                            Behavior on color { ColorAnimation { duration: 90 } }

                            Text {
                                anchors.centerIn: parent
                                text: "Cancel"
                                font.family: "Adwaita Sans"
                                font.pixelSize: 14
                                font.weight: Font.Medium
                                color: "#F5F5F7"
                            }
                            MouseArea {
                                id: cancelBtnArea
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: root.send({cmd: "reject", confirm_id: root.confirmId})
                            }
                        }

                        // Destructive action: Run (restrained red text)
                        Rectangle {
                            width: (parent.width - 10) / 2
                            height: 36
                            radius: 18
                            color: runBtnArea.pressed ? "#3A3A3C" : runBtnArea.containsMouse ? "#2C2C2E" : "#1C1C1E"
                            Behavior on color { ColorAnimation { duration: 90 } }

                            Text {
                                anchors.centerIn: parent
                                text: "Run"
                                font.family: "Adwaita Sans"
                                font.pixelSize: 14
                                font.weight: Font.DemiBold
                                color: "#FF453A"
                            }
                            MouseArea {
                                id: runBtnArea
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: root.send({cmd: "confirm", confirm_id: root.confirmId})
                            }
                        }
                    }
                }
            }

            // Stable slots keep animations and pointer grabs alive across progress updates.
            Repeater {
                id: jobShelf
                model: 3
                Loader {
                    id: slot
                    required property int index
                    anchors.horizontalCenter: parent.horizontalCenter
                    active: index < root.activeJobs.length
                    sourceComponent: JobPill {
                        modelData: root.activeJobs[slot.index] || ({})
                        onCancel: root.send({cmd: "cancel_job", job_id: modelData.id})
                    }
                }
            }
        }
    }

    // Each cue owns its animation so fast consecutive actions can overlap.
    component CueEffect: Item {
        id: effect
        required property var cue
        property int lifetime: cue.duration_ms || 340
        property real progress
        readonly property real travel: 1 - Math.pow(1 - progress, 3)
        x: cue.x
        y: cue.y
        opacity: Math.min(1, (1 - progress) * 2.5)

        NumberAnimation on progress {
            from: 0
            to: 1
            duration: effect.lifetime
            onFinished: effect.destroy()
        }
    }

    component Beacon: Rectangle {
        width: 8
        height: 8
        radius: 4
        color: "#38BDF8"
        border.width: 1
        border.color: "#C0FFFFFF"

        Rectangle {
            anchors.centerIn: parent
            width: parent.width + 10
            height: width
            radius: width / 2
            color: Qt.alpha(parent.color, 0.20)
        }
    }

    PanelWindow {
        id: overlay
        anchors { top: true; bottom: true; left: true; right: true }
        color: "transparent"
        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
        WlrLayershell.namespace: "kite-overlay"
        exclusiveZone: -1
        mask: Region {}
        visible: stage.children.length > 0

        Item {
            id: stage
            anchors.fill: parent
        }

        function showCue(cue) {
            switch (cue.kind) {
            case "click":
            case "double_click":
            case "right_click":
                ripple.createObject(stage, {cue})
                break
            case "drag":
                trajectory.createObject(stage, {cue})
                break
            case "highlight":
            case "crop":
                highlight.createObject(stage, {cue})
                break
            case "scroll":
                scrollHint.createObject(stage, {cue})
                break
            }
        }

        Component {
            id: ripple
            CueEffect {
                id: pulse
                readonly property color tint: cue.kind === "right_click" ? "#FF9F0A" : "#38BDF8"
                readonly property bool twice: cue.kind === "double_click"

                Repeater {
                    model: pulse.twice ? 2 : 1
                    Rectangle {
                        required property int index
                        readonly property real t: pulse.twice ? (pulse.progress - index * 0.35) / 0.65 : pulse.progress
                        visible: t >= 0 && t < 1
                        anchors.centerIn: parent
                        width: 10 + 52 * (1 - Math.pow(1 - Math.max(0, t), 2))
                        height: width
                        radius: width / 2
                        opacity: 1 - t
                        border.color: pulse.tint
                        border.width: 2
                        color: Qt.alpha(pulse.tint, 0.10)
                    }
                }

                Beacon {
                    anchors.centerIn: parent
                    color: pulse.tint
                    scale: 1 + 0.4 * Math.sin(pulse.progress * Math.PI * (pulse.twice ? 3 : 1))
                }
            }
        }

        Component {
            id: trajectory
            CueEffect {
                id: drag
                lifetime: 420
                readonly property real dx: cue.x2 - cue.x
                readonly property real dy: cue.y2 - cue.y

                Rectangle {
                    y: -1
                    height: 2
                    width: Math.hypot(drag.dx, drag.dy) * drag.travel
                    transformOrigin: Item.Left
                    rotation: Math.atan2(drag.dy, drag.dx) * 180 / Math.PI
                    color: "#38BDF8"
                    antialiasing: true
                    Rectangle {
                        anchors.fill: parent
                        anchors.margins: -3
                        radius: 4
                        color: "#3038BDF8"
                    }
                }
                Beacon { anchors.centerIn: parent }
                Beacon {
                    x: drag.dx * drag.travel - width / 2
                    y: drag.dy * drag.travel - height / 2
                }
            }
        }

        Component {
            id: highlight
            CueEffect {
                id: targetBox
                width: cue.w
                height: cue.h

                Rectangle {
                    anchors.fill: parent
                    anchors.margins: -5 * (1 - targetBox.travel)
                    radius: 12
                    border.width: 2
                    border.color: "#38BDF8"
                    color: "#1838BDF8"
                }

                Rectangle {
                    visible: !!targetBox.cue.label
                    x: 8
                    y: targetBox.y >= 34 ? -30 : 8
                    width: tag.width + 20
                    height: 24
                    radius: 12
                    color: "#ED06141F"
                    border.color: "#8038BDF8"
                    Text {
                        id: tag
                        anchors.centerIn: parent
                        width: Math.min(implicitWidth, 220)
                        text: targetBox.cue.label || ""
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.family: "Adwaita Sans"
                        font.pixelSize: 12
                        font.weight: Font.DemiBold
                        color: "#BAE6FD"
                    }
                }
            }
        }

        Component {
            id: scrollHint
            CueEffect {
                id: hint
                readonly property bool up: /↑|up/i.test(cue.label || "") || cue.y2 < 0
                Rectangle {
                    x: 12
                    y: -14 + (hint.up ? -28 : 28) * hint.travel
                    width: 28
                    height: 28
                    radius: 14
                    color: "#CC06141F"
                    border.color: "#5538BDF8"
                    Text {
                        anchors.centerIn: parent
                        text: hint.up ? "↑" : "↓"
                        font.pixelSize: 18
                        color: "#7DD3FC"
                    }
                }
            }
        }
    }
}
