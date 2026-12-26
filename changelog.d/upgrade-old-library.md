- Fixed: a library from version 1.5.3 or older could not be opened after an
  upgrade when pictures from a protected reference folder had been deleted for
  good. It now opens, and the rest of the library stays as it was. Such a
  library that had already been through version 1.6 or 1.7 could be refused on
  some starts and open on others. It now opens every time.
