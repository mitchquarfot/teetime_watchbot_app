import io
import json
import logging
import tempfile
import unittest
from datetime import time
from pathlib import Path
from unittest.mock import patch

from config_model import AppConfig, CourseConfig, SchedulerConfig
from main import cmd_history, cmd_status
from models import Preferences
from observability import JsonFormatter, metric


class JsonLoggingTests(unittest.TestCase):
    def test_metric_is_structured_json(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter())
        logger = logging.getLogger("test.metric")
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)

        metric(logger, "provider_success", provider="teeitup", offers=3)

        payload = json.loads(stream.getvalue())
        self.assertEqual(payload["event"], "metric")
        self.assertEqual(payload["metric"], "provider_success")
        self.assertEqual(payload["offers"], 3)


class OperatorCommandTests(unittest.TestCase):
    def config(self, state_path):
        return AppConfig(
            courses=(CourseConfig(
                name="Test",
                type="teeitup",
                url="https://test",
                alias="test",
                facility_id=1,
                course_id="test",
            ),),
            preferences=Preferences(
                earliest=time(6, 30),
                latest=time(9, 30),
                preferred_time=time(7, 30),
            ),
            scheduler=SchedulerConfig(),
            state_path=state_path,
        )

    def test_status_and_history_are_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self.config(str(Path(tmp) / "state.sqlite3"))
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                cmd_status(config)
                status = json.loads(output.getvalue())
            self.assertTrue(status["config_valid"])
            self.assertEqual(status["courses"], 1)
            self.assertIn("liveness", status)
            self.assertIn("freshness", status)
            self.assertIn("health", status)

            with patch("sys.stdout", new_callable=io.StringIO) as output:
                cmd_history(config, 5)
                history = json.loads(output.getvalue())
            self.assertEqual(history["alerts"], [])
            self.assertEqual(history["deliveries"], [])


if __name__ == "__main__":
    unittest.main()