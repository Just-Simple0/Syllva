# Apple Silicon 고정 전사 모델: 런타임 빌드

작업 순서와 현재 상태는 [로드맵 #116](https://github.com/Just-Simple0/Syllva/issues/116)에서 관리한다. [#117](https://github.com/Just-Simple0/Syllva/issues/117)은 고정 **엔진/패키지** 단계다. 이 단계만으로 첫 실행 다운로드나 일반 설치판 배포가 완료되지는 않는다. [#118](https://github.com/Just-Simple0/Syllva/issues/118)은 설치/복구, [#67](https://github.com/Just-Simple0/Syllva/issues/67)은 사용자가 제공한 실제 장시간 파일의 별도 검증이다.

- 모델: [BuzzASR Korean MLX 8-bit, 고정 리비전](https://huggingface.co/voyagar/BuzzASR-korean-mlx-8bit/tree/b73fdad446cfa19ad50dd919d06d7f96af1726ff). 원본 모델/변환자의 MIT 표기와 저작자 표시를 유지한다. 이 저장소나 설치 이미지에 모델 파일을 넣지 않는다.
- `syllva.buzz_manifest`가 파일명·크기·SHA-256의 단일 기준이다. 검증 전에는 전사를 열지 않는다. 추론 시 열린 파일의 바이트를 다시 확인하고, 모델 디렉터리의 추가 파일·코드나 Hub fallback을 로드하지 않는다. 메타데이터 몇 MB만 임시 복사하며 1.65 GB 가중치를 매번 복사하거나 다시 받지 않는다.
- `mlx==0.33.0`, `mlx-metal==0.33.0`, `mlx-audio==0.6.12`. 실행 시 실제 동봉된 arm64 wheel의 최소 macOS와 현재 OS를 비교한다. 같은 모델명의 다른 가중치나 CPU로 자동 전환하지 않는다. 기존 표준/CT2 빌드와 지원 범위는 이 변형의 옵션에 종속되지 않는다.
- 기존 오디오 파일만 받으며, 전사 서비스는 다운로드·녹음·업로드·자동 저장을 하지 않는다. 16 kHz, 최대 5분 창, 한국어 기본, temperature 0, 이전 텍스트 조건 없음. 기존 타임스탬프·파일 상한과 명시적 가져오기를 유지한다.
- 새 앱 버전이 같은 모델 리비전을 사용할 때는 사용자 단위 별도 앱 지원 폴더의 모델을 재사용한다. 브라우저 UI에 경로를 노출하지 않는다. 앱의 라이브러리 백업/복원에 모델을 넣지 않는다.

## 검증 명령

Apple Silicon macOS에서 분리된 Python 3.12 작업 환경으로 실행한다. 기존 설치 앱, 사용자 데이터나 키체인 상태를 테스트에 쓰지 않는다.

```sh
python -m pip install -e '.[web,pdf,keyring,bundle,transcription-mlx]'
pyinstaller --noconfirm --clean packaging/syllva-core.spec -- --with-mlx-transcription
dist/syllva-core/syllva-core --self-check-mlx
(cd shell && cargo build --locked --release -p syllva-shell --features bundle-smoke)
python scripts/smoke_macos_transcription_app.py \
  shell/target/release/syllva-shell dist/syllva-core \
  --mlx-model "$VERIFIED_BUZZ_SNAPSHOT" --synthetic-wav "$TEST_SPOKEN_WAV"
```

첫 번째 진단은 가중치 없이 GPU 계산과 동봉 모듈만 확인한다. 마지막 명령은 둘 다 arm64인지 확인한 뒤 임시 위치로 옮긴 unsigned 앱, 빈 테스트 HOME/라이브러리와 실제 인증 릴레이를 통해 4 MiB 이하의 짧은 합성 발화 WAV를 전사한다. 가중치는 미리 준비한 고정 스냅샷만 사용하고, 테스트는 가져오기나 설치를 하지 않는다. 오프라인 판정 시 실행 환경에서 외부 네트워크를 차단하되 앱 내부 loopback 통신은 허용한다. 이는 실강의 정확도·장시간 메모리·서명/공증·배포까지 검증했다는 뜻이 아니다.

## 관리 화면과 배포 경계 (#119 → #120)

- 고정 모델 빌드는 **전사 → 한국어 음성 모델 관리…**를 표시한다. 준비 중·미설치·설치됨·실패를 구분하고, 다운로드·나중에 받기·취소·재시도는 사용자 동작으로만 수행한다. 일반 Core/기존 CT2 개발 빌드의 동작은 바꾸지 않는다.
- 삭제는 확인 두 단계다. 이번 빌드가 관리하는 고정 리비전의 원본 일치를 검증하고 나서만 삭제한다. 다른 앱·라이브러리의 전사 접수/실행 중이면 삭제를 거부한다. 완료된 미리보기는 지우지 않고, 외부 폴더나 라이브러리 데이터, 다른 리비전은 탐색/삭제하지 않는다. 다시 받기도 명시적이다.
- **배포 후보 필수 구성:** 지원 Apple Silicon에서 위 MLX 빌드로 만든 arm64 Core와 release Shell을 같은 앱에 패키징한다. Shell은 번들 Core의 고정 모델 마커로 메뉴를 선택하며, 실제 런타임과 Metal 사용 가능 여부는 Core가 확인한다. 가중치는 배포물에 넣지 않는다. CI에서 기본 또는 CT2 Core 검사만 통과한 산출물을 고정 모델 설치판으로 배포하지 않는다.
- **남은 게이트 [#120](https://github.com/Just-Simple0/Syllva/issues/120):** 정확한 배포 후보로 실제 전체 HTTPS 다운로드·중단 후 복구, 설치/업데이트·오프라인 재실행, 실제 장시간 파일과 구간별 정답 대조, 자원 사용을 확인한다. 정식 서명·공증된 배포판의 동작은 임시 unsigned 앱의 합성 발화 테스트로 대체하지 않는다. 실제 녹음이나 라이브러리를 이 저장소에 올리지 않는다.

## Apple Silicon 로컬 설치 이미지 검증 후보 (#120)

이 빌드는 **로컬 검증용**이다. 일반 Syllva 설치판을 바꾸거나 GitHub에 배포하지 않는다.
고정 모델의 가중치는 이미지에 넣지 않는다. 기존 Windows·Linux·일반 Core·CT2 개발 빌드는 그대로다.

Apple Silicon에서 macOS 26 계열, Xcode 도구, arm64 CPython 3.12.15 및 Rust 1.100.1을 준비한다.
아래 명령은 각각 이 후보의 Python 의존성 설치, Rust 공개 의존성 캐시 준비,
그리고 별도의 로컬 이미지 생성이다. Apple Silicon의 macOS 26.0 wheel 쌍을 고정하므로
다른 macOS 계열에서 임의로 wheel을 고르면 후보 빌더가 거부한다.

```sh
python -m pip install -c packaging/macos-fixed-candidate-constraints.txt \
  -e '.[web,pdf,keyring,bundle,transcription-mlx]'
(cd shell && cargo +1.100.1 fetch --locked --target aarch64-apple-darwin)
python scripts/build_macos_fixed_candidate.py \
  --cargo-home "${CARGO_HOME:-$HOME/.cargo}" \
  --rust-toolchain-bin "$(dirname "$(rustup +1.100.1 which rustc)")" \
  --output "$NEW_LOCAL_QA_DIR"
```

`NEW_LOCAL_QA_DIR`는 부모 디렉터리가 있지만 자체는 아직 없는 로컬 경로여야 한다.
패키저는 정확한 커밋의 추적 파일만 시스템 임시 경로에 내보내 Core와 Shell을 직접 빌드한다.
미추적/무시 파일과 출력 경로의 [상위 Cargo 설정](https://doc.rust-lang.org/cargo/reference/config.html#hierarchical-structure)은 빌드에 들어가지 않는다. 지정한 Cargo 캐시에서는
공개 인덱스와 `Cargo.lock`의 SHA-256에 맞는 압축 파일만 새 임시 캐시에 복사한다.
기존 Cargo 설정이나 압축 해제된 소스는 읽지 않는다. 실제 arm64 Rust/Cargo 1.100.1 바이너리로
검사와 빌드를 같은 격리 환경에서 실행하며, Git의 실행 환경에 지정된 외부 워크트리나 설정은 무시한다.
Apple 계정이나 서명 자격 증명을 조회하지 않으며, Apple 공증·GitHub 업로드·앱 설치·모델 다운로드를
하지 않는다. 테스트용 `Syllva.app`, `*-LOCAL-QA-UNSIGNED.dmg`, 파일별 SHA-256·빌드 환경을 기록한
`candidate.json`, DMG 검증용 `SHA256SUMS`를 생성한다. SHA-256은 산출물 무결성 확인용이지 배포자 서명이 아니다.
같은 절차로 다시 만들 수 있으나 Xcode/의존성 빌드나 디스크 이미지의 바이트 단위 재현성을 약속하지 않는다.

최소 OS는 눈에 보이는 wheel 태그가 아니라 동봉된 모든 arm64 Mach-O와 wheel의 하한 중
가장 높은 값이다. [MLX 0.33.0](https://pypi.org/project/mlx/0.33.0/#files)과
[mlx-metal 0.33.0](https://pypi.org/project/mlx-metal/0.33.0/#files)은 여러 macOS용 wheel을 올리지만,
검증에 사용한 **26.0 태그 쌍의 실제 바이너리 하한은 26.2**다.
`--minimum-macos`로 그보다 낮게 표기할 수 없다. 이 값은 OS 메타데이터 하한이며 실제 실행
검증은 26.7.3에서 진행한다. macOS 15용 wheel 쌍·다른 OS·Intel 지원은 별도 검증 없이는 주장하지 않는다.

### 읽기 전용 이미지와 오프라인 검증

`SHA256SUMS`를 대조하고 DMG를 테스트용 임시 위치에 **읽기 전용**으로 마운트한다.
디스크에 포함된 앱으로 다음 검사를 실행한다. 실행기는 앱을 다시 임시 위치로 복사하고
사용자 앱, 라이브러리, 토큰 또는 실제 녹음을 열지 않는다. 외부 네트워크를 차단한 테스트 환경에서
내부 루프백만 허용한다. 검증된 고정 모델 스냅샷과 짧은 **합성 발화**만 테스트 경로로 전달한다.
이 복사본은 DMG나 배포물의 일부가 아니다.

```sh
python scripts/smoke_macos_transcription_app.py \
  --assembled-app "$READ_ONLY_MOUNT/Syllva.app" \
  --mlx-model "$VERIFIED_BUZZ_SNAPSHOT" --synthetic-wav "$TEST_SPOKEN_WAV"
```

이 후보는 격리된 릴레이 검사 진입만 허용한다. 일반 실행은 WebView와 기존 사용자 프로필을
열기 전에 거부한다. 실제 창·Finder 설치·Gatekeeper나 개인 Apple/Canvas 계정 연결은 검사하지 않는다.

**정식 배포 차단 사항:** 현재 `Contents/MacOS/syllva-core/`는 frozen §13.6/E31의
테스트 배치이다. PyInstaller onedir의 코드와 리소스가 섞인 위치를 Developer ID 배포
레이아웃으로 가정하지 않는다. [Apple 번들 배치 안내](https://developer.apple.com/documentation/bundleresources/placing-content-in-a-bundle)와
[비표준 코드 구조 안내](https://developer.apple.com/documentation/xcode/embedding-nonstandard-code-structures-in-a-bundle)에 맞춰 nested Core 배치를
확정하고, 테스트 전용 기능을 끈 Shell을 다시 빌드해 서명된 최종 후보를 검증해야 한다.
Developer ID Application과 공증 권한은 실제 배포를 승인한 소유자가 제공할 별도 단계이며
개인 자격 증명을 소스·로그·PR에 넣지 않는다. 공증 및 Gatekeeper가 정상 동작하는 배포판을
만들기 전 이 이미지를 일반 사용자에게 공개하거나 보안 설정을 변경해 열지 않는다.

## 일반 macOS 번들 배치 검사 (#128)

기존 릴레이 전용 DMG와 별도다. 위와 같은 고정 도구/의존성을 사용하고 아래 명령에
새 출력 디렉터리를 지정한다. 모델이나 녹음 없이 일반 데스크톱 진입점을 가진 **배치 검사용**
`Syllva.app`과 SHA-256 파일 목록 `layout.json`을 만든다. DMG, Developer ID 서명, 공증,
앱 설치, 자동 모델 다운로드, 업로드는 하지 않는다. 기본 및 CT2 패키징에 영향을 주지 않는다.

```sh
python -m scripts.build_macos_fixed_app \
  --cargo-home "${CARGO_HOME:-$HOME/.cargo}" \
  --rust-toolchain-bin "$(dirname "$(rustup +1.100.1 which rustc)")" \
  --output "$NEW_UNSIGNED_LAYOUT_DIR"
```

- 바깥 Shell은 `Contents/MacOS`, 별도 ID를 갖는 Core 앱은 `Contents/Helpers/SyllvaCore.app`에
  둔다. 새 Shell은 파일 위치가 다른 Core 또는 개발용 경로로 자동 전환하지 않는다.
- Core의 실행 파일은 자체 `Contents/MacOS`, 나머지 실제 Mach-O는 바로
  `Contents/Frameworks`, 데이터는 `Contents/Resources`에 둔다. Python import를 위한
  상대 심볼릭 링크만 남긴다. 동명 Python 확장은 각 원래 경로에 기반한 다른 이름으로 배치하고
  원래 import 위치가 가리키는 파일을 보존한다. Metal 셰이더도 리소스로 봉인할 수 있게 두되,
  MLX가 `libmlx` 옆에서 찾을 수 있도록 내부 상대 링크를 둔다.
- [Apple 번들 배치 가이드](https://developer.apple.com/documentation/bundleresources/placing-content-in-a-bundle)와
  [비표준 코드 구조 가이드](https://developer.apple.com/documentation/xcode/embedding-nonstandard-code-structures-in-a-bundle)를
  적용한다. [PyInstaller 6.22.3의 부트로더](https://github.com/pyinstaller/pyinstaller/blob/v6.22.3/bootloader/src/pyi_main.c)는
  앱 안의 실행 파일에서 `Frameworks`를 찾고,
  [MLX 0.33.0](https://github.com/ml-explore/mlx/blob/v0.33.0/mlx/backend/metal/device.cpp)은
  물리적인 라이브러리 위치에서 기본 셰이더를 찾는다.
- 번들 밖/존재하지 않는 심볼릭 링크, Apple 시스템 경로 외 의존성, 번들 밖에서 라이브러리를
  찾는 런패스, 가중치·오디오·라이브러리 파일은 허용하지 않는다. 동봉 Mach-O와 wheel 하한을
  다시 검사해 두 앱의 최소 macOS를 표기한다. 런패스를 수정한 arm64 파일의 기존 서명은
  해당 파일에 한해서만 로컬 ad-hoc 무결성 서명으로 복원한다. 이 서명은 배포자 서명이 아니다.

**일반 UI 검증:** 같은 명령에 `--gui-smoke`를 추가해 별도의 새 폴더에 재빌드한다.
별도 ID와 비영구 WKWebView 저장소를 쓰는 검증 전용 변형이다. 번들을 검증용 경로에 복사한 뒤,
외부 네트워크는 차단하고 내부 루프백만 허용한 별도 테스트 환경에서 실행한다. 아래에서
`QA_APP`은 복사한 검증용 앱이다. 기존 앱과 프로필, 계정, 실녹음은 사용하지 않는다.

```sh
QA_PROFILE="$(mktemp -d /private/tmp/syllva-layout-validation-XXXXXX)"
mkdir -m 700 "$QA_PROFILE/home" "$QA_PROFILE/data"
env -i PATH=/usr/bin:/bin LANG=ko_KR.UTF-8 \
  HOME="$QA_PROFILE/home" SYLLVA_DATA_DIR="$QA_PROFILE/data" \
  "$QA_APP/Contents/MacOS/syllva-shell" --layout-gui-smoke

mkdir -m 700 "$QA_PROFILE/data-reopened"
env -i PATH=/usr/bin:/bin LANG=ko_KR.UTF-8 \
  HOME="$QA_PROFILE/home" SYLLVA_DATA_DIR="$QA_PROFILE/data-reopened" \
  "$QA_APP/Contents/MacOS/syllva-shell" --layout-gui-smoke-reopen
```

검증 전용 코드는 일반 변형에는 없으며, 명시적인 플래그와 새 라이브러리 없이 실행되지 않는다.
실제 앱과 인증 릴레이로 첫 실행 페이지에 접근해 모델이 없는 상태에서 다운로드 동의/건너뛰기가
나타나며 별도의 사용자 선택 전에는 모델 설정 요청이 없음을 확인한다. 완전히 빈 테스트 홈에서
건너뛰면 그 선택만 저장한다. 두 번째 실행은 기존 테스트 홈에 건너뛰기 표식만 있고 새 빈
라이브러리를 쓰는 경우에만 허용된다. 두 실행 모두 실제 인증 릴레이를 통해 라이브러리를
조회한다. 전체 다운로드나 실강의를 검증하는 절차가 아니다. 일반 변형의 기존 WebView
저장 방식은 바뀌지 않는다.

**배포 전 별도 승인·검증:** [Apple의 배포용 서명 절차](https://developer.apple.com/documentation/xcode/creating-distribution-signed-code-for-the-mac/)에
따라 네이티브 의존성부터 Core, 바깥 앱 순으로 각각 서명하고, 같은 팀의 Developer ID
Application과 hardened runtime으로 검증한다. 기본은 별도 권한을 추가하지 않는 것이며 실제
서명 빌드에서 필요성이 확인된 권한만 별도 검토한다. 앱 전체에 한 번에 묶어 서명하는 방식으로
하위 코드 검증을 대체하지 않는다. [공증](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution/),
스테이플 검증, 새 사용자와 기존 사용자 프로필의 설치/업데이트·오프라인 재실행을 완료하기 전에는
이 검증물을 배포하지 않는다. 실제 장시간 전사는 #120/#67의 별도 게이트다.
