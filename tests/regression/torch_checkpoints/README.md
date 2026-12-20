# PyTorch checkpoint fixtures

Files `torch.save` wrote, so the torch-free reader in
`pixlstash/utils/torch_checkpoint.py` is tested on the real format.

- `sa_0_4_vit_b_32_linear.pth`: the ViT-B-32 aesthetic predictor PixlStash
  downloads, copied from LAION-AI/aesthetic-predictor at commit
  `814214009feff106add4bb983807704ccdd5a0db` (MIT licence). Its SHA-256 is the
  pin in `ImageEmbeddingTask.AESTHETIC_MODELS`.
- `aesthetic_reference_scores.json`: the scores `torch.nn.Linear(512, 1)` gives
  with that file for four unit embeddings drawn from the seed it names.
- `linear4_pinned.pth`, `linear4_other.pth`: `torch.nn.Linear(4, 1)` state
  dicts written by `torch.save` (seeds 1 and 2), so the reader is tested on
  files torch itself wrote.
- `tensor_kinds.pth`: a dict of tensors of every dtype the reader handles,
  including views with offsets and strides, a 0-d tensor, an empty one and a
  parameter. `tensor_kinds_expected.npz` holds the same tensors as torch
  converts them to numpy.
- `tensor_kinds_legacy.pth`: the same tensors, written by
  `torch.save(..., _use_new_zipfile_serialization=False)`: the format of files
  saved before torch 1.6, such as facexlib's face parser.
