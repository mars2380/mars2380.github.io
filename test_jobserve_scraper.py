from contextlib import redirect_stdout
from io import StringIO
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import jobserve_scraper
from jobserve_scraper import (
    Job,
    enrich_jobs_with_details,
    fetch_html,
    parse_jobs,
    scrape_search_with_pagination,
    write_html,
)


class JobServeParserTests(unittest.TestCase):
    def test_fetch_html_retries_playwright_timeouts(self):
        class PlaywrightTimeoutError(Exception):
            pass

        page = MagicMock()
        page.goto.side_effect = [PlaywrightTimeoutError("temporary timeout"), None]
        page.content.return_value = "<html>ok</html>"
        browser_context = MagicMock()
        browser_context.new_page.return_value = page
        browser = MagicMock()
        browser.new_context.return_value = browser_context
        playwright = MagicMock()
        playwright.chromium.launch.return_value = browser
        sync_playwright = MagicMock()
        sync_playwright.return_value.start.return_value = playwright
        playwright_module = ModuleType("playwright")
        playwright_module.__path__ = []
        sync_api_module = SimpleNamespace(
            sync_playwright=sync_playwright,
            TimeoutError=PlaywrightTimeoutError,
            Error=Exception,
        )

        with (
            patch.dict(
                sys.modules,
                {
                    "playwright": playwright_module,
                    "playwright.sync_api": sync_api_module,
                },
            ),
            patch("jobserve_scraper.time.sleep") as sleep,
        ):
            html = fetch_html("https://example.test/search", timeout=1)

        self.assertEqual(html, "<html>ok</html>")
        self.assertEqual(page.goto.call_count, 2)
        page.goto.assert_called_with(
            "https://example.test/search",
            wait_until="networkidle",
            timeout=1000,
        )
        sleep.assert_called_once_with(1)
        browser.new_context.assert_called_once_with(
            user_agent=jobserve_scraper.REQUEST_HEADERS["User-Agent"],
            extra_http_headers={
                key: value
                for key, value in jobserve_scraper.REQUEST_HEADERS.items()
                if key != "User-Agent"
            },
            ignore_https_errors=False,
        )

    def test_job_url_uses_job_detail_link_not_results_link(self):
        source_url = (
            "https://www.jobserve.com/gb/en/mob/jobsearch/results/"
            "0939F16F19FE1954F6B4"
        )
        expected_job_url = (
            "https://www.jobserve.com/gb/en/mob/job/"
            "EFC60D4EDCB4138640?shid=0939F16F19FE1954F6B4&page=1"
        )
        html = """
        <ul>
          <li id="J123">
            <a href="/gb/en/mob/job/EFC60D4EDCB4138640?shid=0939F16F19FE1954F6B4&page=1">
              <span class="position">Example role</span>
            </a>
            <a href="/gb/en/mob/jobsearch/results/0939F16F19FE1954F6B4">
              <span>Search results</span>
            </a>
          </li>
        </ul>
        """

        jobs = parse_jobs(html, source_url)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].job_url, expected_job_url)

    def test_generated_html_includes_last_updated_timestamp(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "index.html"
            write_html(output_path, [])

            html = output_path.read_text(encoding="utf-8")

        self.assertRegex(
            html,
            r"<p>Last updated: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}</p>",
        )

    def test_generated_html_has_a_filter_for_each_column(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "index.html"
            write_html(output_path, [])

            html = output_path.read_text(encoding="utf-8")

        self.assertEqual(html.count('data-column-filter aria-label='), 7)
        self.assertIn('aria-label="Filter employment business"', html)
        self.assertIn("row.cells[index].textContent", html)
        self.assertIn('id="job-count" aria-live="polite"', html)

    def test_scraper_fetches_pages_from_the_jobserve_search_session(self):
        search_url = (
            "https://www.jobserve.com/gb/en/mob/jobsearch/results"
            "?savedsearchid=SEARCH123"
        )
        first_page = """
        <span class="searchval">DevOps | London</span>
        <li id="JONE">
          <a href="/gb/en/mob/job/ONE?shid=SESSION123&amp;page=1">
            <span class="position">Page one job</span>
          </a>
          <span class="salary">£500</span>
          <span class="location">London</span>
          <span class="etime">1 hour ago</span>
        </li>
        """
        second_page = """
        <span class="searchval">DevOps | London</span>
        <li id="JTWO">
          <a href="/gb/en/mob/job/TWO?shid=SESSION123&amp;page=2">
            <span class="position">Page two job</span>
          </a>
          <span class="salary">£600</span>
          <span class="location">London</span>
          <span class="etime">2 hours ago</span>
        </li>
        """

        with (
            patch(
                "jobserve_scraper.fetch_html",
                side_effect=[first_page, second_page, "<html></html>"],
            ) as fetch_html,
            patch("jobserve_scraper.time.sleep"),
        ):
            jobs = scrape_search_with_pagination(
                search_url=search_url,
                timeout=10,
                delay=0,
                max_pages=4,
                insecure=False,
            )

        self.assertEqual([job.position for job in jobs], ["Page one job", "Page two job"])
        self.assertEqual(
            [call.args[0] for call in fetch_html.call_args_list],
            [
                search_url,
                "https://www.jobserve.com/gb/en/mob/jobsearch/results/SESSION123?page=2",
                "https://www.jobserve.com/gb/en/mob/jobsearch/results/SESSION123?page=3",
            ],
        )

    def test_details_are_fetched_once_per_unique_job_url(self):
        jobs = [
            Job("Search", "One", "", "https://example.test/one", "London", "1 hour ago"),
            Job("Search", "Two", "", "https://example.test/two", "London", "2 hours ago"),
            Job("Search", "One duplicate", "", "https://example.test/one", "London", "1 hour ago"),
        ]
        detail_fields = {
            "https://example.test/one": ("Agency One", "Contact One"),
            "https://example.test/two": ("Agency Two", "Contact Two"),
        }

        with (
            patch(
                "jobserve_scraper.fetch_html",
                side_effect=lambda url, timeout, insecure: url,
            ) as fetch_html,
            patch(
                "jobserve_scraper.extract_job_detail_fields",
                side_effect=lambda html: detail_fields[html],
            ),
        ):
            enrich_jobs_with_details(jobs, timeout=10, insecure=False)

        self.assertEqual(fetch_html.call_count, 2)
        self.assertEqual(
            [(job.employment_business, job.contact) for job in jobs],
            [
                ("Agency One", "Contact One"),
                ("Agency Two", "Contact Two"),
                ("Agency One", "Contact One"),
            ],
        )

    def test_details_use_the_shared_playwright_fetcher(self):
        jobs = [
            Job("Search", "One", "", "https://example.test/one", "London", "1 hour ago"),
            Job("Search", "One duplicate", "", "https://example.test/one", "London", "1 hour ago"),
        ]
        fetcher = MagicMock()
        fetcher.fetch_html.return_value = "<html></html>"

        with patch(
            "jobserve_scraper.extract_job_detail_fields",
            return_value=("Agency One", "Contact One"),
        ):
            enrich_jobs_with_details(
                jobs,
                timeout=10,
                insecure=False,
                fetcher=fetcher,
            )

        fetcher.fetch_html.assert_called_once_with("https://example.test/one", timeout=10)
        self.assertEqual(
            [(job.employment_business, job.contact) for job in jobs],
            [("Agency One", "Contact One"), ("Agency One", "Contact One")],
        )

    def test_failed_searches_do_not_overwrite_existing_reports(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_html = Path(temp_dir) / "index.html"
            output_json = Path(temp_dir) / "jobs.json"
            output_html.write_text("previous report", encoding="utf-8")
            output_json.write_text("previous data", encoding="utf-8")

            with (
                patch("jobserve_scraper.URLS", ["https://example.test/search"]),
                patch(
                    "jobserve_scraper.scrape_search_with_pagination",
                    side_effect=RuntimeError("network unavailable"),
                ),
                patch(
                    "sys.argv",
                    [
                        "jobserve_scraper.py",
                        "--output-html",
                        str(output_html),
                        "--output-json",
                        str(output_json),
                    ],
                ),
                redirect_stdout(StringIO()) as output,
            ):
                exit_code = jobserve_scraper.main()

            self.assertEqual(exit_code, 1)
            self.assertEqual(output_html.read_text(encoding="utf-8"), "previous report")
            self.assertEqual(output_json.read_text(encoding="utf-8"), "previous data")
            self.assertIn("searches failed", output.getvalue())

    def test_empty_scrapes_do_not_overwrite_existing_reports(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_html = Path(temp_dir) / "index.html"
            output_json = Path(temp_dir) / "jobs.json"
            output_html.write_text("previous report", encoding="utf-8")
            output_json.write_text("previous data", encoding="utf-8")

            with (
                patch("jobserve_scraper.URLS", ["https://example.test/search"]),
                patch("jobserve_scraper.scrape_search_with_pagination", return_value=[]),
                patch(
                    "sys.argv",
                    [
                        "jobserve_scraper.py",
                        "--output-html",
                        str(output_html),
                        "--output-json",
                        str(output_json),
                    ],
                ),
                redirect_stdout(StringIO()) as output,
            ):
                exit_code = jobserve_scraper.main()

            self.assertEqual(exit_code, 1)
            self.assertEqual(output_html.read_text(encoding="utf-8"), "previous report")
            self.assertEqual(output_json.read_text(encoding="utf-8"), "previous data")
            self.assertIn("No jobs were returned", output.getvalue())


if __name__ == "__main__":
    unittest.main()
