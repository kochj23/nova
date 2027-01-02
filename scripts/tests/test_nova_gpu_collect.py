import unittest
import nova_gpu_collect as g

SNAP = {"window_seconds": 90, "privileged": True, "partial": False,
        "gpus": [{"index": 0, "name": "X", "vendor": "AMD", "utilization_percent": 50, "utilization_source": "s",
                  "memory_used_bytes": 1, "memory_total_bytes": 2, "load": {"load1": 0.5, "load5": 0.4, "load15": 0.3},
                  "load_coverage": {"load1": 0.9, "load5": 0.8, "load15": 0.7}, "utilization_age_seconds": 2}],
        "processes": [{"pid": 1, "user": "a", "name": "idle", "gpu_percent": 0, "memory_bytes": 0},
                      {"pid": 2, "user": "a", "name": "small", "gpu_percent": 1.0, "memory_bytes": 5},
                      {"pid": 3, "user": "b", "name": "big", "gpu_percent": 9.0, "memory_bytes": 5},
                      {"pid": 4, "user": "b", "name": "holder", "gpu_percent": None, "memory_bytes": 7}]}


class Rows(unittest.TestCase):
    def test_gpu_row_carries_load_and_flags(self):
        gpus, _ = g.rows("h", SNAP)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0][:5], ("h", 0, "X", "AMD", 50))
        self.assertEqual(gpus[0][12:], (0.5, 0.4, 0.3, 90, True, False, 0.9, 0.7, 2))

    def test_idle_processes_dropped_busiest_first_unknown_share_kept(self):
        _, procs = g.rows("h", SNAP)
        self.assertEqual([p[3] for p in procs], ["big", "small", "holder"])
        self.assertIsNone(procs[2][4])

    def test_missing_sections_give_nothing(self):
        self.assertEqual(g.rows("h", {}), ([], []))

    def test_process_cap(self):
        s = {"processes": [{"pid": i, "gpu_percent": i + 1} for i in range(40)]}
        self.assertEqual(len(g.rows("h", s)[1]), g.MAX_PROCS)


class Store(unittest.TestCase):
    def test_one_timestamp_per_round(self):
        class Cur:
            def __init__(self): self.many = []
            def execute(self, q): pass
            def fetchone(self): return ("T",)
            def executemany(self, q, rows): self.many.append((q.count("%s"), rows))
        c = Cur(); gpus, procs = g.rows("h", SNAP); g.store(c, gpus, procs)
        for n, rows in c.many:
            self.assertTrue(rows and all(r[0] == "T" and len(r) == n for r in rows))


if __name__ == "__main__":
    unittest.main()
