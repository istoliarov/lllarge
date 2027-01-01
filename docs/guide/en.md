---
title: Upload and download iCloud Photos on Windows
description: Upload photos and videos from a PC to iCloud Photos or download originals to an external drive with lllarge. Check for duplicates and resume paused transfers.
lang: en
permalink: /guide/en/
---

# How to transfer photos and videos between Windows and iCloud

<div lang="en-US" markdown="1">

<div class="source-links" markdown="1">

[Русский](ru.md) · [Download for Windows x64](https://github.com/istoliarov/lllarge/releases/latest) · [Home](../index.md)

</div>

Use lllarge to [upload folders to iCloud Photos](#upload) or [download originals to your PC](#download). Each task runs when you start it. Later edits and deletions in the source folder do not automatically propagate to the cloud. The app works with your Photos library. It does not manage iCloud Drive.

**For your first transfer**, try a few photos and a short video. Open the originals on another device when the transfer finishes. Keep an independent backup before transferring a large archive.

<a id="start"></a>

## Install and sign in

1. On the [latest release page](https://github.com/istoliarov/lllarge/releases/latest), expand **Assets** and download `lllarge-v<version>-windows-x64.exe`. The **Source code** archives are for developers.
2. Run the EXE. Choose **Install** to create shortcuts or **Skip installation** to run the portable copy.
3. The first launch selects Russian for a Russian system language and English otherwise. To switch to English, choose **Настройки → Оформление → Язык → English (US)**. To switch back, use **Settings → Appearance → Language**. The app saves your choice and keeps active transfers running.
4. Open **Account**. Enter your Apple ID and password. Clear **Remember me on this computer** on a shared PC. The app does not write your password to disk. When you choose to stay signed in, it saves your session for the next launch.
5. Click **Sign in**. If Apple asks for verification, approve your sign-in on a trusted device, enter the six digits and click **Verify code**. If prompted, approve web access to iCloud on your Apple device.

<a id="storage"></a>

### Can I upload from an external drive if my C drive is nearly full?

To upload from an external drive, select a folder on that drive. You do not need iCloud for Windows or space for a second copy of the entire archive on C. You still need some local space to run the app and store the task database and journal. Downloads require space on the destination drive.

App data defaults to `%LOCALAPPDATA%\lllarge`. To keep it on another drive from the first launch, open PowerShell in the EXE folder and use your downloaded file name. For example, for version 0.16.0 you can run

```powershell
.\lllarge-v0.16.0-windows-x64.exe --data-dir "D:\lllarge-data"
```

Use the same path on later launches. A different path opens a separate queue. Changing the path does not move existing tasks or settings.

<a id="upload"></a>

## How to upload photos and videos to iCloud from a Windows PC

1. Click **New task → To iCloud**. Choose **Add folder** or **Add files**. You can combine folders from several drives in a single task.
2. Click **Check**. Review how many files the app plans to upload and skip. It checks for duplicates in the selection and, when enabled, against the iCloud catalog.
3. If the catalog lacks enough information, choose **Verify by content**. This reads matching originals from iCloud and uses download bandwidth.
4. Check your available iCloud storage and click **Upload**. Leave the source drives connected and avoid renaming files while the task runs.
5. Open **Tasks** and review the results. If **View duplicates** is available, inspect the matching items. The app does not automatically delete them.

**Live Photos.** By default the app pairs a photo and its MOV file in the same folder. They may appear as two separate items in iCloud. To upload only stills, choose **Settings → Copy settings → Live Photos → Photo only** before checking the files.

<a id="smart-switch"></a>

### Import Samsung Smart Switch backups

1. In **Copy → To iCloud**, select a folder containing your backups. Wait for the Samsung Smart Switch panel. If the app does not recognize the backup, select individual media folders to avoid importing system images.
2. Choose backups, media types and folders. The camera filter keeps `DCIM/Camera`. Protected and service sections are excluded. Pre-edit versions and neighboring ordinary folders require explicit selection.
3. The app keeps Motion Photo originals intact. To also send an extracted clip, choose the separate video option. Review the extra storage before starting.
4. Open the counters to review results. Adjust dates, associate pre-edit versions or exclude files, then analyze again. Confirm the final selection to begin.
5. After verification, open **Smart Switch collections** in the gallery. Source folders and Samsung favorites are kept locally. Marking favorites in iCloud is optional and requires separate consent for existing assets. Recheck dates or pending actions without resending media.

**iCloud albums.** Enable the cloud check and album mapping. For each folder, name a new personal album, select an existing album or skip the folder. After confirmation the app adds verified assets and reads back their membership. Rechecking or retrying album actions does not resend media. iCloud may display a different date.

**Motion Photo conversion.** Choose the still and MOV option to send both parts directly without staging files. They share an identifier. Album and favorite actions apply to the still. The plan flags estimated poster times and unsupported formats that will be sent unchanged. iCloud on Windows may show two objects. History distinguishes a confirmed Live Photo, two separate assets and an unverified result.

**Export to Live Photo** also works without signing in to iCloud. Choose a destination outside the backup folders to save each pair in a subfolder of `Live Photos`. Export the selection or an individual shot from the plan. Repeating the export checks existing files and never overwrites them.

Encrypted backups are not unpacked. Keep your source backup.

<a id="gallery"></a>

## How to view photos and videos without saving a copy

1. Sign in and select **New task → To computer → Gallery**. The first visit opens **List**. The app remembers your choice after that. If the catalog is unavailable, wait for indexing or click **Refresh**.
2. Pick a month. The gallery groups items by day in UTC. Open a photo and use the arrow keys or the filmstrip to move between items. Press **Esc** to return to the gallery. If iCloud has no preview, the tile shows the file name.
3. Open a video and press **Play**. The player selects **Medium** when available. Choose **Data saver** to reduce traffic. If only **Original** is available, you can check its size before starting playback.

The gallery is read-only. Viewing media creates no transfer task or saved copy. Streaming uses bandwidth, particularly at original quality. If playback or seeking fails, try another quality or download the video from **List**.

<a id="download"></a>

## How to download iCloud Photos to a PC or an external drive

1. Click **New task → To computer → List** and choose **Refresh**.
2. Select individual items. To download all matching results, clear the selection and review the filters.
3. Click **Choose folder** and select the destination. An empty folder works well for a first test.
4. Click **Download** to save the selected files. Files in progress use the `*.lllarge.part` suffix in your destination until the size check passes. Leave partial files in place so downloads can resume where supported.

**How do I download all my iCloud photos?** Refresh the library, clear the filters and deselect individual files. Click **Download all…** and check the item count before confirming. If a filter is active, the app downloads only the matching results.

<a id="resume"></a>

## Track, pause and resume

The bar tracks the percentage of planned bytes. If you have uploaded 60 small photos and 40 large videos remain, you might have transferred just 20% of the bytes. Batches count completed files. A single file shows live progress up to 99% while waiting for confirmation.

### Why the upload can be smaller than the folder

1. Select **ⓘ** beside the file count or open **File queue → Report** during or after upload. The first row shows file sizes at scan time. The current folder size and space allocated on disk can differ.
2. Expand **Excluded from upload** and select a reason to see the files. The list separates copies, iCloud matches, upload history, excluded formats, system files and Live Photo videos omitted in still-only mode. A history match alone cannot confirm that a file is still in iCloud.
3. Compare the plan with the uploaded, pending, failed and unconfirmed totals. Both files in a Live Photo count toward the total, but the queue and verification treat them as a pair. Older tasks show only recorded data. A missing size makes the reported total a lower bound.
4. Check iCloud before resending unconfirmed files. Wait for final verification if enabled. You can inspect new copies in the report. Save CSV or JSON before removing the task. Exports include local paths, including excluded files.

### Checking the upload result

In **File queue → Errors**, select **Retry all** to return failed files to the current task without pausing. During the initial check, select **Retry after verification**. Retries take priority over new files once a transfer slot is free and any iCloud cooldown has ended. If iCloud may already have accepted a file, the app checks it without resending it. During final or manual verification, wait for the check to finish.

Leave the app open after the last transfer. With catalog checking enabled, lllarge refreshes the iCloud index and can retry a network failure once if no data was sent, the source is unchanged and the catalog rules out a match. Uncertain uploads and missing entries get another check at 5, 15 and 30 minutes after the first incomplete check. You can pause during this wait. Only one task can run at a time.

- **Completed and verified** means the uploaded items match by size and SHA-256 and no new duplicates were identified in the available data. This check can use cached hashes.
- **Completed with warnings** means there are new copies, missing confirmations or gaps in verification. Choose **View discrepancies** to see missing, different and partially verified items. **View duplicates** includes copies added by other devices since the task started. The app never deletes duplicates.
- **Completed with errors** means some files failed to upload. Choose **View errors** to see why. Fix the problem and select **Retry all**. For uncertain uploads this repeats verification. Check iCloud before choosing **Upload again…** for an individual item.

**Verify all uploads** streams available originals for uploaded items from iCloud and compares their SHA-256 hashes with the upload plan. This can use as much bandwidth as the whole upload. It saves no local copies. **Verify again** in the report refreshes the catalog without requiring a full download. Neither check resends files.

### Pausing and resuming

- **Tasks** shows the average speed, file count and time remaining. After the first estimate, the time changes at most once every 30 seconds. The last estimate remains visible while waiting.
- Green means the transfer is healthy, yellow indicates a temporary issue, and red means a stopped transfer or another issue requiring attention. Hover over the indicator for details.
- Click **Pause** and let the current operations finish. Wait for **Paused** before disconnecting a drive. Use **Resume** on the same task. An interrupted upload may restart the individual file from the beginning.
- Closing the Windows app window minimizes it to the system tray. To exit, right-click its icon and choose **Quit lllarge**. On the next launch, sign in to the same account and resume the existing task.
- Save the report first. On a completed or canceled task, select **Remove from list**, type `DELETE` in uppercase and select **OK**. Review the task name in the second prompt. After five seconds, select **OK** again or choose **Cancel**. Removing a task makes its report and retry options unavailable. All files on the computer and in iCloud stay in place.

<a id="help"></a>

## Troubleshooting

| What you see | What to do |
| --- | --- |
| No verification code | Check trusted device notifications and text messages. Once the countdown ends, choose **Request a new code**. |
| Yellow indicator, HTTP 503 or 429 | Wait for the automatic retry. The app reduces the request rate when iCloud is temporarily limiting transfers. |
| Sign-in required | Sign in again to the same account under **Account**, then open **Tasks**. |
| File sent but unconfirmed | Wait for the final check. Use **Verify again** if available. Choose **Upload again…** only after checking that the file is absent from iCloud. |
| File errors | Open **File queue → Errors**. Check drive access, permissions and available space. Fix the cause and select **Retry all**. |
| Empty task list | Check your account, the `--data-dir` path and the launch mode. Demo mode (`--mock`) has a separate database. |

**Journal.** Choose **Settings → Application → Diagnostics → View journal → Export journal**. Review the saved JSON before sharing it. For a bug report, start with the app version, transfer direction and steps to reproduce. Never post passwords, verification codes, session files, the task database or personal photos.

<a id="update"></a>

## Updates

Go to **Settings → Application → Updates** and click **Check now**. Public releases download without a GitHub account. Pause active tasks and choose **Install and restart** or **Install on exit**. The second option requires quitting from the tray. The app verifies the downloaded EXE against the SHA-256 checksum.

If GitHub is temporarily unavailable, try again later or download the EXE from [Releases](https://github.com/istoliarov/lllarge/releases). Start the app with the same data folder and resume your task.

</div>
