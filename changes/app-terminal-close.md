---
app: patch
---
Closing a desktop terminal no longer waits on an idle PTY reader on macOS. POSIX shells receive SIGHUP before the terminal is released.
