import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nepen.weak_labels import (
    SUMMARY_SYSTEM_PROMPT,
    build_summary_prompt,
    generate_weak_labels,
    parse_chat_response,
    read_documents,
)

NEPALI = "अर्थमन्त्रीले आज संसदमा बजेट सार्वजनिक गर्ने तयारी गरेका छन्।"


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.raised = False

    def raise_for_status(self):
        self.raised = True

    def json(self):
        return self.payload


class FakeClient:
    def __init__(self, contents):
        self.contents = list(contents)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        content = self.contents.pop(0)
        if isinstance(content, Exception):
            raise content
        return FakeResponse({"choices": [{"message": {"content": content}}]})


class TestPromptBuilding(unittest.TestCase):
    def test_prompt_contains_instructions_and_source(self):
        messages = build_summary_prompt(f"  {NEPALI}  ", max_words=90)
        self.assertEqual(messages[0], {"role": "system", "content": SUMMARY_SYSTEM_PROMPT})
        self.assertIn(NEPALI, messages[1]["content"])
        self.assertIn("90", messages[1]["content"])

    def test_empty_text_is_rejected(self):
        with self.assertRaises(ValueError):
            build_summary_prompt("   ")


class TestResponseParsing(unittest.TestCase):
    def test_extracts_and_normalizes_content(self):
        payload = {"choices": [{"message": {"content": "  The budget will be unveiled.\u200b  "}}]}
        self.assertEqual(parse_chat_response(payload), "The budget will be unveiled.")

    def test_malformed_and_empty_payloads_raise(self):
        with self.assertRaises(ValueError):
            parse_chat_response({"choices": []})
        with self.assertRaises(ValueError):
            parse_chat_response({"choices": [{"message": {"content": "   "}}]})
        with self.assertRaises(ValueError):
            parse_chat_response({})


class TestWeakLabelGeneration(unittest.TestCase):
    def test_calls_endpoint_per_document_and_builds_summarize_records(self):
        client = FakeClient(["The finance minister will unveil the budget.", "Rates were cut."])
        records = generate_weak_labels(
            [NEPALI, "नेपाल राष्ट्र बैंकले ब्याजदर घटाएको छ।"],
            client=client,
            base_url="http://127.0.0.1:8081/v1",
            model="local-model",
            api_key="secret-token",
        )
        self.assertEqual(len(records), 2)
        self.assertTrue(all(record.task == "summarize" for record in records))
        self.assertEqual(records[0].target, "The finance minister will unveil the budget.")
        self.assertEqual(client.calls[0]["url"], "http://127.0.0.1:8081/v1/chat/completions")
        self.assertEqual(client.calls[0]["headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(client.calls[0]["json"]["model"], "local-model")
        self.assertEqual(client.calls[0]["json"]["messages"][0]["role"], "system")

    def test_blank_documents_are_skipped_and_summaries_trimmed(self):
        client = FakeClient(["one two three four five"])
        records = generate_weak_labels([NEPALI, "   "], client=client, max_words=3)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(records[0].target, "one two three")

    def test_endpoint_failure_propagates(self):
        client = FakeClient([RuntimeError("connection refused")])
        with self.assertRaises(RuntimeError):
            generate_weak_labels([NEPALI], client=client)


class TestDocumentReading(unittest.TestCase):
    def test_reads_jsonl_and_plain_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "docs.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"text": "पहिलो लेख"}\n')
                handle.write('{"source": "दोस्रो लेख"}\n')
                handle.write("\n")
                handle.write("तेस्रो लेख\n")
            self.assertEqual(read_documents(path), ["पहिलो लेख", "दोस्रो लेख", "तेस्रो लेख"])

    def test_invalid_json_reports_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "docs.jsonl")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write('{"text": }\n')
            with self.assertRaises(ValueError) as ctx:
                read_documents(path)
            self.assertIn("docs.jsonl:1", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
