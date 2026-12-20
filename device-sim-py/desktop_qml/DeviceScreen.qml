import QtQuick
import QtQuick.Controls.Material
import QtQuick.Layouts
import QtQuick.Dialogs

Rectangle {
    id: stage
    required property QtObject device
    required property var screenState

    color: "#dfe8df"
    Material.theme: Material.Dark
    Material.accent: "#9ed9b6"
    radius: 20
    border.color: "#d1ddd3"

    Rectangle {
        id: enclosure
        anchors.centerIn: parent
        width: Math.min(stage.width - 32, 492, (stage.height - 34) * 1.03)
        height: width / 1.03
        radius: 32
        color: "#21302a"
        border.color: "#31433a"
        border.width: 2

        Rectangle {
            width: 7
            height: 7
            radius: 4
            color: "#738a7c"
            border.color: "#10251b"
            anchors.horizontalCenter: parent.horizontalCenter
            y: 14
        }

        Rectangle {
            id: screen
            objectName: "deviceScreen"
            anchors.fill: parent
            anchors.margins: 14
            anchors.topMargin: 32
            anchors.bottomMargin: 36
            radius: 20
            clip: true
            color: "#0e211a"
            border.color: "#375748"

            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 15
                spacing: 9

                RowLayout {
                    Layout.fillWidth: true
                    visible: !stage.screenState.luaRunning && (
                        (stage.screenState.page === "home" && !stage.screenState.ringing
                         && !stage.screenState.callFeedback)
                        || !!stage.screenState.binding
                    )
                    Label {
                        text: stage.device.text("◉ 小钛")
                        font.pixelSize: 14
                        font.weight: Font.DemiBold
                        color: "#b6e5ca"
                    }
                    Item { Layout.fillWidth: true }
                    Label {
                        text: stage.screenState.binding ? stage.device.text("绑定设备") : stage.screenState.status
                        color: "#a4c5b4"
                        font.pixelSize: 13
                    }
                }

                StackLayout {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    currentIndex: stage.screenState.luaRunning ? 8 :
                                  stage.screenState.binding ? 1 :
                                  stage.screenState.ringing ? 5 :
                                  stage.screenState.online && stage.screenState.callFeedback ? 6 :
                                  stage.screenState.page === "menu" ? 2 :
                                  stage.screenState.page === "contacts" ? 3 :
                                  stage.screenState.page === "room" ? 4 :
                                  stage.screenState.page === "recorder" ? 7 :
                                  stage.screenState.page === "image_recognition" ? 9 :
                                  stage.screenState.page === "audio_recognition" ? 10 : 0

                    Item {
                        ColumnLayout {
                            anchors.fill: parent
                            spacing: 8
                            Item {
                                Layout.fillWidth: true
                                Layout.fillHeight: true

                                Item {
                                    anchors.centerIn: parent
                                    width: Math.min(parent.width * 0.70, 208)
                                    height: Math.min(parent.height * 0.70, 150)
                                    visible: !preview.visible

                                    Row {
                                        anchors.horizontalCenter: parent.horizontalCenter
                                        anchors.verticalCenter: parent.verticalCenter
                                        anchors.verticalCenterOffset: -6
                                        spacing: parent.width * 0.21
                                        Repeater {
                                            model: 2
                                            Rectangle {
                                                width: Math.min(51, parent.parent.width * 0.26)
                                                height: Math.min(58, parent.parent.height * 0.52)
                                                radius: width / 2.8
                                                color: "#bef3d3"
                                                Rectangle {
                                                    width: parent.width * 0.31
                                                    height: parent.height * 0.57
                                                    radius: width / 2
                                                    x: parent.width * 0.53
                                                    anchors.verticalCenter: parent.verticalCenter
                                                    color: "#24513b"
                                                }
                                            }
                                        }
                                    }
                                    Rectangle {
                                        anchors.horizontalCenter: parent.horizontalCenter
                                        anchors.bottom: parent.bottom
                                        anchors.bottomMargin: 4
                                        width: Math.min(26, parent.height * 0.29)
                                        height: stage.screenState.owner === "ai" ? 11 : 5
                                        radius: height / 2
                                        color: "#9ed9b6"
                                        Behavior on height { NumberAnimation { duration: 150 } }
                                    }
                                }

                                Image {
                                    id: preview
                                    objectName: "videoPreview"
                                    anchors.fill: parent
                                    visible: status === Image.Ready
                                    source: stage.screenState.preview
                                    fillMode: Image.PreserveAspectFit
                                    cache: false
                                }

                                TapHandler {
                                    enabled: stage.screenState.online
                                    onTapped: stage.device.primary()
                                }
                            }
                            Label {
                                objectName: "aiCaption"
                                Layout.fillWidth: true
                                visible: stage.screenState.online && stage.screenState.owner === "ai"
                                         && !stage.screenState.pending && text.length > 0
                                text: stage.screenState.aiCaption
                                textFormat: Text.PlainText
                                horizontalAlignment: Text.AlignHCenter
                                wrapMode: Text.Wrap
                                maximumLineCount: 2
                                elide: Text.ElideRight
                                font.pixelSize: 16
                                color: "#e4faed"
                            }
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6
                                Label {
                                    Layout.fillWidth: true
                                    text: stage.device.text(!stage.screenState.online ? "请查看设备日志" :
                                                           stage.screenState.pending ? "点屏幕接听" :
                                                           stage.screenState.owner ? "点屏幕结束会话" :
                                                           "点屏幕开始 AI 对话")
                                    color: "#a4c5b4"
                                    font.pixelSize: 13
                                    wrapMode: Text.WordWrap
                                }
                                ActionButton {
                                    visible: !!stage.screenState.pending
                                    text: stage.device.text("拒接")
                                    onClicked: stage.device.end()
                                }
                                ActionButton {
                                    enabled: stage.screenState.online
                                    text: stage.device.text("设备菜单")
                                    onClicked: stage.device.showMenu()
                                }
                            }
                        }
                    }


                    ColumnLayout {
                        spacing: 6
                        Item { Layout.fillHeight: true }
                        Label {
                            Layout.fillWidth: true
                            visible: stage.screenState.binding !== "waiting"
                            text: stage.device.text(stage.screenState.binding === "complete" ? "绑定成功，正在启动…" :
                                                    stage.screenState.binding === "refreshing" ? "正在刷新验证码…" :
                                                    "正在获取验证码…")
                            horizontalAlignment: Text.AlignHCenter
                            wrapMode: Text.WordWrap
                            font.pixelSize: 19
                            color: "#e4faed"
                        }
                        ColumnLayout {
                            visible: stage.screenState.binding === "waiting"
                            Layout.fillWidth: true
                            spacing: 5
                            Repeater {
                                model: ["打开 https://xiaotai.chat", "首次使用先注册，已有账号直接登录",
                                        "选择「添加设备」，输入下方验证码"]
                                Label {
                                    required property string modelData
                                    Layout.fillWidth: true
                                    horizontalAlignment: Text.AlignHCenter
                                    wrapMode: Text.WordWrap
                                    text: stage.device.text(modelData)
                                    color: "#d7eee0"
                                    font.pixelSize: 13
                                }
                            }
                            RowLayout {
                                objectName: "pairingDigits"
                                Layout.alignment: Qt.AlignHCenter
                                Layout.topMargin: 8
                                Layout.bottomMargin: 4
                                spacing: 5
                                Repeater {
                                    model: stage.screenState.code.split("")
                                    Rectangle {
                                        required property string modelData
                                        Layout.preferredWidth: Math.min(42, (screen.width - 48) / 6)
                                        Layout.preferredHeight: Math.min(52, screen.height * 0.19)
                                        radius: 8
                                        color: "#254538"
                                        Label {
                                            anchors.centerIn: parent
                                            text: parent.modelData
                                            color: "#dafee7"
                                            font.pixelSize: Math.min(29, parent.height * 0.63)
                                            font.weight: Font.DemiBold
                                            font.features: { "tnum": 1 }
                                        }
                                    }
                                }
                            }
                            Label {
                                Layout.fillWidth: true
                                visible: stage.screenState.remaining >= 0
                                text: stage.device.text("有效期剩余 {seconds} 秒").replace("{seconds}", stage.screenState.remaining)
                                horizontalAlignment: Text.AlignHCenter
                                color: "#bef3d3"
                                font.pixelSize: 13
                            }
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text(stage.screenState.fileMedia ? "等待绑定" : "等待绑定，验证码将语音播报 3 次")
                                horizontalAlignment: Text.AlignHCenter
                                wrapMode: Text.WordWrap
                                color: "#a4c5b4"
                                font.pixelSize: 12
                            }
                        }
                        Item { Layout.fillHeight: true }
                    }

                    ColumnLayout {
                        spacing: 8
                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text("设备菜单")
                                color: "#e4faed"
                                font.pixelSize: 18
                            }
                            ActionButton { text: stage.device.text("返回"); onClicked: stage.device.home() }
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: 2
                            uniformCellWidths: true
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("AI 对话"); onClicked: stage.device.primary() }
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("AI 录音笔"); objectName: "recorderMenuButton"; onClicked: stage.device.showRecorder() }
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("AI 音频识别"); objectName: "audioRecMenuButton"; onClicked: stage.device.showAudioRecognition() }
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("AI 识图"); objectName: "imageRecMenuButton"; onClicked: stage.device.showImageRecognition() }
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("多人对讲"); onClicked: stage.device.showRoom() }
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("呼叫设备"); onClicked: stage.device.showContacts("call") }
                            ActionButton { Layout.fillWidth: true; text: stage.device.text("呼叫微信"); onClicked: stage.device.showContacts("wxcall") }
                        }
                        ActionButton { text: stage.device.text("命令帮助"); onClicked: stage.device.send("help") }
                        Item { Layout.fillHeight: true }
                    }

                    ColumnLayout {
                        id: contactsPage
                        readonly property bool wechat: stage.screenState.contactKind === "wxcall"
                        readonly property bool hasContacts: stage.screenState.contacts.length > 0
                        spacing: 8

                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text(contactsPage.wechat ? "呼叫微信" : "呼叫设备")
                                color: "#e4faed"
                                font.pixelSize: 18
                            }
                            ActionButton { text: stage.device.text("返回"); onClicked: stage.device.home() }
                        }
                        RowLayout {
                            visible: !contactsPage.hasContacts
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            spacing: 12
                            Image {
                                visible: contactsPage.wechat && stage.screenState.contactsReady
                                source: visible ? stage.device.wechatQr : ""
                                Layout.preferredWidth: Math.min(110, screen.width * 0.36)
                                Layout.preferredHeight: width
                                fillMode: Image.PreserveAspectFit
                                Accessible.name: stage.device.text("添加微信联系人")
                            }
                            Label {
                                Layout.fillWidth: true
                                wrapMode: Text.WordWrap
                                color: "#c2dfd0"
                                text: stage.device.text(!stage.screenState.contactsReady ? "正在读取联系人…" :
                                        contactsPage.wechat ? "用微信扫码登录小程序，选择这台设备并授权呼叫。" :
                                        "暂无联系人，请在设备页添加。")
                            }
                        }
                        ListView {
                            id: names
                            visible: contactsPage.hasContacts
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            clip: true
                            model: stage.screenState.contacts
                            onModelChanged: currentIndex = count ? 0 : -1
                            delegate: ItemDelegate {
                                required property int index
                                required property var modelData
                                width: names.width
                                text: (modelData.name || stage.device.text("未命名微信联系人"))
                                      + (modelData.offline ? " · " + stage.device.text("离线") : "")
                                highlighted: ListView.isCurrentItem
                                palette.buttonText: "#e4faed"
                                palette.highlight: "#275441"
                                onClicked: names.currentIndex = index
                            }
                            ScrollBar.vertical: ScrollBar {}
                        }
                        RowLayout {
                            visible: contactsPage.hasContacts
                            Layout.fillWidth: true
                            enabled: stage.screenState.online && names.currentIndex >= 0
                            ActionButton {
                                objectName: "voiceCallButton"
                                Layout.fillWidth: true
                                highlighted: true
                                text: stage.device.text("语音呼叫")
                                onClicked: stage.device.dial(names.currentIndex, "audio")
                            }
                            ActionButton {
                                Layout.fillWidth: true
                                text: stage.device.text("视频呼叫")
                                onClicked: stage.device.dial(names.currentIndex, "video")
                            }
                        }
                    }

                    ColumnLayout {
                        spacing: 8
                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text("多人对讲")
                                color: "#e4faed"
                                font.pixelSize: 18
                            }
                            ActionButton { text: stage.device.text("返回"); onClicked: stage.device.home() }
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            enabled: stage.screenState.online
                            columns: 2
                            uniformCellWidths: true
                            ActionButton {
                                objectName: "createRoomButton"
                                Layout.fillWidth: true
                                text: stage.device.text("创建房间")
                                onClicked: stage.device.roomOperation("room create")
                            }
                            ActionButton {
                                Layout.fillWidth: true
                                text: stage.device.text("加入房间")
                                onClicked: {
                                    roomCode.clear();
                                    joinDialog.open();
                                    roomCode.forceActiveFocus();
                                }
                            }
                        }
                        Label {
                            objectName: "roomFeedback"
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            text: stage.screenState.roomFeedback
                            color: "#c2dfd0"
                            wrapMode: Text.WordWrap
                            verticalAlignment: Text.AlignVCenter
                        }
                        ActionButton {
                            objectName: "talkButton"
                            Layout.fillWidth: true
                            implicitHeight: 45
                            enabled: stage.screenState.online && stage.screenState.page === "room"
                            highlighted: true
                            text: stage.device.text(pressed ? "松开结束" : "按住说话")
                            onPressedChanged: stage.device.setTalk(pressed)
                        }
                        ActionButton {
                            Layout.fillWidth: true
                            enabled: stage.screenState.online
                            text: stage.device.text("退出房间")
                            onClicked: stage.device.roomOperation("room-leave")
                        }
                    }
                    ColumnLayout {
                        objectName: "waitingCallScreen"
                        readonly property bool incoming: stage.screenState.ringing === "incoming"
                        spacing: 12

                        Item { Layout.fillHeight: true }
                        Rectangle {
                            Layout.alignment: Qt.AlignHCenter
                            Layout.preferredWidth: 64
                            Layout.preferredHeight: 64
                            radius: 32
                            color: "#254538"
                            Label {
                                anchors.centerIn: parent
                                text: stage.screenState.pending === "voip" || stage.screenState.owner === "voip"
                                      ? stage.device.text("微信") : stage.device.text("设备")
                                font.pixelSize: 16
                                color: "#d7eee0"
                            }
                        }
                        Label {
                            Layout.fillWidth: true
                            text: stage.screenState.callerName ||
                                  stage.device.text(parent.incoming ? (stage.screenState.pending === "voip" ?
                                                    "微信来电" : "设备来电") : "正在呼叫")
                            textFormat: Text.PlainText
                            horizontalAlignment: Text.AlignHCenter
                            elide: Text.ElideRight
                            font.pixelSize: 24
                            color: "#e4faed"
                        }
                        Label {
                            Layout.fillWidth: true
                            text: stage.device.text(parent.incoming ? "等待接听" : "等待对方接听")
                            horizontalAlignment: Text.AlignHCenter
                            color: "#a4c5b4"
                        }
                        Item { Layout.fillHeight: true }
                        RowLayout {
                            Layout.alignment: Qt.AlignHCenter
                            spacing: 12
                            ActionButton {
                                implicitWidth: 105
                                implicitHeight: 44
                                text: stage.device.text(stage.screenState.ringing === "incoming" ? "拒接" : "取消呼叫")
                                onClicked: stage.device.end()
                            }
                            ActionButton {
                                objectName: "screenAnswer"
                                implicitWidth: 105
                                implicitHeight: 44
                                visible: stage.screenState.ringing === "incoming"
                                highlighted: true
                                text: stage.device.text("接听")
                                onClicked: stage.device.primary()
                            }
                        }
                    }
                    Item {
                        objectName: "callResultScreen"

                        Rectangle {
                            anchors.centerIn: parent
                            width: Math.min(parent.width, 294)
                            height: resultContent.implicitHeight + 36
                            radius: 18
                            color: "#193329"
                            border.color: "#365347"

                            ColumnLayout {
                                id: resultContent
                                anchors.left: parent.left
                                anchors.right: parent.right
                                anchors.top: parent.top
                                anchors.margins: 18
                                spacing: 9

                                Rectangle {
                                    Layout.alignment: Qt.AlignHCenter
                                    Layout.preferredWidth: 42
                                    Layout.preferredHeight: 42
                                    radius: 21
                                    color: "#483a25"
                                    border.color: "#625236"
                                    Label {
                                        anchors.centerIn: parent
                                        text: "!"
                                        font.pixelSize: 23
                                        font.weight: Font.DemiBold
                                        color: "#f4ca88"
                                    }
                                }
                                Label {
                                    objectName: "callFeedback"
                                    Layout.fillWidth: true
                                    Layout.topMargin: 2
                                    text: stage.screenState.callFeedback
                                    textFormat: Text.PlainText
                                    wrapMode: Text.WordWrap
                                    horizontalAlignment: Text.AlignHCenter
                                    font.pixelSize: 22
                                    font.weight: Font.DemiBold
                                    color: "#eef9f1"
                                }
                                Label {
                                    Layout.fillWidth: true
                                    visible: !!text
                                    text: stage.screenState.callFeedbackDetail
                                    textFormat: Text.PlainText
                                    wrapMode: Text.WordWrap
                                    horizontalAlignment: Text.AlignHCenter
                                    font.pixelSize: 13
                                    color: "#b4cfc0"
                                }
                                ActionButton {
                                    objectName: "dismissCallResult"
                                    Layout.alignment: Qt.AlignHCenter
                                    Layout.topMargin: 6
                                    Layout.preferredWidth: 116
                                    Layout.preferredHeight: 38
                                    highlighted: true
                                    text: stage.device.text("确定")
                                    onClicked: stage.device.dismissCallFeedback()
                                }
                            }
                        }
                    }
                    ColumnLayout {
                        id: recorderPage
                        objectName: "recorderScreen"
                        readonly property string recState: stage.screenState.recorderState || "idle"
                        readonly property bool checked: !!stage.screenState.recorderServiceChecked
                        readonly property bool serviceEnabled: !!stage.screenState.recorderServiceEnabled
                        readonly property int recBytes: stage.screenState.recorderBytes || 0
                        readonly property int maxBytes: Math.max(1, stage.screenState.recorderMaxBytes || 5242880)
                        readonly property real recDuration: stage.screenState.recorderDuration || 0
                        readonly property var levels: stage.screenState.recorderLevels || []
                        readonly property real capacityRatio: Math.min(1.0, recBytes / maxBytes)
                        spacing: 8

                        function formatDuration(sec) {
                            var total = Math.max(0, Math.floor(sec));
                            var m = Math.floor(total / 60);
                            var s = total % 60;
                            return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
                        }
                        function formatMb(bytes) {
                            return (bytes / 1048576.0).toFixed(2) + " MB";
                        }
                        function barLevel(index, totalBars) {
                            var list = recorderPage.levels;
                            if (!list || list.length === 0)
                                return 0.0;
                            var offset = totalBars - list.length;
                            if (index < offset)
                                return 0.0;
                            var v = Number(list[index - offset]);
                            return isNaN(v) ? 0.0 : Math.max(0.0, Math.min(1.0, v));
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text("AI 录音笔")
                                color: "#e4faed"
                                font.pixelSize: 18
                            }
                            ActionButton {
                                objectName: "recorderRefreshButton"
                                visible: !recorderPage.serviceEnabled && recorderPage.recState === "idle"
                                enabled: stage.screenState.online
                                text: stage.device.text("刷新")
                                onClicked: stage.device.refreshRecorderConfig()
                            }
                            ActionButton {
                                text: stage.device.text("返回")
                                onClicked: stage.device.home()
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8
                            Rectangle {
                                id: recDot
                                width: 9
                                height: 9
                                radius: 5
                                color: recorderPage.recState === "recording" ? "#f27c7c" :
                                       recorderPage.recState === "paused" ? "#f4ca88" :
                                       recorderPage.recState === "uploading" ? "#89c9f5" :
                                       recorderPage.serviceEnabled ? "#9ed9b6" : "#809185"
                                SequentialAnimation on opacity {
                                    running: recorderPage.recState === "recording"
                                    loops: Animation.Infinite
                                    NumberAnimation { from: 1.0; to: 0.25; duration: 550 }
                                    NumberAnimation { from: 0.25; to: 1.0; duration: 550 }
                                    onRunningChanged: if (!running) recDot.opacity = 1.0
                                }
                            }
                            Label {
                                objectName: "recorderStatusLabel"
                                Layout.fillWidth: true
                                text: stage.device.text(
                                    recorderPage.recState === "recording" ? "录音中" :
                                    recorderPage.recState === "paused" ? "已暂停" :
                                    recorderPage.recState === "uploading" ? "正在上传识别…" :
                                    recorderPage.recState === "starting" ? "正在启动录音…" :
                                    !recorderPage.checked ? "正在检查服务状态…" :
                                    recorderPage.serviceEnabled ? "服务已开启，可开始录音" : "AI 录音笔服务未开启"
                                )
                                color: "#d7eee0"
                                font.pixelSize: 13
                                wrapMode: Text.WordWrap
                            }
                        }

                        Label {
                            objectName: "recorderDurationLabel"
                            Layout.fillWidth: true
                            text: recorderPage.formatDuration(recorderPage.recDuration)
                            horizontalAlignment: Text.AlignHCenter
                            font.pixelSize: 36
                            font.weight: Font.DemiBold
                            font.features: { "tnum": 1 }
                            color: "#e4faed"
                        }

                        Rectangle {
                            id: waveformDeck
                            objectName: "recorderWaveformDeck"
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Layout.minimumHeight: 82
                            radius: 14
                            color: "#091712"
                            border.color: recorderPage.recState === "recording" ? "#3b6b58" : "#224034"
                            clip: true

                            ColumnLayout {
                                anchors.fill: parent
                                anchors.margins: 10
                                spacing: 6

                                RowLayout {
                                    Layout.fillWidth: true
                                    Label {
                                        text: recorderPage.recState === "recording" ? "● REC" :
                                              recorderPage.recState === "paused" ? "❚❚ PAUSED" :
                                              recorderPage.recState === "uploading" ? "▲ UPLOAD" : "READY"
                                        font.pixelSize: 11
                                        font.weight: Font.DemiBold
                                        font.letterSpacing: 1
                                        color: recorderPage.recState === "recording" ? "#f27c7c" :
                                               recorderPage.recState === "paused" ? "#f4ca88" :
                                               recorderPage.recState === "uploading" ? "#89c9f5" : "#7fa593"
                                    }
                                    Item { Layout.fillWidth: true }
                                    Label {
                                        objectName: "recorderSizeLabel"
                                        text: recorderPage.formatMb(recorderPage.recBytes) + " / " + recorderPage.formatMb(recorderPage.maxBytes)
                                        font.pixelSize: 11
                                        font.features: { "tnum": 1 }
                                        color: recorderPage.capacityRatio >= 0.9 ? "#f27c7c" : "#97baa8"
                                    }
                                }

                                Item {
                                    id: waveArea
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true

                                    Rectangle {
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.verticalCenter: parent.verticalCenter
                                        height: 1
                                        color: "#1f3c30"
                                    }

                                    Row {
                                        id: waveBars
                                        anchors.centerIn: parent
                                        spacing: 3
                                        readonly property int barCount: 32
                                        readonly property real barWidth: Math.max(2, (waveArea.width - (barCount - 1) * spacing) / barCount)

                                        Repeater {
                                            model: waveBars.barCount
                                            Rectangle {
                                                required property int index
                                                readonly property real level: recorderPage.barLevel(index, waveBars.barCount)
                                                readonly property real maxBarHeight: Math.max(12, waveArea.height - 6)
                                                width: waveBars.barWidth
                                                height: Math.max(4, Math.round(4 + level * (maxBarHeight - 4)))
                                                anchors.verticalCenter: parent.verticalCenter
                                                radius: width / 2
                                                color: recorderPage.recState === "paused" ? "#e6be78" :
                                                       recorderPage.recState === "uploading" ? "#7bc4f0" :
                                                       recorderPage.recState === "recording" ? (level > 0.78 ? "#ff927a" : "#7ef0b5") :
                                                       level > 0 ? "#4e8a6f" : "#213f33"
                                                Behavior on height { NumberAnimation { duration: 70 } }
                                            }
                                        }
                                    }
                                }

                                Rectangle {
                                    objectName: "recorderProgressBar"
                                    Layout.fillWidth: true
                                    height: 4
                                    radius: 2
                                    color: "#1a3329"
                                    Rectangle {
                                        width: Math.round(parent.width * recorderPage.capacityRatio)
                                        height: parent.height
                                        radius: 2
                                        color: recorderPage.capacityRatio >= 0.95 ? "#f27c7c" :
                                               recorderPage.capacityRatio >= 0.8 ? "#f4ca88" : "#6be2a8"
                                        Behavior on width { NumberAnimation { duration: 90 } }
                                    }
                                }
                            }
                        }

                        Label {
                            objectName: "recorderFeedback"
                            Layout.fillWidth: true
                            Layout.preferredHeight: 38
                            text: stage.screenState.recorderFeedback || stage.screenState.recorderServiceReason || ""
                            textFormat: Text.PlainText
                            color: "#c2dfd0"
                            font.pixelSize: 12
                            wrapMode: Text.WordWrap
                            horizontalAlignment: Text.AlignHCenter
                            verticalAlignment: Text.AlignVCenter
                            maximumLineCount: 2
                            elide: Text.ElideRight
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8
                            ActionButton {
                                objectName: "recorderStartButton"
                                Layout.fillWidth: true
                                implicitHeight: 42
                                highlighted: recorderPage.recState === "idle" || recorderPage.recState === "paused"
                                enabled: stage.screenState.online && recorderPage.serviceEnabled
                                         && (recorderPage.recState === "idle" || recorderPage.recState === "paused")
                                text: stage.device.text(recorderPage.recState === "paused" ? "继续" : "开始")
                                onClicked: stage.device.recorderStart()
                            }
                            ActionButton {
                                objectName: "recorderPauseButton"
                                Layout.fillWidth: true
                                implicitHeight: 42
                                enabled: stage.screenState.online && recorderPage.recState === "recording"
                                text: stage.device.text("暂停")
                                onClicked: stage.device.recorderPause()
                            }
                            ActionButton {
                                objectName: "recorderStopButton"
                                Layout.fillWidth: true
                                implicitHeight: 42
                                enabled: stage.screenState.online
                                         && (recorderPage.recState === "recording" || recorderPage.recState === "paused")
                                text: stage.device.text("停止")
                                onClicked: stage.device.recorderStop()
                            }
                        }
                    }

                    Item {
                        id: luaPage
                        objectName: "luaPage"
                        readonly property bool incomingVisit: stage.screenState.ringing === "incoming"
                                                              || stage.screenState.pending === "call"
                                                              || stage.screenState.pending === "voip"
                        readonly property bool outgoingVisit: stage.screenState.ringing === "outgoing"
                        readonly property bool activeCall: stage.screenState.owner === "call"
                                                           || stage.screenState.owner === "voip"
                        readonly property bool aiActive: stage.screenState.owner === "ai"
                                                         || stage.screenState.aiState > 0

                        ColumnLayout {
                            anchors.fill: parent
                            spacing: 6

                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6
                                Label {
                                    objectName: "luaAppTitle"
                                    Layout.fillWidth: true
                                    text: stage.screenState.luaAppName || stage.device.text("应用")
                                    color: "#b6e5ca"
                                    font.pixelSize: 13
                                    font.weight: Font.DemiBold
                                    elide: Text.ElideRight
                                }
                                Label {
                                    visible: luaPage.incomingVisit || luaPage.outgoingVisit
                                             || luaPage.activeCall || luaPage.aiActive
                                    text: luaPage.incomingVisit ? stage.device.text("来访待审批") :
                                          luaPage.outgoingVisit ? stage.device.text("正在呼叫") :
                                          luaPage.activeCall ? stage.device.text("通话中") :
                                          stage.device.text("AI 对话")
                                    color: luaPage.incomingVisit ? "#f7ca71" : "#9ed9b6"
                                    font.pixelSize: 12
                                }
                                ActionButton {
                                    objectName: "luaExitButton"
                                    text: stage.device.text("退出应用")
                                    onClicked: stage.device.closeLuaApp()
                                }
                            }

                            Item {
                                Layout.fillWidth: true
                                Layout.fillHeight: true

                                Rectangle {
                                    id: luaViewport
                                    objectName: "luaCanvas"
                                    anchors.centerIn: parent
                                    readonly property real fitScale: Math.min(parent.width / 304, parent.height / 192)
                                    width: Math.max(1, Math.floor(304 * fitScale))
                                    height: Math.max(1, Math.floor(192 * fitScale))
                                    color: "#000000"
                                    radius: 8
                                    clip: true

                                    Image {
                                        id: luaImage
                                        objectName: "luaFrameImage"
                                        anchors.fill: parent
                                        source: stage.screenState.luaFrame
                                        fillMode: Image.Stretch
                                        cache: false
                                        smooth: false
                                    }

                                    Label {
                                        anchors.centerIn: parent
                                        visible: stage.screenState.luaLoading
                                        text: stage.device.text("正在加载应用…")
                                        color: "#b6e5ca"
                                        font.pixelSize: 13
                                    }

                                    MouseArea {
                                        id: luaTouchArea
                                        objectName: "luaTouchArea"
                                        anchors.fill: parent
                                        acceptedButtons: Qt.LeftButton
                                        enabled: !stage.screenState.luaLoading
                                        function mapX(px) {
                                            return Math.max(0, Math.min(303, Math.floor(px * 304 / Math.max(1, width))))
                                        }
                                        function mapY(py) {
                                            return Math.max(0, Math.min(191, Math.floor(py * 192 / Math.max(1, height))))
                                        }
                                        onPressed: (mouse) => stage.device.luaPointer(1, mapX(mouse.x), mapY(mouse.y))
                                        onPositionChanged: (mouse) => {
                                            if (pressed)
                                                stage.device.luaPointer(2, mapX(mouse.x), mapY(mouse.y))
                                        }
                                        onReleased: (mouse) => stage.device.luaPointer(3, mapX(mouse.x), mapY(mouse.y))
                                        onCanceled: stage.device.luaPointer(4, -1, -1)
                                    }
                                }
                            }

                            Label {
                                Layout.fillWidth: true
                                visible: stage.screenState.online && luaPage.aiActive
                                         && stage.screenState.aiCaption.length > 0
                                text: stage.screenState.aiCaption
                                textFormat: Text.PlainText
                                horizontalAlignment: Text.AlignHCenter
                                wrapMode: Text.Wrap
                                maximumLineCount: 2
                                elide: Text.ElideRight
                                font.pixelSize: 13
                                color: "#e4faed"
                            }

                            RowLayout {
                                Layout.fillWidth: true
                                visible: stage.screenState.online
                                spacing: 6

                                ActionButton {
                                    objectName: "luaAcceptButton"
                                    visible: luaPage.incomingVisit
                                    Layout.fillWidth: true
                                    text: stage.device.text("同意")
                                    onClicked: stage.device.luaAction(1, "")
                                }
                                ActionButton {
                                    objectName: "luaRejectButton"
                                    visible: luaPage.incomingVisit
                                    Layout.fillWidth: true
                                    text: stage.device.text("拒绝")
                                    onClicked: stage.device.luaAction(2, "")
                                }
                                ActionButton {
                                    objectName: "luaCancelButton"
                                    visible: luaPage.outgoingVisit
                                    Layout.fillWidth: true
                                    text: stage.device.text("取消呼叫")
                                    onClicked: stage.device.luaAction(7, "")
                                }
                                ActionButton {
                                    objectName: "luaLeaveButton"
                                    visible: luaPage.activeCall && !luaPage.outgoingVisit
                                    Layout.fillWidth: true
                                    text: stage.device.text("挂断")
                                    onClicked: stage.device.luaAction(5, "")
                                }
                                ActionButton {
                                    objectName: "luaMicButton"
                                    visible: luaPage.activeCall && !luaPage.outgoingVisit
                                    Layout.fillWidth: true
                                    text: stage.device.text(stage.screenState.muted ? "开麦" : "静音")
                                    onClicked: stage.device.luaToggleMic()
                                }
                                ActionButton {
                                    objectName: "luaAiButton"
                                    visible: !luaPage.incomingVisit && !luaPage.outgoingVisit && !luaPage.activeCall
                                    Layout.fillWidth: true
                                    text: stage.device.text(luaPage.aiActive ? "结束 AI" : "AI 对话")
                                    onClicked: stage.device.luaToggleAi()
                                }
                                ActionButton {
                                    objectName: "luaInviteButton"
                                    visible: !luaPage.incomingVisit && !luaPage.outgoingVisit
                                             && !luaPage.activeCall && !luaPage.aiActive
                                    Layout.fillWidth: true
                                    text: stage.device.text("呼叫设备")
                                    onClicked: {
                                        stage.device.luaRefreshContacts()
                                        luaContactMenu.open()
                                    }

                                    Menu {
                                        id: luaContactMenu
                                        y: -height
                                        Repeater {
                                            model: stage.screenState.deviceContacts
                                            MenuItem {
                                                required property var modelData
                                                text: modelData.name || modelData.target
                                                enabled: !modelData.offline
                                                onTriggered: stage.device.luaAction(6, modelData.target)
                                            }
                                        }
                                        MenuItem {
                                            visible: !stage.screenState.deviceContacts
                                                     || stage.screenState.deviceContacts.length === 0
                                            enabled: false
                                            text: stage.device.text("暂无可呼叫设备")
                                        }
                                    }
                                }
                            }
                        }
                    }

                    ColumnLayout {
                        id: imageRecPage
                        objectName: "imageRecognitionScreen"
                        readonly property string imgState: stage.screenState.imageRecState || "idle"
                        readonly property bool busy: imgState !== "idle"
                        readonly property bool checked: !!stage.screenState.imageRecServiceChecked
                        readonly property bool serviceEnabled: !!stage.screenState.imageRecServiceEnabled
                        readonly property var schemes: stage.screenState.imageRecSchemes || []
                        readonly property string selectedSchemeId: stage.screenState.imageRecSchemeId || ""
                        readonly property string alarmLevel: stage.screenState.imageRecAlarmLevel || ""
                        readonly property string alarmType: stage.screenState.imageRecAlarmType || ""
                        readonly property string alarmReason: stage.screenState.imageRecAlarmReason || ""
                        readonly property real alarmConfidence: stage.screenState.imageRecAlarmConfidence || 0
                        readonly property bool hasAlarmBadge: !!alarmLevel && alarmLevel !== "none"
                        spacing: 6

                        function schemeIndex(targetId) {
                            for (var i = 0; i < schemes.length; i++) {
                                if (schemes[i].scheme_id === targetId)
                                    return i;
                            }
                            return schemes.length > 0 ? 0 : -1;
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text("AI 识图")
                                color: "#e4faed"
                                font.pixelSize: 18
                            }
                            ActionButton {
                                objectName: "imageRecRefreshButton"
                                visible: !imageRecPage.busy
                                enabled: stage.screenState.online
                                text: stage.device.text("刷新")
                                onClicked: stage.device.refreshImageRecognitionConfig()
                            }
                            ActionButton {
                                text: stage.device.text("返回")
                                onClicked: stage.device.home()
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            Rectangle {
                                width: 8
                                height: 8
                                radius: 4
                                color: imageRecPage.busy ? "#89c9f5" :
                                       imageRecPage.serviceEnabled ? "#9ed9b6" : "#809185"
                            }
                            Label {
                                objectName: "imageRecStatusLabel"
                                Layout.fillWidth: true
                                text: stage.device.text(
                                    imageRecPage.imgState === "capturing" ? "正在采集画面…" :
                                    imageRecPage.imgState === "uploading" ? "正在上传图片…" :
                                    imageRecPage.imgState === "waiting" ? "等待 AI 识图结果…" :
                                    !imageRecPage.checked ? "正在检查服务状态…" :
                                    imageRecPage.serviceEnabled ? "服务已开启，可拍照识图" : "AI 识图服务未开启"
                                )
                                color: "#d7eee0"
                                font.pixelSize: 12
                                elide: Text.ElideRight
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            visible: imageRecPage.schemes.length > 0
                            spacing: 6
                            Label {
                                text: stage.device.text("方案")
                                color: "#a4c5b4"
                                font.pixelSize: 12
                            }
                            ComboBox {
                                id: schemeCombo
                                objectName: "imageSchemeCombo"
                                Layout.fillWidth: true
                                implicitHeight: 32
                                enabled: !imageRecPage.busy && imageRecPage.schemes.length > 0
                                model: imageRecPage.schemes
                                textRole: "name"
                                valueRole: "scheme_id"
                                currentIndex: imageRecPage.schemeIndex(imageRecPage.selectedSchemeId)
                                onActivated: (idx) => {
                                    if (idx >= 0 && idx < imageRecPage.schemes.length)
                                        stage.device.selectImageScheme(imageRecPage.schemes[idx].scheme_id);
                                }
                            }
                        }

                        TextField {
                            id: imageQuestionField
                            objectName: "imageQuestionField"
                            Layout.fillWidth: true
                            implicitHeight: 34
                            topPadding: 4
                            bottomPadding: 4
                            font.pixelSize: 12
                            maximumLength: 500
                            enabled: !imageRecPage.busy
                            placeholderText: stage.device.text("可选：输入想问的问题（留空按方案分析）")
                            onAccepted: {
                                if (snapRecognizeButton.enabled)
                                    snapRecognizeButton.clicked();
                            }
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Layout.minimumHeight: 110
                            radius: 12
                            color: "#091712"
                            border.color: imageRecPage.busy ? "#3b6b58" : "#224034"
                            clip: true

                            ScrollView {
                                anchors.fill: parent
                                anchors.margins: 8
                                contentWidth: availableWidth
                                clip: true

                                ColumnLayout {
                                    width: parent.width
                                    spacing: 6

                                    RowLayout {
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.imageRecPreview || !!stage.screenState.imageRecRequestId
                                        spacing: 8

                                        Rectangle {
                                            visible: !!stage.screenState.imageRecPreview
                                            Layout.preferredWidth: 84
                                            Layout.preferredHeight: 54
                                            radius: 6
                                            color: "#112820"
                                            border.color: "#2b4d3f"
                                            clip: true
                                            Image {
                                                objectName: "imageRecPreviewImage"
                                                anchors.fill: parent
                                                source: stage.screenState.imageRecPreview
                                                fillMode: Image.PreserveAspectCrop
                                                cache: false
                                            }
                                        }

                                        ColumnLayout {
                                            Layout.fillWidth: true
                                            spacing: 2
                                            Label {
                                                objectName: "imageRecTaskIdLabel"
                                                Layout.fillWidth: true
                                                visible: !!stage.screenState.imageRecRequestId
                                                text: stage.device.text("任务：{id}").replace("{id}", stage.screenState.imageRecRequestId)
                                                textFormat: Text.PlainText
                                                color: "#9ed9b6"
                                                font.pixelSize: 11
                                                elide: Text.ElideMiddle
                                            }
                                            Label {
                                                Layout.fillWidth: true
                                                visible: !!stage.screenState.imageRecImageInfo
                                                text: stage.screenState.imageRecImageInfo
                                                textFormat: Text.PlainText
                                                color: "#8eb19f"
                                                font.pixelSize: 11
                                            }
                                            Label {
                                                objectName: "imageRecTaskStatusLabel"
                                                Layout.fillWidth: true
                                                visible: !!stage.screenState.imageRecTaskStatus
                                                text: stage.device.text("状态：{status}").replace("{status}", stage.screenState.imageRecTaskStatus)
                                                textFormat: Text.PlainText
                                                color: "#a4c5b4"
                                                font.pixelSize: 11
                                            }
                                        }
                                    }

                                    Rectangle {
                                        objectName: "imageRecAlarmBanner"
                                        visible: imageRecPage.hasAlarmBadge
                                        Layout.fillWidth: true
                                        radius: 8
                                        color: imageRecPage.alarmLevel === "critical" ? "#4b1e1e" :
                                               imageRecPage.alarmLevel === "warning" ? "#4a371b" : "#1c3645"
                                        border.color: imageRecPage.alarmLevel === "critical" ? "#c95b5b" :
                                                      imageRecPage.alarmLevel === "warning" ? "#d9a24c" : "#5da7cc"
                                        implicitHeight: alarmLabel.implicitHeight + 10

                                        Label {
                                            id: alarmLabel
                                            objectName: "imageRecAlarmLabel"
                                            anchors.fill: parent
                                            anchors.margins: 5
                                            text: (imageRecPage.alarmLevel === "critical" ? stage.device.text("严重警告") :
                                                   imageRecPage.alarmLevel === "warning" ? stage.device.text("警告") :
                                                   stage.device.text("提示"))
                                                  + (imageRecPage.alarmType ? " · " + imageRecPage.alarmType : "")
                                                  + (imageRecPage.alarmConfidence > 0 ? " (" + Math.round(imageRecPage.alarmConfidence * 100) + "%)" : "")
                                                  + (stage.screenState.imageRecAlarmDowngraded ? " · " + stage.device.text("已降级") : "")
                                                  + (imageRecPage.alarmReason ? "\n" + imageRecPage.alarmReason : "")
                                            textFormat: Text.PlainText
                                            color: "#f7ecec"
                                            font.pixelSize: 11
                                            wrapMode: Text.WordWrap
                                        }
                                    }

                                    Label {
                                        objectName: "imageRecSummaryLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.imageRecSummary
                                        text: stage.screenState.imageRecSummary
                                        textFormat: Text.PlainText
                                        color: "#eef9f1"
                                        font.pixelSize: 13
                                        font.weight: Font.DemiBold
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "imageRecSpeechLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.imageRecSpeechText
                                        text: stage.device.text("播报：{text}").replace("{text}", stage.screenState.imageRecSpeechText)
                                        textFormat: Text.PlainText
                                        color: "#b6e5ca"
                                        font.pixelSize: 12
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "imageRecLabelsText"
                                        Layout.fillWidth: true
                                        visible: (stage.screenState.imageRecLabels || []).length > 0
                                        text: stage.device.text("标签：{labels}").replace("{labels}", (stage.screenState.imageRecLabels || []).join("、"))
                                        textFormat: Text.PlainText
                                        color: "#8eb19f"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "imageRecFallbackLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.imageRecFallbackText
                                        text: stage.screenState.imageRecFallbackText
                                        textFormat: Text.PlainText
                                        color: "#d7eee0"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "imageRecFeedback"
                                        Layout.fillWidth: true
                                        visible: !!text
                                        text: stage.screenState.imageRecFeedback || stage.screenState.imageRecServiceReason || ""
                                        textFormat: Text.PlainText
                                        color: "#a4c5b4"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            ActionButton {
                                id: snapRecognizeButton
                                objectName: "snapRecognizeButton"
                                Layout.fillWidth: true
                                implicitHeight: 38
                                highlighted: true
                                enabled: stage.screenState.online && imageRecPage.serviceEnabled
                                         && !imageRecPage.busy && stage.screenState.hasVideo
                                text: stage.device.text(imageRecPage.busy ? "正在识图…" : "拍照识图")
                                onClicked: stage.device.submitImageRecognition(
                                    imageRecPage.selectedSchemeId,
                                    imageQuestionField.text
                                )
                            }
                            ActionButton {
                                objectName: "chooseImageButton"
                                implicitHeight: 38
                                enabled: stage.screenState.online && imageRecPage.serviceEnabled && !imageRecPage.busy
                                text: stage.device.text("选图识图")
                                onClicked: imageFileDialog.open()
                            }
                        }
                    }

                    ColumnLayout {
                        id: audioRecPage
                        objectName: "audioRecognitionScreen"
                        property string inputMode: "file" // "file" | "mic"
                        readonly property string audState: stage.screenState.audioRecState || "idle"
                        readonly property bool busy: audState !== "idle"
                        readonly property bool recording: audState === "recording"
                        readonly property bool checked: !!stage.screenState.audioRecServiceChecked
                        readonly property bool serviceEnabled: !!stage.screenState.audioRecServiceEnabled
                        readonly property var options: stage.screenState.audioRecOptions || []
                        readonly property string selectedOptionId: stage.screenState.audioRecOptionId || ""
                        readonly property var currentOption: optionById(selectedOptionId)
                        readonly property bool optionEnabled: currentOption ? !!currentOption.effective_enabled : serviceEnabled
                        spacing: 4

                        function optionIndex(targetId) {
                            for (var i = 0; i < options.length; i++) {
                                if (options[i].option_id === targetId)
                                    return i;
                            }
                            return options.length > 0 ? 0 : -1;
                        }
                        function optionById(targetId) {
                            var idx = optionIndex(targetId);
                            return idx >= 0 ? options[idx] : null;
                        }
                        function formatSec(sec) {
                            var total = Math.max(0, Math.floor(sec || 0));
                            var m = Math.floor(total / 60);
                            var s = total % 60;
                            return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            Label {
                                Layout.fillWidth: true
                                text: stage.device.text("AI 音频识别")
                                color: "#e4faed"
                                font.pixelSize: 17
                            }
                            ActionButton {
                                objectName: "audioRecRefreshButton"
                                visible: !audioRecPage.busy
                                enabled: stage.screenState.online
                                implicitHeight: 28
                                text: stage.device.text("刷新")
                                onClicked: stage.device.refreshAudioRecognitionConfig()
                            }
                            ActionButton {
                                implicitHeight: 28
                                text: stage.device.text("返回")
                                onClicked: stage.device.home()
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            Rectangle {
                                width: 8
                                height: 8
                                radius: 4
                                color: audioRecPage.recording ? "#f27c7c" :
                                       audioRecPage.busy ? "#89c9f5" :
                                       audioRecPage.serviceEnabled ? "#9ed9b6" : "#809185"
                            }
                            Label {
                                objectName: "audioRecStatusLabel"
                                Layout.fillWidth: true
                                text: stage.device.text(
                                    audioRecPage.audState === "recording" ? "正在麦克风录音…" :
                                    audioRecPage.audState === "preparing" ? "正在校验与准备音频…" :
                                    audioRecPage.audState === "uploading" ? "正在上传音频…" :
                                    audioRecPage.audState === "waiting" ? "等待 AI 音频识别结果…" :
                                    !audioRecPage.checked ? "正在检查服务状态…" :
                                    audioRecPage.serviceEnabled ? "服务已开启，可上传或录音识别" : "AI 音频识别服务未开启"
                                )
                                color: "#d7eee0"
                                font.pixelSize: 11
                                elide: Text.ElideRight
                            }
                            Label {
                                objectName: "audioRecQuotaLabel"
                                visible: !!stage.screenState.audioRecQuotaText
                                text: stage.screenState.audioRecQuotaText
                                textFormat: Text.PlainText
                                color: "#8eb19f"
                                font.pixelSize: 10
                                elide: Text.ElideRight
                            }
                        }

                        ColumnLayout {
                            Layout.fillWidth: true
                            visible: audioRecPage.options.length > 0
                            spacing: 2
                            RowLayout {
                                Layout.fillWidth: true
                                spacing: 6
                                Label {
                                    text: stage.device.text("方案")
                                    color: "#a4c5b4"
                                    font.pixelSize: 12
                                }
                                ComboBox {
                                    id: audioSchemeCombo
                                    objectName: "audioSchemeCombo"
                                    Layout.fillWidth: true
                                    implicitHeight: 28
                                    enabled: !audioRecPage.busy && audioRecPage.options.length > 0
                                    model: audioRecPage.options
                                    textRole: "name"
                                    valueRole: "option_id"
                                    currentIndex: audioRecPage.optionIndex(audioRecPage.selectedOptionId)
                                    onActivated: (idx) => {
                                        if (idx >= 0 && idx < audioRecPage.options.length)
                                            stage.device.selectAudioOption(audioRecPage.options[idx].option_id);
                                    }
                                }
                            }
                            Label {
                                objectName: "audioRecLimitsLabel"
                                Layout.fillWidth: true
                                visible: !!audioRecPage.currentOption
                                text: audioRecPage.currentOption
                                      ? ((audioRecPage.currentOption.effective_enabled
                                          ? stage.device.text("已生效") : stage.device.text("未生效"))
                                         + " · " + (audioRecPage.currentOption.limits_label || ""))
                                      : ""
                                textFormat: Text.PlainText
                                color: audioRecPage.optionEnabled ? "#9ed9b6" : "#f4ca88"
                                font.pixelSize: 10
                                elide: Text.ElideRight
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            ActionButton {
                                objectName: "audioModeFileButton"
                                Layout.fillWidth: true
                                implicitHeight: 26
                                enabled: !audioRecPage.busy
                                highlighted: audioRecPage.inputMode === "file"
                                text: stage.device.text("本地音频文件")
                                onClicked: audioRecPage.inputMode = "file"
                            }
                            ActionButton {
                                objectName: "audioModeMicButton"
                                Layout.fillWidth: true
                                implicitHeight: 26
                                enabled: !audioRecPage.busy
                                highlighted: audioRecPage.inputMode === "mic"
                                text: stage.device.text("麦克风录音")
                                onClicked: audioRecPage.inputMode = "mic"
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            visible: audioRecPage.inputMode === "file"
                            spacing: 6
                            Label {
                                objectName: "audioSelectedFileLabel"
                                Layout.fillWidth: true
                                text: stage.screenState.audioRecSelectedFileName
                                      || stage.device.text("未选择音频文件（支持 WAV/Ogg/PCM/MP3 等）")
                                textFormat: Text.PlainText
                                color: stage.screenState.audioRecSelectedFileName ? "#e4faed" : "#8eb19f"
                                font.pixelSize: 11
                                elide: Text.ElideMiddle
                            }
                            ActionButton {
                                objectName: "chooseAudioFileButton"
                                implicitHeight: 26
                                enabled: !audioRecPage.busy
                                text: stage.device.text("选择文件")
                                onClicked: audioFileDialog.open()
                            }
                        }

                        Label {
                            objectName: "audioRecMicNoteLabel"
                            Layout.fillWidth: true
                            visible: audioRecPage.inputMode === "mic"
                            text: audioRecPage.recording
                                  ? (stage.device.text("已录时长：") + audioRecPage.formatSec(stage.screenState.audioRecRecordingSec))
                                  : (stage.screenState.audioRecMicSupported
                                     ? stage.device.text("本机麦克风已就绪，点击下方按钮开始录音")
                                     : (stage.screenState.audioRecMicReason || stage.device.text("当前平台不支持本机麦克风录音，请切换至本地音频文件")))
                            textFormat: Text.PlainText
                            color: audioRecPage.recording ? "#f27c7c" :
                                   stage.screenState.audioRecMicSupported ? "#b6e5ca" : "#f4ca88"
                            font.pixelSize: 11
                            wrapMode: Text.WordWrap
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            Layout.fillHeight: true
                            Layout.minimumHeight: 60
                            radius: 12
                            color: "#091712"
                            border.color: audioRecPage.busy ? "#3b6b58" : "#224034"
                            clip: true

                            ScrollView {
                                anchors.fill: parent
                                anchors.margins: 8
                                contentWidth: availableWidth
                                clip: true

                                ColumnLayout {
                                    width: parent.width
                                    spacing: 4

                                    Label {
                                        objectName: "audioRecTaskIdLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.audioRecRequestId
                                        text: stage.device.text("任务：{id}").replace("{id}", stage.screenState.audioRecRequestId)
                                        textFormat: Text.PlainText
                                        color: "#9ed9b6"
                                        font.pixelSize: 11
                                        elide: Text.ElideMiddle
                                    }
                                    Label {
                                        objectName: "audioRecTaskStatusLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.audioRecTaskStatus || !!stage.screenState.audioRecAudioInfo
                                        text: (stage.screenState.audioRecTaskStatus
                                               ? stage.device.text("状态：{status}").replace("{status}", stage.screenState.audioRecTaskStatus)
                                               : "")
                                              + (stage.screenState.audioRecAudioInfo
                                                 ? (stage.screenState.audioRecTaskStatus ? " · " : "") + stage.screenState.audioRecAudioInfo
                                                 : "")
                                        textFormat: Text.PlainText
                                        color: "#a4c5b4"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }

                                    Rectangle {
                                        objectName: "audioRecAlarmBanner"
                                        visible: !!stage.screenState.audioRecAlarmActive
                                        Layout.fillWidth: true
                                        radius: 8
                                        color: "#4a371b"
                                        border.color: "#d9a24c"
                                        implicitHeight: audioAlarmLabel.implicitHeight + 8

                                        Label {
                                            id: audioAlarmLabel
                                            objectName: "audioRecAlarmLabel"
                                            anchors.fill: parent
                                            anchors.margins: 4
                                            text: stage.screenState.audioRecAlarmText || stage.device.text("触发声音异常告警")
                                            textFormat: Text.PlainText
                                            color: "#f7ecec"
                                            font.pixelSize: 11
                                            wrapMode: Text.WordWrap
                                        }
                                    }

                                    Label {
                                        objectName: "audioRecSummaryLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.audioRecSummary
                                        text: stage.screenState.audioRecSummary
                                        textFormat: Text.PlainText
                                        color: "#eef9f1"
                                        font.pixelSize: 13
                                        font.weight: Font.DemiBold
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "audioRecStageLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.audioRecAsrStatus || !!stage.screenState.audioRecSummaryStatus
                                        text: (stage.screenState.audioRecAsrStatus
                                               ? stage.device.text("转写：{status}（{count} 句）")
                                                   .replace("{status}", stage.screenState.audioRecAsrStatus)
                                                   .replace("{count}", stage.screenState.audioRecSegmentCount || 0)
                                               : "")
                                              + (stage.screenState.audioRecSummaryStatus
                                                 ? (stage.screenState.audioRecAsrStatus ? " · " : "")
                                                   + stage.device.text("总结：{status}").replace("{status}", stage.screenState.audioRecSummaryStatus)
                                                 : "")
                                        textFormat: Text.PlainText
                                        color: "#b6e5ca"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "audioRecSpeechLabel"
                                        Layout.fillWidth: true
                                        visible: !!stage.screenState.audioRecSpeechHint
                                        text: stage.screenState.audioRecSpeechHint
                                        textFormat: Text.PlainText
                                        color: "#b6e5ca"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "audioRecLabelsText"
                                        Layout.fillWidth: true
                                        visible: (stage.screenState.audioRecLabels || []).length > 0
                                        text: stage.device.text("标签：{labels}").replace("{labels}", (stage.screenState.audioRecLabels || []).join("、"))
                                        textFormat: Text.PlainText
                                        color: "#8eb19f"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }

                                    Label {
                                        objectName: "audioRecFeedback"
                                        Layout.fillWidth: true
                                        visible: !!text
                                        text: stage.screenState.audioRecFeedback
                                              || (audioRecPage.currentOption && !audioRecPage.currentOption.effective_enabled ? audioRecPage.currentOption.reason : "")
                                              || stage.screenState.audioRecServiceReason
                                              || ""
                                        textFormat: Text.PlainText
                                        color: "#a4c5b4"
                                        font.pixelSize: 11
                                        wrapMode: Text.WordWrap
                                    }
                                }
                            }
                        }

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 6
                            ActionButton {
                                objectName: "submitAudioRecButton"
                                visible: audioRecPage.inputMode === "file"
                                Layout.fillWidth: true
                                implicitHeight: 34
                                highlighted: true
                                enabled: stage.screenState.online && audioRecPage.optionEnabled && !audioRecPage.busy
                                text: stage.device.text(audioRecPage.busy ? "正在识别…" : "开始识别")
                                onClicked: {
                                    if (!stage.screenState.audioRecSelectedFile) {
                                        audioFileDialog.open();
                                    } else {
                                        stage.device.submitAudioFileRecognition(
                                            audioRecPage.selectedOptionId,
                                            stage.screenState.audioRecSelectedFile
                                        );
                                    }
                                }
                            }
                            ActionButton {
                                objectName: "micAudioRecButton"
                                visible: audioRecPage.inputMode === "mic"
                                Layout.fillWidth: true
                                implicitHeight: 34
                                highlighted: true
                                enabled: stage.screenState.online && audioRecPage.optionEnabled
                                         && (audioRecPage.recording
                                             || (!audioRecPage.busy && stage.screenState.audioRecMicSupported))
                                text: stage.device.text(
                                    audioRecPage.recording ? "停止并识别" :
                                    audioRecPage.busy ? "正在识别…" : "开始录音"
                                )
                                onClicked: {
                                    if (audioRecPage.recording)
                                        stage.device.stopAudioMicRecognition();
                                    else
                                        stage.device.startAudioMicRecognition(audioRecPage.selectedOptionId);
                                }
                            }
                            ActionButton {
                                objectName: "cancelAudioMicButton"
                                visible: audioRecPage.inputMode === "mic" && audioRecPage.recording
                                implicitHeight: 34
                                text: stage.device.text("取消")
                                onClicked: stage.device.cancelAudioMicRecognition()
                            }
                        }
                    }
                }
            }
        }

        Label {
            anchors.horizontalCenter: parent.horizontalCenter
            anchors.bottom: parent.bottom
            anchors.bottomMargin: 10
            color: "#a4b9aa"
            text: "XIAOTAI"
            font.pixelSize: 11
            font.letterSpacing: 4
        }
    }

    FileDialog {
        id: audioFileDialog
        title: stage.device.text("选择要识别的音频文件")
        nameFilters: [stage.device.text("音频文件 (*.wav *.ogg *.opus *.pcm *.mp3 *.m4a *.flac)")]
        onAccepted: stage.device.selectAudioFile(selectedFile)
    }

    FileDialog {
        id: imageFileDialog
        title: stage.device.text("选择要识别的图片")
        nameFilters: [stage.device.text("图片文件 (*.jpg *.jpeg *.png *.webp)")]
        onAccepted: stage.device.submitImageFileRecognition(
            stage.screenState.imageRecSchemeId || "",
            imageQuestionField.text,
            selectedFile
        )
    }

    Dialog {
        id: joinDialog
        title: stage.device.text("加入房间")
        modal: true
        anchors.centerIn: parent
        onAccepted: stage.device.roomOperation("room-join " + roomCode.text)

        TextField {
            id: roomCode
            placeholderText: stage.device.text("六位房间号")
            inputMethodHints: Qt.ImhDigitsOnly
            maximumLength: 6
            validator: RegularExpressionValidator { regularExpression: /^[0-9]{6}$/ }
            onAccepted: if (acceptableInput) joinDialog.accept()
        }
        footer: DialogButtonBox {
            ActionButton {
                text: stage.device.text("确定")
                enabled: roomCode.acceptableInput
                DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole
            }
            ActionButton {
                text: stage.device.text("取消")
                DialogButtonBox.buttonRole: DialogButtonBox.RejectRole
            }
        }
    }
}
