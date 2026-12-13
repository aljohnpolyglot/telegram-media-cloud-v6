---
name: telegram-aljohn-drive
description: Use the user's local Telegram Media Cloud v6 credentials and session to send an explicitly requested final file to the Aljohn Drive chat.
---

# Aljohn Drive delivery

Use only when the user requests a Telegram delivery. Find the Media Cloud v6 bridge on the current computer by locating its `README.txt` and `app.py`; paths are machine-specific. Read those files before sending. Its Python environment is `.venv\Scripts\python.exe`.

Credentials and the authorized Telethon user session are kept under `D:\TelegramMediaCloud\.env` and `D:\TelegramMediaCloud\telegram_user.session` (or the bridge's documented fallback when D: is unavailable). Read values in process only. Never print or commit credentials. Transfer the `.env` file only when the user explicitly requests it and the destination is verified private; never transfer session bytes or authorization codes.

Before sending, finish and validate the final artifact. Resolve the intended `Aljohn Drive` dialog from its title and recent document history; do not trust the bridge's saved target or hard-code a peer ID. If multiple dialogs match and the intended one is unclear, ask the user. Send the artifact as a Telegram document with its original filename. Verify the resulting message ID, chat title, filename, and size through Telegram before reporting success. Do not copy an EPUB into the auto-watched Spool unless intentionally using its full queue and cleanup workflow; the bridge may delete a verified Spool copy. Keep the original project artifact intact.
