import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core.config import load_settings


class ConfigTests(unittest.TestCase):
    def test_cloud_configuration_is_loaded_from_persistent_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory)
            state = runtime / "state"
            state.mkdir()
            (state / "cloud-config.json").write_text(
                json.dumps(
                    {
                        "FITTRACK_API_URL": "https://runtime.example",
                        "FITTRACK_DESKTOP_API_TOKEN": "s" * 40,
                        "FITTRACK_SYNC_SOURCE": "runtime-gym",
                        "FITTRACK_CLOUD_SYNC": "1",
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"FITTRACK_RUNTIME_DIR": str(runtime)},
                clear=True,
            ):
                settings = load_settings()
                self.assertEqual(settings.log_dir, runtime / "logs")
                self.assertEqual(settings.django_base_url, "https://runtime.example")
                self.assertEqual(settings.desktop_api_token, "s" * 40)
                self.assertEqual(os.environ["FITTRACK_CLOUD_SYNC"], "1")


if __name__ == "__main__":
    unittest.main()
