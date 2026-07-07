"""Pure decision logic for SaaS group approval — fully unit-testable (no Graph/IO).

- detect_product(): which SaaS product/tier an Amaranth approval is for.
- resolve_group(): product -> target/other Entra group id (from config).
- classify_and_plan(): given live membership, classify new/duplicate/upgrade/downgrade
  and compute the exact add/remove actions (idempotent; tier switch = remove old + add new).
"""
from __future__ import annotations

PREMIUM_VALUES = ("claude premium", "premium", "프리미엄", "프리미어")
STANDARD_VALUES = ("claude standard", "standard", "스탠다드", "스탠더드", "표준")
CLAUDE_HINTS = ("claude", "클로드")
NOTION_HINTS = ("notion", "노션")
MCP_HINTS = ("mcp 연동", "mcp연동", "model context protocol", "mcp")


def _has(words, *texts) -> bool:
    return any(w in t for w in words for t in texts if t)


def detect_product(form_name: str = "", doc_title: str = "", contents_text: str = "", checked_labels=None) -> dict:
    """Return {product, tier, ambiguous}. product in
    {claude_standard, claude_premium, claude, notion, mcp, None}. 'claude'+ambiguous=True
    means tier could not be decided automatically -> operator must choose."""
    label_blob = " ".join(str(x).lower() for x in (checked_labels or []))
    blob = " ".join(x.lower() for x in (form_name, doc_title, contents_text) if x)
    if _has(MCP_HINTS, label_blob, blob):
        return {"product": "mcp", "tier": None, "ambiguous": False}
    if _has(NOTION_HINTS, label_blob, blob):
        return {"product": "notion", "tier": None, "ambiguous": False}
    if _has(CLAUDE_HINTS, label_blob, blob):
        for scope in (label_blob, blob):  # labels (authoritative form choice) win over free text
            prem = _has(PREMIUM_VALUES, scope)
            std = _has(STANDARD_VALUES, scope)
            if prem and not std:
                return {"product": "claude_premium", "tier": "premium", "ambiguous": False}
            if std and not prem:
                return {"product": "claude_standard", "tier": "standard", "ambiguous": False}
        return {"product": "claude", "tier": None, "ambiguous": True}
    return {"product": None, "tier": None, "ambiguous": False}


def resolve_group(product: str, cfg: dict) -> tuple[str, str]:
    """Return (target_group_id, other_group_id). other is the opposite Claude tier
    (for upgrade/downgrade) or '' for notion/mcp. Empty target => not configured."""
    ids = {
        "claude_standard": cfg.get("CLAUDE_STANDARD_MS_GROUP_ID", "") or "",
        "claude_premium": cfg.get("CLAUDE_PREMIUM_MS_GROUP_ID", "") or "",
        "notion": cfg.get("NOTION_MS_GROUP_ID", "") or "",
        "mcp": cfg.get("MCP_MS_GROUP_ID", "") or "",
    }
    target = ids.get(product, "")
    other = ""
    if product == "claude_premium":
        other = ids["claude_standard"]
    elif product == "claude_standard":
        other = ids["claude_premium"]
    return target, other


def classify_and_plan(product: str, target_gid: str, other_gid: str, in_target: bool, in_other: bool) -> tuple[str, list]:
    """Return (classification, actions). actions = list of ('add'|'remove', group_id).
    Idempotent: derived purely from desired-end-state vs live membership."""
    actions: list = []
    if other_gid and in_other:
        actions.append(["remove", other_gid])
    if not in_target:
        actions.append(["add", target_gid])

    if in_target and other_gid and in_other:
        classification = "cleanup"          # already in target but stale in other -> just remove other
    elif in_target:
        classification = "duplicate"        # already correct -> no-op (actions empty)
    elif other_gid and in_other:
        classification = "upgrade" if product == "claude_premium" else "downgrade"
    else:
        classification = "new"
    return classification, actions
