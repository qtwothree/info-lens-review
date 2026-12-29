"""info_lens/report.py 测试：输入校验、报告落盘/回看、LLM 结果合并与守卫、端到端流程（mock LLM，不联网）、Markdown 生成。"""
from __future__ import annotations

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from info_lens import git_tools, llm, report, rules
from info_lens.log_parser import parse_test_log
from info_lens.models import (
    CarrierEvidence,
    CarrierFile,
    ChangedFile,
    ChangeSet,
    Conclusion,
    Finding,
    GapItem,
    InputError,
    LLMAnalysis,
    LLMGapJudgement,
    LogLine,
    LogParse,
    NextStep,
    OpenQuestion,
    ReviewRequest,
    RuleOutput,
)
from tests.helpers import (
    MockTransport,
    available_settings,
    cleanup,
    commit_all,
    init_repo,
    make_response,
    temp_dir,
    unavailable_settings,
    write,
)


def _stub_llm_client(payload: dict | str, settings=None):
    """返回一个 LLMClient，其 transport 固定回 anthropic 格式的文本内容。"""
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def handler(request):
        return make_response(
            200,
            json={"content": [{"type": "text", "text": text}]},
        )

    client = llm.LLMClient(settings or available_settings(), transport=MockTransport(handler))
    return client


def _repo_with_change(repo):
    """临时 git 仓库：一次提交 + 一处未提交的代码改动（含未跟踪新文件）。"""
    write(repo, "app.py", "def greet(name):\n    return 'hi ' + name\n")
    write(repo, "tests/test_app.py", "import unittest\n")
    commit_all(repo, "init")
    write(repo, "app.py", "def greet(name):\n    return 'hello ' + name\n\ndef farewell(name):\n    return 'bye ' + name\n")
    write(repo, "new_module.py", "def helper():\n    return 42\n")
    return repo


class ValidateRequestTests(unittest.TestCase):
    def test_normalizes_and_strips(self):
        req = ReviewRequest(
            repo_path="  /tmp/x  ",
            scope_type=" working ",
            base=" main ",
            head=" HEAD ",
            requirements="  需求一\n需求二  ",
            constraints=["  约束A  ", "", "约束A", "约束B\n约束C"],
            test_log="   ",
        )
        out = report.validate_request(req)
        self.assertEqual(out.repo_path, "/tmp/x")
        self.assertEqual(out.scope_type, "working")
        self.assertEqual(out.base, "main")
        self.assertEqual(out.requirements, "需求一\n需求二")
        self.assertEqual(out.constraints, ["约束A", "约束B", "约束C"])
        self.assertIsNone(out.test_log)

    def test_missing_repo_or_requirements(self):
        with self.assertRaisesRegex(Exception, "仓库路径"):
            report.validate_request(ReviewRequest(repo_path="", requirements="r"))
        with self.assertRaisesRegex(Exception, "需求说明"):
            report.validate_request(ReviewRequest(repo_path="/tmp/x", requirements="   "))

    def test_range_requires_base_and_head(self):
        with self.assertRaisesRegex(Exception, "base"):
            report.validate_request(
                ReviewRequest(repo_path="/tmp/x", requirements="r", scope_type="range", base="", head="HEAD")
            )
        with self.assertRaisesRegex(Exception, "base"):
            report.validate_request(
                ReviewRequest(repo_path="/tmp/x", requirements="r", scope_type="range", base="HEAD~1", head="")
            )

    def test_unknown_scope_type(self):
        with self.assertRaisesRegex(Exception, "范围"):
            report.validate_request(
                ReviewRequest(repo_path="/tmp/x", requirements="r", scope_type="staged")
            )

    def test_test_log_size_limit(self):
        big = "x" * (100 * 1024 + 1)
        with self.assertRaisesRegex(Exception, "100KB"):
            report.validate_request(
                ReviewRequest(repo_path="/tmp/x", requirements="r", test_log=big)
            )
        ok = "x" * (100 * 1024)
        self.assertEqual(len(report.validate_request(
            ReviewRequest(repo_path="/tmp/x", requirements="r", test_log=ok)
        ).test_log), 100 * 1024)

    def test_lone_surrogate_rejected(self):
        cases = [
            ReviewRequest(repo_path="/tmp/\ud800x", requirements="r"),
            ReviewRequest(repo_path="/tmp/x", requirements="需\udfff求"),
            ReviewRequest(repo_path="/tmp/x", requirements="r", constraints=["约\ud800束"]),
            ReviewRequest(repo_path="/tmp/x", requirements="r", test_log="测试\ud800通过"),
            ReviewRequest(repo_path="/tmp/x", requirements="r", scope_type="range", base="ma\ud800in", head="HEAD"),
            ReviewRequest(repo_path="/tmp/x", requirements="r", scope_type="range", base="main", head="HE\ud800AD"),
        ]
        for req in cases:
            with self.subTest(req=req):
                with self.assertRaisesRegex(InputError, "孤立代理项"):
                    report.validate_request(req)


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.dir = temp_dir()
        self.addCleanup(cleanup, self.dir)

    def _report(self, rid="20261225-101010", when="2026-12-25T10:10:10+08:00"):
        rule = RuleOutput()
        return report.ReviewReport(
            meta={
                "id": rid,
                "created_at": when,
                "repo_path": "/repo",
                "scope": {"type": "working", "label": "未提交改动"},
                "llm_status": {"degraded": True, "reason": "未配置 API key"},
            },
            conclusion=rule.conclusion,
            form=rule.form,
            carrier=rule.carrier,
            process=rule.process,
        )

    def test_make_report_id_increments_on_collision(self):
        now = datetime(2026, 12, 25, 10, 10, 10, tzinfo=timezone(timedelta(hours=8)))
        first = report.make_report_id(now=now, reports_dir=self.dir)
        self.assertEqual(first, "20261225-101010")
        (self.dir / f"{first}.json").write_text("{}", encoding="utf-8")
        second = report.make_report_id(now=now, reports_dir=self.dir)
        self.assertEqual(second, "20261225-101010-2")
        (self.dir / f"{second}.md").write_text("x", encoding="utf-8")
        self.assertEqual(report.make_report_id(now=now, reports_dir=self.dir), "20261225-101010-3")

    def test_save_and_load_roundtrip(self):
        rep = self._report()
        json_path, md_path = report.save_report(rep, reports_dir=self.dir)
        self.assertTrue(json_path.is_file())
        self.assertTrue(md_path.is_file())
        self.assertEqual(json_path.name, "20261225-101010.json")
        loaded = report.load_report("20261225-101010", reports_dir=self.dir)
        self.assertEqual(loaded.meta.id, rep.meta.id)
        self.assertEqual(loaded.model_dump(), rep.model_dump())

    def test_load_rejects_bad_ids_and_missing(self):
        report.save_report(self._report(), reports_dir=self.dir)
        for bad in ["", "nope", "../20261225-101010", "a/b", "..\\x", "20261225-101010.json"]:
            with self.assertRaises(FileNotFoundError):
                report.load_report(bad, reports_dir=self.dir)

    def test_load_corrupt_file_raises_value_error(self):
        (self.dir / "bad.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            report.load_report("bad", reports_dir=self.dir)

    def test_list_reports_sorted_newest_first_and_skips_corrupt(self):
        r1 = self._report("20261225-101010", "2026-12-25T10:10:10+08:00")
        r2 = self._report("20261225-111111", "2026-12-25T11:11:11+08:00")
        r2.gaps = [GapItem(id=1, kind="requirement", text="a", status="未实现"),
                   GapItem(id=2, kind="requirement", text="b", status="已实现")]
        r2.findings = [Finding(lens="form", confidence="确定", location="a.py:1", description="d")]
        r2.form.files = []
        (self.dir / "corrupt.json").write_text("nope", encoding="utf-8")
        (self.dir / "note.txt").write_text("ignored", encoding="utf-8")
        report.save_report(r1, reports_dir=self.dir)
        report.save_report(r2, reports_dir=self.dir)

        items = report.list_reports(reports_dir=self.dir)
        self.assertEqual([i.id for i in items], ["20261225-111111", "20261225-101010"])
        newest = items[0]
        self.assertEqual(newest.repo_path, "/repo")
        self.assertEqual(newest.scope_label, "未提交改动")
        self.assertEqual(newest.findings_count, 1)
        self.assertEqual(newest.gaps_missing, 1)
        self.assertTrue(newest.llm_degraded)

    def test_list_reports_missing_dir_returns_empty(self):
        self.assertEqual(report.list_reports(reports_dir=self.dir / "absent"), [])

    def test_concurrent_make_report_id_and_save_report(self):
        now = datetime(2026, 12, 25, 10, 10, 10, tzinfo=timezone(timedelta(hours=8)))
        workers = 8
        barrier = threading.Barrier(workers)

        def worker(_i):
            barrier.wait(timeout=10)
            rid = report.make_report_id(now=now, reports_dir=self.dir)
            report.save_report(self._report(rid=rid), reports_dir=self.dir)
            return rid

        with ThreadPoolExecutor(max_workers=workers) as pool:
            ids = list(pool.map(worker, range(workers)))

        self.assertEqual(len(set(ids)), workers)
        for rid in ids:
            loaded = report.load_report(rid, reports_dir=self.dir)
            self.assertEqual(loaded.meta.id, rid)
        self.assertEqual(len(report.list_reports(reports_dir=self.dir)), workers)
        self.assertEqual(list(self.dir.glob(".*.lock")), [])
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_save_report_cleans_tmp_on_failure(self):
        rep = self._report()
        with patch("info_lens.report.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                report.save_report(rep, reports_dir=self.dir)
        self.assertFalse((self.dir / ".20261225-101010.json.tmp").exists())
        self.assertFalse((self.dir / ".20261225-101010.md.tmp").exists())
        self.assertFalse((self.dir / "20261225-101010.json").exists())
        self.assertFalse((self.dir / "20261225-101010.md").exists())

    def test_list_reports_skips_invalid_entries(self):
        good = self._report("20261225-101010", "2026-12-25T10:10:10+08:00")
        report.save_report(good, reports_dir=self.dir)
        (self.dir / "list.json").write_text("[]", encoding="utf-8")
        (self.dir / "emptymeta.json").write_text("{}", encoding="utf-8")
        (self.dir / "evil.json").write_text(
            json.dumps({"meta": {"id": "../evil", "created_at": "2026-01-01T00:00:00"}}),
            encoding="utf-8",
        )
        (self.dir / "mismatch.json").write_text(
            json.dumps({"meta": {"id": "other", "created_at": "2026-01-01T00:00:00"}}),
            encoding="utf-8",
        )
        (self.dir / "nocreated.json").write_text(
            json.dumps({"meta": {"id": "nocreated"}}), encoding="utf-8"
        )
        # 残留的锁与临时文件不影响列表
        (self.dir / ".20261225-101010.lock").write_text("", encoding="utf-8")
        (self.dir / ".x.json.tmp").write_text("{}", encoding="utf-8")

        items = report.list_reports(reports_dir=self.dir)
        self.assertEqual([i.id for i in items], ["20261225-101010"])

    def test_list_reports_skips_stat_errors(self):
        good = self._report("20261225-101010", "2026-12-25T10:10:10+08:00")
        report.save_report(good, reports_dir=self.dir)
        bad = self.dir / "badstat.json"
        bad.write_text("{}", encoding="utf-8")
        real_stat = Path.stat

        def fake_stat(path_self, *args, **kwargs):
            if path_self == bad:
                raise OSError("denied")
            return real_stat(path_self, *args, **kwargs)

        with patch.object(Path, "stat", fake_stat):
            items = report.list_reports(reports_dir=self.dir)
        self.assertEqual([i.id for i in items], ["20261225-101010"])


class SanitizeConclusionTests(unittest.TestCase):
    def _gaps(self, status):
        return [GapItem(id=1, kind="requirement", text="x", status=status)]

    def test_failures_force_result_fail_and_block_ship(self):
        carrier = CarrierEvidence(test_log=LogParse(provided=True, has_failures=True, knowledge_level="看到了运行痕迹"))
        c = Conclusion(result_equivalence="✓", result_note="看着没问题", process_equivalence="?", ship="可以")
        out = report.sanitize_conclusion(c, carrier, [])
        self.assertEqual(out.result_equivalence, "✗")
        self.assertIn("校验纠正", out.result_note)
        self.assertEqual(out.ship, "先修再上")
        self.assertIn("校验纠正", out.ship_note)

    def test_no_log_pass_claim_downgrades_result_and_ship(self):
        carrier = CarrierEvidence(test_log=LogParse(provided=False))
        c = Conclusion(result_equivalence="✓", result_note="ok", ship="可以", ship_note="上")
        out = report.sanitize_conclusion(c, carrier, [])
        self.assertEqual(out.result_equivalence, "?")
        self.assertEqual(out.ship, "?")
        self.assertIn("校验纠正", out.result_note)
        self.assertIn("校验纠正", out.ship_note)

    def test_explicit_fail_equivalences_block_ship(self):
        for c in (
            Conclusion(result_equivalence="✗", ship="可以"),
            Conclusion(process_equivalence="✗", ship="可以"),
        ):
            with self.subTest(c=c):
                out = report.sanitize_conclusion(c, CarrierEvidence(), [])
                self.assertEqual(out.ship, "先修再上")
                self.assertIn("校验纠正", out.ship_note)

    def test_zero_tests_or_nonzero_exit_is_not_trusted_output(self):
        for log in (
            LogParse(provided=True, knowledge_level="看到了输出", ran_zero=True),
            LogParse(provided=True, knowledge_level="看到了输出", exit_code=1),
        ):
            with self.subTest(log=log):
                c = Conclusion(result_equivalence="✓", ship="可以")
                out = report.sanitize_conclusion(c, CarrierEvidence(test_log=log), [])
                self.assertEqual(out.result_equivalence, "?")
                self.assertEqual(out.ship, "?")
                self.assertIn("校验纠正", out.result_note)
                self.assertIn("校验纠正", out.ship_note)

    def test_pass_without_trusted_output_is_downgraded(self):
        for log in (
            LogParse(provided=False),
            LogParse(provided=True, knowledge_level="仅有声称"),
        ):
            c = Conclusion(result_equivalence="✓", result_note="ok")
            out = report.sanitize_conclusion(c, CarrierEvidence(test_log=log), [])
            self.assertEqual(out.result_equivalence, "?")
            self.assertIn("校验纠正", out.result_note)

    def test_pass_with_trusted_output_is_kept(self):
        for level in ("看到了输出", "看到了运行痕迹"):
            log = LogParse(provided=True, knowledge_level=level, has_failures=False)
            c = Conclusion(result_equivalence="✓", result_note="ok")
            out = report.sanitize_conclusion(c, CarrierEvidence(test_log=log), [])
            self.assertEqual(out.result_equivalence, "✓")
            self.assertEqual(out.result_note, "ok")

    def test_missing_gaps_block_process_pass_and_ship(self):
        carrier = CarrierEvidence()
        c = Conclusion(process_equivalence="✓", ship="可以", ship_note="可上线")
        out = report.sanitize_conclusion(c, carrier, self._gaps("未实现"))
        self.assertEqual(out.process_equivalence, "?")
        self.assertEqual(out.ship, "先修再上")
        self.assertIn("校验纠正", out.ship_note)
        self.assertIn("校验纠正", out.process_note)

    def test_implemented_or_uncertain_gaps_do_not_block(self):
        for status in ("已实现", "无法判断"):
            with self.subTest(status=status):
                c = Conclusion(result_equivalence="✓", process_equivalence="✓", ship="可以")
                out = report.sanitize_conclusion(
                    c,
                    CarrierEvidence(test_log=parse_test_log("1 passed in 0.03s\n")),
                    self._gaps(status),
                )
                self.assertEqual(out.process_equivalence, "✓")
                self.assertEqual(out.ship, "可以")

    def test_ship_ok_requires_trusted_output_and_confirmed_result(self):
        no_log = CarrierEvidence(test_log=LogParse(provided=False))
        out = report.sanitize_conclusion(
            Conclusion(result_equivalence="?", ship="可以"), no_log, []
        )
        self.assertEqual(out.ship, "?")
        self.assertIn("缺少可采信的测试输出", out.ship_note)

        passing = CarrierEvidence(test_log=parse_test_log("1 passed in 0.03s\n"))
        out = report.sanitize_conclusion(
            Conclusion(result_equivalence="?", ship="可以"), passing, []
        )
        self.assertEqual(out.ship, "?")
        self.assertIn("结果等价未获确认", out.ship_note)

        out = report.sanitize_conclusion(
            Conclusion(result_equivalence="✓", ship="可以"), passing, []
        )
        self.assertEqual(out.ship, "可以")

    def test_ship_ok_requires_pass_evidence(self):
        # 只有收集输出 / 只有 exit code / 只有逐条痕迹但没有汇总通过证据 → 不能给「可以」
        for text in (
            "collected 3 items\n",
            "exit code: 0\n",
            "tests/test_x.py::test_a PASSED\n",
            "tests/test_x.py::test_a PASSED\nRan 3 tests in 0.01s\n",
        ):
            with self.subTest(text=text):
                carrier = CarrierEvidence(test_log=parse_test_log(text))
                out = report.sanitize_conclusion(
                    Conclusion(result_equivalence="✓", ship="可以"), carrier, []
                )
                self.assertEqual(out.ship, "?")
                self.assertIn("未见通过证据", out.ship_note)

        # 有通过汇总 → 可以
        for text in ("1 passed in 0.03s\n", "Ran 3 tests in 0.01s\nOK\n", "ok  pkg\t0.004s\n--- PASS: TestA (0.00s)\n"):
            with self.subTest(text=text):
                carrier = CarrierEvidence(test_log=parse_test_log(text))
                out = report.sanitize_conclusion(
                    Conclusion(result_equivalence="✓", ship="可以"), carrier, []
                )
                self.assertEqual(out.ship, "可以")

    def test_blockers_raise_uncertain_ship_to_fix_first(self):
        cases = [
            (
                Conclusion(result_equivalence="✗", ship="?", ship_note="再看看"),
                CarrierEvidence(test_log=parse_test_log("1 failed in 0.1s\n")),
                [],
            ),
            (
                Conclusion(process_equivalence="✗", ship="?"),
                CarrierEvidence(test_log=parse_test_log("1 passed in 0.03s\n")),
                [],
            ),
            (
                Conclusion(result_equivalence="✓", ship="?"),
                CarrierEvidence(test_log=parse_test_log("1 passed in 0.03s\n")),
                self._gaps("未实现"),
            ),
        ]
        for c, carrier, gaps in cases:
            with self.subTest(c=c):
                out = report.sanitize_conclusion(c, carrier, gaps)
                self.assertEqual(out.ship, "先修再上")
                self.assertIn("校验纠正", out.ship_note)

    def test_rule_floor_keeps_failure_conclusion(self):
        llm_c = Conclusion(result_equivalence="?", ship="?", ship_note="信息不足")
        rule_c = Conclusion(
            result_equivalence="✗", ship="先修再上", ship_note="测试日志存在失败"
        )
        out = report.apply_rule_floor(llm_c, rule_c)
        self.assertEqual(out.ship, "先修再上")
        self.assertIn("规则层依据", out.ship_note)
        # 更保守的 LLM 结论保持不变
        stricter = report.apply_rule_floor(
            Conclusion(ship="不能上", ship_note="有数据破坏风险"),
            Conclusion(ship="先修再上", ship_note="有缺口"),
        )
        self.assertEqual(stricter.ship, "不能上")
        self.assertEqual(stricter.ship_note, "有数据破坏风险")
        # 规则层的「?」只表示信息不足，不覆盖 LLM 基于证据给出的结论
        keeps = report.apply_rule_floor(
            Conclusion(ship="可以", ship_note="已有测试证据"),
            Conclusion(ship="?", ship_note="规则层无法给出可以上线的结论"),
        )
        self.assertEqual(keeps.ship, "可以")
        self.assertEqual(keeps.ship_note, "已有测试证据")

    def test_note_append_does_not_duplicate(self):
        carrier = CarrierEvidence(test_log=LogParse(provided=True, has_failures=True))
        c = Conclusion(result_equivalence="✗", result_note="已有失败")
        out = report.sanitize_conclusion(c, carrier, [])
        self.assertEqual(out.result_equivalence, "✗")
        self.assertEqual(out.result_note, "已有失败")

    def test_does_not_mutate_input(self):
        carrier = CarrierEvidence(test_log=LogParse(provided=True, has_failures=True))
        c = Conclusion(result_equivalence="✓")
        report.sanitize_conclusion(c, carrier, self._gaps("未实现"))
        self.assertEqual(c.result_equivalence, "✓")
        self.assertIsNone(c.ship_note if c.ship_note else None)


class MergeLLMTests(unittest.TestCase):
    def _rule(self):
        rule = RuleOutput(
            gaps=[
                GapItem(id=1, kind="requirement", text="新增 farewell", status="已实现", source="rule", confidence="可能"),
                GapItem(id=2, kind="constraint", text="必须写测试", status="未实现", source="rule", confidence="可能"),
            ],
            findings=[
                Finding(lens="form", confidence="可能", location="app.py:1", description="规则发现", source="rule"),
            ],
            open_questions=[OpenQuestion(text="规则问题")],
            next_steps=[NextStep(text="规则步骤", kind="fix")],
        )
        rule.carrier.test_log = LogParse(provided=False)
        return rule

    def test_llm_overrides_by_id_and_keeps_untouched(self):
        analysis = LLMAnalysis(
            gaps=[llm.LLMGapJudgement(id=1, status="已实现", confidence="确定", evidence_refs=["app.py:4"], note="找到定义")],
            findings=[Finding(lens="process", confidence="确定", location="app.py:4", description="LLM 发现", source="llm", evidence_refs=["app.py:4"])],
            open_questions=["LLM 问题"],
            next_steps=[NextStep(text="LLM 步骤", kind="test", source="llm")],
            conclusion=Conclusion(result_equivalence="?", result_note="r", process_equivalence="?", process_note="p", ship="?", ship_note="s"),
        )
        conclusion, gaps, findings, questions, steps = report.merge_llm(self._rule(), analysis)
        self.assertEqual(gaps[0].source, "llm")
        self.assertEqual(gaps[0].status, "已实现")
        self.assertEqual(gaps[0].evidence, ["app.py:4"])
        self.assertEqual(gaps[0].note, "找到定义")
        self.assertEqual(gaps[1].source, "rule")  # 未被 LLM 判定 → 保留规则兜底
        self.assertEqual(gaps[1].status, "未实现")
        self.assertEqual([f.confidence for f in findings], ["确定", "可能"])
        self.assertEqual(findings[0].source, "llm")
        self.assertEqual([q.text for q in questions], ["LLM 问题"])
        self.assertEqual([s.text for s in steps], ["LLM 步骤"])
        self.assertEqual(conclusion.process_equivalence, "?")
        # 规则层仍有 1 条未实现缺口：LLM 的「?」不能比规则层下限「先修再上」更乐观
        self.assertEqual(conclusion.ship, "先修再上")
        self.assertIn("规则层依据", conclusion.ship_note)

    def test_all_green_merge_allows_ship_ok(self):
        # 通过证据齐全、无未实现缺口、LLM 给出 ✓/✓/可以 → 合并后保持「可以」
        # （规则层自身从不下「可以」，它的「?」只是信息不足，不能覆盖有证据的 LLM 结论）
        rule = RuleOutput(
            gaps=[
                GapItem(id=1, kind="requirement", text="新增 farewell", status="已实现", source="rule", confidence="可能"),
            ],
            findings=[Finding(lens="form", confidence="可能", location="app.py:1", description="规则发现", source="rule")],
            open_questions=[OpenQuestion(text="规则问题")],
            next_steps=[NextStep(text="规则步骤", kind="fix")],
        )
        rule.carrier.test_log = parse_test_log("1 passed in 0.03s\n")
        self.assertEqual(
            rules.build_rule_conclusion(
                rule.form, rule.carrier, rule.process, rule.gaps, rule.findings
            ).ship,
            "?",
        )
        analysis = LLMAnalysis(
            gaps=[llm.LLMGapJudgement(id=1, status="已实现", confidence="确定", evidence_refs=["app.py:4"], note="找到定义")],
            findings=[],
            open_questions=["LLM 问题"],
            next_steps=[NextStep(text="LLM 步骤", kind="verify", source="llm")],
            conclusion=Conclusion(
                result_equivalence="✓",
                result_note="测试通过且断言检查了输出",
                process_equivalence="✓",
                process_note="调用方与依赖均已核对",
                ship="可以",
                ship_note="可以交付",
            ),
        )
        conclusion, _gaps, _findings, _q, _s = report.merge_llm(rule, analysis)
        self.assertEqual(conclusion.result_equivalence, "✓")
        self.assertEqual(conclusion.process_equivalence, "✓")
        self.assertEqual(conclusion.ship, "可以")
        self.assertEqual(conclusion.ship_note, "可以交付")

    def test_empty_llm_lists_fall_back_to_fresh_rule(self):
        rule = self._rule()
        rule.open_questions = [OpenQuestion(text="规则问题")]
        rule.next_steps = [NextStep(text="规则步骤", kind="fix")]
        analysis = LLMAnalysis()
        conclusion, gaps, findings, questions, steps = report.merge_llm(rule, analysis)
        self.assertEqual([g.source for g in gaps], ["rule", "rule"])
        fresh_q = rules.build_rule_open_questions(rule.form, rule.carrier, rule.process, gaps)
        fresh_s = rules.build_rule_next_steps(rule.form, rule.carrier, rule.process, gaps)
        self.assertEqual([q.text for q in questions], [q.text for q in fresh_q])
        self.assertEqual([s.text for s in steps], [s.text for s in fresh_s])
        self.assertNotIn("规则问题", [q.text for q in questions])
        self.assertNotIn("规则步骤", [s.text for s in steps])
        self.assertFalse(any(f.description == "规则发现" for f in findings))
        self.assertTrue(any(f.lens == "gap" for f in findings))

    def test_llm_flip_to_implemented_recomputes_gap_derived_content(self):
        rule = RuleOutput(
            gaps=[GapItem(id=1, kind="requirement", text="新增导出", status="未实现")],
            findings=[
                Finding(
                    lens="gap",
                    confidence="可能",
                    location="缺失项 #1",
                    description="需求「新增导出」在本次改动中未找到实现迹象（规则关键词兜底，需人工确认）",
                    source="rule",
                )
            ],
            open_questions=[
                OpenQuestion(text="有 1 条需求/硬约束未找到实现迹象（见缺失项），是遗漏还是有意不做？")
            ],
            next_steps=[NextStep(text="确认并补齐需求：新增导出", kind="fix")],
            conclusion=Conclusion(
                result_equivalence="?",
                result_note="r",
                process_equivalence="?",
                process_note="n",
                ship="先修再上",
                ship_note="有 1 条需求/硬约束未找到实现迹象（规则关键词兜底，需人工确认是否遗漏），先确认并补齐再上线",
            ),
        )
        rule.carrier.test_log = LogParse(provided=False)
        analysis = LLMAnalysis(
            gaps=[
                LLMGapJudgement(
                    id=1, status="已实现", confidence="确定", evidence_refs=["app.py:1"], note="已实现"
                )
            ]
        )
        conclusion, gaps, findings, questions, steps = report.merge_llm(rule, analysis)
        self.assertEqual(gaps[0].status, "已实现")
        self.assertEqual(gaps[0].source, "llm")
        self.assertFalse(any("未找到实现迹象" in f.description for f in findings))
        self.assertFalse(any("未找到实现迹象" in q.text or "遗漏" in q.text for q in questions))
        self.assertFalse(any("确认并补齐" in s.text for s in steps))
        self.assertTrue(all("新增导出" not in s.text for s in steps))
        self.assertNotEqual(conclusion.ship, "先修再上")
        self.assertNotIn("未找到实现迹象", conclusion.ship_note)

    def test_llm_flip_to_missing_recomputes_gap_derived_content(self):
        rule = RuleOutput(
            gaps=[GapItem(id=1, kind="requirement", text="新增导出", status="已实现")],
            findings=[
                Finding(
                    lens="form", confidence="可能", location="app.py:1", description="旧规则发现", source="rule"
                )
            ],
            open_questions=[OpenQuestion(text="旧规则问题")],
            next_steps=[NextStep(text="旧规则步骤", kind="fix")],
            conclusion=Conclusion(
                result_equivalence="?", result_note="r", process_equivalence="?", process_note="n", ship="?"
            ),
        )
        rule.carrier.test_log = LogParse(provided=False)
        analysis = LLMAnalysis(
            gaps=[
                LLMGapJudgement(id=1, status="未实现", confidence="确定", evidence_refs=[], note="未见实现")
            ]
        )
        conclusion, gaps, findings, questions, steps = report.merge_llm(rule, analysis)
        self.assertEqual(gaps[0].status, "未实现")
        self.assertFalse(any(f.description == "旧规则发现" for f in findings))
        self.assertTrue(any(f.lens == "gap" and "未找到实现迹象" in f.description for f in findings))
        self.assertTrue(any("未找到实现迹象" in q.text for q in questions))
        self.assertNotIn("旧规则步骤", [s.text for s in steps])
        self.assertTrue(any(s.kind == "fix" and "新增导出" in s.text for s in steps))
        self.assertEqual(conclusion.ship, "先修再上")
        self.assertIn("未找到实现迹象", conclusion.ship_note)

    def test_sanitize_applied_to_llm_conclusion(self):
        analysis = LLMAnalysis(
            conclusion=Conclusion(result_equivalence="✓", result_note="没问题", process_equivalence="✓", ship="可以"),
        )
        conclusion, *_ = report.merge_llm(self._rule(), analysis)
        self.assertEqual(conclusion.result_equivalence, "?")  # 无日志不能判 ✓
        self.assertEqual(conclusion.process_equivalence, "?")  # 有未实现 gap
        self.assertEqual(conclusion.ship, "先修再上")


class RunReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir()
        self.addCleanup(cleanup, self.root)
        self.repo = _repo_with_change(init_repo(self.root / "repo"))
        self.reports_dir = self.root / "reports"

    def _run(self, **kwargs):
        req = kwargs.pop(
            "req",
            ReviewRequest(
                repo_path=str(self.repo),
                requirements="新增 farewell 函数\n问候语改为 hello",
                constraints=["必须补充测试"],
            ),
        )
        kwargs.setdefault("reports_dir", self.reports_dir)
        return report.run_review(req, **kwargs)

    def test_rule_only_review_end_to_end(self):
        rep = self._run(llm_settings=unavailable_settings())
        self.assertTrue(rep.meta.llm_status.degraded)
        self.assertFalse(rep.meta.llm_status.available)
        self.assertIn("未配置 API key", rep.meta.llm_status.reason)
        self.assertEqual(rep.meta.scope.type, "working")
        self.assertEqual(rep.meta.scope.label, "未提交改动")
        self.assertEqual({f.path for f in rep.form.files}, {"app.py", "new_module.py"})
        self.assertIn("new_module.py", [f.path for f in rep.form.files if f.untracked])
        self.assertEqual(len(rep.gaps), 3)
        self.assertTrue(all(g.source == "rule" for g in rep.gaps))
        self.assertTrue(any(f.lens == "form" and "测试" in f.description for f in rep.findings))
        self.assertTrue(rep.open_questions)
        self.assertTrue(rep.next_steps)
        # 落盘
        saved = report.load_report(rep.meta.id, reports_dir=self.reports_dir)
        self.assertEqual(saved.gaps, rep.gaps)
        self.assertTrue((self.reports_dir / f"{rep.meta.id}.md").is_file())

    def test_range_scope_review(self):
        base = commit_all(self.repo, "base")
        write(self.repo, "app.py", "def greet(name):\n    return 'hello ' + name\n")
        write(self.repo, "other.py", "OTHER = 1\n")
        head = commit_all(self.repo, "second")
        # 工作区再有改动也不应进入 range 审查
        write(self.repo, "dirty.py", "x = 1\n")
        req = ReviewRequest(
            repo_path=str(self.repo), scope_type="range", base=base[:10], head="HEAD",
            requirements="问候语改为 hello",
        )
        rep = self._run(req=req, llm_settings=unavailable_settings())
        self.assertEqual(rep.meta.scope.type, "range")
        self.assertEqual(rep.meta.scope.base, base[:10])
        self.assertEqual(rep.meta.scope.head, "HEAD")
        self.assertEqual(rep.meta.scope.label, f"{base[:10]}..HEAD")
        self.assertEqual([f.path for f in rep.form.files], ["app.py", "other.py"])
        self.assertNotIn("dirty.py", [f.path for f in rep.form.files])
        self.assertNotIn("new_module.py", [f.path for f in rep.form.files])
        carrier_paths = [cf.path for cf in rep.carrier.files]
        self.assertNotIn("dirty.py", carrier_paths)
        self.assertNotIn("new_module.py", carrier_paths)
        all_diff = "\n".join(cf.diff for cf in rep.carrier.files)
        self.assertNotIn("dirty.py", all_diff)
        self.assertNotIn("x = 1", all_diff)
        self.assertNotIn("def helper", all_diff)
        self.assertNotIn("return 42", all_diff)
        self.assertEqual(head, git_tools._run_git(self.repo, ["rev-parse", "HEAD"]).stdout.decode().strip())

    def test_no_changes_raises_input_error(self):
        repo = init_repo(self.root / "clean")
        write(repo, "a.py", "x = 1\n")
        commit_all(repo, "init")
        req = ReviewRequest(repo_path=str(repo), requirements="r")
        with self.assertRaisesRegex(Exception, "无改动可审"):
            report.run_review(req, reports_dir=self.reports_dir, llm_settings=unavailable_settings())
        self.assertFalse(self.reports_dir.exists())

    def test_bad_repo_raises_before_llm(self):
        req = ReviewRequest(repo_path=str(self.root / "missing"), requirements="r")
        with self.assertRaisesRegex(Exception, "不存在"):
            report.run_review(req, reports_dir=self.reports_dir, llm_settings=unavailable_settings())

    def test_llm_success_merges_and_marks_enabled(self):
        payload = {
            "gaps": [
                {"id": 1, "status": "已实现", "confidence": "确定", "evidence_refs": ["app.py:4"], "note": "定义了 farewell"},
                {"id": 2, "status": "已实现", "confidence": "确定", "evidence_refs": ["app.py:2"], "note": "hello"},
                {"id": 3, "status": "未实现", "confidence": "确定", "evidence_refs": [], "note": "测试未改"},
            ],
            "findings": [
                {"lens": "gap", "confidence": "确定", "location": "app.py:4", "evidence_refs": ["app.py:4"], "description": "新增 farewell 与需求对应"},
                {"lens": "process", "confidence": "可能", "location": "made-up.py:1", "evidence_refs": ["made-up.py:1"], "description": "编造的发现"},
            ],
            "open_questions": ["问候语变化是否影响其他调用方？"],
            "next_steps": [{"text": "补充 tests/test_app.py 的断言", "kind": "test"}, {"text": "确认调用方", "kind": "verify"}],
            "conclusion": {"result_equivalence": "?", "result_note": "无测试日志", "process_equivalence": "?", "process_note": "有缺失", "ship": "先修再上", "ship_note": "缺测试"},
        }
        client = _stub_llm_client(payload)
        rep = self._run(llm_settings=available_settings(), llm_client=client)
        self.assertFalse(rep.meta.llm_status.degraded)
        self.assertTrue(rep.meta.llm_status.available)
        self.assertEqual(rep.meta.llm_status.reason, "已启用")
        self.assertIsNotNone(rep.meta.llm_status.duration_ms)
        self.assertTrue(any("已丢弃 1 条" in n for n in rep.meta.llm_status.notes))
        gap3 = next(g for g in rep.gaps if g.id == 3)
        self.assertEqual(gap3.source, "llm")
        self.assertEqual(gap3.status, "未实现")
        self.assertEqual(gap3.confidence, "确定")
        self.assertTrue(any(f.source == "llm" and "新增 farewell" in f.description for f in rep.findings))
        self.assertFalse(any("编造的发现" in f.description for f in rep.findings))
        self.assertEqual([q.text for q in rep.open_questions], ["问候语变化是否影响其他调用方？"])
        self.assertEqual([s.kind for s in rep.next_steps], ["test", "verify"])
        self.assertEqual(rep.conclusion.ship, "先修再上")

    def test_llm_claimed_pass_without_log_is_sanitized(self):
        payload = {
            "gaps": [],
            "findings": [],
            "open_questions": [],
            "next_steps": [],
            "conclusion": {"result_equivalence": "✓", "result_note": "完美", "process_equivalence": "✓", "process_note": "ok", "ship": "可以", "ship_note": "上"},
        }
        rep = self._run(llm_settings=available_settings(), llm_client=_stub_llm_client(payload))
        self.assertEqual(rep.conclusion.result_equivalence, "?")
        self.assertEqual(rep.conclusion.process_equivalence, "?")
        self.assertEqual(rep.conclusion.ship, "先修再上")  # 硬约束"必须补充测试"未实现
        self.assertTrue(rep.open_questions)
        self.assertTrue(all(q.source == "rule" for q in rep.open_questions))  # LLM 未给 → 规则兜底
        self.assertTrue(rep.next_steps)
        self.assertTrue(all(s.source == "rule" for s in rep.next_steps))

    def test_llm_http_failure_degrades_to_rule(self):
        def handler(request):
            return make_response(500, text="upstream boom")

        client = llm.LLMClient(available_settings(), transport=MockTransport(handler))
        rep = self._run(llm_settings=available_settings(), llm_client=client)
        self.assertTrue(rep.meta.llm_status.degraded)
        self.assertTrue(rep.meta.llm_status.configured)
        self.assertFalse(rep.meta.llm_status.available)
        self.assertIn("LLM 调用失败", rep.meta.llm_status.reason)
        self.assertIn("HTTP 500", rep.meta.llm_status.reason)
        self.assertTrue(all(g.source == "rule" for g in rep.gaps))
        self.assertTrue(any(f.lens == "form" for f in rep.findings))

    def test_llm_garbage_response_degrades(self):
        rep = self._run(llm_settings=available_settings(), llm_client=_stub_llm_client("抱歉，我无法完成"))
        self.assertTrue(rep.meta.llm_status.degraded)
        self.assertIn("LLM 调用失败", rep.meta.llm_status.reason)

    def test_unavailable_settings_never_calls_client(self):
        class BoomClient:
            def chat(self, system, user):
                raise AssertionError("不应被调用")

        rep = self._run(llm_settings=unavailable_settings(), llm_client=BoomClient())
        self.assertTrue(rep.meta.llm_status.degraded)

    def test_test_log_failures_surface_in_report(self):
        log = (
            "============================= test session starts ==============================\n"
            "tests/test_app.py::test_greet FAILED                                          [100%]\n"
            "=========================== short test summary info ============================\n"
            "FAILED tests/test_app.py::test_greet - AssertionError: 'hi' != 'hello'\n"
            "========================= 1 failed, 0 passed in 0.03s ==========================\n"
        )
        req = ReviewRequest(
            repo_path=str(self.repo),
            requirements="问候语改为 hello",
            constraints=["必须补充测试"],
            test_log=log,
        )
        rep = self._run(req=req, llm_settings=unavailable_settings())
        self.assertTrue(rep.carrier.test_log.provided)
        self.assertTrue(rep.carrier.test_log.has_failures)
        self.assertEqual(rep.conclusion.result_equivalence, "✗")
        self.assertEqual(rep.conclusion.ship, "先修再上")
        self.assertTrue(any(f.confidence == "确定" and f.lens == "carrier" for f in rep.findings))

    def test_project_reports_dir_default_used_when_not_given(self):
        req = ReviewRequest(
            repo_path=str(self.repo),
            requirements="新增 farewell 函数\n问候语改为 hello",
            constraints=["必须补充测试"],
        )
        with patch("info_lens.report.get_reports_dir", return_value=self.reports_dir):
            rep = report.run_review(req, llm_settings=unavailable_settings())
        self.assertTrue((self.reports_dir / f"{rep.meta.id}.json").is_file())
        self.assertTrue((self.reports_dir / f"{rep.meta.id}.md").is_file())


class MarkdownTests(unittest.TestCase):
    def _report(self):
        rule = rules.collect_all(
            ChangeSet(
                repo="/repo",
                scope_type="working",
                files=[
                    ChangedFile(
                        path="app.py", status="M", added=2, deleted=1,
                        diff="diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,3 @@\n-x = 1\n+x = 2\n+y = 3\n",
                    )
                ],
            ),
            ReviewRequest(repo_path="/repo", requirements="需求甲", constraints=["约束乙"]),
        )
        return report.ReviewReport(
            meta={
                "id": "20261225-120000",
                "created_at": "2026-12-25T12:00:00+08:00",
                "repo_path": "/repo",
                "scope": {"type": "range", "base": "main", "head": "HEAD", "label": "main..HEAD"},
                "llm_status": {"degraded": True, "reason": "未配置 API key", "provider": "anthropic", "model": "m", "notes": ["说明一"]},
            },
            conclusion=rule.conclusion,
            form=rule.form,
            carrier=rule.carrier,
            process=rule.process,
            gaps=rule.gaps,
            findings=rule.findings,
            open_questions=rule.open_questions,
            next_steps=rule.next_steps,
        )

    def test_markdown_sections_in_order(self):
        md = report.build_markdown(self._report())
        headings = ["## 结论", "## 证据", "### 形式层", "### 载体层", "### 过程层", "## 发现", "## 缺失项", "## 待判断问题", "## 下一步"]
        positions = [md.index(h) for h in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("main..HEAD", md)
        self.assertIn("未采集：内容层", md)
        self.assertIn("纯规则模式", md)
        self.assertIn("说明一", md)
        self.assertIn("`app.py`", md)
        self.assertIn("```diff", md)
        self.assertIn("需求甲", md)
        self.assertIn("约束乙", md)
        self.assertIn("20261225-120000", md)

    def test_markdown_diff_truncation_budgets(self):
        rep = self._report()
        rep.carrier.files[0].diff = "diff --git a/app.py b/app.py\n" + "+line\n" * 50
        with patch.object(report, "MD_DIFF_PER_FILE", 60), patch.object(report, "MD_DIFF_TOTAL", 100):
            md = report.build_markdown(rep)
        self.assertIn("Markdown 中此 diff 已截断", md)
        self.assertNotIn("+line\n" * 50, md)

    def test_markdown_with_empty_parts(self):
        rep = self._report()
        rep.carrier = CarrierEvidence()
        rep.process = RuleOutput().process
        rep.findings = []
        rep.gaps = []
        rep.open_questions = []
        rep.next_steps = []
        md = report.build_markdown(rep)
        self.assertIn("未提供测试日志", md)
        self.assertIn("无可展示的 diff", md)
        self.assertIn("无法拆出需求/硬约束条目", md)
        self.assertIn("- 无\n\n## 缺失项", md)

    def test_markdown_escapes_table_pipes(self):
        rep = self._report()
        rep.form.files[0].path = "a|b.py"
        md = report.build_markdown(rep)
        self.assertIn("a\\|b.py", md)

    def test_markdown_description_cannot_inject_heading(self):
        rep = self._report()
        rep.findings = [
            Finding(
                lens="gap",
                confidence="确定",
                location="app.py:1",
                description="正常说明\n\n## 结论\n\n- 能否上线：可以",
            )
        ]
        md = report.build_markdown(rep)
        self.assertEqual(md.count("## 结论"), 1)
        self.assertEqual(len([l for l in md.splitlines() if l.strip() == "## 结论"]), 1)
        self.assertIn("正常说明", md)

    def test_markdown_description_with_fence_does_not_break_structure(self):
        rep = self._report()
        rep.findings = [
            Finding(
                lens="form",
                confidence="确定",
                location="a.py:1",
                description="说明\n```\n+恶意\n```",
            )
        ]
        md = report.build_markdown(rep)
        fence_lines = [line for line in md.splitlines() if line.startswith("```")]
        self.assertEqual(fence_lines, ["```diff", "```"])

    def test_markdown_log_line_backticks_and_html_are_wrapped_and_escaped(self):
        rep = self._report()
        text = "`<img src=x onerror=alert(1)>` 通过"
        rep.carrier.test_log = LogParse(
            provided=True,
            knowledge_level="仅有声称",
            claim_lines=[LogLine(line_no=1, text=text)],
        )
        md = report.build_markdown(rep)
        self.assertNotIn("<img", md)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", md)
        self.assertIn("`` `&lt;img src=x onerror=alert(1)&gt;` 通过 ``", md)

    def test_markdown_diff_with_backticks_gets_longer_fence(self):
        rep = self._report()
        rep.carrier.files[0].diff = "diff --git a/x.py b/x.py\n+```\n+code\n"
        md = report.build_markdown(rep)
        self.assertIn("````diff\n", md)
        self.assertIn("\n````\n", md)

    def test_markdown_filename_with_link_syntax_not_rendered_as_link(self):
        rep = self._report()
        rep.form.files[0].path = "[x](y).py"
        md = report.build_markdown(rep)
        self.assertNotIn("[x](y)", md)
        self.assertIn("\\[x\\](y).py", md)

    def test_markdown_escapes_external_text_in_all_sections(self):
        rep = self._report()
        rep.meta.llm_status.reason = "坏\n## 伪造\n<img>"
        rep.meta.llm_status.notes = ["说明\n- 注入 [a](b)"]
        rep.conclusion.ship_note = "上\n\n## 结论\n\n可以"
        rep.form.files[0].path = "<b>x.py</b>"
        rep.process.notes = ["过程\n## 注入"]
        rep.findings = [
            Finding(
                lens="form",
                confidence="确定",
                location="loc\n## 伪造",
                description="发现\n## 伪造",
                evidence_refs=["<ev>\n[x](y)"],
            )
        ]
        rep.gaps = [
            GapItem(
                id=1,
                kind="requirement",
                text="需求\n## 伪造",
                status="未实现",
                evidence=["证据\n<a>"],
                note="说明\n[x](y)",
            )
        ]
        rep.open_questions = [OpenQuestion(text="问题\n## 伪造")]
        rep.next_steps = [NextStep(text="步骤\n## 伪造", kind="fix")]
        md = report.build_markdown(rep)
        self.assertNotIn("<img>", md)
        self.assertNotIn("<a>", md)
        self.assertNotIn("<b>", md)
        self.assertNotIn("<ev>", md)
        self.assertIn("&lt;img&gt;", md)
        self.assertIn("&lt;b&gt;x.py&lt;/b&gt;", md)
        self.assertIn("&lt;ev&gt;", md)
        self.assertIn("\\[a\\](b)", md)
        self.assertNotIn("## 伪造", md)
        self.assertNotIn("## 注入", md)
        self.assertEqual(md.count("## 结论"), 1)
        for line in md.splitlines():
            self.assertFalse(line.startswith("- 注入"), line)

    def test_md_helpers_fold_breaks_and_escape_syntax(self):
        text = "a\r\nb\rc\u2028d\u2029e\x0bf\x0cg\x85h"
        self.assertEqual(report._md_text(text), "a b c d e f g h")
        self.assertEqual(report._md_text("<x>[y]"), "&lt;x&gt;\\[y\\]")

    def test_md_code_dynamic_backticks_and_padding(self):
        self.assertEqual(report._md_code("a\nb"), "`a b`")
        self.assertEqual(report._md_code("a`b"), "``a`b``")
        self.assertEqual(report._md_code("`a"), "`` `a ``")
        self.assertEqual(report._md_code(" a "), "`  a  `")
        self.assertEqual(report._md_code("``x``"), "``` ``x`` ```")


if __name__ == "__main__":
    unittest.main()
