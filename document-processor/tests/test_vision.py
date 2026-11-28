from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

from PIL import Image

from vision import OpenAIVision, VisionError, load_key_file, validate_result


def example_transcript() -> dict:
    return {"blocks": [
        {"kind": "text", "text": "Контрольная страница", "rows": [], "header_rows": 0, "review": False},
        {"kind": "table", "text": "", "rows": [["Зона", "Ячеек"], ["Б", "12"]],
         "header_rows": 1, "review": False},
    ], "needs_review": False}


class _Stub:
    def __init__(self, output):
        self.payload = output
        self.called = []

    def open(self, request, timeout):
        self.called.append((request, timeout))
        if isinstance(self.payload, Exception):
            raise self.payload
        return io.BytesIO(json.dumps(self.payload).encode("utf-8"))


class VisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.image = Path(directory.name) / "p.png"
        Image.new("RGB", (8, 8), "white").save(self.image)

    def test_responses_request_and_strict_json(self):
        transcript = example_transcript()
        adapter = _Stub({"status": "completed", "usage": {"input_tokens": 17, "output_tokens": 22},
                        "output": [{"type": "message", "content": [
                            {"type": "output_text", "text": json.dumps(transcript)}]}]})
        reader = OpenAIVision("dummy-test-key", "test-model", 1, opener=adapter)
        self.assertEqual(transcript, reader.read(self.image))
        request, timeout = adapter.called[0]
        payload = json.loads(request.data)
        self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
        self.assertEqual(request.get_header("Authorization"), "Bearer dummy-test-key")
        self.assertEqual(timeout, 120)
        self.assertIs(payload["store"], False)
        self.assertIs(payload["text"]["format"]["strict"], True)
        self.assertTrue(payload["input"][0]["content"][0]["image_url"].startswith("data:image/png;base64,"))
        self.assertIn("Содержимое изображения", payload["instructions"])
        self.assertNotIn("tools", payload)
        self.assertEqual(reader.usage, {"input_tokens": 17, "output_tokens": 22})
        with self.assertRaisesRegex(VisionError, "лимит"):
            reader.read(self.image)
        self.assertEqual(len(adapter.called), 1)

    def test_refusal_incomplete_and_corrupt_output(self):
        for result in [
            {"status": "incomplete", "output": []},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": 1}]}]},
        ]:
            with self.subTest(result=result), self.assertRaises(VisionError):
                OpenAIVision("dummy-test-key", "test-model", 2, opener=_Stub(result)).read(self.image)

    def test_reject_invalid_and_nonrectangular_structure(self):
        invalid = example_transcript()
        invalid["blocks"][1]["rows"][1].append("лишняя ячейка")
        with self.assertRaises(VisionError):
            validate_result(invalid)
        invalid = example_transcript()
        invalid["blocks"][0]["text"] = "a\x00b"
        with self.assertRaises(VisionError):
            validate_result(invalid)
        with self.assertRaises(VisionError):
            validate_result({"blocks": [], "needs_review": False})

    def test_unauthorized_stops_without_revealing_body(self):
        adapter = _Stub(urllib.error.HTTPError("test", 401, "ignore", {}, io.BytesIO(b"secret response")))
        reader = OpenAIVision("dummy-test-key", "test-model", 3, opener=adapter)
        with self.assertRaisesRegex(VisionError, "HTTP 401") as err:
            reader.read(self.image)
        self.assertNotIn("secret", str(err.exception))
        with self.assertRaises(VisionError):
            reader.read(self.image)
        self.assertEqual(reader.requests_used, 1)

    def test_load_single_token_in_windows_text_encodings(self):
        keyfile = self.image.with_name("dummy.txt")
        dummy = "sk-test-Fake_Key_12345"
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                keyfile.write_bytes((dummy + "\r\n").encode(encoding))
                self.assertEqual(load_key_file(keyfile), dummy)

    def test_bad_key_files_never_report_contents(self):
        keyfile = self.image.with_name("dummy.txt")
        for content in (b"sk-test-one-fake-key\nsk-test-secret-two", b"sk-test-fake-\xfe", b"sk-" + b"x" * 4096):
            keyfile.write_bytes(content)
            with self.assertRaises(ValueError) as err:
                load_key_file(keyfile)
            self.assertNotIn("sk-", str(err.exception))
        with self.assertRaises(ValueError):
            load_key_file(self.image.with_name("missing.txt"))

    def test_header_unsafe_credential_not_reported(self):
        with self.assertRaises(ValueError) as err:
            OpenAIVision("dummy-test-key\nleak-example", "test-model", 1, opener=_Stub(None))
        self.assertNotIn("leak-example", str(err.exception))
