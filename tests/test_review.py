import sqlite3
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.db import Store
from app.domain.contracts import POLICY
from app.errors import Forbidden
from app.jsoncodec import dump
from app.service import CatalogService
from tests.support import CatalogCase, PUBLISHER, VIEWER

TEST_POLICY = {**POLICY, "review_generation_marker": True}


class ReviewCase(CatalogCase):
    def new_release(self, generation):
        staged = self.edit("stage", {"policy": TEST_POLICY}, f"stage-{generation}-{uuid4().hex[:8]}")
        return self.edit("publish", {"revision": staged["revision"], "expected_generation": generation},
                         f"publish-{generation}-{uuid4().hex[:8]}")["generation"]

    def observe_feedback(self, generation, vendor, selected):
        impression = uuid4().hex
        with self.catalog.store.transaction(write=True) as db:
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                       (impression, VIEWER.name, generation, dump([vendor])))
            db.execute("INSERT INTO exposures(impression,generation,item) VALUES (?,?,?)",
                       (impression, generation, vendor))
            if selected:
                db.execute("INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
                           (impression, vendor, "selected"))
        return impression

    def traffic(self, generation, profile):
        for vendor, exposures, selections in profile:
            for index in range(exposures):
                self.observe_feedback(generation, vendor, index < selections)

    def review(self, generation):
        return self.catalog.vendor_review(PUBLISHER, generation)

    def vendor_map(self, period):
        return {row["item_id"]: row for row in period["vendors"]}


class VendorReviewTests(ReviewCase):
    def test_per_vendor_current_and_previous_rates_with_diverging_overall_numbers(self):
        old = self.seed()
        # Last month: VN-301 is a small shop (10 exposures) at 100%, VN-401 a large shop (100) at 80%.
        self.traffic(old, [("VN-301", 10, 10), ("VN-401", 100, 80)])
        new = self.new_release(old)
        # This month both shops worsen: VN-301 drops to 90%, VN-401 drops to 70%.
        # VN-301's exposure grows tenfold; the small high-rate shop now dominates the pool,
        # which is exactly why the volume-weighted number moves the wrong way.
        self.traffic(new, [("VN-301", 100, 90), ("VN-401", 50, 35)])

        report = self.review(new)
        current, previous = report["current"], report["previous"]
        self.assertEqual(previous["generation"], old)
        self.assertEqual(current["generation"], new)

        self.assertEqual(self.vendor_map(previous)["VN-301"]["selection_rate"], 1.0)
        self.assertEqual(self.vendor_map(current)["VN-301"]["selection_rate"], 0.9)
        self.assertEqual(self.vendor_map(previous)["VN-401"]["selection_rate"], 0.8)
        self.assertEqual(self.vendor_map(current)["VN-401"]["selection_rate"], 0.7)

        # The comparable headline number treats each vendor as one vote: it must fall.
        self.assertEqual(previous["equal_weight_selection_rate"], 0.9)
        self.assertEqual(current["equal_weight_selection_rate"], 0.8)
        self.assertLess(current["equal_weight_selection_rate"], previous["equal_weight_selection_rate"])
        self.assertEqual(report["rate_change"]["equal_weight_selection_rate"], -0.1)

        # The pooled rate is still reported, but labeled, and rises despite every vendor worsening.
        self.assertGreater(current["pooled_selection_rate"], previous["pooled_selection_rate"])
        self.assertAlmostEqual(previous["pooled_selection_rate"], 90 / 110, 6)
        self.assertAlmostEqual(current["pooled_selection_rate"], 125 / 150, 6)

    def test_small_vendor_keeps_an_equal_voice_under_tenfold_exposure_gap(self):
        generation = self.seed()
        # Small shop 90% selected on 10 exposures, large shop 0% on 100 exposures.
        self.traffic(generation, [("VN-301", 10, 9), ("VN-401", 100, 0)])
        period = self.review(generation)["current"]
        # Equal weight: (0.9 + 0.0) / 2, not the exposure-dominated pooled figure.
        self.assertEqual(period["equal_weight_selection_rate"], 0.45)
        self.assertEqual(period["vendor_count"], 2)
        self.assertAlmostEqual(period["pooled_selection_rate"], 9 / 110, 6)

    def test_vendor_without_traffic_has_null_rate_and_is_excluded_from_equal_weight(self):
        generation = self.seed()
        self.traffic(generation, [("VN-101", 4, 1)])
        period = self.review(generation)["current"]
        only = self.vendor_map(period)["VN-101"]
        self.assertEqual(only["selection_rate"], 0.25)
        self.assertEqual(period["equal_weight_selection_rate"], 0.25)
        self.assertEqual(period["pooled_selection_rate"], 0.25)
        self.assertEqual(period["vendor_count"], 1)

    def test_first_release_reports_null_previous_period(self):
        generation = self.seed()
        report = self.review(generation)
        self.assertIsNone(report["parent_generation"])
        self.assertIsNone(report["previous"])
        self.assertIsNone(report["rate_change"])

    def test_viewer_cannot_read_review(self):
        with self.assertRaises(Forbidden):
            self.catalog.vendor_review(VIEWER, self.seed())

    def test_retrying_the_same_receipt_does_not_double_count(self):
        generation = self.seed()
        impression = self.observe_feedback(generation, "VN-101", selected=False)
        payload = {"impression_id": impression, "item_id": "VN-101", "event": "selected"}
        first = self.catalog.add_feedback(VIEWER, payload)
        second = self.catalog.add_feedback(VIEWER, payload)
        self.assertTrue(first["recorded"])
        self.assertFalse(second["recorded"])
        vendor = self.vendor_map(self.review(generation)["current"])["VN-101"]
        self.assertEqual(vendor["exposures"], 1)
        self.assertEqual(vendor["selections"], 1)

    def test_failed_switch_keeps_the_previous_release_readout_unchanged(self):
        old = self.seed()
        self.traffic(old, [("VN-101", 10, 5)])
        staged = self.edit("stage", {"policy": TEST_POLICY}, "switch-stage")
        # A stale expected_generation loses the compare-and-swap, so no new release goes live.
        with self.assertRaises(Exception):
            self.edit("publish", {"revision": staged["revision"], "expected_generation": old + 999}, "switch-fail")
        self.assertEqual(self.catalog.status()["generation"], old)
        report = self.review(old)
        vendor = self.vendor_map(report["current"])["VN-101"]
        self.assertEqual((vendor["exposures"], vendor["selections"], vendor["selection_rate"]), (10, 5, 0.5))
        self.assertIsNone(report["previous"])

    def test_rollback_keeps_each_generations_immutable_readout(self):
        first = self.seed()
        self.traffic(first, [("VN-101", 10, 8)])
        second = self.new_release(first)
        self.traffic(second, [("VN-101", 10, 2)])
        # Roll the live pointer back to the first release. Historical per-generation data must stay intact.
        rolled = self.edit("rollback", {"expected_generation": second, "target_generation": first}, "rollback")
        self.assertEqual(self.catalog.status()["generation"], rolled["generation"])
        self.assertEqual(self.vendor_map(self.review(first)["current"])["VN-101"]["selection_rate"], 0.8)
        self.assertEqual(self.vendor_map(self.review(second)["current"])["VN-101"]["selection_rate"], 0.2)
        # The rolled-back release carries its own parent chain for the previous-period comparison.
        self.assertEqual(self.review(rolled["generation"])["parent_generation"], second)

    def test_readout_for_one_hundred_thousand_impressions_is_under_250ms(self):
        generation = self.seed()
        vendors = ["VN-101", "VN-201", "VN-301", "VN-401", "VN-501"]
        total = 100_000
        with self.catalog.store.transaction(write=True) as db:
            impression_rows = []
            exposure_rows = []
            response_rows = []
            for index in range(total):
                impression = f"imp-{index:07d}"
                vendor = vendors[index % len(vendors)]
                impression_rows.append((impression, VIEWER.name, generation, dump([vendor])))
                exposure_rows.append((impression, generation, vendor))
                if index % 10 < 3:
                    response_rows.append((impression, vendor, "selected"))
            db.executemany("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)", impression_rows)
            db.executemany("INSERT INTO exposures(impression,generation,item) VALUES (?,?,?)", exposure_rows)
            db.executemany("INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)", response_rows)

        started = time.perf_counter()
        report = self.review(generation)
        elapsed_ms = (time.perf_counter() - started) * 1000
        self.assertLessEqual(elapsed_ms, 250, f"review took {elapsed_ms:.1f}ms")
        self.assertEqual(report["current"]["total_exposures"], total)
        self.assertEqual(sum(row["exposures"] for row in report["current"]["vendors"]), total)
        self.assertEqual(report["current"]["vendor_count"], len(vendors))


class SchemaMigrationTests(ReviewCase):
    def test_version_one_database_backfills_exposures_on_open(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite3"
            legacy = sqlite3.connect(path)
            legacy.execute("PRAGMA foreign_keys=ON")
            legacy.executescript(
                "CREATE TABLE impressions(id TEXT PRIMARY KEY, actor TEXT NOT NULL, "
                "generation INTEGER NOT NULL, ids TEXT NOT NULL, "
                "created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);"
                "CREATE TABLE responses(impression TEXT NOT NULL, item TEXT NOT NULL, event TEXT NOT NULL, "
                "created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(impression,item,event));"
            )
            legacy.executemany("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)", [
                ("imp-1", "legacy", 1, dump(["VN-101", "VN-201"])),
                ("imp-2", "legacy", 1, dump(["VN-301"])),
            ])
            legacy.execute("INSERT INTO responses VALUES (?,?,?,CURRENT_TIMESTAMP)",
                           ("imp-1", "VN-101", "selected"))
            legacy.commit()
            legacy.close()

            Store(path).initialize()
            service = CatalogService(path)
            self.assertEqual(service.status()["status"], "ok")
            with service.store.transaction() as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
                backfilled = db.execute(
                    "SELECT impression,item FROM exposures ORDER BY impression,item").fetchall()
                self.assertEqual([tuple(row) for row in backfilled],
                                 [("imp-1", "VN-101"), ("imp-1", "VN-201"), ("imp-2", "VN-301")])
            # Re-opening an already migrated store is a no-op, not a duplicate backfill.
            Store(path).initialize()
            with service.store.transaction() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM exposures").fetchone()[0], 3)
