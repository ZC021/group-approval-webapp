"""App-level flow tests (state machine + delegated executor + ingest + audit).

Uses a temp DB and a fake delegated Graph (no network), so the full
confirm→approve→Entra path is exercised deterministically.
Run: python3 -m unittest discover -s tests
"""
import json, os, sys, tempfile, pathlib, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app, core, amaranth_ingest, graph_client as gc


class FakeGraph:
    """In-memory stand-in for the delegated GraphClient."""
    def __init__(self):
        self.members = set()      # (group_id, user_id)
        self.calls = []           # [('add'|'remove', group_id)]
        self.raise_on_add = False

    def find_user_by_email(self, email):
        uid = "u-" + email.split("@")[0]
        return {"id": uid, "displayName": "Display-" + uid, "mail": email, "userPrincipalName": email}

    def is_member(self, gid, uid):
        return (gid, uid) in self.members

    def add_group_member(self, gid, uid):
        if self.raise_on_add:
            raise gc.GraphError("Graph 403 POST: Insufficient privileges to complete the operation.")
        self.calls.append(("add", gid)); self.members.add((gid, uid))

    def remove_group_member(self, gid, uid):
        self.calls.append(("remove", gid)); self.members.discard((gid, uid))


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        app.DB_PATH = pathlib.Path(self.tmp) / "t.sqlite3"
        app.init_db()
        self.fake = FakeGraph()
        self._cg, self._as, self._apply, self._cfg = gc.cached_graph, gc.auth_status, app.APPLY, app.CFG
        app.CFG = dict(app.CFG, CLAUDE_STANDARD_MS_GROUP_ID="STD", CLAUDE_PREMIUM_MS_GROUP_ID="PREM", NOTION_MS_GROUP_ID="", MCP_MS_GROUP_ID="")
        gc.cached_graph = lambda cfg: self.fake
        gc.auth_status = lambda cfg: {"logged_in": True, "name": "Operator", "upn": "operator@example.com"}
        app.APPLY = False
        self.STD = app.CFG.get("CLAUDE_STANDARD_MS_GROUP_ID")
        self.PREM = app.CFG.get("CLAUDE_PREMIUM_MS_GROUP_ID")

    def tearDown(self):
        gc.cached_graph, gc.auth_status, app.APPLY, app.CFG = self._cg, self._as, self._apply, self._cfg

    def row(self, d):
        with app.connect() as c:
            return c.execute("SELECT * FROM requests WHERE doc_id=?", (d,)).fetchone()

    # --- ingest / detection ---
    def test_upsert_resolves_premium_group(self):
        app.upsert_request({"doc_id": "P", "doc_title": "Claude Premium 신청", "form_name": "claude premium", "applicant_name": "Sample User", "contents_text": "premium"})
        r = self.row("P")
        self.assertEqual(r["product"], "claude_premium")
        self.assertEqual(r["target_group_id"], self.PREM)
        self.assertEqual(r["other_group_id"], self.STD)
        self.assertEqual(r["status"], "PENDING_REVIEW")

    def test_ingest_filters_relevant(self):
        snap = pathlib.Path(self.tmp) / "snap.json"
        snap.write_text(json.dumps({"items": [
            {"docId": "A", "title": "[계정] Claude Premium 사용 신청", "createdBy": "Applicant A"},
            {"docId": "B", "title": "Notion 워크스페이스", "createdBy": "Applicant B"},
            {"docId": "C", "title": "연차 휴가 신청서", "createdBy": "Out of Scope"},
            {"docId": "", "title": "Claude", "createdBy": "No Id"},
        ]}, ensure_ascii=False), encoding="utf-8")
        collected, skipped, rows = amaranth_ingest.ingest(snap, dry=True, cfg=app.CFG)
        self.assertEqual(collected, 2)
        self.assertEqual(skipped, 2)
        self.assertEqual(sorted(x["product"] for x in rows), ["claude_premium", "notion"])

    # --- guards ---
    def test_confirm_blocked_when_group_unconfigured(self):
        app.upsert_request({"doc_id": "N", "doc_title": "Notion 신청", "form_name": "notion", "applicant_name": "Sample User", "contents_text": "notion"})
        ok, msg = app.confirm_user("N", "operator@example.com", "op")
        self.assertFalse(ok)
        self.assertIn("대상 그룹 미설정", msg)

    # --- new: confirm + dry-run approve makes no Graph changes ---
    def test_new_confirm_then_dryrun_approve(self):
        app.upsert_request({"doc_id": "P", "doc_title": "Claude Premium", "form_name": "claude premium", "applicant_name": "Sample User", "contents_text": "premium"})
        ok, _ = app.confirm_user("P", "operator@example.com", "op")
        self.assertTrue(ok)
        r = self.row("P")
        self.assertEqual(r["status"], "USER_CONFIRMED")
        self.assertEqual(r["classification"], "new")
        self.assertEqual(json.loads(r["planned_actions"]), [["add", self.PREM]])
        ok, _ = app.approve("P", "op")
        r = self.row("P")
        self.assertEqual(r["status"], "DONE")
        self.assertIn("DRY_RUN", r["last_result"])
        self.assertEqual(self.fake.calls, [])   # dry-run = no changes

    # --- upgrade: remove(STD)+add(PREM), apply + idempotent re-approve ---
    def test_upgrade_apply_and_idempotent(self):
        self.fake.members.add((self.STD, "u-up"))
        app.upsert_request({"doc_id": "U", "doc_title": "Claude Premium 업그레이드", "form_name": "claude premium", "applicant_name": "Upgrade User", "contents_text": "premium"})
        app.confirm_user("U", "up@example.com", "op")
        r = self.row("U")
        self.assertEqual(r["classification"], "upgrade")
        self.assertEqual(json.loads(r["planned_actions"]), [["remove", self.STD], ["add", self.PREM]])
        app.APPLY = True
        app.approve("U", "op")
        self.assertEqual(self.fake.calls, [("remove", self.STD), ("add", self.PREM)])
        self.assertIn((self.PREM, "u-up"), self.fake.members)
        self.assertNotIn((self.STD, "u-up"), self.fake.members)
        # re-approve from RETRY -> idempotent no-op (duplicate)
        with app.connect() as c:
            c.execute("UPDATE requests SET status='RETRY' WHERE doc_id='U'"); c.commit()
        self.fake.calls = []
        app.approve("U", "op")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.row("U")["classification"], "duplicate")

    # --- failure surfaces Graph reason into RETRY/audit ---
    def test_graph_failure_surfaces_reason(self):
        self.fake.raise_on_add = True
        app.upsert_request({"doc_id": "E", "doc_title": "Claude Premium", "form_name": "claude premium", "applicant_name": "Sample User", "contents_text": "premium"})
        app.confirm_user("E", "operator@example.com", "op")
        app.APPLY = True
        ok, msg = app.approve("E", "op")
        self.assertFalse(ok)
        r = self.row("E")
        self.assertEqual(r["status"], "RETRY")
        self.assertIn("Insufficient privileges", r["last_result"])
        self.assertIn("Insufficient privileges", msg)
        with app.connect() as c:
            a = c.execute("SELECT message FROM audit WHERE doc_id='E' AND event='GRAPH_FAILED'").fetchone()
        self.assertIsNotNone(a)
        self.assertIn("Insufficient privileges", a["message"])

    # --- reject ---
    def test_reject(self):
        app.upsert_request({"doc_id": "R", "doc_title": "Claude Premium", "form_name": "claude premium", "applicant_name": "Sample User", "contents_text": "premium"})
        ok, _ = app.reject("R", "op")
        self.assertTrue(ok)
        self.assertEqual(self.row("R")["status"], "REJECTED")

    # --- rendering smoke ---
    def test_render_and_audit(self):
        app.upsert_request({"doc_id": "P", "doc_title": "Claude Premium", "form_name": "claude premium", "applicant_name": "Sample User", "contents_text": "premium"})
        h = app.render("x")
        self.assertIn("SaaS 그룹 승인", h)
        self.assertIn("Sample User", h)
        self.assertIn("Claude Premium", h)
        app.confirm_user("P", "operator@example.com", "op"); app.approve("P", "op")
        a = app.render_audit("")
        self.assertIn("감사 로그", a)
        self.assertIn("P", a)


if __name__ == "__main__":
    unittest.main()
