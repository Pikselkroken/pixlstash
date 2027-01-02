- Fixed: on Windows, a library folder written with a `\\?\` prefix, such as
  `\\?\C:\Photos`, is recognised as the library already registered at
  `C:\Photos`, instead of being added as a second library over the same folder.
