# PyInstaller spec for the Core sidecar (onedir; implementation spec §13.6, R2-5 spike).
# Build: pyinstaller --noconfirm --clean packaging/syllva-core.spec  ->  dist/syllva-core/
import argparse
import os
import platform

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

parser = argparse.ArgumentParser()
variant = parser.add_mutually_exclusive_group()
variant.add_argument("--with-transcription", action="store_true")
variant.add_argument("--with-mlx-transcription", action="store_true")
options = parser.parse_args()

hidden = (
    collect_submodules("uvicorn")          # loops/protocols are imported by name at run time
    + collect_submodules("keyring.backends")
    + collect_submodules("syllva.core")
    + collect_submodules("syllva.ui")
    + collect_submodules("syllva.state.v2")
    + collect_submodules("syllva.intake.v2")
)
datas = collect_data_files("syllva", includes=["**/*.sql", "ui/static/*"])

excludes = ["tkinter", "gi", "PyQt5", "PySide6", "matplotlib", "PIL", "mcp",
            "syllva.mcp", "syllva.adapters.github", "pytest"]
binaries = []
if options.with_mlx_transcription:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise SystemExit("the opt-in MLX Core requires an Apple Silicon build host")
    from importlib.metadata import distribution
    from syllva.stt_mlx import BUNDLE_MARKER, PINS, runtime_supported
    if not runtime_supported():
        raise SystemExit("pinned MLX runtime or compatible macOS wheels unavailable")
    hidden += ["av", "mlx.core", "mlx._reprlib_fix", "mlx.__array_api_info", "mlx.nn", "mlx_audio.stt.models.whisper.whisper",
               "transformers.models.whisper.tokenization_whisper", "tokenizers", "numpy"]
    # Preserve wheel layout: libmlx loads Metal shaders relative to its dylib.
    for name in ("libmlx.dylib", "libjaccl.dylib", "mlx.metallib"):
        source = distribution("mlx-metal").locate_file("mlx/lib/" + name)
        (datas if name.endswith(".metallib") else binaries).append((str(source), "mlx/lib"))
    # The registry scans filesystem package directories and parses the local
    # MODEL_REMAPPING source. PyInstaller's PYZ alone provides neither.
    for relative in ("mlx_audio/stt/utils.py", "mlx_audio/stt/models/whisper/__init__.py"):
        datas.append((str(distribution("mlx-audio").locate_file(relative)), os.path.dirname(relative)))
    datas.append((os.path.join(SPECPATH, BUNDLE_MARKER), "."))
    for package in PINS:
        datas += copy_metadata(package)
    excludes += ["torch", "torchaudio", "torchvision", "tensorflow", "jax", "ctranslate2", "faster_whisper",
                 "onnxruntime", "mlx_lm", "mlx_vlm", "IPython"]
elif options.with_transcription:
    hidden += ["av", "ctranslate2", "faster_whisper", "numpy", "onnxruntime", "tokenizers"]
    datas += collect_data_files("faster_whisper", includes=["assets/*.onnx"])
    datas += copy_metadata("faster-whisper")
else:
    excludes += ["numpy", "av", "ctranslate2", "faster_whisper", "onnxruntime", "tokenizers"]

if not options.with_mlx_transcription:
    excludes += ["mlx", "mlx_audio", "transformers"]

a = Analysis(
    ["core_entry.py"],
    pathex=[],
    hiddenimports=hidden,
    binaries=binaries,
    datas=datas,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="syllva-core", console=True, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="syllva-core", upx=False)
