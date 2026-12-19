- Fixed: a connection over a 6to4, Teredo or local-use NAT64 address counted
  as coming from the local network wherever it came from, so it was given the
  full access and plain-HTTP allowance meant for local connections only. Such
  a connection now counts as remote, unless its 6to4 address belongs to a
  machine on the local network.
