# Canvas 첨부 원본 보관과 기존 전사문 연결

- 완결 수집에서 확인한 Canvas 공지 첨부와 모듈 파일만 대상으로 한다. 파일이 연결된 과목에 속하는지 다시 확인하고 지원 형식, 크기, 사용자 제한을 검사한다. 내려받은 길이와 Canvas 메타데이터를 다시 검증한 뒤에만 원본 바이트를 로컬 라이브러리에 보관한다. 보관에는 URL, 검증자 또는 토큰을 넣지 않는다.
- 보관 확인은 한 과목당 최대 20개 또는 45초이며, 다음 수집에서는 오래전에 확인한 파일부터 본다. 상태 화면은 현재 수집의 보관 확인 수, 대상 외, 실패와 미확인을 구분한다. 미확인은 아직 보관 확인이 끝나지 않았다는 뜻이다. 파일이 Canvas 목록에서 사라져도 저장된 원본을 이 수집 작업이 삭제하지 않는다.
- 현재 과목 연결의 가장 최근 수집이 완료된 경우에만 Canvas 모듈 목록에서 확인한 외부 도구(ExternalTool) 항목 수를 별도로 표시한다. 이는 외부 도구 항목 수이지 파일 수가 아니며, 첨부 원본 보관 비율에 포함하지 않는다. 외부 도구의 실행 주소나 원본은 보관하지 않는다.
- 기존 보관 원본과 같은 바이트는 새 버전을 만들지 않는다. 새 수정 시각이 확인되고 현재 원본에만 연결된 미검증 자료는 버전 체인을 만든다. 검증된 자료나 자동 교체 근거가 부족한 자료는 기존 자료를 바꾸지 않고 새 원본을 검토 대기열에 둔다. 검토 화면에서 사용자가 기존 검증 자료에 이 원본을 적용할 때만, 이미 보관한 바이트로 기존 수동 교체 경로를 실행한다. 적용 전 대상의 현재 버전과 최신 보관본을 다시 확인한다.
- 기존 전사문을 가져올 때는 정확한 녹화 날짜 제목, 주차, 명시된 학기 날짜를 바탕으로 같은 날짜의 세션에만 연결한다. 외부 도구 자료의 본문이나 녹음은 가져오지 않는다. 학기 날짜는 Canvas 과목을 연결할 때 받은 값이며, 이전 연결에 학기 날짜가 없으면 과목을 다시 연결하거나 수동으로 분류한다.
- 수집 시작 시 기존 달력은 닫힌다. 완결 수집에서 현재 프로필과 과목 연결에 대한 달력만 열린다. 불완전 수집, 날짜·주차 불일치, 모호한 세션은 자동 연결하지 않는다. 이 달력은 녹화 날짜를 기준으로만 쓰며, 강의자료가 실제로 다뤄진 차시 또는 시험 범위를 뜻하지 않는다.
- 지원 범위는 Canvas 기본 첨부와 기존 텍스트 전사문이다. LearningX 내부 자료, 음성에서 전사문 생성, 원본의 별도 폴더/Drive 내보내기는 후속이다.


## PDF changes in the return briefing

Newly stored PDF bytes and subsequent PDF content revisions appear separately
from Canvas module-list changes. Changing the filename or MIME label on the
same previously archived bytes is metadata-only and does not produce an alert. The displayed time describes
the collection, not the provider’s upload time. Restoring missing bytes that match
a prior receipt is not a new revision. A later unchanged check can still display
the last verified changes, marked as previous and scoped to the current link.
Earlier receipts that did not record a change are not backfilled. An unchecked
LearningX item does not become a verified local archive.
