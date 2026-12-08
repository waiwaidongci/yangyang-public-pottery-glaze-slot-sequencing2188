"""Early pickup frees bench/rack gaps while every pickup record stays retained."""
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import handoffs
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


BENCH_A = {"id": "bench-A", "kind": "bench", "room": "south", "finishes": ["matte"],
           "max_dimension": 42, "start_at": 1796680600, "end_at": 1796682600, "buffer": 60, "priority": 6}
RACK_A = {"id": "rack-A", "kind": "rack", "room": "south", "finishes": ["matte"],
          "max_dimension": 42, "start_at": 1796681000, "end_at": 1796682600, "buffer": 60, "priority": 6}
# A later bench lets another order reach the freed tail of rack-A after an early pickup.
BENCH_LATE = {"id": "bench-late", "kind": "bench", "room": "south", "finishes": ["matte"],
              "max_dimension": 42, "start_at": 1796681200, "end_at": 1796682600, "buffer": 60, "priority": 3}
BENCH_B = {"id": "bench-B", "kind": "bench", "room": "south", "finishes": ["matte"],
           "max_dimension": 42, "start_at": 1796682700, "end_at": 1796683600, "buffer": 60, "priority": 3}
RACK_B = {"id": "rack-B", "kind": "rack", "room": "south", "finishes": ["matte"],
          "max_dimension": 42, "start_at": 1796682700, "end_at": 1796683600, "buffer": 60, "priority": 3}

WINDOW = {"start_at": 1796680600, "end_at": 1796683700}
TURNOVER = {"room": "south", "finish": "matte", "ware_cm": 25,
            "bench_seconds": 230, "dry_minimum": 360, "dry_maximum": 660}


class EarlyCollectionWorkbench(Workbench):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "early.sqlite3"
        self.app = Application(self.path, configure, ACTIONS, REPLAY_ACTIONS)

    def feed(self, rows):
        self.app.dispatch("stage-glaze-room-calendar", {"feed": "morning-feed", "rows": rows})
        self.app.dispatch("publish-glaze-room-calendar",
                          {"feed": "morning-feed", "expected_version": 0, "reason": "当日台架目录"})

    def ready(self, piece, ready_at=1796676400, recorded_at=1796679988, event=0):
        return self.app.dispatch("record-clay-piece-progress", {
            "fact_id": f"ready-{piece}", "subject": piece, "recorded_at": recorded_at,
            "effective_at": recorded_at, "expected_event": event,
            "state": {"kind": "piece", "status": "ready", "ready_at": ready_at}})[0]

    def recommend(self, plan_id, piece, known_at=1796680000):
        return self.app.dispatch("recommend-glaze-turnover",
                                 {"plan_id": plan_id, "known_at": known_at, **WINDOW,
                                  "piece": piece, **TURNOVER})[0]

    def open(self, plan_id, option_id, review, at=1796680008):
        return self.app.dispatch("open-glaze-turnover", {"plan_id": plan_id, "option_id": option_id,
                                                         "handoff": review, "actor": "op-lin", "at": at})[0]

    def approve(self, review, at=1796680009):
        return self.app.dispatch("review-glaze-turnover", {"handoff": review, "expected_sequence": 1,
                                                           "action": "approve", "actor": "op-mira",
                                                           "at": at, "note": "复核承诺"})[0]

    def complete(self, review, at=1796682000, **collection):
        data = {"handoff": review, "expected_sequence": 2, "action": "complete",
                "actor": "op-mira", "at": at, "note": "完结交接"}
        data.update(collection)
        return self.app.dispatch("review-glaze-turnover", data)[0]

    def backfill(self, review, sequence, actor="op-lin", **changes):
        data = {"handoff": review, "expected_sequence": sequence, "actor": actor,
                "recorded_at": 1796682100, "collected_at": 1796681900, "freed": False,
                "note": "学员晚到，补录取件"}
        data.update(changes)
        return self.app.dispatch("record-handoff-collection", data)[0]

    def detail(self, review):
        return self.app.dispatch("inspect-handoff", {"handoff": review})[0]


class EarlyGapTests(EarlyCollectionWorkbench):
    def setUp(self):
        super().setUp()
        self.feed([BENCH_A, BENCH_LATE, RACK_A])
        self.ready("bowl-C19")
        self.ready("bowl-C20", recorded_at=1796679989)
        first = self.recommend("plan-one", "bowl-C19")
        self.option = first["options"][0]["id"]
        self.open("plan-one", self.option, "review-one")
        self.approve("review-one")

    def test_early_completion_opens_gap_and_next_order_finds_the_rack(self):
        evidence = self.detail("review-one")["option"]["evidence"]
        freed_at = evidence["rack_start"] + 200
        self.assertLess(freed_at, evidence["latest_collect"])
        completed = self.complete("review-one", collected_at=freed_at, freed=True)
        self.assertEqual(completed["state"], "completed")
        # The original approved claims remain stored; only the live view shortens the freed tail.
        with self.app.storage.connection() as db:
            claims = handoffs.occupied(db, WINDOW["start_at"], WINDOW["end_at"])
        rack = next(item for item in claims if item["subject"] == RACK_A["id"])
        self.assertEqual(rack["end_at"], freed_at)
        # The second order now reaches the freed segment of the same rack via the later bench.
        second = self.recommend("plan-two", "bowl-C20", known_at=1796680050)
        self.assertEqual(second["status"], "recommendations")
        rack_claim = next(item for item in second["options"][0]["claims"]
                          if item["subject"] == RACK_A["id"])
        self.assertGreaterEqual(rack_claim["start_at"], freed_at)
        # Before the early pickup the same second order had no viable bench for that rack.
        self.assertTrue(all(item["subject"] == BENCH_LATE["id"]
                            for item in second["options"][0]["claims"]
                            if item["subject"].startswith("bench")))

    def test_original_approval_early_and_backfilled_pickups_are_all_retained(self):
        evidence = self.detail("review-one")["option"]["evidence"]
        freed_at = evidence["rack_start"] + 200
        self.complete("review-one", collected_at=freed_at, freed=True)
        record = self.backfill("review-one", 2, collected_at=freed_at + 100,
                               note="学员实际晚到，先前并未空出")
        self.assertEqual(record["state"], "completed")
        detail = self.detail("review-one")
        self.assertEqual([(item["sequence"], item["freed"]) for item in detail["collections"]],
                         [(1, True), (2, False)])
        self.assertTrue(all(item["collected_at"] for item in detail["collections"]))
        # The approved option and its claims are still the immutable record of approval.
        self.assertEqual(detail["option"]["id"], self.option)

    def test_same_completion_retry_does_not_duplicate_the_released_gap(self):
        evidence = self.detail("review-one")["option"]["evidence"]
        freed_at = evidence["rack_start"] + 200
        first = self.complete("review-one", collected_at=freed_at, freed=True)
        retry = self.complete("review-one", collected_at=freed_at, freed=True)
        self.assertEqual(retry, first)
        self.assertEqual([item["action"] for item in self.detail("review-one")["history"]],
                         ["open", "approve", "complete"])
        self.assertEqual(len(self.detail("review-one")["collections"]), 1)


class BackfillConflictTests(EarlyCollectionWorkbench):
    def setUp(self):
        super().setUp()
        self.feed([BENCH_A, BENCH_LATE, RACK_A])
        self.ready("bowl-C19")
        self.ready("bowl-C20", recorded_at=1796679989)
        first = self.recommend("plan-one", "bowl-C19")
        self.open("plan-one", first["options"][0]["id"], "review-one")
        self.approve("review-one")
        evidence = self.detail("review-one")["option"]["evidence"]
        self.freed_at = evidence["rack_start"] + 200
        self.complete("review-one", collected_at=self.freed_at, freed=True)
        # The second order moves into the freed segment using the later bench.
        second = self.recommend("plan-two", "bowl-C20", known_at=1796680050)
        self.second_claims = second["options"][0]["claims"]
        self.open("plan-two", second["options"][0]["id"], "review-two", at=1796680051)
        self.approve("review-two", at=1796680052)

    def test_late_not_freed_backfill_names_the_order_that_must_move(self):
        overlap = self.freed_at + 100
        result = self.backfill("review-one", 2, collected_at=overlap, note="先前并未空出")
        conflicts = result["reschedule"]
        self.assertEqual([item["handoff"] for item in conflicts], ["review-two"])
        # Only the shared rack is double-booked; the later bench and the other piece are not.
        self.assertEqual(conflicts[0]["subjects"], [RACK_A["id"]])
        second_rack = next(item for item in self.second_claims if item["subject"] == RACK_A["id"])
        first_rack = next(item for item in self.detail("review-one")["option"]["claims"]
                          if item["subject"] == RACK_A["id"])
        # The second order's rack interval genuinely overlaps the re-extended first claim.
        self.assertTrue(second_rack["start_at"] < first_rack["end_at"]
                        and first_rack["start_at"] < second_rack["end_at"])
        # The same segment can no longer be treated as free: the rack reads as occupied there.
        with self.app.storage.connection() as db:
            blocked = handoffs.occupied(db, overlap, overlap + 1)
        self.assertIn(RACK_A["id"], {item["subject"] for item in blocked})
        # A fresh order no longer has any viable slot once the gap is re-closed.
        third = self.recommend("plan-three", "bowl-C20", known_at=1796680055)
        self.assertEqual(third["status"], "no_match")

    def test_backfilled_conflict_cannot_be_recorded_twice(self):
        first = self.backfill("review-one", 2, collected_at=self.freed_at + 100)
        # A retried delivery reuses the same sequence and returns the stored record.
        retry = self.backfill("review-one", 2, collected_at=self.freed_at + 100)
        self.assertEqual(retry, first)
        self.assertEqual(len(self.detail("review-one")["collections"]), 2)

    def test_backfill_requires_a_completed_handoff_and_a_known_sequence(self):
        with self.assertRaises(ServiceError) as failure:
            self.backfill("review-two", 1)
        self.assertEqual(failure.exception.code, "transition_denied")
        with self.assertRaises(ServiceError) as failure:
            self.backfill("review-one", 9)
        self.assertEqual(failure.exception.code, "handoff_moved")

    def test_pickup_outside_any_claim_is_rejected_and_records_nothing(self):
        with self.assertRaises(ServiceError) as failure:
            self.backfill("review-one", 2, collected_at=WINDOW["end_at"] - 1)
        self.assertEqual(failure.exception.code, "collection_outside_claim")
        self.assertEqual(len(self.detail("review-one")["collections"]), 1)


class OtherPieceUnaffectedTests(EarlyCollectionWorkbench):
    def test_early_pickup_of_one_piece_leaves_another_handoffs_claims_intact(self):
        self.feed([BENCH_A, RACK_A, BENCH_B, RACK_B])
        self.ready("bowl-C19")
        self.ready("bowl-C20", recorded_at=1796679989)
        first = self.recommend("plan-one", "bowl-C19")
        self.open("plan-one", first["options"][0]["id"], "review-one")
        self.approve("review-one")
        # The other order is planned onto a disjoint bench/rack pair.
        second = self.recommend("plan-two", "bowl-C20", known_at=1796680001)
        self.assertEqual(second["options"][0]["id"], f"{BENCH_B['id']}+{RACK_B['id']}")
        self.open("plan-two", second["options"][0]["id"], "review-two")
        self.approve("review-two")
        before = sorted((item["subject"], item["start_at"], item["end_at"])
                        for item in self.detail("review-two")["option"]["claims"])
        evidence = self.detail("review-one")["option"]["evidence"]
        self.complete("review-one", collected_at=evidence["rack_start"] + 200, freed=True)
        after = self.detail("review-two")
        self.assertEqual(after["state"], "approved")
        self.assertEqual(sorted((item["subject"], item["start_at"], item["end_at"])
                                for item in after["option"]["claims"]), before)
        self.assertEqual(after["collections"], [])


class PlainCompletionTests(EarlyCollectionWorkbench):
    def test_completion_without_pickup_record_keeps_full_claims(self):
        self.feed([BENCH_A, RACK_A])
        self.ready("bowl-C19")
        plan = self.recommend("plan-one", "bowl-C19")
        self.open("plan-one", plan["options"][0]["id"], "review-one")
        self.approve("review-one")
        completed = self.complete("review-one")
        self.assertEqual(completed["collections"], [])
        with self.app.storage.connection() as db:
            occupied = handoffs.occupied(db, WINDOW["start_at"], WINDOW["end_at"])
        self.assertEqual(len(occupied), 3)
