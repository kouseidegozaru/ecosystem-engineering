"""CLI（設計書14）：demo が承認待ちで止まり、--approve で完了することを自動テストで再現する。"""
import io
import subprocess
import sys
import unittest
from pathlib import Path

from ecosystem_engineering.cli import main

ROOT = Path(__file__).resolve().parent.parent


def capture(argv):
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(argv)
    return code, buf.getvalue()


class CliTest(unittest.TestCase):
    def test_demo_stops_at_approval(self):
        code, out = capture(["demo"])
        self.assertEqual(code, 0)
        self.assertIn("承認待ちで停止", out)
        self.assertIn("送信済みメール数: 0", out)
        self.assertIn("awaiting_approval", out)
        self.assertNotIn("モック送信", out)

    def test_demo_approve_completes(self):
        code, out = capture(["demo", "--approve"])
        self.assertEqual(code, 0)
        self.assertIn("承認待ちで停止", out)  # 止まったうえで
        self.assertIn("人間が承認", out)
        self.assertIn("completed", out)
        self.assertIn("モック送信", out)
        self.assertIn("送信（モック）数: 1", out)
        self.assertIn("ハッシュ連鎖の検証: OK", out)

    def test_demo_reject_does_not_send(self):
        code, out = capture(["demo", "--reject"])
        self.assertEqual(code, 0)
        self.assertIn("closed_rejected", out)
        self.assertIn("送信（モック）数: 0", out)

    def test_demo_with_unanswerable_question_escalates(self):
        code, out = capture(["demo", "--approve", "--question", "AquaPure Xのろ過容量は？"])
        self.assertEqual(code, 0)
        self.assertIn("needs_human", out)
        self.assertIn("送信（モック）数: 0", out)

    def test_eval_and_evolution_commands(self):
        code, out = capture(["eval"])
        self.assertEqual((code, "正答率" in out), (0, True))
        code, out = capture(["eval", "--json"])
        self.assertIn('"schema": "evaluation_report_v1"', out)
        code, out = capture(["evolution"])
        self.assertIn("rejected", out)
        self.assertIn("ApprovalRequired", out)

    def test_module_entrypoint_runs_as_subprocess(self):
        for args in (["demo"], ["demo", "--approve"]):
            r = subprocess.run([sys.executable, "-m", "ecosystem_engineering", *args], cwd=ROOT,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stderr, "")


class NoExternalDependenciesTest(unittest.TestCase):
    def test_only_stdlib_imports(self):
        import ast
        stdlib = set(sys.stdlib_module_names)
        pkg = ROOT / "ecosystem_engineering"
        for path in pkg.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    mods = [node.module.split(".")[0]]
                for m in mods:
                    self.assertIn(m, stdlib, f"{path.name}: 外部依存 {m}")

    def test_no_llm_framework_names_in_code(self):
        pkg = ROOT / "ecosystem_engineering"
        banned = ("langgraph", "langchain", "openai", "anthropic", "autogen", "crewai")
        for path in pkg.glob("*.py"):
            text = path.read_text(encoding="utf-8").lower()
            for word in banned:
                self.assertNotIn(word, text, f"{path.name} に {word}")


if __name__ == "__main__":
    unittest.main()
