# Installation

[한국어](installation.ko.md) · [Operator Guide](README.md)

## Requirements

- Python 3.11+
- macOS or Windows for the checked-in desktop scheduler profiles
- Git
- External provider accounts only for the features you intend to enable

## Clone and create an environment

```bash
git clone https://github.com/Just-Simple0/Syllva.git
cd Syllva
python -m venv .venv
```

Activate it:

```bash
# macOS / Linux shell
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

Install the editable beta with the features needed for local development/operator validation:

```bash
pip install -e '.[dev,mcp,drive,notion,pdf]'
```

The `pdf` extra is required for PDF preview/text extraction paths. Optional provider adapters remain behind their respective extras.

## Initialize local state

```bash
syllva init
syllva doctor
syllva status
syllva behavior lint
```

`syllva init` creates only missing local configuration/state files. It does not provision a live Notion workspace, watch Drive, enroll credentials, or enable a scheduler.

`syllva doctor` is expected to report incomplete configuration until the provider IDs and credentials needed by your selected features are supplied.

## Repository checks

Before opening an operational PR or enabling a scheduler, run:

```bash
python -m pytest -q
python scripts/lint_behavior_projection.py
python -m compileall -q src
```

The repository CI runs on macOS and Windows. Passing automated checks does not prove live provider/client E2E.

## Next

Continue with [Configuration](configuration.md), then configure only the lanes you intend to use.

### Optional Apple Silicon transcription sidecar (developer build)

The default Core bundle does not include local transcription dependencies. To
build the opt-in Core sidecar on Apple Silicon (Python 3.12), run from the repository:

```sh
python -m pip install '.[pdf,web,keyring,bundle,transcription]'
(cd packaging && pyinstaller --noconfirm --clean --distpath ../dist-stt \
  --workpath ../build-stt syllva-core.spec -- --with-transcription)
python scripts/smoke_core_bundle.py dist-stt/syllva-core/syllva-core
dist-stt/syllva-core/syllva-core --self-check-transcription
```

The diagnostic tests the frozen dependencies, bundled voice-activity detector,
and synthetic AAC and MP3 decoding. It does not use a speech model or check Korean
accuracy. This builds the Core sidecar only, not a signed desktop installer.
Speech inference still requires an existing, compatible local model. In the desktop app, select it
with **전사 → 로컬 모델 폴더 선택…** (Transcription → Choose local model folder). This checks the
required files without loading the speech weights. The saved path applies to new transcriptions
without a restart. Use **전사 → 모델 설정 해제…** to forget the path without deleting the model
or affecting active jobs and drafts. The developer `SYLLVA_STT_MODEL_DIR` override, if set,
takes precedence and locks the menu setting until it is unset.

The separate Apple Silicon CI job also assembles a temporary unsigned
`Syllva.app` and executes its release Shell without opening a window:

```sh
(cd shell && cargo build --release --locked -p syllva-shell --features bundle-smoke)
python scripts/smoke_macos_transcription_app.py shell/target/release/syllva-shell dist-stt/syllva-core
```

The smoke checks the bundled sidecar path with a deliberately unusable debug
override, the Shell's actual stdio handshake and loopback relay, the explicit
no-model refusal, the rejection of renderer-based selection, setting and clearing a synthetic
folder through the same native transport, and clean Core exit. It uses empty temporary data and home
directories. This is not Finder launch, an interactive WebView test, an
installer, distribution signing, notarization, or speech inference.

### Fixed Korean speech model (opt-in MLX build)

In a build with the fixed MLX runtime, open **녹음 파일 전사**. Choose **음성 모델 다운로드**
to fetch the one [pinned BuzzASR Korean 8-bit model](https://huggingface.co/voyagar/BuzzASR-korean-mlx-8bit/tree/b73fdad446cfa19ad50dd919d06d7f96af1726ff)
(1.65 GB, model card: MIT). This downloads public model files only; audio and library data
stay on the device. The downloader first checks the packaged runtime and Metal GPU.
Progress counts received bytes; transcription is enabled only after verification.
**나중에 받기** remembers the choice. Other study features remain available.
A cancelled or interrupted transfer can be restarted here. No download starts at launch,
on update, or when a recording is opened. Verified files live outside the app and course
library, so an app restart, app update or library change does not require another copy.
This setup is separate from the older CTranslate2 developer build above.

In this build the **전사 → 한국어 음성 모델 관리…** menu opens model status, not a folder picker.
**모델 삭제…** opens a confirmation with **모델 유지** (cancel) focused. Confirming removes
only the verified managed revision. An active upload or inference prevents removal; a
finished preview can still be explicitly imported after removing the model. External
models, course data, transcripts and other model revisions are untouched. To reinstall,
choose **음성 모델 다운로드**. A disabled or unsupported runtime leaves library features available.

This describes the fixed runtime variant, not every Syllva binary. The default cross-platform
CI Core and the older CTranslate2 smoke build are not the Apple Silicon fixed-model release
candidate. See the [release acceptance checklist](https://github.com/Just-Simple0/Syllva/issues/120).

If storage cleanup is interrupted, the app keeps showing **남은 모델 파일 정리…**, including
after restarting. Confirm this action to re-verify and remove only remaining model bytes;
it does not download anything. Files that no longer match are preserved, not deleted to
force success. Do not remove your library or unrelated models to recover disk space.

An Apple Silicon **local QA image** can be made by the [candidate build procedure](../plans/fixed-korean-transcription.md#apple-silicon-로컬-설치-이미지-검증-후보-120).
It is a model-free, unsigned test artifact, not a public installer or a replacement for the existing builds.
