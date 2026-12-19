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
