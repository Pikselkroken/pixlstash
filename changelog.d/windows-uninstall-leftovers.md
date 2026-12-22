## fix/windows-uninstall-leftovers

- Uninstalling the Windows server now removes its program files. Before, the installed Python packages stayed in the program folder. If the server is still running, the uninstaller offers to stop it first. Your library is not touched.
