import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hygiene


class AuditTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, path, data="data", stamp=100):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data)
        os.utime(target, (stamp, stamp))
        os.utime(target.parent, (stamp, stamp))

    def test_backups(self):
        base = "cnpg-backups/live/live-postgres/base/"
        self.write(base + "20261217T030000/backup.info", "status=DONE\n")
        self.write(base + "20261217T030000/data.tar")
        self.write(base + "20261215T030000/backup.info", "status=FAILED")
        self.write(base + "20261214T030000/backup.info", "status=DONE")
        self.write(base + "20261218T030000/backup.info", "status=STARTED", 99999)
        self.write("cnpg-backups/retired/old")
        metrics = list(hygiene.cnpg(self.root, {"live", "missing"}, 100000))
        self.assertIn('versitygw_cnpg_incomplete{db_cluster="live-postgres"} 2', metrics)
        self.assertIn('versitygw_cnpg_unconfigured{db_cluster="retired-postgres"} 1', metrics)
        self.assertIn('versitygw_cnpg_latest_backup_timestamp_seconds{db_cluster="missing-postgres"} 0', metrics)
        self.assertIn('versitygw_cnpg_latest_backup_timestamp_seconds{db_cluster="live-postgres"} 100.0', metrics)

    def test_restic(self):
        repo = "minecraft-backups/minecraft-vanilla-restic/"
        for folder in ("locks", "snapshots"):
            self.write(repo + folder + "/" + "a" * 64)
            self.write(repo + folder + "/" + "b" * 64, stamp=200)
        metrics = list(hygiene.restic(self.root))
        self.assertIn('versitygw_restic_oldest_lock_timestamp_seconds{repository="minecraft"} 100.0', metrics)
        self.assertIn('versitygw_restic_latest_snapshot_timestamp_seconds{repository="minecraft"} 200.0', metrics)

    def test_delete_candidates(self):
        self.write("tempo/left")
        self.write("tempo/recreated", stamp=500)
        self.write("other/file")
        (self.root / "tempo/link").symlink_to(self.root / "other")
        keys = ["left", "left", "removed", "recreated", "../other/file", "link/file", "folder/"]
        rows = [(200000000000, f"01:02:03 | vgw | 204 |   1ms | client | DELETE | /tempo/{k} | - | x-id=DeleteObject\n")
                for k in keys]
        with patch.object(hygiene, "deletes", return_value=rows):
            metrics = list(hygiene.residuals(self.root, {"tempo"}, 100000))
        self.assertIn('versitygw_delete_candidates{bucket="tempo"} 1', metrics)
        self.assertIn("versitygw_delete_keys_checked 3", metrics)
        self.assertIn("versitygw_delete_entries_skipped 3", metrics)
        self.assertTrue((self.root / "tempo/left").exists())


if __name__ == "__main__":
    unittest.main()
