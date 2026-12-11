import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "redact_harbor_artifacts",
    Path(__file__).resolve().parents[1] / "redact_harbor_artifacts.py",
)
redactor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(redactor)


class RedactionTest(unittest.TestCase):
    def test_collects_credentials_without_treating_token_limits_as_secrets(self):
        values = redactor.credential_values(
            {
                "EXA_API_KEY": "fake-exa",
                "HARBOR_MAX_TOKENS": "8192",
                "HARBOR_ANALYZER_ENABLED": "1",
                "API_KEY": "",
                "HARBOR_LLM_KWARGS": '{"api_key":"fake-llm","max_tokens":8192,"extra_headers":{"x-auth":"fake-header"}}',
                "OPENCODE_CONFIG_CONTENT": '{"provider":{"custom":{"options":{"apiKey":"fake-opencode"}}}}',
                "OPENCODE_RUNTIME_SECRETS_JSON": '{"CUSTOM_AUTH":"fake-runtime"}',
                "HARBOR_ANTHROPIC_CUSTOM_HEADERS": "Authorization: Bearer fake-bearer",
                "HTTPS_PROXY": "https://user:fake-password@proxy.example.test",
            }
        )
        self.assertEqual(
            set(values),
            {
                b"fake-exa",
                b"fake-llm",
                b"fake-header",
                b"fake-opencode",
                b"fake-runtime",
                b"Bearer fake-bearer",
                b"fake-password",
            },
        )

    def test_redacts_overlapping_values_in_binary_and_hidden_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".transcript"
            path.write_bytes(b"\xff fake-long-key fake-long 8192")
            redactor.redact(root, [b"fake-long-key", b"fake-long"])
            self.assertEqual(path.read_bytes(), b"\xff *** *** 8192")

    def test_rejects_secret_filenames_and_symlinks(self):
        for kind in ("filename", "symlink"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                if kind == "filename":
                    (root / "fake-secret.log").touch()
                else:
                    (root / "link").symlink_to(root / "missing")
                with self.assertRaises(ValueError):
                    redactor.redact(root, [b"fake-secret"])

    def test_cli_reports_why_upload_was_refused_without_sensitive_details(self):
        for kind, reason in (
            ("filename", "credential in artifact filename"),
            ("symlink", "symlink in staged artifacts"),
            ("config", "invalid JSON in credential configuration"),
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                environment = {"API_KEY": "fake-secret"}
                if kind == "filename":
                    (root / "fake-secret.log").touch()
                elif kind == "symlink":
                    (root / "fake-secret.log").symlink_to(root / "missing")
                else:
                    environment["HARBOR_LLM_KWARGS"] = "fake-secret"
                result = subprocess.run(
                    [sys.executable, SPEC.origin, tmp],
                    env=environment,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                self.assertIn("refusing to upload", result.stderr)
                self.assertNotIn(tmp, result.stderr)
                self.assertNotIn("fake-secret", result.stderr)


if __name__ == "__main__":
    unittest.main()
