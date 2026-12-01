- Sorting by character likeness ranks the pictures once per grid load instead
  of once per page, so large views such as Unassigned fill much faster, and
  pictures with equal likeness no longer swap places between pages.
- Fixed: rating a picture no longer recomputes every smart score in the
  library unless it changes the rated pictures smart scores learn from: which
  pictures those are, or a rating among them. Undo, redo and merging
  duplicates now refresh smart scores when they do change them.
