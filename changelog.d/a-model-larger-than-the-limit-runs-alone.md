- Fixed: JoyCaption now runs at the default VRAM limit on graphics cards with
  16 GB or less, as long as about 11 GB are free. Since 2.1.0 its captions and
  tags waited for ever there, without a message.
- Fixed: JoyCaption no longer stops after the first batch on a graphics card
  with little memory to spare. The memory of the loaded model was counted a
  second time, so the next batch waited for room that never came.
