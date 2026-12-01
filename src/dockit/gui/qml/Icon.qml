import QtQuick
import QtQuick.Shapes

Item {
    id: root
    property string name: ""
    property color color: "white"
    property real size: 20
    property real stroke: 1.85
    width: Math.round(size)
    height: Math.round(size)
    implicitWidth: Math.round(size)
    implicitHeight: Math.round(size)

    Shape {
        preferredRendererType: Shape.CurveRenderer
        width: 24
        height: 24
        scale: root.width / 24
        transformOrigin: Item.TopLeft
        antialiasing: true
        smooth: true

        ShapePath {
            strokeColor: root.color
            strokeWidth: root.stroke
            fillColor: "transparent"
            capStyle: ShapePath.RoundCap
            joinStyle: ShapePath.RoundJoin
            PathSvg { path: Icons.paths[root.name] || "" }
        }
    }
}
