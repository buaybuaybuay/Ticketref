import importlib
import os
import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

from test_reporting import ReportingTestResult, Tee, write_reports


BACKEND_DIR = Path(__file__).resolve().parent
REPORT_DIR = BACKEND_DIR.parent / "test-results" / "report"
EVIDENCE_DIR = REPORT_DIR / "evidence"
LOG_PATH = REPORT_DIR / "test-run.log"


def main():
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["TICKET_TEST_ARTIFACTS_DIR"] = str(EVIDENCE_DIR)

    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for module_name in ("test_app", "ui_automation"):
        module = importlib.import_module(module_name)
        suite.addTests(loader.loadTestsFromModule(module))

    started_at = time.monotonic()
    with LOG_PATH.open("w", encoding="utf-8") as log_file:
        runner = unittest.TextTestRunner(
            stream=Tee(sys.stderr, log_file),
            verbosity=2,
            resultclass=ReportingTestResult,
        )
        result = runner.run(suite)
    duration = time.monotonic() - started_at
    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")

    write_reports(
        result,
        REPORT_DIR,
        EVIDENCE_DIR,
        LOG_PATH,
        generated_at,
        duration,
    )
    print("Test Summary: {}".format(REPORT_DIR / "test-summary.html"))
    print("Test Report:  {}".format(REPORT_DIR / "test-report.html"))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
