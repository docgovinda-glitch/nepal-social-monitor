import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nepen.config import ServeConfig
from nepen.infer import EchoEngine, InferenceService, ServeConfigError, find_ct2_model_dir

try:
    from fastapi.testclient import TestClient

    from nepen.api import API_VERSION, create_app

    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False

NEPALI = "अर्थमन्त्रीले बजेट सार्वजनिक गर्ने तयारी गरेका छन्।"


def echo_service(**overrides) -> InferenceService:
    config = ServeConfig(backend="echo", **overrides)
    return InferenceService(config=config, engine=EchoEngine())


class TestEchoEngine(unittest.TestCase):
    def test_translate_prefixes_and_echoes_source(self):
        engine = EchoEngine()
        self.assertEqual(engine.generate([NEPALI], "translate"), [f"[echo-en] {NEPALI}"])

    def test_summarize_returns_first_sentence(self):
        engine = EchoEngine()
        output = engine.generate([f"{NEPALI} नेपाल राष्ट्र बैंकले ब्याजदर घटाएको छ।"], "summarize")[0]
        self.assertEqual(output, f"[echo-summary] {NEPALI}")

    def test_unknown_task_is_rejected(self):
        with self.assertRaises(ValueError):
            EchoEngine().generate([NEPALI], "transliterate")


class TestInferenceService(unittest.TestCase):
    def test_long_input_is_translated_chunk_by_chunk(self):
        service = echo_service(max_chunk_chars=40)
        sentences = [f"यो वाक्य नम्बर {index} हो।" for index in range(6)]
        output = service.translate([" ".join(sentences)])[0]
        self.assertGreater(output.count("[echo-en]"), 1)
        for index in range(6):
            self.assertIn(f"वाक्य नम्बर {index}", output)

    def test_summarize_trims_to_word_budget(self):
        service = echo_service(max_summary_words=3)
        output = service.summarize(["एक दुई तीन चार पाँच छ सात।"])[0]
        self.assertEqual(len(output.split()), 3)

    def test_input_validation(self):
        service = echo_service(max_batch_size=2, max_input_chars=80)
        with self.assertRaises(ValueError):
            service.translate([])
        with self.assertRaises(ValueError):
            service.translate(["a", "b", "c"])
        with self.assertRaises(ValueError):
            service.translate(["x" * 81])
        with self.assertRaises(ValueError):
            service.translate(["   "])
        with self.assertRaises(ValueError):
            service.translate([None])
        self.assertEqual(len(service.translate([NEPALI, NEPALI])), 2)

    def test_describe_reports_backend_and_limits(self):
        described = echo_service().describe()
        self.assertEqual(described["backend"], "echo")
        self.assertEqual(described["source_lang"], "ne_NP")

    def test_neural_backends_require_a_model_directory(self):
        with self.assertRaises(ValueError):
            ServeConfig(backend="ct2", model_dir="")


class TestCt2ModelDiscovery(unittest.TestCase):
    def test_nested_model_directory_is_found(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            nested = os.path.join(tmp, "ctranslate2_model")
            os.makedirs(nested)
            open(os.path.join(nested, "model.bin"), "wb").close()
            self.assertEqual(find_ct2_model_dir(tmp), nested)
            self.assertEqual(find_ct2_model_dir(os.path.join(tmp, "missing")), "")


@unittest.skipUnless(HAS_FASTAPI, "fastapi/httpx not installed")
class TestHttpApi(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(create_app(service=echo_service()))

    def test_health_reports_backend_and_limits(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["backend"], "echo")
        self.assertEqual(body["version"], API_VERSION)
        self.assertEqual(body["tasks"], ["translate", "summarize"])

    def test_translate_and_summarize_single_text(self):
        translated = self.client.post("/translate", json={"text": NEPALI})
        self.assertEqual(translated.status_code, 200)
        self.assertEqual(translated.json()["output"], f"[echo-en] {NEPALI}")
        summarized = self.client.post("/summarize", json={"text": NEPALI})
        self.assertEqual(summarized.status_code, 200)
        self.assertTrue(summarized.json()["output"].startswith("[echo-summary]"))

    def test_batch_endpoints_preserve_order(self):
        texts = ["पहिलो वाक्य।", "दोस्रो वाक्य।"]
        response = self.client.post("/translate/batch", json={"texts": texts})
        self.assertEqual(response.status_code, 200)
        outputs = response.json()["outputs"]
        self.assertEqual(len(outputs), 2)
        self.assertIn("पहिलो", outputs[0])
        self.assertIn("दोस्रो", outputs[1])

    def test_invalid_payloads_are_rejected(self):
        self.assertEqual(self.client.post("/translate", json={"text": ""}).status_code, 422)
        self.assertEqual(self.client.post("/translate", json={}).status_code, 422)
        too_many = ["वाक्य।"] * 40
        self.assertEqual(self.client.post("/translate/batch", json={"texts": too_many}).status_code, 400)

    def test_missing_backend_surfaces_as_service_unavailable(self):
        app = create_app(config=ServeConfig(backend="echo"))
        app.state.service = None
        broken = TestClient(app)
        with mock.patch("nepen.api._build_service", side_effect=ServeConfigError("no model")):
            response = broken.get("/health")
        self.assertEqual(response.status_code, 503)
        self.assertIn("no model", response.json()["detail"])


@unittest.skipUnless(HAS_FASTAPI, "fastapi/httpx not installed")
class TestLoopbackGuard(unittest.TestCase):
    def test_api_refuses_non_loopback_hosts(self):
        from nepen.api import ensure_loopback

        with self.assertRaises(ValueError):
            ensure_loopback("0.0.0.0")
        with self.assertRaises(ValueError):
            ensure_loopback("")
        self.assertEqual(ensure_loopback("127.0.0.1"), "127.0.0.1")
        self.assertEqual(ensure_loopback("::1"), "::1")

    def test_from_env_reads_overrides(self):
        with mock.patch.dict(
            os.environ,
            {"NEPEN_BACKEND": "ct2", "NEPEN_MODEL_DIR": "/tmp/ct2", "NEPEN_MAX_BATCH_SIZE": "5"},
        ):
            config = ServeConfig.from_env()
        self.assertEqual(config.backend, "ct2")
        self.assertEqual(config.max_batch_size, 5)
        with mock.patch.dict(os.environ, {"NEPEN_PORT": "not-a-port"}):
            with self.assertRaises(ValueError):
                ServeConfig.from_env()


if __name__ == "__main__":
    unittest.main()
