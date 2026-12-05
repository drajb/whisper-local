# GPU Acceleration Setup

GPU acceleration lets you run bigger Whisper models with faster transcription. On CPU, `tiny` and `base` models work well. With a GPU, you can comfortably run `medium`, `large`, and `large-v3-turbo` for significantly better accuracy.

## Automatic Setup (Recommended)

On first launch, Whisper Local detects your GPU and offers to install the required runtime libraries automatically:

```
🖥️ System check...
   ✓ Detected NVIDIA GeForce RTX 4070
   ✗ NVIDIA CUDA runtime not found

  ┌─────────────────────────────────────────────────────────┐
  │ GPU acceleration available                              │
  │ Use NVIDIA GeForce RTX 4070 for fast transcription?     │
  │                                                         │
  │ [1] Setup GPU, install CUDA                             │
  │     1.2 GB download, 1.8 GB disk space                  │
  │                                                         │
  │ [2] Skip for now                                        │
  │     Use CPU transcription for this session              │
  │                                                         │
  │ [3] Use CPU only                                        │
  │     Don't ask again                                     │
  └─────────────────────────────────────────────────────────┘

  Press a number to choose:
```

# Manual Setup

If you prefer to install GPU dependencies yourself, have an [AMD RDNA 1 GPU](#amd--rdna-1-rocm-62), or need to troubleshoot, follow the instructions below.

To enable GPU mode, set these in your [user settings](../README.md#️-configuration):
```yaml
whisper:
  device: cuda
  compute_type: float16
```
Note: `cuda` applies to both [NVIDIA](#nvidia-cuda) and [AMD](#amd--rdna-2-rocm) GPUs.
[Intel GPUs](#intel-openvino) use the `openvino` backend with `device: gpu` instead.

## NVIDIA (CUDA)

**Requirements:** NVIDIA GPU with CUDA support (GTX 900 series or newer)

### Option A: pip packages (simplest)

```
pip install nvidia-cuda-runtime-cu12 nvidia-cublas-cu12 nvidia-cudnn-cu12
```

Install them into the same Python environment Whisper Local runs in. Whisper Local finds them in `site-packages\nvidia\*\bin` on its own, so there's no need to copy DLLs anywhere. Run `whisper-local --doctor` to confirm: the **CUDA libraries** line should read `[OK]`.

### Option B: CUDA Toolkit installer

Install CUDA Toolkit 12 (CUDA 13 is not yet supported by faster-whisper):
```
winget install Nvidia.CUDA --version 12.9
```
Or download from [nvidia.com/cuda-downloads](https://developer.nvidia.com/cuda-downloads)

Then verify with `nvidia-smi`, set `device: cuda` and `compute_type: float16`, and restart Whisper Local.

## AMD — RDNA 2+ (ROCm)

**Requirements:** AMD GPU with RDNA 2 or newer (RX 6000, 7000, 9000 series)

First, install the ROCm prerequisites using **one** of these two methods:

#### Method A: HIP SDK 7.1 installer

1. Install [HIP SDK 7.1](https://www.amd.com/en/developer/resources/rocm-hub/hip-sdk.html)
2. **DLL fix required:** HIP 7.1 renamed `hipblas.dll` to `libhipblas.dll`, which CTranslate2 doesn't recognize. Go to the ROCm bin folder (e.g. `C:\Program Files\AMD\ROCm\7.1\bin`), find `libhipblas.dll`, and copy it as `hipblas.dll` in the same folder.

#### Method B: ROCm SDK via pip (HIP 7.2)

**Prerequisite:** [AMD Adrenalin 26.1.1](https://www.amd.com/en/resources/support-articles/release-notes/RN-RAD-WIN-26-1-1.html) graphics driver or newer

```powershell
pip install --no-cache-dir `
    https://repo.radeon.com/rocm/windows/rocm-rel-7.2/rocm_sdk_core-7.2.0.dev0-py3-none-win_amd64.whl `
    https://repo.radeon.com/rocm/windows/rocm-rel-7.2/rocm_sdk_libraries_custom-7.2.0.dev0-py3-none-win_amd64.whl `
    https://repo.radeon.com/rocm/windows/rocm-rel-7.2/rocm-7.2.0.dev0.tar.gz
```

Then install the ROCm CTranslate2 wheel:

### Portable exe

1. Build a release exe locally (see [`pyapp-build/CLAUDE.md`](../pyapp-build/CLAUDE.md))
2. Run `whisper-local.exe`
3. Set `device: cuda` and `compute_type: float16`

### pip

1. Install the ROCm CTranslate2 wheel matching your Python version from [ctranslate2-rocm-wheels](https://github.com/PinW/ctranslate2-rocm-wheels/releases/tag/v4.7.1-rocm72):
   ```
   pip install ctranslate2-4.7.1-cp313-cp313-win_amd64.whl --force-reinstall --no-deps
   ```
2. Set `device: cuda` and `compute_type: float16`
3. Restart Whisper Local

### pipx

1. Install the ROCm CTranslate2 wheel into the pipx venv from [ctranslate2-rocm-wheels](https://github.com/PinW/ctranslate2-rocm-wheels/releases/tag/v4.7.1-rocm72):
   ```
   pipx runpip whisper-local install ctranslate2-4.7.1-cp313-cp313-win_amd64.whl --force-reinstall --no-deps
   ```
2. Set `device: cuda` and `compute_type: float16`
3. Restart Whisper Local

## AMD — RDNA 1 (ROCm 6.2)

**Requirements:** AMD GPU with RDNA 1 architecture (RX 5000 series)

> **Note:** The portable exe AMD variant ships with RDNA 2+ support. RDNA 1 users should install via pip or pipx.

1. Follow the instructions at **[ctranslate2-rocm-rdna1](https://github.com/PinW/ctranslate2-rocm-rdna1)** to install the custom wheel and prerequisites
   - For pip: `pip install <wheel> --force-reinstall --no-deps`
   - For pipx: `pipx runpip whisper-local install <wheel> --force-reinstall --no-deps`
2. Set `device: cuda` and `compute_type: float16`
3. Restart Whisper Local

## Intel (OpenVINO)

**Requirements:** An Intel GPU — an Arc discrete/Pro card, the Arc iGPU in a Core Ultra laptop, or an Iris Xe iGPU — with a current Intel graphics driver. For Arc cards and Core Ultra processors that is the [Intel Arc Graphics driver](https://www.intel.com/content/www/us/en/download/785597/intel-arc-iris-xe-graphics-windows.html); for Iris Xe, use the graphics driver Intel lists for your processor. That's the whole stack: no CUDA, no oneAPI, no toolkits.

Intel GPUs use a dedicated OpenVINO backend instead of the CTranslate2 `cuda` path.

### pip

```
pip install "whisper-local[openvino]"
```

### pipx

```
pipx inject whisper-local openvino-genai==2026.3.0.0
```

Then set in your user settings:

```yaml
whisper:
  backend: openvino
  device: gpu
  compute_type: int8
```

and restart Whisper Local. Models download pre-converted on first use (`medium` ≈ 790 MB); the first launch also compiles the model for your GPU (one-time, ~15 s — later launches take ~2 s).

**Measured on an Arc Pro 140T** (Core Ultra 200H laptop iGPU): `medium` transcribes a 17 s recording in **~1.5 s** — 5.4x faster than `medium` on CPU with the default backend.

Notes:
- `compute_type: int8` is recommended; `float16` selects the fp16 model variant.
- The `distil-*` models have no OpenVINO variant; all standard models (`tiny` … `large-v3-turbo`, `.en` variants) work.
- Decoding is greedy on this backend (upstream limitation) — `beam_size` is ignored.
- `whisper.languages` ("languages you speak") is not supported: OpenVINO reports no per-language detection scores to choose from, so `language: auto` detects across all languages. Set `whisper.language` to pin one.
- `device: npu` and `device: auto` are accepted too; `gpu` is the tested path.
- If transcription misbehaves, set `device: cpu` (still ~3x faster than the default backend on CPU) and run `whisper-local --doctor`.
- `--export-model` / `--import-model` work with this backend for [offline machines](offline-models.md).

## CPU (no setup needed)

CPU mode works out of the box with no extra dependencies.

- Use `compute_type: int8` for the best speed (default)
- `tiny` and `base` models transcribe quickly on most machines
- `small` is usable but slower — larger models will be very slow on CPU
