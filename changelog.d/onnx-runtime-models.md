- Search and picture embeddings now run on ONNX Runtime instead of PyTorch.
  Your stored embeddings and scores stay valid: the new models give the same
  results. After the update PixlStash downloads two new models once: the
  search model (about 600 MB) and a small one for searching descriptions
  (about 90 MB). The old search model, `laion/CLIP-ViT-B-32-laion2B-s34B-b79K`,
  is no longer used and can be deleted in the Models tab.
- JoyCaption now runs on llama.cpp. It needs about 6 GB of memory, runs on the
  GPU on Apple Silicon Macs with 16 GB of RAM or more, and needs about 10 GB
  of free RAM on the CPU instead of 38 GB. It downloads a new 5.8 GB model and
  a small llama.cpp server the first time it is used (the CUDA build is about
  850 MB). Saved precision settings carry over: NF4 becomes Q4_K, the others
  Q8_0. The old model, `fancyfeast/llama-joycaption-beta-one-hf-llava`, is no
  longer used and can be deleted in the Models tab.
- Florence-2 descriptions and the Segment action now run on ONNX Runtime.
  Descriptions match the old ones, on the CPU and on an NVIDIA GPU. A detected
  box can move by a tiny amount.
  PixlStash downloads the new model the first time it is used: about 1.1 GB
  for Base or 3.3 GB for Large fine-tuned. The old models,
  `florence-community/Florence-2-base` and
  `florence-community/Florence-2-large-ft`, are no longer used and can be
  deleted in the Models tab. On a GPU it uses more memory than before: about
  1.9 GB for Base and 4.9 GB for Large fine-tuned. If your VRAM limit is lower
  than that, descriptions, Segment and text reading run on the CPU.
  The default limit is 4 GB on cards with up to 8 GB. On such a card, Large
  fine-tuned runs on the CPU, which is slower, unless you raise the limit to
  6 GB. On cards with 6 GB the setting stops at 4 GB, so Large fine-tuned
  always runs on the CPU there.
- Fixed: Segment and text reading waited forever when the model needed more
  memory than the VRAM limit allows. They now run on the CPU, as descriptions
  already did.
- The Studio's room reading, the Saturation match plugin and the freckle
  hair finder now run on ONNX Runtime. The Studio downloads new
  depth models the first time it reads a room: about 1.9 GB for Depth Pro
  and 100 MB for Depth-Anything. It also keeps a 1.9 GB converted copy of
  Depth Pro in the cache folder. Depth Pro uses up to about 7 GB of memory
  and can be several times slower on CPUs that ran it in float16 before.
  The old models, `apple/DepthPro-hf` and
  `depth-anything/Depth-Anything-V2-Small-hf`, are no longer used and can be
  deleted in the Models tab.
- The Studio's 3D figures no longer need PyTorch. The one-time install for
  them is now about 1 MB instead of about 500 MB, and each figure is posed
  in a fraction of a second. Poses can differ slightly from before, mostly
  in the hands and the standing knee.
- The PixlStash tagger now runs on ONNX Runtime and uses the model you already
  downloaded. On a GPU its tags, scores and anomaly hints are the same as
  before. On the CPU a few can differ, because it uses 8-bit math there. On a
  GPU it uses more memory per picture, so its batches can be smaller.
- On an NVIDIA GPU, the PixlStash tagger and WD14 now give their working memory
  back after each batch. Other models less often have to wait or unload for it.
- PixlStash no longer installs PyTorch. A pip install is several gigabytes
  smaller, and so is the desktop app's NVIDIA GPU download, which now holds
  ONNX Runtime with CUDA's libraries. A third-party plugin that uses PyTorch
  now has to install it itself.
- With pip, an NVIDIA GPU needs two commands after this update:
  `pip uninstall -y onnxruntime onnxruntime-gpu`, then
  `pip install "onnxruntime-gpu~=1.32.0" "nvidia-cuda-runtime~=13.0"
  "nvidia-cuda-nvrtc~=13.0" "nvidia-curand~=10.0" "nvidia-cudnn-cu13~=9.0"`.
  Run both again after each later update, because an update installs the CPU
  build of ONNX Runtime again and the models then run on the CPU. The README
  has the commands for an AMD GPU.
- With pip, an update does not remove PyTorch, Transformers and the other
  packages that PixlStash no longer uses. On Linux they take about 4 GB. The
  README has one command that removes them, under "After you update a pip
  install". Do not run it if a third-party plugin, or another program in the
  same Python environment, still needs them.
- The desktop app's old AMD (ROCm) GPU download is removed. It only held
  PyTorch, which PixlStash no longer uses, and it is deleted at start-up. On
  Linux with an AMD GPU, JoyCaption now runs on the GPU through llama.cpp
  without any download. With ROCm 7 and MIGraphX installed, Settings →
  Compute offers a new AMD GPU download of about 21 MB that moves the other
  models to the GPU too. Without it they run on the CPU.
