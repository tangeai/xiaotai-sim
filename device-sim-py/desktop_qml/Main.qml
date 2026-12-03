import QtQuick
import QtQuick.Controls.Material
import QtQuick.Layouts
import QtQuick.Dialogs

ApplicationWindow {
    id: window
    required property QtObject device
    readonly property var state: device ? device.state : ({})
    readonly property color ink: "#182823"
    readonly property color quiet: "#53665e"
    readonly property color accent: "#176a51"

    width: 1100
    height: 740
    minimumWidth: 800
    minimumHeight: 620
    visible: true
    title: device.text("小钛设备模拟器")
    color: "#eef1ed"
    font.pixelSize: 14
    Material.theme: Material.Light
    Material.accent: accent
    Material.primary: accent
    palette.windowText: ink
    palette.buttonText: ink
    palette.text: ink
    palette.button: "#edf2ee"
    palette.base: "#ffffff"
    palette.highlight: accent
    palette.highlightedText: "#ffffff"
    palette.mid: "#cdd7d0"

    onClosing: device.close()
    onActiveChanged: if (!active && device) device.setTalk(false)

    header: Rectangle {
        height: 68
        color: "#fbfcfa"
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 28
            anchors.rightMargin: 28
            spacing: 12

            Image {
                Layout.preferredWidth: 34
                Layout.preferredHeight: 34
                source: window.device.appIcon
                fillMode: Image.PreserveAspectFit
                mipmap: true
            }
            Label {
                text: window.device.text("小钛设备模拟器")
                font.pixelSize: 18
                font.weight: Font.DemiBold
            }
            Item { Layout.fillWidth: true }
            Rectangle {
                implicitWidth: connection.implicitWidth + 24
                implicitHeight: 32
                radius: 16
                color: window.state.online ? "#e5f3e9" : "#eef0ec"
                Row {
                    id: connection
                    anchors.centerIn: parent
                    spacing: 7
                    Rectangle {
                        anchors.verticalCenter: parent.verticalCenter
                        width: 7
                        height: 7
                        radius: 4
                        color: window.state.online ? "#278355" : "#809185"
                    }
                    Label {
                        text: window.state.online ? window.device.text("在线") : window.state.status
                        color: window.state.online ? "#235b41" : window.quiet
                    }
                }
            }
        }
        Rectangle {
            anchors.bottom: parent.bottom
            width: parent.width
            height: 1
            color: "#dbe3dc"
        }
    }

    RowLayout {
        anchors.fill: parent
        anchors.margins: 24
        spacing: 20

        DeviceScreen {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumWidth: 385
            device: window.device
            screenState: window.state
        }

        Rectangle {
            Layout.preferredWidth: Math.min(376, window.width * 0.41)
            Layout.fillHeight: true
            radius: 20
            color: "#fbfcfa"
            border.color: "#dce5dd"

            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 20
                spacing: 14

                ScrollView {
                    id: controls
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    contentWidth: availableWidth

                    ColumnLayout {
                        width: controls.availableWidth
                        spacing: 13

                        Label {
                            text: window.device.text(window.state.binding ? "绑定到你的账号" : "设备控制")
                            font.pixelSize: 24
                            font.weight: Font.DemiBold
                            Layout.topMargin: 3
                        }

                        ColumnLayout {
                            visible: !!window.state.binding
                            Layout.fillWidth: true
                            spacing: 12
                            Label {
                                text: window.device.text("输入左侧屏幕上的六位验证码。")
                                Layout.fillWidth: true
                                wrapMode: Text.WordWrap
                                color: window.quiet
                            }
                            ActionButton {
                                text: window.device.text("打开设备页　↗")
                                Layout.fillWidth: true
                                implicitHeight: 42
                                highlighted: true
                                onClicked: window.device.openDevices()
                            }
                            ActionButton {
                                visible: !window.state.fileMedia
                                enabled: window.state.canReplay
                                text: window.device.text("重播验证码")
                                Layout.fillWidth: true
                                onClicked: window.device.playCode()
                            }
                            Label {
                                visible: !!text
                                text: window.state.voiceNote
                                Layout.fillWidth: true
                                wrapMode: Text.WordWrap
                                color: window.quiet
                            }
                        }

                        ColumnLayout {
                            visible: !window.state.binding
                            Layout.fillWidth: true
                            spacing: 12

                            GridLayout {
                                Layout.fillWidth: true
                                columns: 2
                                uniformCellWidths: true
                                columnSpacing: 8
                                rowSpacing: 8
                                enabled: window.state.online

                                ActionButton {
                                    objectName: "primaryButton"
                                    Layout.fillWidth: true
                                    implicitHeight: 42
                                    highlighted: true
                                    text: window.device.text(window.state.pending ? "接听" :
                                                             window.state.owner ? "结束会话" : "AI 对话")
                                    onClicked: window.device.primary()
                                }
                                ActionButton {
                                    Layout.fillWidth: true
                                    implicitHeight: 42
                                    enabled: !!(window.state.pending || window.state.owner)
                                    text: window.device.text(window.state.pending ? "拒接" : "挂断")
                                    onClicked: window.device.end()
                                }
                                ActionButton {
                                    Layout.fillWidth: true
                                    implicitHeight: 38
                                    text: window.device.text("呼叫设备")
                                    onClicked: window.device.showContacts("call")
                                }
                                ActionButton {
                                        objectName: "wechatButton"
                                    Layout.fillWidth: true
                                    implicitHeight: 38
                                    text: window.device.text("呼叫微信")
                                    onClicked: window.device.showContacts("wxcall")
                                }
                                ActionButton {
                                    objectName: "roomButton"
                                    Layout.fillWidth: true
                                    implicitHeight: 38
                                    text: window.device.text("多人对讲")
                                    onClicked: window.device.showRoom()
                                }
                                ActionButton {
                                    Layout.fillWidth: true
                                    implicitHeight: 38
                                    text: window.device.text("设备菜单")
                                    onClicked: window.device.showMenu()
                                }
                            }

                            Rectangle {
                                Layout.fillWidth: true
                                Layout.preferredHeight: mediaControls.implicitHeight + 24
                                radius: 13
                                color: "#edf3ee"

                                ColumnLayout {
                                    id: mediaControls
                                    anchors.fill: parent
                                    anchors.margins: 12
                                    spacing: 7
                                    Label {
                                        text: window.device.text(window.state.fileMedia ? "模拟音视频文件" : "电脑外设")
                                        font.weight: Font.DemiBold
                                    }
                                    Label {
                                        Layout.fillWidth: true
                                        visible: !!window.state.audio
                                        text: window.device.text("音频") + "  " + window.state.audio
                                        elide: Text.ElideMiddle
                                        color: window.quiet
                                    }
                                    Label {
                                        Layout.fillWidth: true
                                        visible: !!window.state.video
                                        text: window.device.text("视频") + "  " + window.state.video
                                        elide: Text.ElideMiddle
                                        color: window.quiet
                                    }
                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 8
                                        ActionButton {
                                            Layout.fillWidth: true
                                            enabled: window.state.fileMedia ? !window.state.stopping : window.state.online
                                            text: window.device.text(window.state.fileMedia ? "选择音频" :
                                                                     window.state.muted ? "开启麦克风" : "关闭麦克风")
                                            onClicked: {
                                                if (window.state.fileMedia)
                                                    mediaDialog.choose("audio");
                                                else
                                                    window.device.toggleMic();
                                            }
                                        }
                                        ActionButton {
                                            Layout.fillWidth: true
                                            enabled: window.state.fileMedia ? !window.state.stopping : window.state.online
                                            text: window.device.text(window.state.fileMedia ? "选择视频" :
                                                                     window.state.volume ? "扬声器静音" : "恢复声音")
                                            onClicked: {
                                                if (window.state.fileMedia)
                                                    mediaDialog.choose("video");
                                                else
                                                    window.device.toggleSpeaker();
                                            }
                                        }
                                    }
                                    RowLayout {
                                        visible: !window.state.fileMedia
                                        enabled: window.state.online
                                        Label {
                                            text: window.device.text("音量")
                                            color: window.quiet
                                        }
                                        Slider {
                                            Layout.fillWidth: true
                                            to: 100
                                            stepSize: 1
                                            value: window.state.volume
                                            live: false
                                            onMoved: window.device.setVolume(Math.round(position * to))
                                        }
                                        Label {
                                            text: window.state.volume + "%"
                                            Layout.minimumWidth: 38
                                            horizontalAlignment: Text.AlignRight
                                        }
                                    }
                                }
                            }

                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 5
                                Label {
                                    text: window.device.text("设备命令")
                                    font.weight: Font.DemiBold
                                }
                                RowLayout {
                                    enabled: window.state.online
                                    TextField {
                                        id: command
                                        objectName: "commandField"
                                        Layout.fillWidth: true
                                        implicitHeight: 43
                                        placeholderText: "help"
                                        onAccepted: sendButton.clicked()
                                    }
                                    ActionButton {
                                        id: sendButton
                                        text: window.device.text("发送")
                                        onClicked: {
                                            if (window.device.send(command.text)) {
                                                command.clear();
                                                logToggle.checked = true;
                                            }
                                        }
                                    }
                                }
                            }
                            ActionButton {
                                Layout.fillWidth: true
                                text: window.device.text("打开设备页　↗")
                                onClicked: window.device.openDevices()
                            }
                        }
                    }
                }

                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 8
                    RowLayout {
                        Layout.fillWidth: true
                        ActionButton {
                            id: logToggle
                            Layout.fillWidth: true
                            checkable: true
                            text: window.device.text("设备日志") + (checked ? "  ▴" : "  ▾")
                        }
                        ActionButton {
                            enabled: !window.state.stopping
                            text: window.device.text("重新启动")
                            onClicked: window.device.restart()
                        }
                    }
                    ScrollView {
                        id: logView
                        objectName: "logView"
                        Layout.fillWidth: true
                        Layout.preferredHeight: 140
                        visible: logToggle.checked
                        contentWidth: availableWidth
                        clip: true
                        TextArea {
                            text: window.device.logs
                            readOnly: true
                            selectByMouse: true
                            wrapMode: Text.WrapAnywhere
                            font.pixelSize: 12
                            onTextChanged: cursorPosition = length
                        }
                    }
                }
            }
        }
    }

    Connections {
        target: window.device
        function onShowLog() { logToggle.checked = true; }
    }

    FileDialog {
        id: mediaDialog
        property string kind
        title: window.device.text("选择与启动编码格式匹配的素材")
        function choose(value) {
            kind = value;
            open();
        }
        onAccepted: {
            if (window.state.running) {
                applyMedia.kind = kind;
                applyMedia.file = selectedFile;
                applyMedia.open();
            } else {
                window.device.useMedia(kind, selectedFile);
            }
        }
    }

    Dialog {
        id: applyMedia
        property string kind
        property url file
        title: window.device.text("应用素材")
        modal: true
        anchors.centerIn: parent
        standardButtons: Dialog.Ok | Dialog.Cancel
        Label {
            text: window.device.text("重新启动设备以使用所选文件？")
            wrapMode: Text.WordWrap
        }
        onAccepted: window.device.useMedia(kind, file)
    }
}
