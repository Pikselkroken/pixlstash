- Fixed: switching to another library while an upload import was still running
  stopped the import half way and threw away the pictures it had not reached.
  The switch is now refused with a message that an import is still running.
