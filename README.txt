MEDIA -> TELEGRAM CLOUD BRIDGE v6
================================

WHAT V6 IS
----------
A local Windows website launched by a BAT file. It treats D:\TelegramMediaCloud\Spool as a media blackhole:

  iPhone / USB / PC / drag-drop
           -> SAFE D: STAGING
           -> optional duration-aware video compression
           -> Telegram upload worker(s)
           -> Telegram verifier
           -> Sweeper local cleanup

The pipeline stages are independent, so ingest can keep freeing the iPhone while a video is compressing and other files are uploading/verifying.

START
-----
1. Extract this ZIP to a normal Windows folder.
2. Double-click iPhone_Telegram_Media.bat.
3. Keep the BAT window open while the local site is running.
4. The launcher creates D:\TelegramMediaCloud plus Spool, Cache, Work, .env and .gitignore automatically when D: exists.
5. The website binds only to 127.0.0.1 and uses a random authorization token each launch.

UPGRADING FROM v5
-----------------
Close v5 and extract v6 over the same app folder. Keep the existing data folder.
v6 migrates old config.json Telegram API credentials into D:\TelegramMediaCloud\.env and copies the old Telethon session into the stable D: cloud home when needed.
See UPGRADE_FROM_V5.txt.

BLACKHOLE AUTO-WATCHER
----------------------
The parser/watcher agent recursively scans every finished, nonempty regular file in the configured Spool every X seconds (default 5). Unknown extensions are sent as exact Telegram documents; .crdownload, .part, .partial, .tmp and .download files wait until renamed:

  D:\TelegramMediaCloud\Spool\anything\any\depth\video.mov
      -> detected automatically
      -> queued directly (no D: -> D: duplicate copy)
      -> upload/compress pipeline

The watcher samples size/mtime before admitting media so an Explorer copy that is still growing is left alone until a later pass.
A persistent spool ledger prevents already-clouded retained files from being re-added.

Settings:
- Auto-detect new Spool items: ON/OFF
- Scan every: 2..3600 seconds
- Auto-start Telegram when new media appears: ON/OFF

You can still press "Scan + drain now" for an immediate manual pass.

OVERSIZE VIDEO COMPRESSION
--------------------------
Telegram file cap selector:
- 2 GB standard
- 4 GB Premium

When "Auto-compress videos that exceed Telegram's file cap" is OFF:
- any file above the selected cap is marked Oversize / skipped
- it remains safely on disk
- it is NOT deleted

When it is ON:
- oversized videos go to the Compressor agent
- ffmpeg probes the real VIDEO DURATION first
- v6 calculates a target bitrate from duration and the Telegram byte cap
- output is H.264/AAC MP4 with faststart
- the target has safety headroom below the cap
- if the first encode is still too large, v6 makes one more conservative retry
- the original staged file remains untouched until the compressed upload is verified
- the compressed derivative is temporary and is removed after verification

This is intentionally duration-aware rather than a naive "shrink original by X percent" pass.

PARALLEL AGENTS / PERFORMANCE
-----------------------------
The v6 queue is compartmentalized:

Agent 0  Parser / Spool watcher
Agent 1  iPhone / removable-source ingest
Agent 2  oversized-video compressor
Agent 3  Telegram uploader worker pool
Agent 4  Telegram verifier
Agent 5  Sweeper / local deleter

These can overlap. Example: the iPhone ingest agent can copy/delete the next source item while Telegram worker #1 uploads a photo album, worker #2 uploads a video, and the verifier checks a completed message.

Parallel Telegram uploads default to 3 and are configurable from 1 to 4. Multiple workers improve queue throughput when Telegram and the connection allow it; one large file still uses one worker.
Default is 1 because it is the safest for rate limits and slower connections. Increase it only if your network/PC handles it well. Telegram can still throttle the account; v6 treats errors as retryable queue errors rather than deleting local media.

LARGE-FIRST PRIORITY
--------------------
Enable "Prioritize large files first" to prefer the biggest queued media during ingest/compression/upload scheduling.
This is useful when the goal is to free large chunks of iPhone/D: space quickly.

PHOTO ALBUM BATCHING
--------------------
In Telegram Media mode, photos can be grouped into albums/media-groups.
Choose 1..10:
- 1 = send photos individually
- 2..10 = group up to that many photos per Telegram media send

Videos/audio are not mixed into those photo batches.

SWEEPER / AUTO DELETE AGENT
---------------------------
Sweeper ON (recommended blackhole mode):
- Telegram upload finishes
- verifier re-reads the Telegram message
- only after successful verification, Sweeper removes the safe local spool copy
- empty Spool subfolders are pruned

Sweeper OFF:
- item is still marked cloud verified
- local staged/spool original is kept
- the persistent ledger prevents the watcher from uploading it again

"Sweep verified files now" can later delete retained verified files.
The manual sweeper refuses to delete paths outside the configured Spool root.

IMPORTANT: compressed derivatives under Work are temporary and are always disposable after Telegram verification even when Sweeper is OFF. The staged/original spool copy is the one controlled by the Sweeper toggle.

.env / TELEGRAM CREDENTIALS
---------------------------
v6 creates:

  D:\TelegramMediaCloud\.env
  D:\TelegramMediaCloud\.gitignore

.env contains placeholders:

  TELEGRAM_API_ID=
  TELEGRAM_API_HASH=
  TELEGRAM_PHONE=

You can press "Open .env in Notepad" in Settings and fill these once, or use the one-time credential fields in the website. The website writes API ID/hash into .env instead of config.json.

The stable Telethon login session is also kept at:

  D:\TelegramMediaCloud\telegram_user.session

So extracting a new app version does not normally require entering API ID/hash again, and usually does not require a Telegram code again unless Telegram invalidates the session.

The .gitignore beside the cloud home ignores:
- .env
- *.session
- *.session-journal
- Cache/
- Spool/
- Work/

Do not share .env or telegram_user.session.

TELEGRAM LOGIN
--------------
If .env already has API ID/hash:
1. Open Settings.
2. Enter your phone number (or let TELEGRAM_PHONE prefill it).
3. Send login code.
4. Enter the code and 2FA password if required.
5. Choose Aljohn Drive or paste its invite link.

Telegram Desktop may be closed. This app uses your Telegram user session directly through Telethon.

TELEGRAM SEND MODES
-------------------
Media
- closest to clicking Telegram + -> Media
- gallery photo behavior
- native/streaming video behavior where supported
- photos may be recompressed by Telegram
- photo album grouping applies here

Smart
- video/audio sent as native media
- photos sent as original file bytes

Original File
- document/file behavior for everything

IPHONE / REMOVABLE SOURCE SAFETY
--------------------------------
For Move operations:

  source
    -> copy ONE file to D:\TelegramMediaCloud\Spool
    -> verify byte size + SHA-256
    -> delete source original
    -> SAFE ON D:
    -> remaining cloud pipeline runs without needing the iPhone/USB

So once the queue says Safe on D:, that item's cloud transfer no longer depends on the removable device.

The first destructive iPhone test should still use one disposable photo/video because Windows' Apple/WPD Delete behavior can vary by driver/iOS version. If source deletion fails, the verified D: copy remains and the queue shows an error.

IPHONE CACHE / BIG FILES
------------------------
The v4+ persistent cache is still present:

  D:\TelegramMediaCloud\Cache

"Scan whole iPhone" builds a metadata index once. After that, normal folder navigation, global search, Big files, Big folders and folder byte totals are served mainly from SQLite/cache instead of repeatedly fighting WPD.

Folders can be checkbox-selected and recursively queued. Overlapping folder selections are deduplicated.

PREVIEWS
--------
Photos/videos use cached thumbnails when available.
For iPhone videos, the app first tries Windows' device-provided thumbnail. If needed, Preview can stage a temporary copy and use ffmpeg to extract the first frame.
Once media is staged on D:, preview generation no longer depends on the phone.

DRAG AND DROP / PC FILES
------------------------
Drag files/folders into the website:
- copy into Spool
- keep original source (browser security does not expose a trustworthy source path for deletion)

Native Add files / Add folder:
- stage to D:
- keep originals

Move from USB / drive:
- native Windows picker
- stage + verify to D:
- delete selected source after successful stage verification

RECOVERY
--------
The queue is SQLite-backed. After a crash/restart:
- interrupted ingest returns to queued/staged safely
- interrupted compression discards an incomplete derivative and retries from the staged original
- uploaded rows resume at verifier/cleanup when message IDs exist
- Telegram marker captions are used for dedupe/recovery
- retained blackhole files use the persistent spool ledger

FILES / LOCATIONS
-----------------
Default on a PC with D:

  D:\TelegramMediaCloud\
      .env
      .gitignore
      telegram_user.session
      Spool\
      Cache\
      Work\

If D: does not exist, the app falls back to a local data\TelegramMediaCloud directory under the application.
