#!/usr/bin/env python3
"""Live Amaranth collector for SaaS group requests.

Optionally loads a local Amaranth approval-sync client module and reads the
reference inbox in read-only mode. It normalizes selected checkbox labels into
SaaS products, then creates PENDING_REVIEW requests through app.upsert_request.
"""
from __future__ import annotations
import importlib.util
import re
import sys
from datetime import timedelta
from pathlib import Path

import graph_client as gc

ROOT = Path(__file__).resolve().parent
CFG = gc.load_config()
# Optional read-only Amaranth collector module path.
SYNC_MODULE = CFG.get("AMARANTH_SYNC_MODULE", "amaranth_approval_sync.py")

SUBSCRIPTION_FORM = "[계정] 구독형 서비스 계정사용 신청서"
MCP_FORM = "[보안] MCP 연동 신청서"
COMPLETE_STATUSES = {"종결", "완료", "approved", "complete", "completed"}
CANON_LABEL = {"claude_premium": "Claude Premium", "claude_standard": "Claude Standard",
               "notion": "Notion", "mcp": "mcp", "claude": "claude"}

_AAS = None


def _aas():
    global _AAS
    if _AAS is None:
        path = Path(SYNC_MODULE)
        if not path.exists():
            raise RuntimeError("Amaranth 수집 모듈 없음: %s (AMARANTH_SYNC_MODULE 설정)" % path)
        spec = importlib.util.spec_from_file_location("amaranth_approval_sync", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        _AAS = mod
    return _AAS


def _norm(s):
    return re.sub(r"\s+", "", (s or "").strip().lower())


def checked_labels(html):
    """선택된(checked) 체크박스의 라벨 텍스트만 추출. name 속성은 엉터리라 라벨로 판정."""
    out = []
    for mt in re.finditer(r'<input[^>]*type="?checkbox"?[^>]*>(?:&nbsp;|\s)*([^<&]+)', html or "", re.I):
        if "checked" in mt.group(0).lower():
            lab = re.sub(r"\s+", " ", mt.group(1)).strip()
            if lab:
                out.append(lab)
    return out


def products_in_doc(form_name, title, checked):
    """문서가 요청하는 in-scope 제품 목록(중복 제거, 순서 유지)."""
    if "mcp연동" in _norm(form_name) or "mcp연동" in _norm(title):
        return ["mcp"]
    prods = []
    for lab in checked:
        low = lab.lower()
        if "claude premium" in low:
            prods.append("claude_premium")
        elif "claude standard" in low:
            prods.append("claude_standard")
        elif low.strip() == "notion":
            prods.append("notion")
    if not prods:  # 체크박스로 못 찾으면 제목/폼명 보조판정
        import core
        det = core.detect_product(form_name, title, "", checked)
        if det.get("product"):
            prods.append(det["product"])
    seen, out = set(), []
    for p in prods:
        if p in ("claude_standard", "claude_premium", "notion", "mcp", "claude") and p not in seen:
            seen.add(p); out.append(p)
    return out


def collect(lookback_days=None, completed_only=True, limit=200, page_cap=20):
    """수집 실행. returns {created, docs_in_scope, skipped, pages}."""
    import app  # lazy (app imports amaranth_live lazily too)
    if lookback_days is None:
        lookback_days = int(CFG.get("AMARANTH_LOOKBACK_DAYS", "14"))
    m = _aas()
    cfg = m.build_config()
    client = m.ApprovalApiClient(cfg)
    boxes = m.map_menu_ids(client.fetch_box_list())
    box = boxes.get("60")
    if not box:
        raise RuntimeError("수신참조함(box 60) 없음")
    menu_id = box["menuId"]
    from_dt = (m.utc_now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    to_dt = m.utc_now().strftime("%Y-%m-%d")
    want = {_norm(SUBSCRIPTION_FORM), _norm(MCP_FORM)}
    created = scanned = skipped = 0
    page = 1
    while page <= page_cap and scanned < limit:
        body = {"menuId": menu_id, "fromDt": from_dt, "toDt": to_dt, "pageSize": "100", "keyWord": "",
                "readYN": "", "operYN": "", "searchKind": "1", "searchEmpSeq": [],
                "docStsList": [{"docSts": c} for c in m.DEFAULT_DOC_STATUS_CODES],
                "page": str(page), "sort": "30", "langCode": "kr", "companyInfo": {"compSeq": cfg.comp_seq}}
        payload = {"header": {"empSeq": cfg.emp_seq, "groupSeq": cfg.group_seq}, "body": body}
        resp = client.post_json(cfg.a02_url, payload, auth=client.resolve_read_auth())
        items = m.find_first_key(resp, ("eaDocList", "list", "docList", "items"))
        if not isinstance(items, list) or not items:
            break
        for raw in items:
            if not isinstance(raw, dict):
                continue
            nd = m.normalize_doc_item(raw, box_code="60", menu_id=menu_id)
            if _norm(nd.get("formName")) not in want:
                continue
            status = (nd.get("docStatus") or "").strip()
            if completed_only and status not in COMPLETE_STATUSES and status.lower() not in COMPLETE_STATUSES:
                skipped += 1
                continue
            doc_id = str(nd.get("docId") or "")
            if not doc_id:
                skipped += 1
                continue
            detail = client.fetch_detail(doc_id=doc_id)
            checked = checked_labels(str(detail.get("contents") or ""))
            prods = products_in_doc(nd.get("formName", ""), nd.get("docTitle", ""), checked)
            scanned += 1
            if not prods:
                skipped += 1
                continue
            for prod in prods:
                key = doc_id if len(prods) == 1 else (doc_id + ":" + prod)
                app.upsert_request({
                    "doc_id": key, "doc_no": str(nd.get("docNo") or ""),
                    "doc_title": nd.get("docTitle", ""), "form_name": nd.get("formName", ""),
                    "applicant_name": nd.get("createdBy", ""), "dept_name": nd.get("deptName", ""),
                    "contents_text": "", "checked_labels": [CANON_LABEL[prod]],
                })
                created += 1
        if len(items) < 100:
            break
        page += 1
    return {"created": created, "docs_in_scope": scanned, "skipped": skipped, "pages": page}


if __name__ == "__main__":
    import json
    print(json.dumps(collect(lookback_days=int(sys.argv[1]) if len(sys.argv) > 1 else 14), ensure_ascii=False))
