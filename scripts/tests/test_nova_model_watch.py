import unittest
from datetime import datetime, timezone

import nova_model_watch as w

NOW = datetime(2027, 1, 4, tzinfo=timezone.utc)


def m(mid, day, kind="text-generation", downloads=10):
    return {"id": mid, "createdAt": f"2027-01-{day:02d}T00:00:00.000Z", "pipeline_tag": kind, "downloads": downloads}


class Family(unittest.TestCase):
    def test_names_in_every_form_nova_uses(self):
        self.assertEqual(w.family("qwen3.5:9b"), ("qwen", 3.5))
        self.assertEqual(w.family("mlx-community/Qwen3-8B-4bit"), ("qwen", 3.0))
        self.assertEqual(w.family("/Users/Shared/mlx-models/qwen2.5-32b-4bit"), ("qwen", 2.5))
        self.assertEqual(w.family("gpt-oss:120b"), ("gpt-oss", None))
        self.assertEqual(w.family("nomic-embed-text:latest")[0], "nomic-embed-text")

    def test_running_takes_the_highest_version_and_skips_aliases(self):
        r = w.running_families(["qwen3.5:9b", "qwen3:8b", "nova:latest", "gemma4:e4b", "llamacpp"])
        self.assertEqual(r, {"qwen": 3.5, "gemma": 4.0})


class Pick(unittest.TestCase):
    def test_newer_generation_first_old_and_other_kinds_dropped(self):
        listing = [m("mlx-community/Qwen3.5-9B-8bit", 2, downloads=900), m("mlx-community/Qwen4-9B-4bit", 3, downloads=5),
                   m("mlx-community/Whisper-v9", 3, kind="automatic-speech-recognition"),
                   dict(m("mlx-community/Gemma4-old", 1), createdAt="2026-12-01T00:00:00.000Z"),
                   m("mlx-community/Brandnew-7B", 2, downloads=50)]
        ours, others, total = w.pick(listing, {"qwen": 3.5, "gemma": 4.0}, NOW)
        self.assertEqual([c["id"].split("/")[1] for c in ours], ["Qwen4-9B-4bit", "Qwen3.5-9B-8bit"])
        self.assertEqual([c["newer"] for c in ours], [True, False])
        self.assertEqual([c["id"] for c in others], ["mlx-community/Brandnew-7B"])
        self.assertEqual(total, 3)

    def test_render_says_when_there_is_nothing(self):
        self.assertIn("Nothing new", w.render([], [], 0, {"qwen": 3.5}, 7))


if __name__ == "__main__":
    unittest.main()
