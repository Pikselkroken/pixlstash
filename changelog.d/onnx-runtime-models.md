- Search and picture embeddings now run on ONNX Runtime instead of PyTorch.
  Your stored embeddings and scores stay valid: the new models give the same
  results. After the update PixlStash downloads the new search model once
  (about 600 MB). The old one, `laion/CLIP-ViT-B-32-laion2B-s34B-b79K`, is no
  longer used and can be deleted in the Models tab.
