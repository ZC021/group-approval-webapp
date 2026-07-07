import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import detect_product, resolve_group, classify_and_plan

CFG = {
    "CLAUDE_STANDARD_MS_GROUP_ID": "STD", "CLAUDE_PREMIUM_MS_GROUP_ID": "PREM",
    "NOTION_MS_GROUP_ID": "", "MCP_MS_GROUP_ID": "",
}

class DetectProductTest(unittest.TestCase):
    def test_label_premium_wins(self):
        self.assertEqual(detect_product(checked_labels=["Claude Premium"])["product"], "claude_premium")
    def test_label_standard(self):
        self.assertEqual(detect_product(checked_labels=["Claude Standard"])["product"], "claude_standard")
    def test_text_premium(self):
        self.assertEqual(detect_product(doc_title="[계정] Claude Premium 사용 신청")["product"], "claude_premium")
    def test_text_standard(self):
        self.assertEqual(detect_product(contents_text="클로드 스탠다드 신청합니다")["product"], "claude_standard")
    def test_both_tier_words_ambiguous(self):
        r = detect_product(contents_text="Claude Standard 에서 Premium 으로 전환")
        self.assertEqual(r["product"], "claude"); self.assertTrue(r["ambiguous"])
    def test_label_beats_ambiguous_text(self):
        r = detect_product(contents_text="standard 에서 premium 전환", checked_labels=["Claude Premium"])
        self.assertEqual(r["product"], "claude_premium")
    def test_notion(self):
        self.assertEqual(detect_product(doc_title="Notion 계정 신청")["product"], "notion")
    def test_mcp(self):
        self.assertEqual(detect_product(form_name="[보안]MCP 연동 신청서")["product"], "mcp")
    def test_none(self):
        self.assertIsNone(detect_product(doc_title="한컴오피스 신청")["product"])

class ResolveGroupTest(unittest.TestCase):
    def test_premium_target_and_other(self):
        self.assertEqual(resolve_group("claude_premium", CFG), ("PREM", "STD"))
    def test_standard_target_and_other(self):
        self.assertEqual(resolve_group("claude_standard", CFG), ("STD", "PREM"))
    def test_notion_unconfigured_empty(self):
        self.assertEqual(resolve_group("notion", CFG), ("", ""))

class ClassifyPlanTest(unittest.TestCase):
    def test_new_add_only(self):
        c, a = classify_and_plan("claude_standard", "STD", "PREM", in_target=False, in_other=False)
        self.assertEqual(c, "new"); self.assertEqual(a, [["add", "STD"]])
    def test_duplicate_noop(self):
        c, a = classify_and_plan("claude_standard", "STD", "PREM", in_target=True, in_other=False)
        self.assertEqual(c, "duplicate"); self.assertEqual(a, [])
    def test_upgrade_remove_old_add_new(self):
        c, a = classify_and_plan("claude_premium", "PREM", "STD", in_target=False, in_other=True)
        self.assertEqual(c, "upgrade"); self.assertEqual(a, [["remove", "STD"], ["add", "PREM"]])
    def test_downgrade(self):
        c, a = classify_and_plan("claude_standard", "STD", "PREM", in_target=False, in_other=True)
        self.assertEqual(c, "downgrade"); self.assertEqual(a, [["remove", "PREM"], ["add", "STD"]])
    def test_cleanup_in_both(self):
        c, a = classify_and_plan("claude_premium", "PREM", "STD", in_target=True, in_other=True)
        self.assertEqual(c, "cleanup"); self.assertEqual(a, [["remove", "STD"]])
    def test_notion_additive_new(self):
        c, a = classify_and_plan("notion", "NOT", "", in_target=False, in_other=False)
        self.assertEqual(c, "new"); self.assertEqual(a, [["add", "NOT"]])
    def test_notion_duplicate(self):
        c, a = classify_and_plan("notion", "NOT", "", in_target=True, in_other=False)
        self.assertEqual(c, "duplicate"); self.assertEqual(a, [])

if __name__ == "__main__":
    unittest.main()
