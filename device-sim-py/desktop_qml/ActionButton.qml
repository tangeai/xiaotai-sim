import QtQuick
import QtQuick.Controls.Material

Button {
    id: control
    readonly property bool onDark: Material.theme === Material.Dark

    topInset: 2
    bottomInset: 2
    leftPadding: 12
    rightPadding: 12
    topPadding: 7
    bottomPadding: 7

    contentItem: Label {
        text: control.text
        font: control.font
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
        color: !control.enabled ? (control.onDark ? "#83988b" : "#687b70") :
               control.highlighted ? (control.onDark ? "#10291c" : "#ffffff") :
               control.onDark ? "#e3f5e9" : "#182823"
    }

    background: Rectangle {
        implicitWidth: 70
        implicitHeight: 32
        radius: 9
        color: !control.enabled ? (control.onDark ? "#20352b" : "#ebefec") :
               control.highlighted ? (control.onDark ? (control.down ? "#7bc59a" : "#99deb5") :
                                                       (control.down ? "#10543e" : "#176a51")) :
               control.down ? (control.onDark ? "#3b6650" : "#d5e7da") :
               control.hovered || control.checked ? (control.onDark ? "#365746" : "#e4efe6") :
               control.onDark ? "#284538" : "#f0f4f0"
        border.width: 1
        border.color: control.visualFocus ? (control.onDark ? "#9ed9b6" : "#176a51") :
                      control.highlighted && control.enabled ? color :
                      control.onDark ? "#3b584a" : "#d9e4da"
    }
}
