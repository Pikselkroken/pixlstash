- Fixed: a setting sent through the API with a value it cannot hold, such as
  a list for the column count or a number too large to store, got a server
  error or was saved anyway. It is now refused with a message naming the
  setting.
