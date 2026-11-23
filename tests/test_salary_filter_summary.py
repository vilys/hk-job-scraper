# -*- coding: utf-8 -*-
"""`--salary-min` 排除明細：三態判定、跨頁累計、人類摘要（零請求、離線）。

為何要分「薪金不足」與「無法判斷」：
  兩者都會讓職位從結果消失，但意義相反——前者是使用者要的篩選，
  後者是站方沒有薪金資訊（Negotiable / Competitive / 空白）。混為一談會讓
  求職者誤判「市面沒有高薪職缺」。本檔守住四件事：
  1. `_salary_min_verdict` 三態正確（含時薪換算、區間取上限、無法解析）；
  2. `scrape_all` 跨頁累計，且 `report()["salaryFilter"]` 可被 CLI 取用；
  3. 人類摘要把 unknown 筆數與說明印出來，0 筆時也講清楚；
  4. JSON 封套（schema v2）不因這次改動新增鍵。
"""
from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout

from base_scraper import BaseScraper
from hkjobs import aggregate, cli, contract
from hkjobs.contract import SourceResult, search_payload
from job_model import JobRecord


def make_job(job_id="j1", salary="", posted_date="1d ago", source="dummy"):
    return JobRecord(
        job_id=job_id,
        source=source,
        title="Engineer",
        company="Example Ltd",
        location="Hong Kong",
        salary=salary,
        job_type="Full time",
        industry="IT",
        description="",
        requirements="",
        url=f"https://example.test/job/{job_id}",
        posted_date=posted_date,
        scraped_at="2026-11-15T00:00:00",
    )


class _SalaryStub(BaseScraper):
    """不連網的假來源：只回傳預設頁面資料。"""

    source = "dummy"

    def __init__(self, pages):
        super().__init__()
        self.pages = pages
        self.visited = []

    def search(self, keyword, page, district, category=None, industry=None, sort=None):
        self.visited.append(page)
        return list(self.pages.get(page, []))

    def get_detail(self, job_url):
        return None

    def _sleep(self, extra=0.0):
        pass


class TestVerdict(unittest.TestCase):
    def test_three_states(self):
        cases = {
            "$30,000 per month": "keep",
            "$10,000 per month": "below",
            "Negotiable": "unknown",
            "": "unknown",
            "Competitive": "unknown",
        }
        for salary, expected in cases.items():
            with self.subTest(salary=salary):
                job = make_job(salary=salary)
                self.assertEqual(
                    BaseScraper._salary_min_verdict(job, 17000), expected
                )

    def test_uses_upper_bound_like_site(self):
        # $15,000–$20,000 的上限達 17,000 → keep（與站方 salaryMin 語意一致）
        job = make_job(salary="$15,000 – $20,000 per month")
        self.assertEqual(BaseScraper._salary_min_verdict(job, 17000), "keep")
        self.assertEqual(BaseScraper._salary_min_verdict(job, 21000), "below")

    def test_hourly_is_converted_before_compare(self):
        # 120 × 176 = 21,120 → keep；45 × 176 = 7,920 → below
        self.assertEqual(
            BaseScraper._salary_min_verdict(make_job(salary="$120 per hour"), 17000),
            "keep",
        )
        self.assertEqual(
            BaseScraper._salary_min_verdict(make_job(salary="$45 per hour"), 17000),
            "below",
        )

    def test_legacy_bool_matches_verdict(self):
        for salary in ("$30,000 per month", "$10,000 per month", "Negotiable"):
            with self.subTest(salary=salary):
                job = make_job(salary=salary)
                self.assertEqual(
                    BaseScraper._meets_salary_min(job, 17000),
                    BaseScraper._salary_min_verdict(job, 17000) == "keep",
                )


class TestAccumulation(unittest.TestCase):
    def _pages(self):
        return {
            1: [
                make_job("high", "$30,000 per month"),
                make_job("low", "$10,000 per month"),
                make_job("neg", "Negotiable"),
            ],
            2: [
                make_job("blank", ""),
                make_job("low2", "$12,000 per month"),
            ],
        }

    def test_counts_split_by_reason(self):
        s = _SalaryStub(self._pages())
        s.scrape_all("x", max_pages=2, salary_min=17000)
        self.assertEqual(s.salary_filter, {"below": 2, "unknown": 2})

    def test_report_exposes_stats(self):
        s = _SalaryStub(self._pages())
        s.scrape_all("x", max_pages=2, salary_min=17000)
        self.assertEqual(s.report()["salaryFilter"], {"below": 2, "unknown": 2})

    def test_stats_reset_between_runs(self):
        s = _SalaryStub(self._pages())
        s.scrape_all("x", max_pages=2, salary_min=17000)
        s.scrape_all("x", max_pages=1, salary_min=17000)
        self.assertEqual(s.salary_filter, {"below": 1, "unknown": 1})

    def test_no_salary_min_leaves_stats_empty(self):
        s = _SalaryStub(self._pages())
        s.scrape_all("x", max_pages=1)
        self.assertEqual(s.salary_filter, {"below": 0, "unknown": 0})


def _render(results, salary_min=17000):
    out = io.StringIO()
    jobs = [j.to_dict() for r in results if r.status == "ok" for j in r.jobs]
    v2 = [aggregate.to_v2(j) for j in jobs]
    with redirect_stdout(out):
        cli._print_human(
            results,
            contract.exit_code_for(results),
            jobs=v2,
            out_path=None,
            no_list=True,
            salary_min=salary_min,
        )
    return out.getvalue()


class TestHumanSummary(unittest.TestCase):
    def test_unknown_reason_is_printed(self):
        r = SourceResult("dummy", "ok", [make_job(salary="Negotiable")],
                         salary_below=3, salary_unknown=2)
        text = _render([r])
        self.assertIn("薪金排除（本次取回後再篩）：共 5 筆", text)
        self.assertIn("薪金不足 3 筆", text)
        self.assertIn("無法判斷 2 筆", text)
        self.assertIn("不代表薪金偏低", text)

    def test_unknown_zero_omits_note(self):
        r = SourceResult("dummy", "ok", [], salary_below=4, salary_unknown=0)
        text = _render([r])
        self.assertIn("薪金不足 4 筆", text)
        self.assertNotIn("無法判斷", text)

    def test_zero_drop_is_stated(self):
        r = SourceResult("dummy", "ok", [], salary_below=0, salary_unknown=0)
        text = _render([r])
        self.assertIn("薪金排除：0 筆（取回的職位全部符合門檻）", text)

    def test_multi_source_distribution(self):
        a = SourceResult("a", "ok", [], salary_below=3, salary_unknown=1)
        b = SourceResult("b", "ok", [], salary_below=2, salary_unknown=0)
        text = _render([a, b])
        self.assertIn("分布：a 4、b 2", text)

    def test_single_source_has_no_distribution(self):
        r = SourceResult("a", "ok", [], salary_below=3, salary_unknown=1)
        self.assertNotIn("分布：", _render([r]))

    def test_not_printed_without_salary_min(self):
        r = SourceResult("a", "ok", [], salary_below=3, salary_unknown=1)
        self.assertNotIn("薪金排除", _render([r], salary_min=None))


class TestJsonContractUnchanged(unittest.TestCase):
    def test_source_rows_keep_original_keys(self):
        r = SourceResult("dummy", "ok", [make_job(salary="Negotiable")],
                         salary_below=3, salary_unknown=2)
        payload = search_payload({"source": "dummy"}, [r], contract.EXIT_OK)
        self.assertEqual(payload["schemaVersion"], 2)
        self.assertEqual(
            set(payload["summary"]["sources"][0]),
            {"name", "status", "jobs", "error", "coverage"},
        )
        self.assertEqual(len(payload["jobs"]), 1)
        # 13 個來源欄位 + 6 個派生欄位（salary_min/max/period、posted_date_raw、
        # sources、urls）；鍵數與本次改動前相同，證明排除統計沒漏進 jobs[]。
        self.assertEqual(len(payload["jobs"][0]), 19)


if __name__ == "__main__":
    unittest.main()
