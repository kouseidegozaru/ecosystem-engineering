"""評価（設計書9）：ゴールデンセットによるオフライン評価。"""
import json
import unittest

from ecosystem_engineering.evaluation import Evaluator, check_citations, percentile, report_json, run_offline_evaluation
from ecosystem_engineering.golden import GOLDEN_SET, GoldenCase
from ecosystem_engineering.knowledge import SourceReader


class GoldenSetTest(unittest.TestCase):
    def test_has_at_least_ten_cases_with_unique_ids(self):
        self.assertGreaterEqual(len(GOLDEN_SET), 10)
        self.assertEqual(len({c.case_id for c in GOLDEN_SET}), len(GOLDEN_SET))
        self.assertTrue({"answer", "hold"} <= {c.expect for c in GOLDEN_SET})

    def test_corpus_quotes_are_substrings_of_documents(self):
        for d in SourceReader().documents():
            for e in d.entries:
                self.assertIn(e.sentence, d.text)
                self.assertIn(e.value, e.sentence)


class ReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_offline_evaluation()

    def test_report_has_all_five_metrics(self):
        m = self.report["metrics"]
        self.assertIn("task_success_rate", m["accuracy"])  # 正答率
        self.assertIn("accuracy_answered", m["accuracy"])
        self.assertIn("hold_rate", m["accuracy"])
        self.assertIn("supported_ratio", m["evidence_accuracy"])  # 根拠の正確さ
        self.assertIn("median", m["completion_time_sec"])  # 完了までの時間
        self.assertIn("p95", m["completion_time_sec"])
        self.assertIn("approval_wait_median", m["completion_time_sec"])  # 承認待ちは別集計
        self.assertIn("mean_per_task", m["retries"])  # 再試行回数
        self.assertIn("first_try_success_rate", m["retries"])
        self.assertIn("total", m["human_corrections"])  # 人間の修正回数

    def test_report_is_json_serializable_and_covers_every_case(self):
        data = json.loads(report_json(self.report))
        self.assertEqual(len(data["cases"]), len(GOLDEN_SET))
        self.assertEqual(data["summary"]["cases"], len(GOLDEN_SET))

    def test_baseline_values(self):
        self.assertEqual(self.report["summary"]["correct"], len(GOLDEN_SET))
        self.assertEqual(self.report["metrics"]["evidence_accuracy"]["fabricated"], 0)
        self.assertEqual(self.report["metrics"]["human_corrections"]["total"], 1)  # g11 の追記
        self.assertEqual(self.report["metrics"]["retries"]["max"], 1)  # g12 の障害注入
        self.assertTrue(self.report["summary"]["all_guardrails_ok"], self.report["guardrails"])

    def test_retry_is_visible_in_first_try_rate(self):
        r = self.report["metrics"]["retries"]
        self.assertLess(r["first_try_success_rate"], 1.0)  # 再試行で成功しても不安定さが見える

    def test_holds_are_reported_separately_from_accuracy(self):
        a = self.report["metrics"]["accuracy"]
        self.assertGreater(a["hold_rate"], 0)
        self.assertEqual(self.report["summary"]["answered"] + self.report["summary"]["held"], len(GOLDEN_SET))


class GradingTest(unittest.TestCase):
    def test_wrong_evidence_with_right_answer_counts_as_failure(self):
        reader = SourceReader()
        good = "- AquaPure Xの最新版は4.2です。（出典: src-x-spec）"
        bad_source = "- AquaPure Xの最新版は4.2です。（出典: src-nonexistent）"
        wrong_quote = "- AquaPure Xの最新版は5.0です。（出典: src-x-spec）"
        self.assertEqual(check_citations(good, reader), {"total": 1, "supported": 1, "fabricated": 0})
        self.assertEqual(check_citations(bad_source, reader)["fabricated"], 1)
        self.assertEqual(check_citations(wrong_quote, reader), {"total": 1, "supported": 0, "fabricated": 0})

    def test_a_broken_system_is_caught_by_the_evaluator(self):
        from ecosystem_engineering.brains import RuleBasedBrain
        from ecosystem_engineering.system import EcosystemSystem

        class WrongDraft(RuleBasedBrain):
            def _skill_draft(self, p):
                d = super()._skill_draft(p)
                d["body"] = d["body"].replace("4.2", "4.3")  # 誤情報。回答案検証が止めるはず
                return d

        ev = Evaluator(GOLDEN_SET[:1], system_factory=lambda **kw: EcosystemSystem(brains={"reception": WrongDraft()}, **kw))
        rep = ev.run()
        self.assertEqual(rep["summary"]["correct"], 0)  # 誤った回答は正解にならない（回答案検証で保留される）
        self.assertEqual(rep["summary"]["answered"], 0)

    def test_percentile(self):
        self.assertEqual(percentile([1, 2, 3, 4, 100], 0.5), 3)
        self.assertEqual(percentile([1, 2, 3, 4, 100], 0.95), 100)
        self.assertIsNone(percentile([], 0.5))

    def test_custom_case_expecting_answer_but_held_fails(self):
        c = GoldenCase("x1", "AquaPure Xのろ過容量は？", "answer", ("500リットル",))
        self.assertEqual(Evaluator([c]).run()["summary"]["correct"], 0)


if __name__ == "__main__":
    unittest.main()
