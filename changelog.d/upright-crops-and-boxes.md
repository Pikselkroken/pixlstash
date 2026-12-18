- Fixed: a face export of a photo taken with the camera on its side cut the
  faces from the wrong part of the picture.
- Fixed: a person's avatar cut from a photo taken with the camera on its side
  showed the wrong part of the picture.
- Fixed: in a review, the region marked on a photo taken with the camera on its
  side, or rotated in PixlStash, was found on the sideways picture and drawn in
  the wrong place.
- Fixed: Segment on a photo taken with the camera on its side drew its boxes in
  the wrong place.
- Fixed: for a photo taken with the camera on its side, an export's COCO box
  file gave the width and height swapped, and its Ideogram caption file put
  the boxes in the wrong place.
- Fixed: a set's cover showed a photo taken with the camera on its side
  sideways.
- Fixed: a photo taken with the camera on its side was sometimes tagged, or
  had its tag scores filled in, from the picture lying on its side.
- Fixed: Segment boxes saved earlier on a photo taken with the camera on its
  side are moved to the right place. A photo rotated in PixlStash loses its
  saved Segment boxes instead: run Segment on it again.
