#!/usr/bin/env python3
"""Amaranth 승인 → 요청 수집 어댑터 (decoupled).

웹 우선 구현: 라이브 Amaranth API(자체 토큰/AES 키 필요)에 직접 묶지 않고,
승인 항목 JSON 스냅샷을 입력으로 받아 Claude/Notion/MCP 신청만 골라
app.upsert_request()로 PENDING_REVIEW 행을 만든다.

입력 JSON 형식(둘 다 허용):
  - 항목 리스트:           [ {item}, {item}, ... ]
  - 래핑 객체:             {"items":[...]} | {"tasks":[...]} | {"data":[...]}
각 item 의 키는 여러 별칭을 허용한다(아마란스 스냅샷/수동 입력 모두 흡수):
  doc_id   ← doc_id|docId|docSeq|id
  doc_no   ← doc_no|docNo
  title    ← doc_title|title|docTitle|subject
  form     ← form_name|formName|form|template
  name     ← applicant_name|applicant|createdBy|empName|name|drafterName
  dept     ← dept_name|dept|deptName|department
  text     ← contents_text|contents|content|body|summary
  labels   ← checked_labels|checkedLabels|choices  (리스트 또는 콤마문자열)

CLI:
  python3 amaranth_ingest.py snapshot.json          # 수집 실행
  python3 amaranth_ingest.py snapshot.json --dry    # 분류만 출력(DB 미기록)
"""
from __future__ import annotations
import json, sys
from pathlib import Path

import core

# Claude/Notion/MCP 관련 신청만 통과시키는 1차 키워드 게이트(폼명+제목+본문 기준)
RELEVANT_HINTS = core.CLAUDE_HINTS + core.NOTION_HINTS + core.MCP_HINTS + ("claude", "클로드", "notion", "노션", "mcp")


def _first(d: dict, *keys, default=""):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def _labels(d: dict):
    v = _first(d, "checked_labels", "checkedLabels", "choices", default=None)
    if v is None:
        return None
    if isinstance(v, str):
        return [s.strip() for s in v.split(",") if s.strip()]
    if isinstance(v, (list, tuple)):
        return [str(s) for s in v]
    return None


def normalize(item: dict) -> dict:
    return {
        "doc_id": str(_first(item, "doc_id", "docId", "docSeq", "id")),
        "doc_no": str(_first(item, "doc_no", "docNo")),
        "doc_title": str(_first(item, "doc_title", "title", "docTitle", "subject")),
        "form_name": str(_first(item, "form_name", "formName", "form", "template")),
        "applicant_name": str(_first(item, "applicant_name", "applicant", "createdBy", "empName", "name", "drafterName")),
        "dept_name": str(_first(item, "dept_name", "dept", "deptName", "department")),
        "contents_text": str(_first(item, "contents_text", "contents", "content", "body", "summary")),
        "checked_labels": _labels(item),
    }


def is_relevant(f: dict) -> bool:
    blob = " ".join([f.get("form_name", ""), f.get("doc_title", ""), f.get("contents_text", "")] + (f.get("checked_labels") or [])).lower()
    return any(h.lower() in blob for h in RELEVANT_HINTS)


def load_items(path: Path) -> list:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        for k in ("items", "tasks", "data", "approvals", "list"):
            if isinstance(raw.get(k), list):
                return raw[k]
        return [raw]
    return raw if isinstance(raw, list) else []


def ingest(path, dry=False, cfg=None):
    """Returns (collected, skipped, rows). dry=True 면 DB 미기록."""
    items = load_items(Path(path))
    collected, skipped, rows = 0, 0, []
    upsert = None
    if not dry:
        import app  # lazy: app imports graph_client (config required)
        upsert = app.upsert_request
        cfg = cfg or app.CFG
    else:
        import graph_client
        cfg = cfg or graph_client.load_config()
    for item in items:
        f = normalize(item)
        if not f["doc_id"]:
            skipped += 1
            continue
        if not is_relevant(f):
            skipped += 1
            continue
        det = core.detect_product(f["form_name"], f["doc_title"], f["contents_text"], f["checked_labels"])
        target, other = core.resolve_group(det["product"], cfg) if det["product"] else ("", "")
        rows.append({"doc_id": f["doc_id"], "applicant": f["applicant_name"], "product": det["product"],
                     "tier": det["tier"], "ambiguous": det["ambiguous"], "target_group": target or "(미설정)"})
        if not dry:
            upsert(f)
        collected += 1
    return collected, skipped, rows


def main(argv):
    if not argv:
        print(__doc__); return 2
    dry = "--dry" in argv
    path = [a for a in argv if not a.startswith("--")][0]
    collected, skipped, rows = ingest(path, dry=dry)
    print("%s: collected=%d skipped=%d" % ("DRY" if dry else "INGEST", collected, skipped))
    for r in rows:
        print("  %-12s %-8s product=%-15s tier=%-9s ambiguous=%s → %s" % (
            r["doc_id"], r["applicant"], r["product"], r["tier"] or "-", r["ambiguous"], r["target_group"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
