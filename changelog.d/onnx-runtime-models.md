- Search and picture embeddings now run on ONNX Runtime instead of PyTorch.
  Your stored embeddings and scores stay valid: the new models give the same
  results. After the update PixlStash downloads the new search model once
  (about 600 MB). The old one, `laion/CLIP-ViT-B-32-laion2B-s34B-b79K`, is no
  longer used and can be deleted in the Models tab.
- JoyCaption now runs on llama.cpp. It needs about 6 GB of memory, runs on
  the GPU on Apple Silicon Macs, and needs about 10 GB of free RAM on the CPU
  instead of 38 GB. It downloads a new 5.8 GB model and a small
  llama.cpp server the first time it is used (the CUDA build is about 850 MB).
  Saved precision settings carry over: NF4 becomes Q4_K, the others Q8_0. The
  old model, `fancyfeast/llama-joycaption-beta-one-hf-llava`, is no longer
  used and can be deleted in the Models tab.
