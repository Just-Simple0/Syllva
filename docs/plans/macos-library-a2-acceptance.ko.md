# A2: Mac 네이티브 백업 → 복원 → 읽기 전용 열람 확인

대상: [#139](https://github.com/Just-Simple0/Syllva/issues/139) / [#144](https://github.com/Just-Simple0/Syllva/issues/144), 최초 기준 제품 소스 `c5805288f91d28dd62eb80073456d557eb91803a`. 새 후보를 검증하면 정확한 커밋과 번들 해시를 다시 기록한다. 이 문서는 실행 계획이며, 실제 Finder 수락·서명된 배포본 검증을 통과했다는 뜻이 아니다.

## 시작 조건: 별도 Mac 테스트 세션

- 이미 승인·제공된 새 **Apple Silicon macOS 테스트 VM**을 우선한다. VM 대신 별도 OS 사용자를 쓰려면 소유자의 세션·홈·키체인·앱 데이터가 공유되지 않으며 테스트 프로세스의 외부 통신을 막을 수 있다는 근거를 먼저 확보한다. 둘 다 없으면 **실행하지 않는다**. 소유자의 평소 앱이나 Finder에서 시험하지 않고, 계정·시스템 설정·서명 또는 Gatekeeper 설정을 바꾸지 않는다.
- Mac에서 사용하는 네트워크는 테스트 VM 외부와 분리한다. 가상 NIC가 분리됐거나 게스트가 루프백 밖으로 통신할 수 없음을 운영 환경에서 확인한다. Syllva의 일반 Core는 `127.0.0.1` 루프백을 사용하므로 루프백은 남겨 둔다. Apple ID, iCloud, 동기화 폴더, 호스트 공유 폴더·클립보드, 기존 앱·라이브러리·자격증명 없이 시작한다. 네트워크 차단이 환경에 의해 보장되지 않으면 앱 실행을 보류한다.
- 소스와 검증한 의존성 캐시만 테스트 세션으로 가져간다. 모델 다운로드/설치·Canvas 연동·로그인·원본 녹음은 이 검증에 필요 없다. 초기 음성 모델 안내가 나오면 **나중에/건너뛰기**만 선택한다. 테스트 도중 인증이나 권한 상승을 요구하면 중단한다. 키체인 항목을 열거나 나열해서 자격증명 부재를 확인하지 않는다. 아래 seed가 일반/복원 control DB의 Canvas 프로필·과목 링크가 0임을 직접 검증한다.

## 번들: 기존 자동 스모크는 A2가 아니다

| 기존 경로 | 입증하는 것 | 이 수동 테스트에 바로 쓸 수 없는 이유 |
| --- | --- | --- |
| `build_macos_fixed_candidate.py` + `smoke_macos_transcription_app.py` | 격리한 앱 구조·릴레이·Core 스모크 | `local-candidate`는 릴레이 스모크 외 정상 창 실행을 거절한다. |
| `build_macos_fixed_app.py --gui-smoke` | 고유 `layoutqa` ID, 신선한 빈 DB, 실제 WKWebView DOM/릴레이 | `fixed-macos-gui-smoke`는 새 홈·빈 DB만 허용한다. 앱이 Accessory로 시작하고 창도 숨겨져 있다. 실제 전면 메뉴 및 Finder 시트를 검증하지 않는다. |
| `build_macos_fixed_app.py` 기본 프로필 | 정상 `fixed-macos-helper` 번들 배치 | 바깥 ID가 제품과 동일하다. 그대로 소유자 세션에 설치하거나 실행하지 않는다. |

격리 세션이 준비되면 **일반 `fixed-macos-helper` 기능만** 빌드한 A2 전용 조립본을 쓴다. 기존 조립기의 정확한 커밋 내보내기와 오프라인 패키징 경계를 유지한 채, 테스트 전용 조립 단계에서 `build_inputs(..., feature="fixed-macos-helper", validation_identifier="app.syllva.desktop.nativea2")`로 Tauri ID를 정한다. 외부 Info.plist ID도 `app.syllva.desktop.nativea2`, 내장 helper Info.plist ID는 `app.syllva.desktop.nativea2.core`로 맞춘다. 정상 helper 위치와 모델 선택 계약은 바꾸지 않는다. 기존 조립기 CLI에는 이 정상 QA ID 조합을 고르는 플래그가 없으므로, 실제 빌드 전 이 조합을 별도 검토한 테스트용 조립 단계에 명시한다. 기본 번들을 단순히 이름만 바꾸거나 설치된 제품을 복제하지 않는다.

조립은 기존 핀(arm64 CPython 3.12.15, Rust 1.100.1, 고정 wheel·SDK 의존성)과 잠긴 Cargo 캐시를 사용한다. `layout.json`의 실제 소스 커밋·arm64·최소 OS·바이너리/리소스 해시를 기록하고, 외부/내부 ID 및 helper 위치를 확인한다. `layout.json`의 배포 상태는 `"distribution_status": "not signed for distribution or notarized"`다. 기존 조립기는 런패스가 바뀐 arm64 바이너리에 로컬 ad-hoc 코드 무결성만 다시 부여할 수 있다. 이는 Developer ID 서명·공증·서명된 DMG 설치 검증이 아니다. 이 수락 절차에서 별도로 서명하거나 호스트 정책을 바꾸지 않으며, 정책에 막히면 그대로 기록한다.

## 합성 입력 및 읽기 전용 증거 도구

아래 seed와 스냅샷은 GUI를 시작하지 않는다. dev/pdf/web 테스트 의존성이 설치된 정확한 체크아웃에서 기존 오프라인 복원 계약을 한 번 실행한다. 작업 경로는 도구가 임의 이름의 0700 디렉터리로 만든다. 출력은 이 **합성 케이스 경로**다.

```bash
CASE="$(python -m scripts.macos_library_a2_fixture seed)" || exit 1
python -m scripts.macos_library_a2_fixture snapshot "$CASE" ordinary > "$CASE/evidence/seed-ordinary.json"
python -m scripts.macos_library_a2_fixture snapshot "$CASE" reference > "$CASE/evidence/seed-reference.json"
```

- `ordinary`는 처음 띄울 기본 **테스트** 라이브러리다. `reference`는 fixture 계약에서 만든 독립 대조용(네이티브 메뉴 산출물이 아님)이다. 네이티브 저장 대상은 새 `exports/a2-synthetic.syllvabackup`, 복원 대상은 별도 빈 `restores`의 새 자식 폴더다. seed에서 쓴 백업은 이미 폐기되어 네이티브 파일 대신 쓸 수 없다.
- 합성 기대값: 과목 `NET`, PDF `Lec.1 fixture.pdf`의 “First synthetic lecture page”, 전사 `fixture.txt`의 `[00:01:00] synthetic Korean 강의 기록.`, `Fixture exam`의 `Recorded note` / “The note is retained.”, 문항 Q1의 선택 1번 오답. 모두 테스트 기록이며 학교 자료가 아니다.
- 스냅샷은 케이스 내부 역할만 받는다. 각 항목의 상대 이름, 파일/디렉터리 유형, 장치·inode, 모드, 크기, 수정/상태변경 시간(ns), 파일 SHA-256을 출력한다. 읽기 자체로 갱신될 수 있는 atime은 비교하지 않는다. `ordinary`는 시드와 기본 동작 구간의 보조 보고서로 `logs`와 `tmp`를 제외한다. `ordinary-quiescent`는 같은 기본 라이브러리의 **전체 트리**를 읽으며 `logs`와 `tmp`도 비교한다. 두 역할을 섞어 비교하지 않는다. 이 도구는 실제 자료나 일반 홈을 대상으로 쓰지 않는다.
- 파일명·모드·해시·시각 비교는 **같은 객체의 전후** 비교다. 복원본과 활성 DB의 원시 해시가 같아야 하는 것은 아니다. 백업은 활성 DB를 분리/정리하고 메타데이터를 정규화한다. 실행 중 일반 DB를 SQLite로 다시 열거나 검사하지 말고, 아래처럼 일반 Core를 닫은 구간에 비교한다.

## 실제 조작 순서 (아직 미실행)

각 Finder 파일 패널에서는 폴더로 이동(⌘⇧G)으로 이 케이스 경로만 선택한다. 다른 위치나 최근 문서를 찾아 목록을 열지 않는다.

1. **격리·provenance.** 테스트 세션과 외부 통신 차단을 확인하고, 새 QA 식별자/체크섬, 케이스 경로가 모두 승인 범위인지 확인한다. QA 앱을 설치하거나 LaunchAgent를 추가하지 않는다. 승인된 테스트 세션 안에서만 아래처럼 QA 번들의 일반 실행 파일을 임시 터미널에서 직접 띄운다. 같은 번들의 다른 프로세스에 요청을 재사용하는 대신 실제 PID를 기록한다. 환경값은 보조 경계일 뿐 OS 사용자/VM 격리를 대신하지 않는다.

   ```bash
   # 승인된 격리 Mac 테스트 세션에서만. QA_APP은 위에서 대조한 새 QA 번들이다.
   env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin LANG=ko_KR.UTF-8 \
     HOME="$CASE/home" TMPDIR="$CASE/tmp" SYLLVA_DATA_DIR="$CASE/ordinary" \
     "$QA_APP/Contents/MacOS/syllva-shell"
   ```
2. **A2-01 네이티브 백업.** 기본 창에서 `자료 → 학습 라이브러리 백업…`. “암호화하지 않음” 설명과 전면 시트 확인. 먼저 파일 선택에서 취소한다. 목적지가 생기지 않고 기본 창/프로세스가 그대로인지 본다. 다시 열어 새 `$CASE/exports/a2-synthetic.syllvabackup`를 저장한다. 마지막 결과에서 완료를 확인하고 `snapshot "$CASE" archive`를 기록한다. 기존 합성 백업과 같은 이름을 다시 선택한다. macOS의 교체 확인이 나오면 **이 합성 백업에 한해서만** 계속 진행해 경로를 Syllva에 넘긴다. Syllva가 기존 파일을 거절하고 아카이브의 inode·모드·크기·해시·시각이 그대로일 때만 앱의 덮어쓰기 방지를 `PASS`로 기록한다. 교체 시트를 취소했거나 macOS가 경로를 넘기지 않았다면 앱의 거절은 `NOT RUN`이다. 결과 메뉴는 결과 확인만 하고 새 저장을 하지 않아야 한다.
3. **A2-02 새 폴더 복원.** `자료 → 새 폴더로 학습 라이브러리 복원…`, 방금 메뉴로 만든 백업을 골라 기존 `$CASE/restores`를 부모로 지정한다. 마지막 확인을 한 번 취소하고 자식 없음·정상 창 유지·백업 증거 불변을 확인한다. 다시 진행하여 안내된 **새 이름**으로 성공한다. 이름을 기록하고, 새 폴더에 DB·blobs·빈 0600 `db.lock`가 있고 WAL/SHM/journal은 없는지 본다. 기본 세션이 계속 활성이고 백업 보고서가 그대로인지 확인한다. 실제 게시 후 결과가 불명확하면 기존 폴더를 삭제하거나 덮어써 재시도하지 않는다.
4. **A2-03 열람 취소와 결정적 Busy.** `복원본 → 복원본 읽기 전용으로 열기…`에서 파일 패널 취소, 이어서 실제 새 폴더를 선택한 뒤 마지막 동의 취소를 각각 한다. 기본 창·Core PID는 유지되고 viewer는 없어야 한다. 이후 **같은 격리 세션**의 두 번째 테스트 터미널에서 아래처럼 합성 케이스 경로와 폴더 이름을 값으로 받아 기존 빈 잠금 파일을 읽기 전용으로 잠깐 잡는다. 기본 창에서 해당 복원본을 고르면 Busy/잠김 안내가 나고 기본 Core는 닫히지 않아야 한다. Enter로 helper를 끝낸다. 이 사례는 결정적인 외부 락 Busy이며 실제 다운로드/전사 작업 중의 클릭을 대신했다고 기록하지 않는다. 활성 백업 동시 시도를 추가하면 실행 중 메뉴가 보였을 때만 결과를 기록한다. 취소와 게시가 경합하면 최종 안내를 따르며, 타이밍을 놓쳤으면 미관측으로 남긴다.

   ```bash
   # 정확한 체크아웃에서. 첫 터미널에서 값만 복사하고 셸 명령을 붙여넣지 않는다.
   printf 'seed가 만든 합성 CASE 경로: '
   IFS= read -r CASE || exit 1
   printf 'Syllva가 표시한 새 폴더 이름만 (경로 제외): '
   IFS= read -r RESTORED_NAME || exit 1
   export CASE RESTORED_NAME
   python -m scripts.macos_library_a2_fixture hold-lock "$CASE" "$RESTORED_NAME"
   ```

5. **A2-04 정상 종료와 별도 읽기 전용 창.** 열린 편집 작업이 없는 상태에서 방금 복원한 폴더를 다시 선택하고 `기본 앱 닫고 열기`에 동의한다. 이전 기본 창과 일반 Core가 사라진 **뒤에** 읽기 전용 창만 나타나야 한다. 일반 Core의 종료를 관측하고 viewer가 뜬 뒤 `snapshot "$CASE" ordinary-quiescent`를 `ordinary-viewing.json`으로 저장한다. 종료 체크포인트는 비교 창에 넣지 않지만, 이 시점부터는 기본 라이브러리의 로그와 임시 파일까지 본다. 새 폴더의 `snapshot "$CASE" restored "$RESTORED_NAME"`는 마지막 동의 전과 viewer 종료 후에 캡처한다. PDF에 페이지 이미지와 예상 문장이 나타나고, 전사의 타임스탬프와 노트/오답 기록을 실제 창에서 읽을 수 있는지 본다. 편집·제출·Canvas·모델 설치 진입점이 없어야 한다. PDF 네이티브 이미지 렌더링의 PNG 바이트/타입은 Rust Quartz·응답 계약 증거와 연결한다. 화면 관측만으로 PNG MIME 헤더를 직접 관측했다고 쓰지 않는다.
6. **A2-05 수동 복귀·불변 확인.** 읽기 전용 창을 닫는다. viewer Core 없이 앱이 끝나고 기본 앱이 자동으로 뜨지 않아야 한다. viewer Core 종료 뒤, 정상 앱을 다시 띄우기 **전에** `snapshot "$CASE" ordinary-quiescent`를 `ordinary-before-reopen.json`에 저장한다. `ordinary-viewing.json`과 비교해 두 시점 사이의 기본 라이브러리 `logs`·`tmp`까지 불변인지 확인한다. 복원본의 전후 스냅샷과 백업 해시도 비교한다. 비교는 정렬된 JSON을 `cmp`하는 것으로 충분하다. 정상 앱을 **직접** 같은 테스트 경로로 다시 열어 기본 합성 과목과 자료가 여전히 열리는지 확인한다. 복원본이 기본 위치에 들어가거나 로그인/설정이 바뀌었다면 실패다.
7. **증거.** 사례별 `PASS / FAIL / NOT RUN`과 실제 단계, 소스 SHA, outer/helper ID, 번들 체크섬, OS/아키텍처, 로컬 시각, 별도 테스트 세션·루프백 외 차단 근거, 보여 준 실제 메뉴/창, 필요할 때 테스트 PID만 기록한다. 화면은 테스트 창만 캡처하고 정상 사용자 데이터나 경로는 수집하지 않는다. 텍스트·합성 체크섬은 저장할 수 있지만 백업 파일이나 raw 로그 자체는 공유하지 않는다. 실제 Installer, Finder 조작, signed/notarized 배포 체크는 해당 절차를 직접 수행한 경우에만 통과로 기록한다.
