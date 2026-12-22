<!--
Highlights of the coming release, for the release page and the update dialog
of the WebUI. Keep next.de.md in step: same items in the same order.

- At most 10 highlights for normal users: what they can do now, not how it was
  implemented, in one or two short sentences.
- Every item ends with its pull request or issue: (#123) is one of OpenCCU,
  (OpenCCU-Base#123) one of OpenCCU-Base.
- Delete the sections "Important fixes" and "Before you update" if unused.
- For a small release without highlights, replace everything by the word: none

Example:

1. **Sort programs by drag and drop:** Branches, conditions and activities can
   be moved with the mouse. (OpenCCU-Base#397)

Check: python3 scripts/release-notes.py check
The text stays here after the release until the one of the next release replaces
it. A release build refuses the text of the previous release.
-->

## ⭐ Highlights

1. **Sort programs by drag and drop:** Branches, conditions and activities can be moved with the mouse and annotated with notes. The program list shows when a program was last saved. ([#397](https://github.com/OpenCCU/OpenCCU-Base/pull/397))
2. **More flexible time module:** Time ranges such as "from 15 minutes before sunrise, but not before 06:30" can be set directly, optionally with a random offset, e.g. to simulate presence. ([#468](https://github.com/OpenCCU/OpenCCU-Base/pull/468))
3. **Trigger programs on "any value":** A program can react to every new temperature or window handle position without a separate condition for each value. ([#442](https://github.com/OpenCCU/OpenCCU-Base/pull/442))
4. **Fewer add-ons needed:** Almost 90 homebrew device types (HB-…) and the printing of programs, direct links and device parameters are now built in. ([#414](https://github.com/OpenCCU/OpenCCU-Base/pull/414))
5. **More reliable status display:** An hourglass marks channels that have not reported a status since the start. For system variables, "Last modified" now shows when the value actually changed. ([#498](https://github.com/OpenCCU/OpenCCU-Base/pull/498))
6. **More convenient WebUI:** Column titles and filters stay visible while scrolling, many dialogs can be resized and favorites can be sorted by dragging. ([#525](https://github.com/OpenCCU/OpenCCU-Base/pull/525))
7. **Better script editor:** It marks syntax errors in the line, warns about characters that cannot be stored while you type and stays responsive even with long scripts. ([#459](https://github.com/OpenCCU/OpenCCU-Base/pull/459))
8. **Smoother WebUI start:** The login page, the start and the main menu load their data in parallel instead of blocking the browser with one request after another. ([#487](https://github.com/OpenCCU/OpenCCU-Base/pull/487))
9. **Better support for HmIP devices:** Water stop valves can be opened and closed directly in the WebUI, display texts may contain umlauts, and blanks in a pasted KEY or SGTIN no longer make teaching-in fail. ([#405](https://github.com/OpenCCU/OpenCCU-Base/pull/405))
10. **Self-healing connections:** The logic engine and LAN gateways reconnect on their own after disturbances, so devices no longer stay unreachable until a restart. ([#520](https://github.com/OpenCCU/OpenCCU-Base/pull/520))

### 🛠️ Important fixes

- Programs with a key press as condition are triggered by every key press again, including existing programs. ([#4775](https://github.com/OpenCCU/OpenCCU/issues/4775))
- A memory leak in ReGaHss caused by script requests, e.g. from ioBroker or Home Assistant, is fixed. ([#4899](https://github.com/OpenCCU/OpenCCU/issues/4899))
- Uploads via the Home Assistant sidebar (backup, additional software, firmware) work again. ([#506](https://github.com/OpenCCU/OpenCCU-Base/pull/506))

### ⚠️ Before you update

- The add-ons JP-HB-Devices, Programmedrucken, HB-TM-Devices and HB-TM-JP-Reduced are removed automatically, as the firmware replaces them. ([#4931](https://github.com/OpenCCU/OpenCCU/pull/4931)) **Exception:** HB-UNI-Sensor2 to 6, HB-UNI-Sensor-Heizung and HB-UNI-Sensor-Blitz are no longer supported. ([#4944](https://github.com/OpenCCU/OpenCCU/pull/4944))
- "Status and control > Programs" now lists the programs marked as "visible". Only those marked as "operable" can be started there. ([#469](https://github.com/OpenCCU/OpenCCU-Base/pull/469))
