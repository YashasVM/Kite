import QtQuick
import QtQuick.Controls as QQC
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root

    property var event: ({type: "state", revision: 0, state: "idle"})
    property int revision: 0
    property real audioLevel: 0
    property var audioBands: [0, 0, 0, 0, 0, 0, 0, 0, 0]
    property bool justCopied: false
    property bool runningVisible: false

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

    readonly property bool briefSuccess: phase === "done" && !isConfirm && reply.length > 0 && reply.length <= 28 && !reply.includes("\n")
    readonly property bool expandedCard: finished && !briefSuccess

    readonly property string visualMode: {
        if (listening) return "listening"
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
        path: Quickshell.env("XDG_RUNTIME_DIR") + "/skydive/hud.sock"
        connected: true
        onConnectedChanged: {
            if (!connected) {
                collapse.stop()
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

    PanelWindow {
        anchors.top: true
        margins.top: 8
        implicitWidth: 460
        implicitHeight: 320
        color: "transparent"

        exclusionMode: ExclusionMode.Normal
        exclusiveZone: 0

        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
        WlrLayershell.namespace: "skydive"

        mask: Region { item: shell }

        // Pure matte jet-black Apple Dynamic Island capsule anchored top-center, expanding downward.
        Rectangle {
            id: shell
            anchors.top: parent.top
            anchors.horizontalCenter: parent.horizontalCenter

            readonly property int morphDuration: {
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
                if (root.visualMode === "brief") return 156
                if (root.visualMode === "confirm") return 408
                return 392
            }

            height: {
                if (root.visualMode === "idle") return 34
                if (root.visualMode === "listening") return 42
                if (root.visualMode === "thinking") return 44
                if (root.visualMode === "running") return 54
                if (root.visualMode === "brief") return 36
                if (root.visualMode === "confirm") {
                    return Math.max(148, Math.min(280, 108 + confirmCmdText.implicitHeight))
                }
                return Math.max(96, Math.min(280, 68 + answerViewport.height))
            }

            radius: Math.min(height / 2, 26)
            color: "#000000"
            border.color: "#1CFFFFFF"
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
                        if (mouse.button === Qt.RightButton) {
                            root.send({cmd: "toggle_ptt"})
                        } else {
                            root.send({cmd: "toggle_handsfree"})
                        }
                    }

                    QQC.ToolTip.text: root.handsfree
                        ? "Listening · Click to turn off"
                        : "Click to start listening"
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
                        text: root.handsfree ? "Listening" : "Skydive"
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
                        QQC.ToolTip.text: "Quit Skydive"
                        QQC.ToolTip.visible: containsMouse && root.visualMode === "idle"
                        QQC.ToolTip.delay: 450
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
            // 5. BRIEF SUCCESS PILL (156 x 36)
            // ═══════════════════════════════════════════════════════════════
            IslandLayer {
                active: root.visualMode === "brief"
                anchors.top: parent.top
                anchors.horizontalCenter: parent.horizontalCenter
                width: 156
                height: 36

                Row {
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
                        width: Math.min(implicitWidth, 112)
                        text: root.reply
                        maximumLineCount: 1
                        elide: Text.ElideRight
                        textFormat: Text.PlainText
                        font.family: "Adwaita Sans"
                        font.pixelSize: 13
                        font.weight: Font.Medium
                        color: "#F5F5F7"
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
    }
}
