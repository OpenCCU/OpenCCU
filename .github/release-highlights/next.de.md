<!--
Highlights des kommenden Releases für den Update-Dialog der WebUI. Dieselben
Punkte in derselben Reihenfolge wie in next.en.md, Umlaute wie üblich.

- Höchstens 10 Highlights für normale Benutzer: was sie nun tun können, nicht
  wie es umgesetzt wurde, in ein bis zwei kurzen Sätzen.
- Jeder Punkt endet mit seinem Pull Request oder Issue: (#123) für OpenCCU,
  (OpenCCU-Base#123) für OpenCCU-Base. Der Dialog zeigt die Nummern nicht an.
- Nicht benötigte Abschnitte "Wichtige Korrekturen" und "Vor dem Update
  beachten" löschen.
- Bei einem kleinen Release ohne Highlights alles durch das Wort ersetzen: none

Beispiel:

1. **Programme per Drag & Drop sortieren:** Zweige, Bedingungen und Aktivitäten
   lassen sich mit der Maus verschieben. (OpenCCU-Base#397)

Prüfen: python3 scripts/release-notes.py check
-->

## ⭐ Highlights

1. **Programme per Drag & Drop sortieren:** Zweige, Bedingungen und Aktivitäten lassen sich mit der Maus verschieben und mit Notizen versehen. Die Programmliste zeigt, wann ein Programm zuletzt gespeichert wurde. ([#397](https://github.com/OpenCCU/OpenCCU-Base/pull/397))
2. **Flexibleres Zeitmodul:** Zeitbereiche wie „ab 15 Minuten vor Sonnenaufgang, aber nicht vor 06:30“ sind direkt einstellbar, auf Wunsch mit zufälligem Versatz, z. B. zur Anwesenheitssimulation. ([#468](https://github.com/OpenCCU/OpenCCU-Base/pull/468))
3. **Programme „bei jedem Wert“ auslösen:** Ein Programm kann auf jede neue Temperatur oder Fenstergriffstellung reagieren, ohne eigene Bedingung je Wert. ([#442](https://github.com/OpenCCU/OpenCCU-Base/pull/442))
4. **Weniger Addons nötig:** Fast 90 Homebrew-Gerätetypen (HB-…) und das Drucken von Programmen, Direktverknüpfungen und Geräteparametern sind fest eingebaut. ([#414](https://github.com/OpenCCU/OpenCCU-Base/pull/414))
5. **Verlässlichere Statusanzeige:** Eine Sanduhr kennzeichnet Kanäle ohne Statusmeldung seit dem Start. Bei Systemvariablen zeigt „Letzte Änderung“ nun die tatsächliche Wertänderung. ([#498](https://github.com/OpenCCU/OpenCCU-Base/pull/498))
6. **Angenehmere WebUI:** Spaltentitel und Filter bleiben beim Scrollen sichtbar, viele Dialoge sind in der Größe änderbar, Favoriten per Ziehen sortierbar. ([#525](https://github.com/OpenCCU/OpenCCU-Base/pull/525))
7. **Besserer Skripteditor:** Er markiert Syntaxfehler in der Zeile, warnt beim Tippen vor nicht speicherbaren Zeichen und bleibt auch bei langen Skripten flüssig. ([#459](https://github.com/OpenCCU/OpenCCU-Base/pull/459))
8. **Flüssigerer Start der WebUI:** Anmeldeseite, Start und Hauptmenü laden ihre Daten parallel, statt den Browser mit einer Anfrage nach der anderen zu blockieren. ([#487](https://github.com/OpenCCU/OpenCCU-Base/pull/487))
9. **Bessere Unterstützung für HmIP-Geräte:** Wasserstoppventile lassen sich direkt in der WebUI öffnen und schließen, Displaytexte dürfen Umlaute enthalten, und Leerzeichen in einem kopierten KEY oder SGTIN lassen das Anlernen nicht mehr scheitern. ([#405](https://github.com/OpenCCU/OpenCCU-Base/pull/405))
10. **Selbstheilende Verbindungen:** Die Logikschicht und LAN-Gateways verbinden sich nach Störungen von selbst neu, sodass Geräte nicht mehr bis zum Neustart unerreichbar bleiben. ([#520](https://github.com/OpenCCU/OpenCCU-Base/pull/520))

### 🛠️ Wichtige Korrekturen

- Programme mit Tastendruck als Bedingung lösen wieder bei jedem Tastendruck aus, auch bereits bestehende. ([#4775](https://github.com/OpenCCU/OpenCCU/issues/4775))
- Ein Speicherleck in ReGaHss bei Skriptabfragen, z. B. durch ioBroker oder Home Assistant, ist behoben. ([#4899](https://github.com/OpenCCU/OpenCCU/issues/4899))
- Uploads über die Home-Assistant-Seitenleiste (Backup, Zusatzsoftware, Firmware) funktionieren wieder. ([#506](https://github.com/OpenCCU/OpenCCU-Base/pull/506))

### ⚠️ Vor dem Update beachten

- Die Addons JP-HB-Devices, Programmedrucken, HB-TM-Devices und HB-TM-JP-Reduced werden automatisch entfernt, da die Firmware sie ersetzt. ([#4931](https://github.com/OpenCCU/OpenCCU/pull/4931)) **Ausnahme:** HB-UNI-Sensor2 bis 6, HB-UNI-Sensor-Heizung und HB-UNI-Sensor-Blitz werden nicht mehr unterstützt. ([#4944](https://github.com/OpenCCU/OpenCCU/pull/4944))
- „Status und Bedienung > Programme“ zeigt nun die als „sichtbar“ markierten Programme. Starten lassen sich dort nur die „bedienbaren“. ([#469](https://github.com/OpenCCU/OpenCCU-Base/pull/469))
