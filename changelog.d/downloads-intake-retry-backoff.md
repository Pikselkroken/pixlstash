- Fixed: a model in the Downloads folder that could not be moved into the
  default folder was tried again every 17 seconds for as long as the cause
  lasted, and a copy across drives that kept failing copied the whole file and
  logged an error each time. Each try now waits twice as long as the one
  before, up to an hour.
