import QtQuick
import QtQuick.Layouts

// Clean segmented bar for 2-5 mutually exclusive choices:
// - Single equal-width row when every label fits evenly.
// - Single proportional row when short labels can share unused space with longer ones.
// - Balanced multi-row grid on narrow widths (never leaves a 3+1 or 4+1 orphan).
Rectangle {
    id: root
    property var options: []     // [{ id: "...", label: "...", tip: "..." }]
    property string current: ""
    signal picked(string value)

    readonly property int optCount: root.options ? root.options.length : 0
    readonly property int spacingPx: 4
    readonly property int padPx: 4
    property var itemWidths: []

    Layout.fillWidth: true
    Layout.minimumWidth: 0
    implicitHeight: flowWrap.implicitHeight + root.padPx * 2
    radius: 12
    color: Theme.panel
    border.width: 1
    border.color: Theme.border

    function recomputeWidths() {
        const n = root.optCount
        const avail = Math.floor(flowWrap.width)
        const gap = root.spacingPx
        if (n <= 0 || avail <= 0) {
            if (root.itemWidths.length !== 0)
                root.itemWidths = []
            return
        }

        const nat = []
        let totalNat = (n - 1) * gap
        let maxNat = 0
        for (let i = 0; i < n; i++) {
            const m = measurer.itemAt(i)
            let w = m ? (Math.ceil(m.implicitWidth) + 22) : 64
            if (w < 44) w = 44
            nat.push(w)
            totalNat += w
            if (w > maxNat) maxNat = w
        }

        const evenW = (avail - (n - 1) * gap) / n
        const out = []
        let used = 0

        if (maxNat <= evenW) {
            for (let j = 0; j < n; j++) {
                const cw = (j === n - 1) ? Math.max(44, avail - used) : Math.floor(evenW)
                out.push(cw)
                used += cw + gap
            }
        } else if (totalNat <= avail) {
            const extraPer = (avail - totalNat) / n
            for (let k = 0; k < n; k++) {
                const pw = (k === n - 1) ? Math.max(44, avail - used) : Math.floor(nat[k] + extraPer)
                out.push(pw)
                used += pw + gap
            }
        } else {
            const fitCols = Math.max(1, Math.floor((avail + gap) / (maxNat + gap)))
            let cols = Math.min(n, fitCols)
            if (n === 4 && cols === 3) cols = 2
            else if (n === 5 && cols === 4) cols = 3

            for (let idx = 0; idx < n; idx++) {
                const rowStart = Math.floor(idx / cols) * cols
                const rowCount = Math.min(cols, n - rowStart)
                const posInRow = idx - rowStart
                const rowEven = (avail - (rowCount - 1) * gap) / rowCount
                if (posInRow === 0) used = 0
                const gw = (posInRow === rowCount - 1) ? Math.max(44, avail - used) : Math.floor(rowEven)
                out.push(gw)
                used += gw + gap
            }
        }

        let same = out.length === root.itemWidths.length
        if (same) {
            for (let s = 0; s < out.length; s++) {
                if (out[s] !== root.itemWidths[s]) { same = false; break }
            }
        }
        if (!same)
            root.itemWidths = out
    }

    onOptionsChanged: recomputeWidths()
    Component.onCompleted: recomputeWidths()

    // Hidden measurement pass using selected font weight so picking an option never shifts widths.
    Item {
        visible: false
        Repeater {
            id: measurer
            model: root.optCount
            delegate: Txt {
                text: (root.options && index < root.options.length) ? String(root.options[index].label || "") : ""
                font.pixelSize: 13
                font.weight: Font.DemiBold
                onImplicitWidthChanged: root.recomputeWidths()
            }
            onItemAdded: root.recomputeWidths()
            onItemRemoved: root.recomputeWidths()
        }
    }

    Flow {
        id: flowWrap
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.margins: root.padPx
        spacing: root.spacingPx
        onWidthChanged: root.recomputeWidths()

        Repeater {
            id: segRepeater
            model: root.optCount
            delegate: Rectangle {
                id: segItem
                readonly property var opt: root.options && index < root.options.length ? root.options[index] : ({ id: "", label: "", tip: "" })
                readonly property bool sel: String(opt.id) === String(root.current)

                height: 34
                width: (root.itemWidths && index < root.itemWidths.length)
                       ? root.itemWidths[index]
                       : Math.max(44, Math.floor((flowWrap.width - Math.max(0, root.optCount - 1) * root.spacingPx) / Math.max(1, root.optCount)))
                radius: 9
                color: sel ? Theme.accent : (segHover.hovered ? Theme.btn : "transparent")
                scale: segMouse.pressed ? 0.96 : 1.0
                Behavior on color { ColorAnimation { duration: 160; easing.type: Easing.OutCubic } }
                Behavior on scale { NumberAnimation { duration: 100; easing.type: Easing.OutCubic } }

                HoverHandler { id: segHover }

                Txt {
                    id: segLbl
                    anchors.centerIn: parent
                    width: Math.max(0, parent.width - 14)
                    horizontalAlignment: Text.AlignHCenter
                    elide: Text.ElideRight
                    text: String(segItem.opt.label || "")
                    font.pixelSize: 13
                    font.weight: segItem.sel ? Font.DemiBold : Font.Medium
                    color: segItem.sel ? "#0B1218" : Theme.soft
                    Behavior on color { ColorAnimation { duration: 150 } }
                }
                MouseArea {
                    id: segMouse
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.picked(String(segItem.opt.id))
                }
                Tip { text: String(segItem.opt.tip || "") }
            }
        }
    }
}
