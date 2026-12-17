- Fixed: a picture on an unplugged drive whose orientation PixlStash had not
  read yet was recorded as upright. Once the drive was back, its full view
  could show it turned the wrong way, and undoing a rotate could turn it
  wrongly. The picture now waits until its drive returns and is read then.
