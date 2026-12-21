import QtQuick
import QtQuick.Controls as QQC
import Quickshell
import Quickshell.Io
import Quickshell.Wayland

ShellRoot {
    id: root
    property var event: ({state: "idle"})
    readonly property string phase: event.state || "idle"
    readonly property bool micArmed: Boolean(event.handsfree) || phase === "listening"
    readonly property bool listening: phase === "listening"
    readonly property bool busy: phase === "thinking" || phase === "acting"
    readonly property bool finished: phase === "done" || phase === "error"
    readonly property bool expanded: listening || busy || finished
    readonly property string reply: finished ? (event.summary || "").trim() : ""
    readonly property string transcript: (event.transcript || "").trim()
    readonly property real level: Math.max(0, Math.min(1, event.level || 0))

    function send(command: string) {
        if (!socket.connected) return
        socket.write(JSON.stringify({cmd: command}) + "\n")
        socket.flush()
    }

    function dismiss() {
        collapse.stop()
        root.event = {state: "idle", handsfree: root.micArmed}
    }

    Timer {
        id: collapse
        interval: root.reply.length > 40 || root.reply.includes("\n") ? 15000 : 6500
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
        onConnectedChanged: if (!connected) {
            collapse.stop()
            root.event = {state: "idle"}
        }
        parser: SplitParser {
            splitMarker: "\n"
            onRead: data => {
                let next
                try { next = JSON.parse(data) } catch (error) { return }
                if (!next || !next.state) return
                collapse.stop()
                root.event = next
                if (root.finished && !hover.hovered) collapse.restart()
            }
        }
    }

    component Control: Rectangle {
        id: button
        required property string label
        signal clicked()
        QQC.ToolTip.text: label
        QQC.ToolTip.visible: area.containsMouse && button.visible && button.enabled
        QQC.ToolTip.delay: 450
        width: 28
        height: 28
        radius: 14
        color: area.pressed ? "#38ffffff" : area.containsMouse ? "#25ffffff" : "#10ffffff"
        MouseArea {
            id: area
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: button.clicked()
        }
    }

    PanelWindow {
        anchors.bottom: true
        margins.bottom: 2
        implicitWidth: 560
        implicitHeight: 340
        color: "transparent"
        mask: Region { item: shell }
        exclusionMode: ExclusionMode.Ignore
        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: WlrKeyboardFocus.None
        WlrLayershell.namespace: "skydive"

        // Leave room for the shadow inside the fixed surface and outside the input mask.
        Repeater {
            model: 3
            Rectangle {
                required property int index
                readonly property int spread: 8 - index * 3
                anchors.centerIn: shell
                anchors.verticalCenterOffset: 8 - index * 2
                width: shell.width + 2 * spread
                height: shell.height + 2 * spread
                radius: shell.radius + spread
                color: ["#06000000", "#0b000000", "#16000000"][index]
            }
        }

        Rectangle {
            id: shell
            anchors.bottomMargin: 16
            anchors.bottom: parent.bottom
            anchors.horizontalCenter: parent.horizontalCenter
            width: root.expanded ? 460 : 136
            height: !root.expanded ? 34 : root.reply ? 76 + viewport.height : 48
            radius: Math.min(height / 2, 24)
            color: "#ec101218"
            border.color: "#1cffffff"
            border.width: 1
            clip: true

            Rectangle {
                anchors.horizontalCenter: parent.horizontalCenter
                y: 1
                width: shell.width - 2 * shell.radius
                height: 1
                gradient: Gradient {
                    orientation: Gradient.Horizontal
                    GradientStop { position: 0; color: "transparent" }
                    GradientStop { position: 0.5; color: "#14ffffff" }
                    GradientStop { position: 1; color: "transparent" }
                }
            }

            Behavior on width {
                NumberAnimation { duration: 180; easing.type: Easing.OutCubic }
            }
            Behavior on height {
                NumberAnimation { duration: 180; easing.type: Easing.OutCubic }
            }

            HoverHandler {
                id: hover
                onHoveredChanged: {
                    if (hovered) collapse.stop()
                    else if (root.finished) collapse.restart()
                }
            }

            MouseArea {
                anchors.fill: parent
                anchors.rightMargin: 34
                enabled: !root.expanded
                cursorShape: Qt.PointingHandCursor
                onClicked: root.send("toggle_handsfree")
                Row {
                    anchors.centerIn: parent
                    spacing: 8
                    opacity: root.expanded ? 0 : 1
                    Behavior on opacity { NumberAnimation { duration: 70 } }
                    Rectangle {
                        anchors.verticalCenter: parent.verticalCenter
                        width: 6
                        height: 6
                        radius: 3
                        color: root.micArmed ? "#83d8aa" : hover.hovered ? "#edf3ff" : "#99a6bc"
                    }
                    Text {
                        text: root.micArmed ? "Listening" : "Skydive"
                        font.pixelSize: 13
                        font.weight: Font.Medium
                        color: "#e8edf7"
                    }
                }
            }

            Control {
                visible: !root.expanded
                anchors.right: parent.right
                anchors.rightMargin: 4
                anchors.verticalCenter: parent.verticalCenter
                label: "Quit Skydive"
                onClicked: root.send("quit")
                Canvas {
                    anchors.centerIn: parent
                    width: 16
                    height: 16
                    onPaint: {
                        const ctx = getContext("2d")
                        ctx.strokeStyle = "#b7c2d4"
                        ctx.lineWidth = 1.5
                        ctx.lineCap = "round"
                        ctx.beginPath()
                        ctx.arc(8, 8.5, 5.5, -0.85, Math.PI + 0.85)
                        ctx.moveTo(8, 2)
                        ctx.lineTo(8, 7)
                        ctx.stroke()
                    }
                }
            }

            // Keep wrapping and control positions independent of the animated width.
            Item {
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.bottom: parent.bottom
                width: 460
                height: parent.height
                opacity: root.expanded ? Math.max(0, (shell.width - 410) / 50) : 0
                enabled: opacity > 0.9

                Flickable {
                    id: viewport
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.bottom: divider.top
                    anchors.bottomMargin: 10
                    width: 424
                    height: Math.min(200, contentHeight)
                    contentWidth: width
                    contentHeight: answer.implicitHeight
                    clip: true
                    boundsBehavior: Flickable.StopAtBounds
                    flickableDirection: Flickable.VerticalFlick
                    QQC.ScrollIndicator.vertical: QQC.ScrollIndicator {}
                    Text {
                        id: answer
                        width: viewport.width - 10
                        text: root.reply
                        onTextChanged: {
                            viewport.cancelFlick()
                            viewport.contentY = 0
                        }
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        font.pixelSize: 14
                        lineHeightMode: Text.FixedHeight
                        lineHeight: 20
                        color: "#e8edf7"
                    }
                }
                Rectangle {
                    id: divider
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.bottom: bar.top
                    visible: !!root.reply
                    width: viewport.width
                    height: 1
                    color: "#14ffffff"
                }

                Item {
                    id: bar
                    anchors.bottom: parent.bottom
                    width: parent.width
                    height: 48

                    Row {
                        id: indicator
                        anchors.left: parent.left
                        anchors.leftMargin: 18
                        anchors.verticalCenter: parent.verticalCenter
                        height: 24
                        spacing: 3
                        Repeater {
                            model: root.listening ? 5 : 0
                            Rectangle {
                                required property int index
                                anchors.verticalCenter: parent.verticalCenter
                                width: 3
                                property real breath: 0
                                SequentialAnimation on breath {
                                    loops: Animation.Infinite
                                    NumberAnimation { to: 1; duration: 650 + index * 93; easing.type: Easing.InOutSine }
                                    NumberAnimation { to: 0; duration: 650 + index * 93; easing.type: Easing.InOutSine }
                                }
                                height: 4 + 2 * breath + root.level * (0.72 + 0.28 * breath)
                                    * (18 - 4 * Math.abs(index - 2))
                                radius: 1.5
                                color: "#dcfff3"
                                Behavior on height {
                                    NumberAnimation { duration: 65 + index * 9; easing.type: Easing.OutQuad }
                                }
                            }
                        }
                        Rectangle {
                            visible: !root.listening
                            anchors.verticalCenter: parent.verticalCenter
                            width: 7
                            height: 7
                            radius: 4
                            color: "#d7dfec"
                        }
                    }
                    Text {
                        anchors.left: indicator.right
                        anchors.leftMargin: 12
                        anchors.right: controls.left
                        anchors.rightMargin: 12
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.transcript || (root.listening ? "Listening…"
                            : root.busy ? "" : root.phase === "error" ? "Error" : "Done")
                        maximumLineCount: 1
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        font.pixelSize: 14
                        font.weight: Font.Medium
                        color: "#f1f5fc"
                    }
                    Row {
                        id: controls
                        anchors.right: parent.right
                        anchors.rightMargin: 10
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: 6
                        Rectangle {
                            visible: root.busy
                            anchors.verticalCenter: parent.verticalCenter
                            width: status.implicitWidth + 20
                            height: 24
                            radius: 12
                            color: "#12ffffff"
                            Text {
                                id: status
                                anchors.centerIn: parent
                                text: root.phase === "acting" ? "Acting…" : "Thinking…"
                                font.pixelSize: 12
                                color: "#d7dfec"
                                SequentialAnimation on opacity {
                                    running: root.busy
                                    loops: Animation.Infinite
                                    NumberAnimation { from: 1; to: 0.58; duration: 950; easing.type: Easing.InOutSine }
                                    NumberAnimation { to: 1; duration: 950; easing.type: Easing.InOutSine }
                                }
                            }
                        }
                        Text {
                            anchors.verticalCenter: parent.verticalCenter
                            visible: root.finished && !!root.event.tier
                            rightPadding: 6
                            text: {
                                const ms = Math.round(root.event.latency_ms || 0)
                                const time = ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : ms + "ms"
                                return time + " · " + (root.event.tier || "")
                            }
                            textFormat: Text.PlainText
                            font.pixelSize: 12
                            color: "#a4afc1"
                        }
                        Control {
                            visible: !!root.reply
                            label: "Copy reply"
                            onClicked: Quickshell.clipboardText = root.reply
                            Canvas {
                                anchors.centerIn: parent
                                width: 18
                                height: 18
                                onPaint: {
                                    const ctx = getContext("2d")
                                    ctx.strokeStyle = "#e8edf7"
                                    ctx.lineWidth = 1.4
                                    ctx.lineCap = "round"
                                    ctx.beginPath()
                                    ctx.roundedRect(6, 6, 9, 10, 2, 2)
                                    ctx.moveTo(3, 12)
                                    ctx.lineTo(3, 4)
                                    ctx.quadraticCurveTo(3, 2, 5, 2)
                                    ctx.lineTo(11, 2)
                                    ctx.stroke()
                                }
                            }
                        }
                        Control {
                            label: "Toggle hands-free listening"
                            onClicked: root.send("toggle_handsfree")
                            Canvas {
                                anchors.centerIn: parent
                                width: 18
                                height: 18
                                onPaint: {
                                    const ctx = getContext("2d")
                                    ctx.strokeStyle = "#e8edf7"
                                    ctx.lineWidth = 1.5
                                    ctx.lineCap = "round"
                                    ctx.beginPath()
                                    ctx.roundedRect(6.5, 1.5, 5, 9, 2.5, 2.5)
                                    ctx.moveTo(3.5, 8)
                                    ctx.arc(9, 8, 5.5, Math.PI, 0, true)
                                    ctx.moveTo(9, 13.5)
                                    ctx.lineTo(9, 16.5)
                                    ctx.stroke()
                                }
                            }
                        }
                        Control {
                            label: "Stop"
                            onClicked: root.send("stop")
                            visible: root.busy
                            Rectangle {
                                anchors.centerIn: parent
                                width: 9
                                height: 9
                                radius: 2
                                color: "#e8edf7"
                            }
                        }
                        Control {
                            visible: root.finished
                            label: "Dismiss reply"
                            onClicked: root.dismiss()
                            Text {
                                anchors.centerIn: parent
                                text: "×"
                                font.pixelSize: 18
                                color: "#c8d2e6"
                            }
                        }
                    }
                }
            }
        }
    }
}
