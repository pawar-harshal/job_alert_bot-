import os
import tempfile

_here = os.path.dirname(os.path.abspath(__file__))
os.environ["JOB_ALERT_BOT_CONFIG_PATH"] = os.path.join(_here, "..", "job_alert_bot", "data", "config.example.ini")
os.environ["DEDUPE_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")
