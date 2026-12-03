- Fixed: a person a picture gained from a duplicate merge or Keep cover only
  stayed pending and never reached the face already found in it. This applies
  to new merges; a person an earlier merge left pending stays pending.
- Fixed: importing a folder as a person could rename a face that already named
  someone else in a picture the library already had. The person now goes to the
  largest face that names nobody.
