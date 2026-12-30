<p align="center">
  <img src="assets/lllarge-icon.png" width="92" height="92" alt="lllarge">
</p>

<h1 align="center">lllarge · iCloud Photos transfer for Windows</h1>

<p align="center">
  <strong>English</strong> · <a href="README.ru.md" lang="ru">Русский</a>
</p>

<p align="center">
  <strong>Upload folders to iCloud Photos and download originals to any drive without syncing your PC.</strong>
</p>

<p align="center">
  <a href="https://github.com/istoliarov/lllarge/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/istoliarov/lllarge?label=release&amp;color=1667c5"></a>
  <a href="https://github.com/istoliarov/lllarge/actions/workflows/ci.yml"><img alt="CI on master" src="https://github.com/istoliarov/lllarge/actions/workflows/ci.yml/badge.svg?branch=master"></a>
  <a href="https://github.com/istoliarov/lllarge/actions/workflows/ci.yml"><img alt="Test coverage" src="assets/coverage.svg"></a>
  <a href="https://github.com/istoliarov/lllarge/releases"><img alt="Windows x64" src="https://img.shields.io/badge/Windows-x64-0078d4"></a>
  <a href="pyproject.toml"><img alt="Python 3.12–3.15" src="https://img.shields.io/badge/Python-3.12%E2%80%933.15-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="LICENSE"><img alt="lllarge Attribution License" src="https://img.shields.io/badge/license-attribution-53647b"></a>
</p>

<p align="center">
  <a href="https://github.com/istoliarov/lllarge/releases/latest"><strong>Download for Windows x64</strong></a>
  &nbsp; · &nbsp; <a href="https://istoliarov.github.io/lllarge/guide/en/">User guide</a>
  &nbsp; · &nbsp; <a href="CHANGELOG.md">Changelog (in Russian)</a>
</p>

---

**lllarge** is a free Windows app for copying photos and videos in bulk between your PC and iCloud Photos. It reads files directly from an external drive and leaves your originals untouched. Deleting a file from the source folder later won’t delete the copy in iCloud.

![lllarge in demo mode showing an upload, file progress and estimated time remaining](assets/tasks-en.png)

| [Upload photos to iCloud](docs/guide/en.md#upload) | [Download originals](docs/guide/en.md#download) | [Resume a transfer](docs/guide/en.md#resume) |
| --- | --- | --- |
| Add folders from several drives. Check the total size and review potential duplicates before uploading. | Select individual photos and videos or all matching results. Save them directly to an external drive. | Pause a task or minimize the app to the system tray. The queue stays on your PC. |

> lllarge is an independent app that uses Apple’s web services. You can use it without installing iCloud for Windows. Try a few photos and videos first and keep a separate backup before transferring a large archive.

## How to upload photos to iCloud from a Windows PC

1. Open the [latest release](https://github.com/istoliarov/lllarge/releases/latest) and download `lllarge-v<version>-windows-x64.exe` under **Assets**. Install the app or run it as a portable EXE.
2. Open **Account**, sign in with your Apple ID and complete verification. To change the language, go to **Settings → Appearance → Language**.
3. Choose **New task → To iCloud → Add folder → Check**. Review how many files the app will skip, then click **Upload**.
4. Open **Tasks** to track progress. Closing the window minimizes the app to the system tray. To quit, right-click the tray icon and choose **Quit lllarge**.

## How to download iCloud photos and videos to an external drive

1. Sign in and choose **New task → To computer → Refresh**.
2. Select the files you want. To download the entire library, clear the selection and reset all filters.
3. Click **Choose folder** and pick a folder on the external drive. Click **Download** for the selected files or **Download all…** for all matching results.

### What if my C drive is almost full?

You can upload a 500 GB archive directly from an external drive without making another copy on C. You still need some free space for the app, task database and journal. [You can store app data on another drive](docs/guide/en.md#storage).

[Duplicate checks](docs/guide/en.md#upload) · [Pause and resume](docs/guide/en.md#resume) · [Troubleshooting and logs](docs/guide/en.md#help)

## How lllarge compares with other iCloud Photos tools

| App | Works without sync | Upload to iCloud Photos | Download to PC |
| --- | :---: | --- | --- |
| **lllarge** · [free](LICENSE) | **Yes** | **Folders from multiple drives with no temporary copies** | **Any folder, with resumable downloads** |
| [iCloud for Windows](https://support.apple.com/en-us/108994) | No | Via the iCloud Photos folder | [Originals on demand](https://support.apple.com/en-us/118445) |
| [iCloud.com](https://support.apple.com/en-gb/guide/icloud/mmb5dbaf376f/icloud) | Yes | Select files in a browser | [Up to 1,000 items at a time](https://support.apple.com/en-us/111762) |
| [Skykeep](https://github.com/YashwanthKamireddi/Skykeep) · GPL-3.0 | Yes | From a folder, [up to 500 MiB per file](https://github.com/YashwanthKamireddi/Skykeep/blob/8b74711434dcbac7b64447fc08799275791e4e85/crates/quince-icloud/src/photos_upload.rs#L17-L100) | An album or the entire library |
| [Skyfold](https://github.com/zoranmod/skyfold/blob/v1.6.0/README.md#L30-L39) · GPL-3.0 | No | From one watched folder | Automatically to the same folder |
| [iCloud Gallery Sync](https://github.com/Aaaa5458/icloud-gallery-sync/blob/bddbe15a74423b5a1b684fa620cafe9f42b5fe4b/src/igsync/cli.py#L59-L105) · MIT | Yes | Folders via Python | A chosen folder |
| [iCloud Desk](https://github.com/CanderFlower/icloud-desk) · MIT | Yes | [Temporary copy of the entire batch](https://github.com/CanderFlower/icloud-desk/blob/4877d60a6683222712d343f1cc41254e18dbc3fe/app/routes/photos.py#L193-L215) | Original files |
| [PhotoKeeper](https://photokeeper.app/en/) · paid | Yes | [Folders and Live Photos](https://photokeeper.app/en/guides/upload-live-photos-icloud-windows/) | Local drive, with optional scheduling |
| [CopyTrans Cloudly](https://www.copytrans.net/copytranscloudly/) · paid | Yes | Selected photos and videos | Local drive or NAS |
| [Blober](https://blober.io/kb/docs/providers/icloud) · paid | Yes | [Stream from disk](https://blober.io/transfer/local-to-icloud) | [A local folder](https://blober.io/transfer/icloud-to-local) |
| [icloudpd](https://github.com/icloud-photos-downloader/icloud_photos_downloader) · MIT | Yes | No | [One-time or scheduled downloads](https://github.com/icloud-photos-downloader/icloud_photos_downloader/blob/master/docs/mode.md) |

<details>
<summary><strong>How duplicate checks and bulk transfers work</strong></summary>

- **Duplicate checks.** lllarge compares SHA-256 hashes within the queue. By default it refreshes the iCloud catalog before planning the upload. If cloud checks are off, it uses the account’s upload history. The app warns you when it can’t rule out duplicates.
- **After an upload.** Choose **View duplicates** on the task card. To check the entire library, open **Settings → Storage → Find duplicates in iCloud**. Reviewing matches leaves the files intact. Pause any active transfer before refreshing the catalog.
- **iCloud catalog.** Open **Settings → Storage** to see the index size, refresh progress and last check times. On wider screens, you can also click the index status at the bottom left. **Refresh now** retrieves metadata only. By default, the catalog refreshes about once an hour while idle. Turning off background refresh keeps the pre-upload check enabled.
- **Live Photos.** lllarge pairs a photo and a MOV in the same folder by Apple identifier, then by file name. It uploads the video separately after iCloud confirms the photo. **Apple may show the pair as two items.** By default, the app downloads both parts with the same base name.
- **Retries.** For HTTP 421, 429 and 503, lllarge increases the delay between attempts and honors `Retry-After`. Other files can continue if a single file fails. An interrupted upload may restart that file from the beginning.
- **Investigating HTTP 503.** Open **Settings → Application → Diagnostics → View journal → iCloud session statistics**. The tables show throughput by transfer count and request interval. Search for **Request** and expand an entry to see the stage, Apple’s error code and any delay the server requested.
- **Recovery after HTTP 503.** lllarge waits, then tries one transfer. A single 503 leaves the request interval unchanged. If another refusal arrives within a minute, the interval increases up to 4 seconds. iCloud can request a longer pause.
- **Automatic speed control.** After an isolated 503 and a successful retry, **Auto** immediately restores a second transfer. As throughput recovers, the app can use a 0.75-second request interval. It tests a third transfer for one minute at a one-second interval. The comparison uses up to three minutes of confirmed transfers and accounts for recent recovery time. If throughput improves by less than 8%, the app restores the previous limit.
- **Unconfirmed uploads.** If a 503 response leaves the app without item identifiers, it can use the upload receipt’s checksum to find a possible match. It streams the original to verify it. Unresolved items get a final check at the end of the task. The journal shows the results and summarizes HTTP 503 responses by type and size.
- **Resumable downloads.** lllarge writes to `*.lllarge.part` in the destination folder and can resume when the server supports HTTP `Range`. The file gets its final name after the size check. The app skips an existing file only if both its size and SHA-256 hash match.
- **Long transfers.** By default, lllarge keeps your PC awake during transfers. You can set a shared upload and download speed limit in MiB/s in Settings. Leave the field empty to remove the limit.

</details>

<details>
<summary><strong>Application architecture</strong></summary>

```mermaid
flowchart LR
    UI["Desktop interface (127.0.0.1)"] <--> API["FastAPI + SSE"]
    API --> ENG["Transfer engine (retries, sleep prevention, resume)"]
    ENG --> DB[("SQLite WAL (tasks, files, index)")]
    ENG --> SCAN["Read-only scanner and three levels of duplicate checks"]
    ENG --> BE["CloudBackend (iCloud or mock)"]
```

</details>

## Updates and diagnostics

Go to **Settings → Application → Updates** and click **Check now**. Public releases download without a GitHub account. Once the app verifies the SHA-256 checksum, choose **Install and restart** or **Install on exit**.

If the app is waiting for iCloud to confirm a file, let the final check finish. Check your library before manually uploading the file again. The video from a Live Photo may appear separately.

To export a diagnostic report, go to **Settings → Application → Diagnostics → View journal → Export journal**. Review the JSON before sharing it. Never attach session files, the task database, passwords or personal photos.

## Development

To run from source, install Python 3.12–3.15 and [uv](https://docs.astral.sh/uv/). Demo mode uses isolated data and a simulated cloud.

```powershell
uv sync --locked --group dev --group docs --group build
uv run --no-sync lllarge --mock
```

[Contributing](CONTRIBUTING.md) · [Project documentation](docs/index.md) · [Roadmap (in Russian)](docs/grooming/roadmap.md) · [Dependency audit (in Russian)](docs/research/dependencies.md) · [Release process (in Russian)](docs/releases.md) · [Security](SECURITY.md)

## License

© 2026 Igor Stolyarov · [Original repository](https://github.com/istoliarov/lllarge)

The software is provided **as is**, without warranty. Modified versions must retain the author’s name **Igor Stolyarov** and the original repository URL **https://github.com/istoliarov/lllarge**. Include the copyright notice, repository URL and [lllarge Attribution License](LICENSE) when distributing copies. Third-party components retain their own licenses.
