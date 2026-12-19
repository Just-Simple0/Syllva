# Syllva

[English](README.md) · **[공식 문서](https://just-simple0.github.io/Syllva/ko/)**

[![CI](https://github.com/Just-Simple0/Syllva/actions/workflows/ci.yml/badge.svg)](https://github.com/Just-Simple0/Syllva/actions/workflows/ci.yml)
![Version](https://img.shields.io/badge/version-0.1.3--beta-orange)
![Python](https://img.shields.io/badge/python-%3E%3D3.11-blue)
![License](https://img.shields.io/badge/license-MIT-green)

> 대학 강의자료와 전사문을 로컬에 모아, 근거를 확인하며 공부하는 데스크탑 앱입니다.

- Canvas의 과제·공지·모듈 목록을 앱 복귀 시 확인합니다.
- 지원되는 Canvas 첨부를 로컬에 보관합니다. LearningX 내부 파일은 별도입니다.
- 과제 상태는 **Syllva에만** 표시합니다. Canvas에 과제를 제출하거나 상태를 바꾸지 않습니다.
- 기존 텍스트 전사문을 가져오고, 날짜가 확인된 녹화 달력과 연결합니다. 소스 빌드에서는 기존 MP3, WAV, AAC M4A를 로컬에서 전사하고 가져오기 전에 미리 볼 수 있습니다. 새 녹음이나 실시간 자막은 지원하지 않습니다.

**Apple Silicon용 고정 한국어 전사 빌드**에서는 첫 실행 시 **음성 모델 다운로드**로 BuzzASR 한국어 모델(1.65 GB)을 한 번 받습니다. **나중에 받기**를 눌러 곧바로 다른 학습 기능을 써도 됩니다. **전사 → 한국어 음성 모델 관리…**에서 설치 상태를 보거나 다시 받을 수 있고, 별도 확인을 거쳐 앱이 관리하는 모델만 삭제할 수 있습니다. 녹음은 기기에 남으며 모델 선택기, 자동 다운로드, 다른 엔진으로의 전환은 없습니다. 일반 Core에는 전사 런타임이 없고, 기존 CTranslate2 개발 빌드는 네이티브 폴더 선택기를 유지합니다. [빌드 방법과 배포 조건](docs/plans/fixed-korean-transcription.md)을 참고하세요.

모노·스테레오 단일 트랙 MP3/AAC M4A 또는 16 kHz 모노 16비트 PCM WAV를 지원합니다. **파일 크기 200 MiB 이하, 디코딩한 길이 120분 이하를 모두 충족해야 합니다.** 명시적으로 가져온 전사문만 확인 목록에 추가되며 오디오는 라이브러리에 보관하지 않습니다. 격리된 서명 없는 앱의 합성 발화 GPU 테스트는 실제 강의 정확도나 서명된 설치판 배포 검증과는 별개입니다.

> [!WARNING]
> **소스 기반 베타입니다.** 아래 예시는 토큰 없는 로컬 라이브러리 경로입니다. 실제 Canvas 연결은 데스크탑 앱의 설정에서 진행하며, 학교 계정과 네이티브 앱 검증은 별도입니다.

## 로컬 빠른 시작

Python 3.11+와 저장소 checkout이 필요합니다. 데스크탑 Core와 CLI가 같은 라이브러리를 동시에 열지 마세요.

```bash
git clone https://github.com/Just-Simple0/Syllva.git
cd Syllva
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e '.[pdf,web,keyring]'

syllva core --self-check
syllva course add NET "컴퓨터네트워크" --semester 2026-2
syllva intake add lecture.pdf --course NET
syllva intake run
syllva intake list
```

`lecture.pdf`는 직접 선택한 로컬 파일입니다. `syllva setup`, 이전 KNU 동기화 스크립트와 Notion/Drive 설정 화면은 현행 v2 실행 경로가 아닙니다. 기존 파일과 설정은 삭제되지 않습니다.

## 문서

주요 사용자 문서는 **[Syllva 공식 문서 사이트](https://just-simple0.github.io/Syllva/ko/)**에서 검색 가능한 한국어/영어 탐색 구조로 제공합니다.

- 사용자 가이드
- 운영자 가이드
- 개념
- 레퍼런스

Markdown 원본은 [`docs/`](docs/README.ko.md)에서 계속 버전 관리합니다. 과거 구현 계획과 UX 리뷰 기록은 [`docs/plans/`](docs/plans/), [`docs/ux/`](docs/ux/)에 초보자용 문서가 아닌 엔지니어링 증거로 보존합니다.

## 개발

```bash
python -m pytest -q
python scripts/lint_behavior_projection.py
python -m compileall -q src
```

문서 사이트 구현은 [`docs-site/`](docs-site/README.ko.md)에 있으며 Astro Starlight가 저장소의 Markdown 원본을 빌드 시 변환합니다.

## 라이선스

Syllva는 [MIT License](LICENSE)로 배포됩니다.
