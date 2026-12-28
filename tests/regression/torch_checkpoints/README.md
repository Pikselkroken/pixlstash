# PyTorch checkpoint fixtures

Files `torch.save` wrote, so the safe reader in
`pixlstash/utils/torch_checkpoint.py` is tested on the real format.

- `linear4_pinned.pth`: a `torch.nn.Linear(4, 1)` state dict written by
  `torch.save` (seed 1), so the reader is tested on a file torch itself wrote.
- `tensor_kinds.pth`: a dict of tensors of every dtype the reader handles,
  including views with offsets and strides, a 0-d tensor, an empty one and a
  parameter. `tensor_kinds_expected.npz` holds the same tensors as torch
  converts them to numpy.
- `tensor_kinds_legacy.pth`: the same tensors, written by
  `torch.save(..., _use_new_zipfile_serialization=False)`: the format of files
  saved before torch 1.6, such as facexlib's face parser.
