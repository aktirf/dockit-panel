import QtQuick
import QtQuick.Layouts

PageFrame {
    id: settingsPage
    title: Theme.tr("settings_title")
    subtitle: Theme.tr("settings_sub")

    // Language switcher (instant live switch)
    Card {
        id: languageCard
        Layout.fillWidth: true
        Txt { text: Theme.tr("language_card"); font.pixelSize: 16; font.weight: Font.DemiBold }
        Txt {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: Theme.muted
            font.pixelSize: 13
            text: Theme.tr("language_desc")
        }
        SegmentBar {
            current: d.settings && d.settings.lang ? String(d.settings.lang) : "auto"
            options: [
                { id: "auto", label: Theme.tr("lang_auto"), tip: "" },
                { id: "ru", label: "Русский", tip: "" },
                { id: "en", label: "English", tip: "" },
                { id: "uk", label: "Українська", tip: "" }
            ]
            onPicked: function (val) { backend.setLang(val) }
        }
    }

    // Refresh & Overheat
    Card {
        Layout.fillWidth: true
        Txt { text: Theme.tr("monitoring_card"); font.pixelSize: 16; font.weight: Font.DemiBold }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 6
            Txt { text: Theme.tr("refresh_interval"); color: Theme.soft; font.pixelSize: 13 }
            SegmentBar {
                current: String(backend.interval)
                options: [
                    { id: "1", label: "1 " + Theme.tr("unit_s"), tip: Theme.tr("interval_1_tip") },
                    { id: "3", label: "3 " + Theme.tr("unit_s"), tip: Theme.tr("interval_3_tip") },
                    { id: "5", label: "5 " + Theme.tr("unit_s"), tip: Theme.tr("interval_5_tip") },
                    { id: "10", label: "10 " + Theme.tr("unit_s"), tip: Theme.tr("interval_10_tip") }
                ]
                onPicked: function (val) { backend.setInterval(Number(val)) }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 6
            Txt { text: Theme.tr("periph_interval"); color: Theme.soft; font.pixelSize: 13 }
            SegmentBar {
                current: String(backend.periphInterval)
                options: [
                    { id: "5", label: "5 " + Theme.tr("unit_s"), tip: Theme.tr("periph_interval_5_tip") },
                    { id: "10", label: "10 " + Theme.tr("unit_s"), tip: Theme.tr("periph_interval_10_tip") },
                    { id: "30", label: "30 " + Theme.tr("unit_s"), tip: Theme.tr("periph_interval_30_tip") },
                    { id: "60", label: "60 " + Theme.tr("unit_s"), tip: Theme.tr("periph_interval_60_tip") }
                ]
                onPicked: function (val) { backend.setPeriphInterval(Number(val)) }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 6
            Txt { text: Theme.tr("overheat_warn"); color: Theme.soft; font.pixelSize: 13 }
            SegmentBar {
                current: d.settings && d.settings.warn_temp !== undefined ? String(d.settings.warn_temp) : "90"
                options: [
                    { id: "0", label: Theme.tr("off_word"), tip: Theme.tr("off_warn_tip") },
                    { id: "80", label: "80 °C", tip: "" },
                    { id: "85", label: "85 °C", tip: "" },
                    { id: "90", label: "90 °C", tip: "" },
                    { id: "95", label: "95 °C", tip: "" }
                ]
                onPicked: function (val) { backend.setWarnTemp(Number(val)) }
            }
        }
    }

    // Window & startup behavior
    Card {
        Layout.fillWidth: true
        Txt { text: Theme.tr("window_card"); font.pixelSize: 16; font.weight: Font.DemiBold }
        ToggleCard {
            Layout.fillWidth: true
            icon: "pulse"
            label: Theme.tr("notifications")
            tip: Theme.tr("notifications_tip")
            on: d.settings ? d.settings.notify === true : false
            can: d.settings ? d.settings.notifyAvailable === true : false
            onToggled: backend.setNotify(!on)
        }
        ToggleCard {
            Layout.fillWidth: true
            icon: "zap"
            label: Theme.tr("autostart")
            tip: Theme.tr("autostart_tip")
            on: d.settings ? d.settings.autostart === true : false
            onToggled: backend.setAutostart(!on)
        }
        ToggleCard {
            Layout.fillWidth: true
            icon: "layers"
            label: Theme.tr("tray_setting")
            tip: Theme.tr("tray_tip")
            on: d.settings ? d.settings.tray === true : false
            can: d.settings ? d.settings.trayAvailable === true : false
            onToggled: backend.setTray(!on)
        }
        ToggleCard {
            Layout.fillWidth: true
            icon: "sliders"
            label: Theme.tr("compact_nav")
            tip: Theme.tr("compact_nav_tip")
            on: d.settings ? d.settings.compact_nav === true : false
            onToggled: backend.setCompactNav(!on)
        }
    }

    // Accent color picker
    Card {
        id: accentCard
        Layout.fillWidth: true
        Txt { text: Theme.tr("accent_card"); font.pixelSize: 16; font.weight: Font.DemiBold }
        Txt {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: Theme.muted
            font.pixelSize: 13
            text: Theme.tr("accent_desc")
        }
        Flow {
            Layout.fillWidth: true
            spacing: 8
            Repeater {
                model: [
                    { id: "blue", key: "accent_blue", hex: "#5AB0FF" },
                    { id: "mint", key: "accent_mint", hex: "#4CC38A" },
                    { id: "purple", key: "accent_purple", hex: "#A78BFA" },
                    { id: "amber", key: "accent_amber", hex: "#F5B942" },
                    { id: "coral", key: "accent_coral", hex: "#FF7A7A" }
                ]
                delegate: Rectangle {
                    readonly property bool sel: !!(d.settings && (d.settings.accent || "blue") === modelData.id)
                    height: 36
                    width: accentRow.implicitWidth + 24
                    radius: 18
                    color: sel ? Theme.navActive : (accHover.hovered ? Theme.cardInner : Theme.btn)
                    border.width: 1
                    border.color: sel ? modelData.hex : (accHover.hovered ? modelData.hex : Theme.border3)
                    scale: accMouse.pressed ? 0.95 : 1.0
                    Behavior on color { ColorAnimation { duration: 150; easing.type: Easing.OutCubic } }
                    Behavior on border.color { ColorAnimation { duration: 150; easing.type: Easing.OutCubic } }
                    Behavior on scale { NumberAnimation { duration: 100; easing.type: Easing.OutCubic } }
                    HoverHandler { id: accHover }
                    RowLayout {
                        id: accentRow
                        anchors.centerIn: parent
                        spacing: 8
                        Rectangle { implicitWidth: 10; implicitHeight: 10; radius: 5; color: modelData.hex }
                        Txt { text: Theme.tr(modelData.key); font.pixelSize: 13; color: sel ? "#FFFFFF" : Theme.soft }
                    }
                    MouseArea {
                        id: accMouse
                        anchors.fill: parent
                        cursorShape: Qt.PointingHandCursor
                        onClicked: backend.setAccent(modelData.id)
                    }
                }
            }
        }
    }

    // Updates, passwordless peripheral profiles & 1-click component installer
    Card {
        id: updatesCard
        Layout.fillWidth: true
        readonly property var up: (backend && backend.updaterState) ? backend.updaterState : ({})
        readonly property bool isBusy: !!(up.checking === true || up.installing === true || up.syncingProfiles === true)
        readonly property bool hasUpdate: !!(up.available === true)
        readonly property bool restartNeeded: !!(up.restartNeeded === true)
        readonly property int missingCount: Number(up.missingCount || 0)
        readonly property int profilesCount: Number(up.profilesCount || 0)
        readonly property var comps: up.components ? up.components : []

        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            Txt { Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideRight; text: Theme.tr("updates_card"); font.pixelSize: 16; font.weight: Font.DemiBold }
            Chip {
                visible: updatesCard.restartNeeded || updatesCard.hasUpdate || !!(updatesCard.up.checked === true)
                kind: updatesCard.restartNeeded ? "ok" : (updatesCard.hasUpdate ? "setup" : "ok")
                icon: updatesCard.restartNeeded ? "check" : (updatesCard.hasUpdate ? "zap" : "check")
                text: updatesCard.restartNeeded
                      ? Theme.tr("updater_restart_chip")
                      : (updatesCard.hasUpdate
                         ? Theme.tr("updater_available_chip").replace("{ver}", String(updatesCard.up.latest || ""))
                         : Theme.tr("updater_up_to_date"))
            }
        }
        Txt {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: Theme.muted
            font.pixelSize: 13
            text: Theme.tr("updates_desc")
        }

        // App update buttons
        Flow {
            Layout.fillWidth: true
            spacing: 8
            Btn {
                enabled: !updatesCard.isBusy
                implicitHeight: 34
                text: updatesCard.up.checking === true ? Theme.tr("updater_checking") : Theme.tr("updater_check_btn")
                onClicked: backend.checkUpdates()
            }
            Btn {
                visible: updatesCard.hasUpdate && !!(updatesCard.up.canAutoInstall === true)
                enabled: !updatesCard.isBusy
                primary: true
                implicitHeight: 34
                text: updatesCard.up.installing === true
                      ? Theme.tr("updater_installing")
                      : Theme.tr("updater_update_btn").replace("{ver}", String(updatesCard.up.latest || ""))
                onClicked: backend.installAppUpdate()
            }
            Btn {
                visible: updatesCard.hasUpdate
                implicitHeight: 34
                text: Theme.tr("updater_release_notes_btn")
                onClicked: backend.openReleasePage()
            }
        }

        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }

        // Passwordless peripheral JSON profile sync
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            ColumnLayout {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                spacing: 2
                Txt { Layout.fillWidth: true; elide: Text.ElideRight; text: Theme.tr("updater_profiles_title"); font.pixelSize: 14; font.weight: Font.Medium }
                Txt {
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    color: Theme.muted
                    font.pixelSize: 12
                    text: Theme.tr("updater_profiles_sub").replace("{n}", String(updatesCard.profilesCount))
                }
            }
            Btn {
                enabled: !updatesCard.isBusy
                implicitHeight: 34
                text: updatesCard.up.syncingProfiles === true ? Theme.tr("updater_profiles_syncing") : Theme.tr("updater_profiles_btn")
                onClicked: backend.syncPeripheralProfiles()
            }
        }

        Rectangle { Layout.fillWidth: true; height: 1; color: Theme.border }

        // Optional / system components
        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            Txt { Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideRight; text: Theme.tr("updater_components_title"); font.pixelSize: 14; font.weight: Font.Medium }
            Btn {
                visible: updatesCard.missingCount > 0
                enabled: !updatesCard.isBusy
                primary: true
                implicitHeight: 32
                text: Theme.tr("updater_install_all_btn").replace("{n}", String(updatesCard.missingCount))
                onClicked: backend.installComponent("all")
            }
        }

        GridLayout {
            Layout.fillWidth: true
            columns: settingsPage.width >= 680 ? 2 : 1
            columnSpacing: 10
            rowSpacing: 10
            Repeater {
                model: updatesCard.comps
                delegate: Rectangle {
                    id: compTile
                    required property var modelData
                    readonly property bool isInstalled: !!(modelData && modelData.installed === true)
                    readonly property bool canInst: !!(modelData && modelData.canInstall === true)
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    Layout.minimumWidth: 0
                    implicitHeight: compRow.implicitHeight + 20
                    radius: 11
                    color: Theme.cardInner
                    border.width: 1
                    border.color: isInstalled ? Qt.rgba(0.298, 0.765, 0.541, 0.28) : Theme.border2

                    RowLayout {
                        id: compRow
                        anchors.fill: parent
                        anchors.margins: 10
                        spacing: 10
                        ColumnLayout {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            spacing: 2
                            Txt { Layout.fillWidth: true; elide: Text.ElideRight; text: String(compTile.modelData.name || ""); font.pixelSize: 13; font.weight: Font.Medium }
                            Txt { Layout.fillWidth: true; wrapMode: Text.WordWrap; text: String(compTile.modelData.desc || ""); color: Theme.muted; font.pixelSize: 11 }
                        }
                        Chip {
                            visible: compTile.isInstalled || !compTile.canInst
                            kind: compTile.isInstalled ? "ok" : "no"
                            text: compTile.isInstalled ? Theme.tr("updater_installed_chip") : Theme.tr("updater_missing_chip")
                        }
                        Btn {
                            visible: !compTile.isInstalled && compTile.canInst
                            enabled: !updatesCard.isBusy
                            implicitHeight: 30
                            text: Theme.tr("install")
                            tip: String(compTile.modelData.packages || "")
                            onClicked: backend.installComponent(String(compTile.modelData.id || ""))
                        }
                    }
                }
            }
        }
    }

    // About card
    Card {
        Layout.fillWidth: true
        RowLayout {
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            spacing: 14
            Rectangle {
                implicitWidth: 44
                implicitHeight: 44
                radius: 12
                color: "#1B2A3A"
                Icon { anchors.centerIn: parent; name: "gauge"; size: 22; color: Theme.accent }
            }
            ColumnLayout {
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                spacing: 2
                Txt { Layout.fillWidth: true; elide: Text.ElideRight; text: "DOCKIT " + backend.version + " (" + Theme.tr("beta_tag") + ")"; font.pixelSize: 16; font.weight: Font.DemiBold }
                Txt { Layout.fillWidth: true; elide: Text.ElideRight; text: "GPL-3.0-or-later · github.com/aktirf/dockit-panel"; color: Theme.muted; font.pixelSize: 12 }
            }
        }
        Txt {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: Theme.muted
            font.pixelSize: 12
            text: Theme.tr("about_desc")
        }
        Flow {
            Layout.fillWidth: true
            spacing: 8
            Btn {
                text: Theme.tr("welcome_recheck_btn")
                implicitHeight: 34
                tip: Theme.tr("welcome_recheck_tip")
                onClicked: backend.openWelcome()
            }
            Btn {
                text: Theme.tr("copy_report")
                implicitHeight: 34
                onClicked: backend.copyReport()
            }
            Btn {
                text: Theme.tr("report_github_btn")
                implicitHeight: 34
                tip: Theme.tr("report_github_tip")
                onClicked: backend.openIssue("device")
            }
        }
    }
}
