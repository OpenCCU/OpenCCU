# Development guide

## How to build

The fastest and recommended way to develop is using a local [Visual Studio Code](https://code.visualstudio.com/) dev environment. This repository contains a dev container setup for VS Code with all required development tools to build OpenCCU.

1. Please follow the instructions to download and install the [Remote Containers](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers) VS Code extension.
2. Open the root folder inside VS Code, and when prompted re-open the window inside the container (or, from the Command Palette, select 'Rebuild and Reopen in Container').
3. Follow one of the subsections below depending on what component you want to build

### Building OpenCCU images

1. When VS Code has opened your folder in the container (which can take some time for the first run) you will need to start a terminal (Terminal -> New Terminal).
2. Use `make` to build OpenCCU images. If you run `make` without targets, a list of available commands is printed.

### Building and testing the Home Assistant Add-on

1. When VS Code has opened your folder in the container (which can take some time for the first run) you'll need to run the task (Terminal -> Run Task) 'Start Home Assistant', which will bootstrap Supervisor and Home Assistant.
2. You'll then be able to access the normal onboarding process via the Home Assistant instance at `http://localhost:7123/`.
3. The add-on(s) found in your root folder will automatically be found in the Local Add-ons repository.
4. Install the OpenCCU add-on from the Supervisor menu.
5. Once installed, you need to start the add-on.
6. It is useful to enable “Show in sidebar” so you can open the OpenCCU WebUI (Note: you might need to wait a few seconds until it is available).

## Testing OpenCCU-Base pull requests on a running system

Most of the WebUI, the ReGa web scripts and the Tcl libraries of an OpenCCU system come from [OpenCCU-Base](https://github.com/OpenCCU/OpenCCU-Base). `scripts/apply-base-pr.sh` applies open pull requests of that repository to a running test system, so a change can be tried out without building an image. It needs a system built from a recent nightly snapshot and internet access, and is run as root on the system itself:

```sh
wget -qO /tmp/apply-base-pr.sh https://raw.githubusercontent.com/OpenCCU/OpenCCU/master/scripts/apply-base-pr.sh
sh /tmp/apply-base-pr.sh 479
```

The script downloads the OpenCCU-Base sources the system was built from (about 100 MB, stored in `/usr/local/tmp` while it runs), applies the changes of the pull requests to them, generates the affected files (`webui.js`, `style.css`, `DEVDB.tcl`, `homematic.tcl`) the way the `openccu-base` package does and installs the files which differ. It lists these files and asks for confirmation before it changes anything.

- `sh /tmp/apply-base-pr.sh -n 479` only shows what would be changed, `-d` adds the changes as a diff.
- `sh /tmp/apply-base-pr.sh 479 487` applies several pull requests together. Each run replaces the pull requests of the run before, so the system always holds exactly the pull requests of the last run.
- `sh /tmp/apply-base-pr.sh --status` shows the applied pull requests and the changed files.
- `sh /tmp/apply-base-pr.sh --revert` restores the original files. A firmware update does the same, because the saved files and the list of changes are kept in the root filesystem (`/usr/share/apply-base-pr`).
- `sh /tmp/apply-base-pr.sh -k 479` keeps the downloaded sources in `/usr/local/tmp/apply-base-pr-cache` for later runs. `--prune-cache` removes the kept sources of other OpenCCU-Base versions, e.g. after a firmware update.
- `sh /tmp/apply-base-pr.sh --help` lists the remaining options.

Limits:

- Use it on test systems only. The code of a pull request is not reviewed and runs with root permissions. None of it runs for `-n` or before the confirmation. Some files of the system (`webui.js`, `style.css`, `DEVDB.tcl`, the Homematic Tcl package) are created by scripts of OpenCCU-Base, which also load the device descriptions of the WebUI as code. If a pull request changes one of these, the script names the code and creates and compares the files it concerns only after the confirmation (right away with `-y`); a dry run lists them as not compared.
- Changes to compiled programs and to the device descriptions (`src/devicetypes/rftypes`, `src/devicetypes/hs485types`) cannot be applied. The script names them and stops; `--partial` applies the rest of such a pull request.
- A pull request which no longer applies to the sources of the system (for example because it conflicts with a change merged since) is rejected. It has to be rebased first, or the system needs a newer snapshot. Where the sources of the system differ from the ones the pull request was made for, the script compares both files and changes the lines the pull request changes, not other lines which look the same. It asks the GitHub API for the files to compare with (set `GITHUB_TOKEN` if the limit for anonymous requests is reached). Without them it applies a change where its lines are found and names the files with a warning.
- Reload the WebUI without the browser cache after a change (Ctrl+F5).

The image records the OpenCCU-Base revision it was built from in `/etc/openccu-base-version`. On a system without that file the script looks the revision up in this repository using `/VERSION`: a release is tagged with its version, a snapshot is named by the `snapshot bump [...]` commit which published it. That does not work for an image which was built elsewhere (for example by a CI run), or if several snapshots of one day were built from different OpenCCU-Base revisions; `--base <commit>` sets the revision by hand.

The path mapping and the generators of the script have to stay in line with `buildroot-external/package/openccu-base/`. `scripts/testcases/build/test_apply_base_pr.py` tests the script against a directory tree, and `make PRODUCT=<product> check` also compares the files it generates with the ones of the regular build.

## Continuous Integration

OpenCCU uses GitHub Workflows for Continuous Integration. The actions tab shows available workflows.

## Requirements

OCI packages require a secret to be uploaded `CR_PAT`. See GitHub [instructions(<https://docs.github.com/en/packages/guides/migrating-to-github-container-registry-for-docker-images#authenticating-with-the-container-registry>)] on how to create a Personal Access Token to upload to the GitHub Container Registry.

## Workflows

- **ci**: on each push, pull request or manual - builds all artefacts (dev versions)
- **release**: manually triggered - builds a draft release and attach official builds. Updates OCI and Helm latest tags.
- **snapshot**: nightly, started by an external cronjob via `workflow_dispatch` with `only_if_changes=true` (builds only if there are new commits; GitHub's own `schedule` trigger is not used because it starts hours late) - only works on official repo (dummy in fork) - uploads all snapshot versions and lists the pull requests they contain in [docs/SNAPSHOT.md](docs/SNAPSHOT.md)

## How to draft a release

The text of a release starts with up to 10 highlights for normal users, important fixes and hints for the update, followed by the collapsed list of all changes. The update dialog of the WebUI shows the same highlights in the language of the user. `scripts/release-notes.py` creates both from

- `.github/release-highlights/next.en.md` and `next.de.md`: the highlights, written by hand (the files explain how). They stay there after the release until you replace them by those of the next one,
- the merged pull requests of this repository and the changelogs of the OpenCCU-Base components: the list of all changes.

1. During the development, give issues and pull requests that might become a highlight the label `highlight` (in this repository or in OpenCCU-Base).
2. To prepare a draft release, go into the [Release Build](https://github.com/OpenCCU/OpenCCU/actions?query=workflow%3A%22Release+Build%22) action and run it with "Test workflow (dry-run)?" enabled and the upcoming release date in the "Release date override" setting. The release draft `<version>-draft` then contains the list of all changes, and the summary of the workflow run lists the issues and pull requests with the label `highlight`.
3. Write the highlights in both languages into `next.en.md` and `next.de.md` instead of those of the previous release, check them with `python3 scripts/release-notes.py check` and merge them. For a small release without highlights, both files only contain the word `none`. The real build fails right at its start if both files are unchanged since the previous release; two releases with `none` in a row only cause a warning. Do not write the highlights of the next release before the current one is published.
4. Make sure that the `config.yaml` file in the `home-assistant-addon-dev` vs. `home-assistant-addon` top-level directories have all latest development changes merged. You can use the following diff command to analyze:
   `diff -u home-assistant-addon-dev/config.yaml home-assistant-addon/config.yaml`
5. Go to [_Actions_ -> _Release Build_](https://github.com/OpenCCU/OpenCCU/actions?query=workflow%3A%22Release+Build%22)
6. Click on _Run Workflow_
7. Select the branch (Usually `master`)
8. Set the "Release date override" to the actual date (YYYYMMDD) you would like to append to the OCCU (3.XX.YY) version string.
9. Disable "Test workflow (dry-run)?" or otherwise the workflow will just be tested without actually running the time consuming build job or releasing the helm charts, docker, etc. Enable "Create the text of an existing release draft anew" if the highlights or changes are newer than the draft and you did not edit the draft by hand.
10. Click on _Run Workflow_ to start the build. The build does the following
   - creates a new release draft with the 3.XX.YY.YYYYMMDD used as name, tag and version. The text of an existing release draft of this version, also that of the `<version>-draft` of a test run, is **kept** with your edits unless it is created anew; only highlights that were still missing are added. The update dialog always shows the highlights files, not the edits of the draft.
     **NOTE**: if binaries were already uploaded to the draft release you need to delete them before re-triggering the CI or the upload will fail
   - builds all binaries and upload them to the draft release
   - uploads the container with `latest` as tag - NOTE: after this step OCI users using latest will get the update right away!
   - uploads a new release Helm chart using the `OCCU_VERSION` (3.XX.YY) as version. NOTE: after this point the Kubernetes users will get the update right away!
   - bumps all public version references in `release/LATEST-VERSION.js`, `helm/openccu/Chart.yaml`, `release/rpi-imager.json` and `home-assistant-addon/config.yaml`.
   - substitutes all SHA256 checksums in the release draft with the actual binary sha256 checksums.
11. While the draft is being built, the release readme can be updated from the GitHub WebUI (replace the placeholders `XXXXX` of the kind of the release and of the forum link). Save your edits before the job "Update checksums" starts or reload the page after it has finished: an edit page opened before and saved later overwrites the checksums, and an edit saved while the job runs can get lost. In the first case run this job again.
12. Once the build run has completed and all binaries are uploaded to the release draft the typical release archives + images should appear in the release draft assets section.
13. Verify everything and click "Publish" to finally publish the release
14. Update `openccu.de` and make sure to set the new released version in the update server on openccu.de so that every existing user will get a notification.

## Components Update Guide

This short documentation serves as a quick-guide to which and from where components should be update on a regular basis.

- Buildroot:
  <https://buildroot.org/>

- Java-AZUL:
  <https://www.azul.com/downloads/zulu-embedded/>

- CloudMatic Addon:
  <https://github.com/EasySmartHome/CloudMatic-CCUAddon>

- RaspberryPi Linux Kernel:
  <https://github.com/raspberrypi/linux/>

- RaspberryPi rpi-eeprom:
  <https://github.com/raspberrypi/rpi-eeprom/commits/master/firmware/stable>

- Intel e1000e network driver (for OVA):
  <https://sourceforge.net/projects/e1000/files/e1000e%20stable/>

- ASUS Tinkerboard Kernel Patches (Armbian):
  <https://github.com/armbian/build/tree/master/patch/kernel/rockchip-current>
  
- CodeMirror WebUI Script Editor Engine:
  <https://codemirror.net/>

- S.USV Support-Tools:
  <https://s-usv.de/downloads/>

- generic_raw_uart/HB-RF-USB/HB-RF-USB-2/HB-RF-ETH driver:
  <https://github.com/OpenCCU/piVCCU/tree/master/kernel>

- detect_radio_module tool:
  <https://github.com/OpenCCU/piVCCU/tree/master/detect_radio_module>
