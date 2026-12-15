# PyInstaller spec for the Core sidecar (onedir; implementation spec §13.6, R2-5 spike).
# Build: pyinstaller --noconfirm --clean packaging/syllva-core.spec  ->  dist/syllva-core/
import argparse

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

parser = argparse.ArgumentParser()
parser.add_argument("--with-transcription", action="store_true")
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
if options.with_transcription:
    hidden += ["av", "ctranslate2", "faster_whisper", "numpy", "onnxruntime", "tokenizers"]
    datas += collect_data_files("faster_whisper", includes=["assets/*.onnx"])
    datas += copy_metadata("faster-whisper")
else:
    excludes += ["numpy", "av", "ctranslate2", "faster_whisper", "onnxruntime", "tokenizers"]

a = Analysis(
    ["core_entry.py"],
    pathex=[],
    hiddenimports=hidden,
    datas=datas,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="syllva-core", console=True, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="syllva-core", upx=False)
