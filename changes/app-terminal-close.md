---
app: patch
---
Closing a terminal in the app ends its shell and the commands running in it at once, the way closing a terminal window does. On macOS the close no longer hangs, and stopping the session host with a terminal open no longer leaves the host process behind; on Linux it no longer takes two seconds.
