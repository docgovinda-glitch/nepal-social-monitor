import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nepen.config import ServeConfig, TrainConfig
from nepen.data import (
    PrepareConfig,
    Record,
    dedupe_records,
    filter_records,
    format_summary,
    load_records,
    prepare_dataset,
    read_split,
    record_from_mapping,
    split_records,
    task_records,
    write_records,
)

NEPALI_A = "प्रधानमन्त्रीले आज संसदमा सम्बोधन गरे।"
NEPALI_B = "नेपाल राष्ट्र बैंकले ब्याजदर घटाएको छ।"
NEPALI_C = "अर्थमन्त्रीले बजेट सार्वजनिक गर्ने तयारी गरेका छन्।"
ENGLISH_A = "The Prime Minister addressed parliament today."
ENGLISH_B = "Nepal Rastra Bank lowered its policy rate."
ENGLISH_C = "The finance minister is preparing to unveil the budget."


def sample_records(count: int = 30, task: str = "translate"):
    records = []
    for index in range(count):
        records.append(
            Record(
                task=task,
                source=f"नेपाल सरकारले नयाँ नीति ल्याएको छ number {index}।",
                target=f"The Nepal government introduced a new policy number {index}.",
            )
        )
    return records


class TestRecordValidation(unittest.TestCase):
    def test_record_from_mapping_normalizes_and_validates(self):
        record = record_from_mapping(
            {"task": "Translate", "source": f"  {NEPALI_A}\u200b  ", "target": f" {ENGLISH_A} "}
        )
        self.assertEqual(record.task, "translate")
        self.assertEqual(record.source, NEPALI_A)
        self.assertEqual(record.target, ENGLISH_A)

    def test_record_from_mapping_rejects_missing_and_unknown_fields(self):
        with self.assertRaises(ValueError) as ctx:
            record_from_mapping({"task": "translate", "source": NEPALI_A})
        self.assertIn("target", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            record_from_mapping({"task": "transliterate", "source": NEPALI_A, "target": ENGLISH_A})
        self.assertIn("unknown task", str(ctx.exception))
        with self.assertRaises(ValueError):
            record_from_mapping({"task": "translate", "source": "   ", "target": ENGLISH_A})


class TestCorpusLoading(unittest.TestCase):
    def test_load_records_reads_jsonl_and_tsv(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl_path = os.path.join(tmp, "pairs.jsonl")
            tsv_path = os.path.join(tmp, "pairs.tsv")
            write_records([Record("translate", NEPALI_A, ENGLISH_A)], jsonl_path)
            with open(tsv_path, "w", encoding="utf-8") as handle:
                handle.write(f"{NEPALI_B}\t{ENGLISH_B}\n")
            loaded = load_records([jsonl_path, tsv_path], default_task="translate")
        self.assertEqual([row.source for row in loaded], [NEPALI_A, NEPALI_B])
        self.assertTrue(all(row.task == "translate" for row in loaded))

    def test_load_records_requires_task_for_tsv_and_reports_bad_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tsv_path = os.path.join(tmp, "pairs.tsv")
            with open(tsv_path, "w", encoding="utf-8") as handle:
                handle.write(f"{NEPALI_A}\t{ENGLISH_A}\n")
            with self.assertRaises(ValueError):
                load_records([tsv_path])
            broken = os.path.join(tmp, "broken.jsonl")
            with open(broken, "w", encoding="utf-8") as handle:
                handle.write('{"task": "translate", "source": }\n')
            with self.assertRaises(ValueError) as ctx:
                load_records([broken])
            self.assertIn("broken.jsonl:1", str(ctx.exception))
            with self.assertRaises(FileNotFoundError):
                load_records([os.path.join(tmp, "missing.jsonl")])


class TestQualityGates(unittest.TestCase):
    def test_filter_drops_latin_sources_translated_targets_and_outliers(self):
        config = PrepareConfig(min_source_devanagari_ratio=0.15)
        records = [
            Record("translate", NEPALI_A, ENGLISH_A),
            Record("translate", "This is already English.", ENGLISH_A),
            Record("translate", NEPALI_B, NEPALI_C),
            Record("translate", NEPALI_C, "x" * 500),
            Record("translate", "Nepal government ने", "Nepal"),
        ]
        kept, dropped = filter_records(records, config)
        self.assertEqual([row.source for row in kept], [NEPALI_A])
        self.assertEqual(dropped["source_not_devanagari"], 1)
        self.assertEqual(dropped["target_not_english"], 1)
        self.assertEqual(dropped["length_ratio_outlier"], 1)
        self.assertEqual(dropped["source_low_devanagari_ratio"], 1)

    def test_dedupe_keeps_first_occurrence_per_task(self):
        records = [
            Record("translate", NEPALI_A, ENGLISH_A),
            Record("translate", f" {NEPALI_A} ", ENGLISH_B),
            Record("summarize", NEPALI_A, ENGLISH_B),
        ]
        kept, dropped = dedupe_records(records)
        self.assertEqual(len(kept), 2)
        self.assertEqual(dropped, 1)
        self.assertEqual(kept[0].target, ENGLISH_A)

    def test_task_records_filters_enabled_tasks(self):
        records = [Record("translate", NEPALI_A, ENGLISH_A), Record("summarize", NEPALI_B, ENGLISH_B)]
        self.assertEqual(len(task_records(records, ["summarize"])), 1)
        with self.assertRaises(ValueError):
            task_records(records, ["captioning"])


class TestSplittingAndPersistence(unittest.TestCase):
    def test_split_is_deterministic_and_covers_every_task(self):
        records = sample_records(40, "translate") + sample_records(40, "summarize")
        config = PrepareConfig(dev_ratio=0.1, test_ratio=0.1, seed=11)
        first = split_records(records, config)
        second = split_records(records, config)
        self.assertEqual(
            {name: len(rows) for name, rows in first.items()},
            {name: len(rows) for name, rows in second.items()},
        )
        self.assertEqual(first["train"][0].source, second["train"][0].source)
        self.assertEqual(len(first["train"]) + len(first["dev"]) + len(first["test"]), 80)
        for name in ("train", "dev", "test"):
            self.assertEqual({row.task for row in first[name]}, {"translate", "summarize"})

    def test_prepare_dataset_writes_splits_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = sample_records(40, "translate") + [
                Record("summarize", NEPALI_A, ENGLISH_A),
                Record("summarize", NEPALI_B, ENGLISH_B),
            ]
            config = PrepareConfig(dev_ratio=0.1, test_ratio=0.1, seed=3)
            summary = prepare_dataset(records, output_dir=tmp, config=config)
            for split in ("train", "dev", "test"):
                self.assertTrue(os.path.isfile(os.path.join(tmp, f"{split}.jsonl")))
            reloaded = read_split(tmp, "train")
            self.assertEqual(len(reloaded), summary["splits"]["train"])
            self.assertEqual(summary["total"], 42)
            self.assertIn("kept 42 pairs", format_summary(summary))
            self.assertEqual(summary["per_task"]["summarize"]["records"], 2)
        with self.assertRaises(FileNotFoundError):
            read_split(tmp, "train")


class TestConfigValidation(unittest.TestCase):
    def test_train_config_rejects_invalid_combinations(self):
        with self.assertRaises(ValueError):
            TrainConfig(tasks=("caption",))
        with self.assertRaises(ValueError):
            TrainConfig(use_bf16=True, use_fp16=True)
        with self.assertRaises(ValueError):
            TrainConfig(batch_size=0)
        with self.assertRaises(ValueError):
            TrainConfig(epochs=0, max_steps=-1)
        self.assertTrue(TrainConfig(base_model="facebook/mbart-large-50").is_mbart_family)
        self.assertFalse(TrainConfig(base_model="google/mt5-small").is_mbart_family)

    def test_serve_config_requires_model_dir_for_neural_backends(self):
        with self.assertRaises(ValueError):
            ServeConfig(backend="ct2", model_dir="")
        with self.assertRaises(ValueError):
            ServeConfig(backend="grpc", model_dir="x")
        config = ServeConfig(backend="ct2", model_dir="/tmp/model")
        self.assertEqual(config.backend, "ct2")
        self.assertEqual(config.host, "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
