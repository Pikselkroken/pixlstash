- Fixed: the desktop app starts on a computer where a Python path is set for
  other programs. Those packages could be loaded instead of the app's own.
- Fixed: the message after a failed start of the desktop app includes the last
  lines of the server, so the reason is no longer cut off.
- Fixed: on Linux the desktop app's window no longer waits up to two seconds for
  a desktop that is slow to say whether it has a tray.
