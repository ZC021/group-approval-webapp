# 계정·그룹 권한 승인 자동화 웹앱

SaaS 사용 승인 요청을 운영자가 확인한 뒤 Microsoft Entra 그룹 반영까지 이어지도록 만든 작은 Python 웹앱입니다.

권한 요청은 사람이 승인해야 하지만, 승인 후 그룹을 수동으로 찾아 추가하는 과정은 누락과 실수가 생기기 쉬워서 dry-run 중심의 자동화 흐름으로 정리했습니다.

## 구현 범위

- 승인 요청 데이터를 읽어 표준 형태로 정리
- 요청된 서비스와 대상 그룹을 매핑하는 분류 로직 작성
- 운영자가 승인/반려를 선택할 수 있는 웹 화면 구성
- Microsoft Graph delegated OAuth 흐름 지원
- 기본값을 dry-run으로 두어 실제 그룹 변경 전 결과를 먼저 확인하도록 설계
- unittest 기반 테스트 작성

## 폴더별 설명

- `app.py`: 운영자 화면, SQLite 상태 저장, 승인/반려 API를 담당하는 메인 앱입니다.
- `core.py`: 요청 분류, 대상 그룹 매핑, dry-run 결과 생성 같은 핵심 로직입니다.
- `graph_client.py`: Microsoft Graph delegated OAuth와 그룹 반영 호출을 담당합니다.
- `amaranth_ingest.py`: 승인 문서 데이터를 가져와 앱에서 쓰기 좋은 형태로 정리합니다.
- `amaranth_live.py`: 실제 승인 데이터 동기화 흐름을 담당하는 실행 코드입니다.
- `config/`: Entra tenant, app registration, group id 예시 설정이 들어 있습니다.
- `tests/`: 요청 분류, 승인/반려, dry-run, 인증 상태 처리를 검증하는 테스트입니다.
- `run.sh`: 로컬 실행을 편하게 하기 위한 스크립트입니다.

## 실행 방법

```bash
cp config/entra.env.example config/entra.env
python3 app.py
```

브라우저에서 `http://127.0.0.1:8787`로 접속합니다.

실제 Entra와 연결하려면 tenant, app registration, group id를 개인 설정 파일에 넣어야 합니다. 이 파일은 git에 올리지 않습니다.

## 안전 장치

- 기본값은 `SAAS_GROUP_APPLY=0`입니다.
- 이 상태에서는 승인 처리 결과만 기록하고 실제 그룹 멤버십은 바꾸지 않습니다.
- 운영자가 대상 사용자와 그룹을 확인한 뒤에만 `SAAS_GROUP_APPLY=1`로 전환하는 흐름을 전제로 했습니다.

## 검증 방법

```bash
python3 -m unittest discover -s tests
```

## 공개 범위

사내 권한 처리 흐름을 공개용으로 비식별화한 저장소입니다. 실제 승인 문서, 사용자 계정, 그룹 ID, tenant 정보, 토큰은 포함하지 않습니다.

2년차 주니어가 설명하기 좋게, “수동 처리의 실수 가능성을 어떻게 줄였는지”와 “실제 반영 전 dry-run으로 어떻게 확인했는지”를 중심으로 정리했습니다.
