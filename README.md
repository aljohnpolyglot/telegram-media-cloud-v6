# Telegram Media Cloud v6

Windows app for staging media, optionally compressing oversized videos, uploading to Telegram, verifying uploads, and cleaning up only after verification. See [README.txt](README.txt) for setup and safety behavior.

This repository also includes the Codex delivery skill at [`skills/telegram-aljohn-drive/SKILL.md`](skills/telegram-aljohn-drive/SKILL.md).

`.env.example` contains blank placeholders. Keep Telegram credentials, phone numbers, login codes, sessions, runtime databases, queues, and the Python virtual environment out of Git. Transfer credentials only when the user explicitly requests it and the recipient is verified; never transfer session files or login codes. Machine-specific Telegram routing details are also kept out of this public repository.
