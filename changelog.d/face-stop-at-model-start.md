- Fixed: stopping face detection while its models were loading (on a server
  stop, a restore, or another job taking the GPU) could wait up to a minute for
  a detection pass whose result was then thrown away.
