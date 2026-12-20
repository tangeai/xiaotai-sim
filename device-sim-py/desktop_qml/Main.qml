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
    readonly property bool compactHeight: height < 680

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

    component PanelButton: ActionButton {
        implicitHeight: window.compactHeight ? 26 : 32
        topInset: window.compactHeight ? 1 : 2
        bottomInset: window.compactHeight ? 1 : 2
        leftPadding: 6
        rightPadding: 6
        topPadding: window.compactHeight ? 1 : 4
        bottomPadding: window.compactHeight ? 1 : 4
        font.pixelSize: 13
    }

    onClosing: device.close()
    onActiveChanged: if (!active && device) device.setTalk(false)

    header: Rectangle {
        height: window.compactHeight ? 52 : 68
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
        anchors.margins: window.compactHeight ? 10 : 24
        spacing: 20

        DeviceScreen {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumWidth: 385
            device: window.device
            screenState: window.state
        }

        Rectangle {
            objectName: "rightPanel"
            Layout.preferredWidth: Math.min(376, Math.max(344, window.width * 0.41))
            Layout.fillHeight: true
            radius: 20
            color: "#fbfcfa"
            border.color: "#dce5dd"

            ColumnLayout {
                anchors.fill: parent
                anchors.margins: window.compactHeight ? 10 : 14
                spacing: window.compactHeight ? 4 : 8

                ColumnLayout {
                    objectName: "controlPanel"
                    Layout.fillWidth: true
                    spacing: window.compactHeight ? 4 : 8

                    RowLayout {
                        Layout.fillWidth: true
                        Label {
                            Layout.fillWidth: true
                            text: window.device.text(window.state.binding ? "绑定到你的账号" : "设备控制")
                            font.pixelSize: 16
                            font.weight: Font.DemiBold
                            wrapMode: Text.WordWrap
                        }
                        PanelButton {
                            objectName: "openDevicesButton"
                            text: window.device.text("前往小钛设备管理　↗")
                            highlighted: !!window.state.binding
                            onClicked: window.device.openDevices()
                        }
                    }

                    ColumnLayout {
                        visible: !!window.state.binding
                        Layout.fillWidth: true
                        spacing: 8
                        Label {
                            text: window.device.text("输入左侧屏幕上的六位验证码。")
                            Layout.fillWidth: true
                            wrapMode: Text.WordWrap
                            color: window.quiet
                        }
                        PanelButton {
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

                    GridLayout {
                        visible: !window.state.binding
                        Layout.fillWidth: true
                        columns: 3
                        uniformCellWidths: true
                        columnSpacing: 6
                        rowSpacing: window.compactHeight ? 4 : 6
                        enabled: window.state.online

                        PanelButton {
                            objectName: "primaryButton"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            highlighted: true
                            text: window.device.text(window.state.pending ? "接听" :
                                                     window.state.owner ? "结束会话" : "AI 对话")
                            onClicked: window.device.primary()
                        }
                        PanelButton {
                            objectName: "endButton"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            enabled: !!(window.state.pending || window.state.owner)
                            text: window.device.text(window.state.pending ? "拒接" : "挂断")
                            onClicked: window.device.end()
                        }
                        PanelButton {
                            objectName: "roomButton"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("多人对讲")
                            onClicked: window.device.showRoom()
                        }
                        PanelButton {
                            objectName: "wechatButton"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("呼叫微信")
                            onClicked: window.device.showContacts("wxcall")
                        }
                        PanelButton {
                            objectName: "callButton"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("呼叫设备")
                            onClicked: window.device.showContacts("call")
                        }
                        PanelButton {
                            objectName: "menuButton"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("设备菜单")
                            onClicked: window.device.showMenu()
                        }
                    }

                    GridLayout {
                        visible: !window.state.binding || window.device.supportsLuaApps
                        Layout.fillWidth: true
                        columns: 2
                        uniformCellWidths: true
                        columnSpacing: 6
                        rowSpacing: 4

                        PanelButton {
                            objectName: "recorderButton"
                            visible: !window.state.binding
                            enabled: window.state.online
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("AI 录音笔")
                            onClicked: window.device.showRecorder()
                        }
                        PanelButton {
                            objectName: "audioRecognitionButton"
                            visible: !window.state.binding
                            enabled: window.state.online
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("AI 音频识别")
                            onClicked: window.device.showAudioRecognition()
                        }
                        PanelButton {
                            objectName: "imageRecognitionButton"
                            visible: !window.state.binding
                            enabled: window.state.online
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("AI 识图")
                            onClicked: window.device.showImageRecognition()
                        }
                        PanelButton {
                            objectName: "appsButton"
                            visible: window.device.supportsLuaApps
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: window.device.text("应用") + " ▾"
                            onClicked: appsMenu.open()

                            Menu {
                                id: appsMenu
                                y: parent.height

                                MenuItem {
                                    objectName: "aquariumMenuItem"
                                    text: window.device.text("鱼缸")
                                    onTriggered: window.device.openAquarium()
                                }
                                MenuItem {
                                    objectName: "openLuaMenuItem"
                                    text: window.device.text("打开 Lua 应用…")
                                    onTriggered: luaDialog.open()
                                }
                                MenuSeparator {
                                    visible: window.state.luaRunning
                                }
                                MenuItem {
                                    objectName: "closeLuaMenuItem"
                                    visible: window.state.luaRunning
                                    text: window.device.text("退出应用")
                                    onTriggered: window.device.closeLuaApp()
                                }
                            }
                        }
                    }

                    Rectangle {
                        objectName: "luaErrorBanner"
                        visible: !!window.state.luaError
                        Layout.fillWidth: true
                        radius: 8
                        color: "#fff1ef"
                        border.color: "#f2b8b0"
                        implicitHeight: luaErrorRow.implicitHeight + 12

                        RowLayout {
                            id: luaErrorRow
                            anchors.fill: parent
                            anchors.margins: 6
                            spacing: 6
                            Label {
                                objectName: "luaErrorText"
                                Layout.fillWidth: true
                                text: window.state.luaError
                                color: "#8c2d23"
                                font.pixelSize: 12
                                wrapMode: Text.WordWrap
                            }
                            PanelButton {
                                text: window.device.text("关闭")
                                onClicked: window.device.dismissLuaError()
                            }
                        }
                    }

                    Rectangle {
                        visible: !window.state.binding
                        Layout.fillWidth: true
                        Layout.preferredHeight: mediaControls.implicitHeight + (window.compactHeight ? 12 : 16)
                        radius: 11
                        color: "#edf3ee"

                        ColumnLayout {
                            id: mediaControls
                            anchors.fill: parent
                            anchors.margins: window.compactHeight ? 6 : 8
                            spacing: window.compactHeight ? 3 : 4

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6
                                PanelButton {
                                    objectName: "audioControl"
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
                                PanelButton {
                                    objectName: "videoControl"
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
                                Layout.fillWidth: true
                                spacing: 6
                                visible: !!(window.state.audio || window.state.video)
                                Label {
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    Layout.preferredWidth: 1
                                    text: window.state.audio
                                    elide: Text.ElideMiddle
                                    color: window.quiet
                                    font.pixelSize: 12
                                }
                                Label {
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    Layout.preferredWidth: 1
                                    text: window.state.video
                                    elide: Text.ElideMiddle
                                    color: window.quiet
                                    font.pixelSize: 12
                                }
                            }
                            RowLayout {
                                visible: !window.state.fileMedia
                                enabled: window.state.online
                                Layout.fillWidth: true
                                Label {
                                    text: window.device.text("音量")
                                    color: window.quiet
                                }
                                Slider {
                                    Layout.fillWidth: true
                                    Layout.minimumWidth: 0
                                    Layout.preferredHeight: window.compactHeight ? 22 : 25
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
                            ColumnLayout {
                                id: voipCodec
                                Layout.fillWidth: true
                                visible: window.state.hasVideo
                                spacing: window.compactHeight ? 2 : 4
                                property string pending: ""
                                readonly property string selected: pending || window.state.voipUpVideoFormat
                                readonly property bool changed: selected !== window.state.voipUpVideoFormat
                                readonly property bool busy: !!window.state.pending ||
                                    (!!window.state.owner && window.state.owner !== "stream")

                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 6
                                    Label {
                                        Layout.fillWidth: true
                                        text: window.device.text("微信上行编码")
                                        color: window.quiet
                                        wrapMode: Text.WordWrap
                                    }
                                    Repeater {
                                        model: ["h264", "mjpeg"]
                                        PanelButton {
                                            required property string modelData
                                            objectName: "voipCodec_" + modelData
                                            enabled: !window.state.stopping
                                            text: modelData === "h264" ? "H.264" : "MJPEG"
                                            highlighted: voipCodec.selected === modelData
                                            onClicked: voipCodec.pending = modelData
                                        }
                                    }
                                }
                                RowLayout {
                                    Layout.fillWidth: true
                                    visible: voipCodec.changed
                                    spacing: 6
                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        spacing: 1
                                        Label {
                                            objectName: "voipCodecSaveStatus"
                                            Layout.fillWidth: true
                                            text: window.device.text("未保存，当前使用 {codec}").replace(
                                                "{codec}", window.state.voipUpVideoFormat === "h264"
                                                ? "H.264" : window.state.voipUpVideoFormat.toUpperCase())
                                            color: window.quiet
                                            font.pixelSize: 12
                                            wrapMode: Text.WordWrap
                                        }
                                        Label {
                                            Layout.fillWidth: true
                                            visible: voipCodec.busy
                                            text: window.device.text("请先结束当前会话")
                                            color: window.quiet
                                            font.pixelSize: 12
                                            wrapMode: Text.WordWrap
                                        }
                                    }
                                    PanelButton {
                                        objectName: "applyVoipCodec"
                                        enabled: !window.state.stopping && !voipCodec.busy
                                        text: window.device.text("保存并重启")
                                        highlighted: true
                                        onClicked: {
                                            if (window.device.applyVoipUpVideoFormat(voipCodec.selected))
                                                voipCodec.pending = "";
                                        }
                                    }
                                }
                            }
                        }
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        enabled: !window.state.stopping
                        spacing: 6
                        Label {
                            text: window.device.text("设备命令")
                            font.weight: Font.DemiBold
                        }
                        TextField {
                            id: command
                            objectName: "commandField"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            implicitHeight: window.compactHeight ? 30 : 34
                            topPadding: window.compactHeight ? 3 : 5
                            bottomPadding: window.compactHeight ? 3 : 5
                            placeholderText: "help"
                            onAccepted: sendButton.clicked()
                        }
                        PanelButton {
                            id: sendButton
                            objectName: "sendCommandButton"
                            text: window.device.text("发送")
                            onClicked: {
                                if (window.device.submitCommand(command.text))
                                    command.clear();
                            }
                        }
                    }
                }

                ColumnLayout {
                    objectName: "logSection"
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    spacing: window.compactHeight ? 4 : 8
                    RowLayout {
                        Layout.fillWidth: true
                        Label {
                            Layout.fillWidth: true
                            text: window.device.text("设备日志")
                            font.weight: Font.DemiBold
                        }
                        PanelButton {
                            enabled: window.device.hasFullLog
                            text: window.device.text("打开完整日志")
                            onClicked: window.device.openFullLog()
                        }
                        PanelButton {
                            enabled: !window.state.stopping
                            text: window.device.text("重新启动")
                            onClicked: window.device.restart()
                        }
                    }
                    ScrollView {
                        id: logView
                        objectName: "logView"
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        Layout.minimumHeight: window.compactHeight ? 60 : 88
                        Layout.preferredHeight: 140
                        contentWidth: availableWidth
                        clip: true
                        TextArea {
                            text: window.device.logs
                            textFormat: TextEdit.PlainText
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

    FileDialog {
        id: luaDialog
        title: window.device.text("打开 Lua 应用…")
        nameFilters: [window.device.text("Lua 应用 (*.lua *.xsa *.luaapp)")]
        onAccepted: window.device.openLuaApp(selectedFile)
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
