- Fixed: a photo whose camera saved no time zone could be dated an hour off.
  The hour depended on whether daylight saving time was in force on the day
  you imported it. It now uses the offset in force on the day it was taken.
