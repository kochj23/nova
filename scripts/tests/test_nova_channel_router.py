"""nova_channel_router.picked — which proposals a verdict covers (pure; no network, no database)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import nova_channel_router as cr  # noqa: E402

ROWS = [("UC1", "Alpha Garage", "cars"), ("UC2", "Beta Bytes", "tech"), ("UC3", "Gamma Vlogs", "none"),
        ("UC4", "Delta Chapel", "faith"), ("UC5", "Epsilon News", "pool:news")]
SUBJECTS = {"cars": 1, "tech": 1, "belief": 1}


class Picked(unittest.TestCase):
    def test_by_section(self):
        ok, skip = cr.picked(ROWS, ["cars"], SUBJECTS)
        self.assertEqual((ok, skip), ([("UC1", "Alpha Garage", "cars")], []))

    def test_by_name_is_case_insensitive(self):
        self.assertEqual(cr.picked(ROWS, ["beta bytes"], SUBJECTS)[0], [("UC2", "Beta Bytes", "tech")])

    def test_faith_joins_belief_under_either_name(self):
        for pick in ("faith", "belief"):
            self.assertEqual(cr.picked(ROWS, [pick], SUBJECTS)[0], [("UC4", "Delta Chapel", "belief")])

    def test_all_splits_out_channels_with_no_section_to_join(self):
        ok, skip = cr.picked(ROWS, ["ALL"], SUBJECTS)
        self.assertEqual([r[0] for r in ok], ["UC1", "UC2", "UC4"])
        self.assertEqual([r[0] for r in skip], ["UC3", "UC5"])

    def test_nothing_picked(self):
        self.assertEqual(cr.picked(ROWS, ["boats"], SUBJECTS), ([], []))
        self.assertEqual(cr.picked([], ["all"], SUBJECTS), ([], []))


if __name__ == "__main__":
    unittest.main()
