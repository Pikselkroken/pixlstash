- Fixed: JoyCaption did not stop tagging when PixlStash asked it to. Closing
  PixlStash could take a minute, restoring a snapshot could fail, and a
  training run could wait minutes for the GPU. The tagging now stops after the
  pictures it is working on. Their tags are saved, and the rest are tagged later.
