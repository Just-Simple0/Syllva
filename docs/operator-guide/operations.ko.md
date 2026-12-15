# 운영과 복구

[English](operations.md) · [운영자 가이드](README.ko.md)

## 일반 상태 확인

다음부터 시작합니다.

```bash
syllva doctor
syllva status
syllva jobs --limit 20
```

그 다음 의도적으로 bounded work를 실행합니다.

```bash
syllva sync --max-jobs 20
syllva process --max-jobs 20
syllva run --max-jobs 20
```

`syllva retry <job-id>`는 실패 원인을 이해한 뒤 사용하세요. `syllva reprocess <entity-id>`는 명시적 운영자 동작이며 불확실한 외부 상태를 숨기는 용도로 사용하지 않습니다.

## Single active worker

worker mutation 명령은 local single-active-worker lock을 공유합니다. 두 번째 process가 다른 worker가 활성 상태라고 보고하면 진행을 위해 lock을 우회하지 마세요. 먼저 기존 owner/process를 조사합니다.

이 lock은 local process safety이며 distributed lease가 아닙니다.

## Scheduler

저장소에는 다음 파일이 있습니다.

- `deployment/macos/com.syllva.uls.plist`
- `deployment/windows/uls-task.xml`

절대 경로를 수정하고 scheduler 등록 전 수동 `syllva run` 동작을 검증하세요. scheduled process는 interactive shell environment를 자동 상속하지 않을 수 있으므로 credential 공급을 private OS/service mechanism으로 명시적으로 처리해야 합니다.

선택적 LMS schedule은 별도 gate 통과 전 활성화하지 않습니다.

## 학습실 단권화

**학습실 · 단권화**에서 확정된 시험을 선택한 뒤 단원 제목, 본문,
수정 이유와 근거 페이지 또는 전사 시간 구간을 입력합니다.
**변경 미리보기**로 전후 내용을 비교한 후 **이 단원에 저장**을
선택하세요. 다른 단원과 이전에 저장한 본문은 바뀌지 않습니다.

시험 범위나 원본이 바뀌면 이전 본문은 남고 근거만 재확인 대상으로
표시됩니다. 새 범위를 확정한 뒤 해당 단원에서 근거를 다시 선택하세요.
시험별 최대 24개 단원과 단원별 근거 한 곳을 지원합니다. 시험 목록에서
이전 시험을, 근거 목록에서 다음 근거 구간을 더 볼 수 있습니다.
AI 작성과 PDF 내보내기는 포함되지 않습니다.

## 데스크톱 v2 라이브러리 백업과 복구

데스크톱 라이브러리의 같은 데이터 폴더에 `state.sqlite3`과 `blobs/`가
있습니다. SQLite 스냅샷에는 `blobs/`의 강의자료 원본과 근거 파일이
포함되지 않습니다. 보관 PDF 한 건을 따로 저장해도 라이브러리나 학습
기록 전체가 백업되지는 않습니다.

1. Syllva를 종료하고 해당 데이터 폴더에 쓰는 다른 Core도 모두 중지합니다.
   다시 실행하기 전에 SQLite 스냅샷을 만들고 같은 시점의 `blobs/`를 복사합니다.
2. 기존 데이터 폴더는 보존합니다. 비어 있는 별도 데이터 폴더에 스냅샷을
   `state.sqlite3`으로, 파일 폴더를 `blobs/`로 놓습니다. 같은 버전의 테스트용
   Core는 별도 자격 증명 저장소를 쓰는 OS 계정이나, 운영 자격 증명 저장소를
   공유하지 않는 가상 머신에서 실행합니다. 복원 폴더와 복사한 파일은 테스트
   계정 소유로 만들고 비공개 권한을 유지합니다. 원본 라이브러리의 소유권은
   바꾸지 않습니다. `SYLLVA_DATA_DIR`에는 이 복원 사본의 폴더를 지정하세요.
   데이터 폴더만 바꿔도 자격 증명 저장소는 분리되지 않습니다.
   오프라인이어도 Core가 시작될 때 대기 중인 Canvas 연결의 자격 증명을
   OS 저장소에서 삭제할 수 있습니다.
3. 외부 서비스 연결 없이 보관 PDF 원본, 전사 발췌, 제출한 연습 기록과
   근거를 각각 확인합니다. DB만 복구하면 기록이 남아도 누락된 근거 파일은
   볼 수 없습니다.

백업 사본은 비공개로 보관하세요. 이 절차는 OS 자격 증명, 애초에 보관하지
않은 자료, 원격 서비스 상태를 복원하지 않습니다. 아래는 기존 워커 기반
작업의 백업과 복구 절차입니다.

## 백업

다음을 함께 백업합니다.

- `config.yaml` (secret은 내장하지 않음);
- metadata-only `sources.json`;
- 안전한 SQLite backup mechanism으로 만든 SQLite state.

WAL write가 활성화된 상태에서 main SQLite file만 복사하는 것을 완전한 백업으로 가정하지 마세요. credential은 Syllva archive 안이 아니라 OS secret storage에서 별도 백업합니다.

## 복구

1. worker scheduler와 MCP process를 중지합니다.
2. 현재 상태를 별도 recovery copy로 보존합니다.
3. 선택한 config/state를 함께 복원합니다.
4. `syllva status`, `syllva doctor`를 실행합니다.
5. 제한된 source/context smoke check를 수행합니다.
6. 자동화 활성화 전 복원된 local provenance와 Drive/Notion 상태를 reconcile합니다.

과거 SQLite DB를 복원해도 외부 provider나 human approval이 되돌아가는 것은 아닙니다.

## 외부 결과가 불명확할 때

provider mutation timeout이나 응답 유실이 발생하면 readback으로 확인하기 전까지 결과를 unknown으로 처리합니다. “요청이 오류를 반환했다”를 곧바로 “외부 write가 절대 발생하지 않았다”로 바꾸지 않습니다.

### AI 도움을 받은 연습 문항 검토

학습실에서 범위가 확정된 시험과 근거 구간을 선택하고 초안 요청문을 미리 봅니다.
Syllva는 자료를 AI에 보내거나 자동 복사하지 않습니다. 다른 도구에 붙여넣기 전에
강의자료를 공유해도 되는지 확인하세요. 반환된 한 문항의 JSON을 붙여넣고 미리 본 뒤
빈 입력란에 채울 수 있습니다. 문제, 정답, 근거를 직접 확인한 뒤 저장하세요.
범위가 만료되거나 근거 구간이 바뀌거나 다른 세션이 되면 그 초안을 저장할 수 없습니다.
AI 초안은 새 원본 근거가 아닙니다.

동결 v2 명세 §11.2와 §16 항목 10에 따라 기존 외부 LLM 어댑터는 비활성이고,
자동 호출 경로는 별도 설계 결정 대상입니다. 이 기능은 어댑터를 재활성화하거나 모델을 선택하지 않습니다.
