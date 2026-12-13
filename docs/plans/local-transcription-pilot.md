# 기존 음성 파일 전사: 오프라인 CLI 파일럿

녹음·마이크·실시간 자막을 추가하지 않는다. 사용자가 지정한 로컬 16 kHz, 16-bit PCM 모노 WAV 또는 단일 AAC 오디오 트랙의 M4A(최대 90분)를 읽어 새 타임스탬프 Markdown을 만든다. 원본과 기존 출력 파일은 바꾸지 않는다. Markdown은 기존 가져오기 경로로 넣을 수 있다. Alt에서 내보낸 파일도 이 AAC M4A 형식이면 변환 없이 선택할 수 있다. 지원되는 AAC M4A를 로컬에서 16 kHz 모노 PCM으로 변환하며, 실제 Alt 파일과 한국어 강의 인식률은 별도로 검증해야 한다.

이 파일럿에는 사용자가 준비한 다국어 CTranslate2 모델 디렉터리와 선택 설치가 필요하다. 자동 모델 다운로드와 음성 전송은 하지 않는다.

```bash
pip install -e '.[transcription]'
syllva transcribe lecture.wav --model-dir /path/to/local/model --output lecture.md --language ko
syllva intake add lecture.md --course NET
```

모델은 `model.bin`, `config.json`, `tokenizer.json`, `vocabulary.json` 또는 `vocabulary.txt`가 모두 있어야 한다. 파일럿은 모델 가중치 512 MiB까지 허용한다. [고정 버전 1.2.1](https://pypi.org/project/faster-whisper/1.2.1/)의 [생성자](https://github.com/SYSTRAN/faster-whisper/blob/v1.2.1/faster_whisper/transcribe.py)는 토크나이저가 없으면 원격 기본값으로 돌아갈 수 있으므로, 먼저 모든 필수 파일을 확인하고 토크나이저와 모델을 바이트로 넘긴다. 전처리 파일이 없어도 고정 기본값을 바이트로 제공한다. 파일이 있는 경우에는 16 kHz 입력과 맞지 않는 시간축 설정을 거부한다.

합성 WAV·AAC M4A 및 대체 엔진으로 CLI와 데스크톱 경로의 파일 경계, 타임스탬프, 기존 가져오기를 검증한다. 실제 발화 정확도, Apple Silicon 실행, 무음 반복률, 용어 힌트의 효과는 검증 결과 없이 주장하지 않는다. 용어 힌트는 기본 입력과 분리하고, 같은 샘플을 힌트 전후로 비교한 뒤 적용 여부를 결정한다.
