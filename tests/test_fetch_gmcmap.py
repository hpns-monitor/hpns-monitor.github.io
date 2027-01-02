import io
import json
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import requests

from scripts import fetch_gmcmap as fetch


def history_page(timestamp):
    return Mock(text=f"""
        <div id="content-table"><table>
          <thead><tr><th>Date</th><th>CPM</th></tr></thead>
          <tbody><tr><td>{timestamp:%Y-%m-%d %H:%M:%S}</td><td>42</td></tr></tbody>
        </table></div>
    """)


class FetchTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(fetch, "DATA_DIR", directory))
        self.enterContext(patch.object(fetch, "COUNTERS", [fetch.COUNTERS[0]]))
        self.enterContext(patch.dict(os.environ, GITHUB_ACTIONS="true"))
        self.enterContext(self.assertLogs(fetch.log, level="INFO"))
        self.get = self.enterContext(patch.object(requests.Session, "get"))
        self.sleep = self.enterContext(patch.object(fetch.time, "sleep"))
        self.path = directory / f"{fetch.COUNTERS[0]['param_id']}.json"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)

    def save_reading(self, hours_ago=12):
        timestamp = self.now - timedelta(hours=hours_ago)
        state = fetch.load_existing(self.path)
        state["rows"] = [[timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"), 35, None, None, None]]
        self.path.write_text(json.dumps(state))
        return timestamp

    def test_last_retry_recovers_and_appends_readings(self):
        saved = self.save_reading()
        self.get.side_effect = [
            *[requests.ConnectTimeout() for _ in fetch.RETRY_DELAYS],
            history_page(self.now),
            history_page(saved),
        ]
        self.assertEqual(fetch.main(), 0)
        self.assertEqual(self.get.call_args_list[0].kwargs["timeout"], (10, 30))
        self.sleep.assert_has_calls([call(delay) for delay in fetch.RETRY_DELAYS])
        rows = fetch.load_existing(self.path)["rows"]
        self.assertEqual([row[1] for row in rows], [35, 42])

    def test_connect_timeout_warns_and_keeps_recent_history(self):
        saved = self.save_reading()
        before = self.path.read_bytes()
        self.get.side_effect = requests.ConnectTimeout
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(fetch.main(), 0)
        self.assertEqual(self.get.call_count, len(fetch.RETRY_DELAYS) + 1)
        self.assertIn("::warning::", output.getvalue())
        self.assertIn(saved.strftime("%Y-%m-%dT%H:%M:%SZ"), output.getvalue())
        self.assertEqual(self.path.read_bytes(), before)

    def test_later_page_timeout_discards_partial_update(self):
        self.save_reading()
        before = self.path.read_bytes()
        self.get.side_effect = [
            history_page(self.now),
            *[requests.ReadTimeout() for _ in range(len(fetch.RETRY_DELAYS) + 1)],
        ]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(fetch.main(), 0)
        self.assertIn("page 2", output.getvalue())
        self.assertEqual(self.path.read_bytes(), before)

    def test_timeout_without_history_fails(self):
        self.get.side_effect = requests.ConnectTimeout
        self.assertEqual(fetch.main(), 1)
        self.assertFalse(self.path.exists())

    def test_timeout_with_day_old_history_fails(self):
        self.save_reading(hours_ago=24)
        before = self.path.read_bytes()
        self.get.side_effect = requests.ConnectTimeout
        self.assertEqual(fetch.main(), 1)
        self.assertEqual(self.path.read_bytes(), before)

    def test_forbidden_is_a_failure_even_with_recent_history(self):
        self.save_reading()
        response = requests.Response()
        response.status_code = 403
        self.get.return_value = response
        self.assertEqual(fetch.main(), 1)
        self.get.assert_called_once()
        self.sleep.assert_not_called()

    def test_server_error_retries_but_is_not_treated_as_a_timeout(self):
        self.save_reading()
        response = requests.Response()
        response.status_code = 503
        self.get.return_value = response
        self.assertEqual(fetch.main(), 1)
        self.assertEqual(self.get.call_count, len(fetch.RETRY_DELAYS) + 1)

    def test_all_counters_failing_returns_an_error(self):
        fetch.COUNTERS.append({"param_id": "2", "name": "second-counter"})
        self.get.side_effect = requests.ConnectTimeout
        self.assertEqual(fetch.main(), 1)
        self.assertEqual(self.get.call_count, 2 * (len(fetch.RETRY_DELAYS) + 1))
