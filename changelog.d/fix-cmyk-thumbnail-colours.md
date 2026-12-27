- Fixed: a CMYK picture, such as a print file or a scan, showed neon colours
  in its thumbnail, in share copies, in exports and in some pictures sent to
  ComfyUI. PixlStash now converts it through the picture's own colour profile,
  as a browser does. Thumbnails made before the upgrade keep their old colours
  until they are made again.
