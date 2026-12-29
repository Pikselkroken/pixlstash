- Fixed: upgrading from version 1.9 or older left Segment boxes in the wrong
  place on photos that carry a rotation. PixlStash now turns the boxes when it
  first reads the rotation. If you have already upgraded, run Segment again on
  those photos. Photos you segmented with 2.1.0 or 2.1.1 before their rotation
  was read can have their boxes turned twice. Run Segment again on those too.
