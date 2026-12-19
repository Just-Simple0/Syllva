# 설치

[English](installation.md) · [운영자 가이드](README.ko.md)

## 요구사항

- Python 3.11+
- 저장소에 포함된 데스크톱 scheduler profile을 사용할 경우 macOS 또는 Windows
- Git
- 실제로 활성화할 기능에 필요한 외부 provider 계정

## Clone과 가상환경

```bash
git clone https://github.com/Just-Simple0/Syllva.git
cd Syllva
python -m venv .venv
```

활성화:

```bash
# macOS / Linux shell
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

로컬 개발/운영 검증에 필요한 기능을 포함해 editable beta를 설치합니다.

```bash
pip install -e '.[dev,mcp,drive,notion,pdf]'
```

`pdf` extra는 PDF preview/text extraction 경로에 필요합니다. 기타 provider adapter는 각 optional extra 경계 뒤에 있습니다.

## 로컬 상태 초기화

```bash
syllva init
syllva doctor
syllva status
syllva behavior lint
```

`syllva init`은 없는 로컬 설정/상태 파일만 만듭니다. 실제 Notion workspace provisioning, Drive 감시, credential 등록, scheduler 활성화를 하지 않습니다.

선택한 기능에 필요한 provider ID와 credential을 아직 넣지 않았다면 `syllva doctor`가 미완료 설정을 보고하는 것이 정상입니다.

## 저장소 검사

운영 PR을 열거나 scheduler를 활성화하기 전에 다음을 실행하세요.

```bash
python -m pytest -q
python scripts/lint_behavior_projection.py
python -m compileall -q src
```

저장소 CI는 macOS와 Windows에서 실행됩니다. 자동화 검사를 통과해도 실제 provider/client E2E가 증명되는 것은 아닙니다.

## 다음 단계

[설정](configuration.ko.md)으로 이동한 뒤 실제로 사용할 lane만 구성하세요.

### Apple Silicon 전사용 Core 선택 빌드 (개발용)

기본 Core 번들에는 로컬 전사 의존성이 없습니다. Apple Silicon과 Python 3.12
환경에서 [전사용 Core 빌드 명령](installation.md#optional-apple-silicon-transcription-sidecar-developer-build)을
사용하세요. 진단은 번들에 포함된 의존성, 음성 구간 감지, 합성 AAC·MP3 디코딩을
확인합니다. 한국어 인식 품질이나 서명된 데스크탑 설치판의 동작을 확인하는
검사는 아닙니다. 번들을 실행한 뒤 **전사 → 로컬 모델 폴더 선택…**에서 호환되는 모델 폴더를 선택하세요.
모델 파일 구성을 확인하며, 가중치 로드는 전사할 때만 진행합니다. 앱을 재시작할 필요가 없고,
**전사 → 모델 설정 해제…**는 경로만 지웁니다. 진행 중인 전사·기존 초안·모델 파일은 그대로입니다.
개발용 `SYLLVA_STT_MODEL_DIR`가 설정되어 있으면 앱 메뉴보다 우선합니다.

### Apple Silicon 전사 번들의 출시 빌드 점검

별도 CI 작업은 임시 서명 없는 `Syllva.app`을 구성한 뒤 창을 띄우지 않고
출시 빌드의 Shell을 실행합니다. 테스트는 번들 Core 선택(디버그 경로 무시),
실제 stdio 연결, 루프백 중계, 모델 미설정 시 명시적 거부, Core 정상 종료를
빈 임시 데이터·홈 경로에서 확인합니다. Finder 실행, WebView 조작, 설치,
배포 서명 또는 공증, 한국어 음성 인식은 검증하지 않습니다.

### 고정 한국어 음성 모델 설치 (MLX 포함 빌드)

MLX 전사 구성 요소가 포함된 빌드는 **녹음 파일 전사 → 음성 모델 다운로드**를
누르면 [고정된 BuzzASR 한국어 8비트 모델](https://huggingface.co/voyagar/BuzzASR-korean-mlx-8bit/tree/b73fdad446cfa19ad50dd919d06d7f96af1726ff)(1.65 GB, 모델 카드: MIT)만 받습니다.
Mac에서 해당 런타임과 Metal GPU를 쓸 수 있는지 먼저 확인합니다. 진행률은 받은
바이트이며 파일 검증을 마친 뒤에만 전사를 사용할 수 있습니다. 녹음 파일과 학습
자료는 전송하지 않습니다.

**나중에 받기**를 누르면 선택을 기억하며 다른 학습 기능은 그대로 작동합니다.
취소하거나 실패한 다운로드는 이 화면에서 다시 시작하세요. 앱 실행·업데이트나
녹음 파일 열기만으로는 다운로드하지 않습니다. 모델은 앱과 과목 라이브러리 밖에
보관하므로 다시 실행하거나 앱을 업데이트해도 검증된 복사본을 재사용합니다.
위의 CTranslate2 개발 빌드와는 별도의 설정입니다.

이 빌드에서 **전사 → 한국어 음성 모델 관리…**는 폴더 선택기가 아니라 모델 상태를 엽니다.
**모델 삭제…**를 누르면 확인 화면이 열리고 먼저 **모델 유지**에 초점이 갑니다.
최종 확인해야 검증된 관리 모델만 삭제합니다. 파일 업로드나 전사가 진행 중이면 삭제하지
않습니다. 완성된 미리보기는 모델이 없어도 명시적으로 가져올 수 있습니다. 외부 모델 폴더,
다른 리비전, 강의자료와 전사문은 건드리지 않습니다. 다시 설치하려면 **음성 모델 다운로드**를
누르세요. 미지원 기기에서도 라이브러리 등 다른 학습 기능은 사용할 수 있습니다.

일반 플랫폼용 기본 Core와 기존 CTranslate2 CI 산출물은 이 Apple Silicon 고정 모델 배포판이
아닙니다. [실제 배포 후보 검증 목록](https://github.com/Just-Simple0/Syllva/issues/120)을 따르세요.

삭제 도중 저장 공간 정리가 중단되면 재실행 후에도 **남은 모델 파일 정리…**가 표시됩니다.
다시 확인하면 다운로드 없이 남은 모델 파일만 검증해 정리합니다. 내용이 달라진 파일은
보존하고 완료로 표시하지 않습니다. 공간을 확보하려고 라이브러리나 다른 모델을 지울 필요는 없습니다.

Apple Silicon의 [로컬 검증용 이미지 빌드](../plans/fixed-korean-transcription.md#apple-silicon-로컬-설치-이미지-검증-후보-120)는
모델 파일을 넣지 않은 서명 없는 테스트 산출물입니다. 일반 설치판이나 기존 빌드를 대체하지 않습니다.
