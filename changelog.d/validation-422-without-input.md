- Fixed: when the server refuses a request because a field is missing or has
  the wrong form, its answer no longer repeats the values that were sent, such
  as a password. Each error now gives only its type, the field and the message.
