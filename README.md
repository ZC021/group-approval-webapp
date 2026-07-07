# Group Approval Webapp

A small Python web app for turning SaaS access requests into operator-approved Microsoft Entra group updates.

## Problem

Internal SaaS access usually starts in an approval form and ends with someone manually adding users to Entra groups. That manual step is easy to miss, hard to audit, and risky when the wrong group is selected.

This app keeps the human approval step, but automates the repetitive group-sync work after the operator reviews the request.

## Architecture

- `amaranth_live.py` / `amaranth_ingest.py` normalize approval-intake records.
- `core.py` classifies the requested product and maps it to a configured Entra group object ID.
- `app.py` serves the operator dashboard, stores request/audit state in SQLite, and requires an explicit approve/reject action.
- `graph_client.py` uses Microsoft Graph delegated OAuth. It supports browser auth-code login and device-code login for CLI/server use.

No third-party Python packages are required for the core app or tests.

## Dry-run safety design

Group writes are disabled by default. Leave `SAAS_GROUP_APPLY=0` while validating configuration; approvals will record what would happen without changing Entra membership. Set `SAAS_GROUP_APPLY=1` only after an operator confirms the planned target user and group.

## Run locally

```bash
cp config/entra.env.example config/entra.env
# Edit config/entra.env with your tenant, app registration, and group IDs.
python3 app.py
```

Open `http://127.0.0.1:8787`.

For delegated Microsoft Graph auth, sign in from the dashboard or start the device-code flow exposed by the app. Keep token/cache files out of git.

## Tests

```bash
python3 -m unittest discover -s tests
```

The public test suite covers request classification, approval/rejection flow, dry-run behavior, auth-state handling, and audit output.

## Sanitization / 공개 범위

사내 프로젝트를 공개용으로 정리(비식별화)한 저장소입니다. 회사명·내부 데이터·운영 환경 정보(호스트명·내부 주소·계정)는 포함하지 않으며, 예시 데이터는 전부 합성(synthetic)입니다. 세부 구현과 운영 경험은 면접에서 상세히 설명할 수 있습니다.

This is a sanitized public export of an internal project. It contains no company names, internal data, or production environment details (hostnames, internal addresses, accounts); all sample data is synthetic.
