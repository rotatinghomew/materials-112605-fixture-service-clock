from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service import Backend, parse_time  # noqa: E402

AT_PICKUP = "2027-01-18T10:15:00+08:00"
AT_INSTALL = "2027-01-18T10:45:00+08:00"
AT_NOON = "2027-01-18T12:00:00+08:00"


class FixtureLifetimeTests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()

    def test_elapsed_mode_uses_clock_from_activation_start(self):
        result = self.backend.assess_life("J11", target="2027-01-18T10:30:00+08:00",
                                         seen_at=AT_INSTALL)
        self.assertEqual(result["mode"], "elapsed")
        self.assertEqual(result["remaining"], 132)
        self.assertTrue(self.backend.can_install("J11", "W1", at=AT_PICKUP))

    def test_in_band_replacement_arrival_changes_historical_install_review(self):
        at_install_knowledge = self.backend.assess_life(
            "J12", target=AT_INSTALL, seen_at=AT_INSTALL)
        self.assertIsNone(at_install_knowledge["remaining"])
        self.assertEqual((at_install_knowledge["remaining_low"],
                          at_install_knowledge["remaining_high"]), (90, 120))

        later = self.backend.assess_life("J12", target=AT_INSTALL, seen_at="2027-01-18T11:20:00+08:00")
        self.assertTrue(later["exact"])
        self.assertEqual(later["remaining"], 75)
        self.assertFalse(self.backend.can_install(
            "J12", "W2", at="2027-01-18T11:51:00+08:00",
            target=AT_INSTALL, seen_at="2027-01-18T11:51:00+08:00"))

    def test_missing_temperature_is_a_range_not_zero_or_full(self):
        result = self.backend.assess_life("J13", at="2027-01-18T10:15:00+08:00")
        self.assertIsNone(result["remaining"])
        self.assertEqual((result["remaining_low"], result["remaining_high"]), (90, 120))
        # 10:15 时 J13 仍在 VAN-2 且交还回执未到；用 11:30 已确认交还的视角，
        # 把寿命终点放回 10:15，可验证履历区间本身足以满足 W3。
        self.assertTrue(self.backend.can_install(
            "J13", "W3", at="2027-01-18T11:30:00+08:00",
            target="2027-01-18T10:15:00+08:00"))
        self.assertFalse(self.backend.can_install("J13", "W4", at="2027-01-18T10:15:00+08:00"))

    def test_never_started_is_full_life_but_not_claimable(self):
        result = self.backend.assess_life("J14", at=AT_NOON)
        self.assertEqual(result["activation_state"], "never_started")
        self.assertEqual(result["remaining"], 160)
        self.assertFalse(result["valid"])
        self.assertFalse(self.backend.can_install("J14", "W3", at=AT_NOON))

    def test_unconfirmed_activation_has_no_remaining_guess(self):
        result = self.backend.assess_life("J22", at=AT_NOON)
        self.assertIsNone(result["remaining_low"])
        self.assertIsNone(result["remaining_high"])
        self.assertFalse(self.backend.can_install("J22", "W3", at=AT_NOON))


class CustodyAndDispatchTests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()

    def test_arrival_distinguishes_field_held_from_installed(self):
        held = self.backend.custody("J12", at="2027-01-18T11:00:00+08:00")
        self.assertEqual(held["status"], "field_held")
        self.assertEqual(held["disposition"], "site_hold")

        installed = self.backend.custody("J12", at="2027-01-18T11:51:00+08:00")
        self.assertEqual(installed["status"], "installed")

    def test_unarrived_return_does_not_create_extra_stock(self):
        before = self.backend.custody("J13", at="2027-01-18T11:00:00+08:00")
        self.assertEqual(before["status"], "field_unconfirmed")
        after = self.backend.custody("J13", at="2027-01-18T11:30:00+08:00")
        self.assertEqual(after["status"], "returned")

    def test_dispatch_preserves_revision_scarce_choices_and_fixed_receipts(self):
        plan = self.backend.plan_dispatch(at=AT_PICKUP)
        self.assertEqual(plan["assignment"]["W1"], "J11")
        self.assertEqual(plan["assignment"]["W2"], "J12")
        self.assertEqual(plan["assignment"]["W4"], "J21")

        later = self.backend.plan_dispatch(at=AT_NOON)
        self.assertEqual(later["assignment"]["W1"], "J11")
        self.assertEqual(later["assignment"]["W2"], "J12")
        self.assertEqual(later["assignment"]["W4"], "J21")
        self.assertEqual(later["groups"]["PAIR"]["status"], "completed")
        self.assertEqual(later["groups"]["OTHER"]["status"], "ready_to_issue")

    def test_indivisible_group_is_blocked_by_one_unconfirmable_piece(self):
        data = {
            "models": [
                {"id": "M", "mode": "elapsed", "lifetime": 200, "low_temp": 0, "high_temp": 10}
            ],
            "pieces": [
                {"id": "A", "revision": "M", "batch": "B", "station": "WH"},
                {"id": "C", "revision": "M", "batch": "B", "station": "WH"},
            ],
            "orders": [
                {"id": "O1", "station": "s1", "team": "t", "allowed": ["M"],
                 "min_remaining": 100, "group": "KIT"},
                {"id": "O2", "station": "s2", "team": "t", "allowed": ["M"],
                 "min_remaining": 150, "group": "KIT"},
                {"id": "SOLO", "station": "s3", "team": "t2", "allowed": ["M"],
                 "min_remaining": 50, "group": "SOLO"},
            ],
            "activation": [
                {"id": "AA", "serial": "A", "started": "2027-01-18T09:00:00+08:00",
                 "state": "ok", "entered": "2027-01-18T09:00:00+08:00"},
                {"id": "AC", "serial": "C", "started": "2027-01-18T07:30:00+08:00",
                 "state": "ok", "entered": "2027-01-18T07:30:00+08:00"},
            ],
            "segments": [],
            "receipts": [],
        }
        backend = Backend(data)
        at = "2027-01-18T09:30:00+08:00"  # A remaining 170, C remaining 80
        plan = backend.plan_dispatch(at=at)
        # C cannot meet O2's 150; KIT cannot be issued even though O1 has A.
        self.assertFalse(plan["groups"]["KIT"]["can_issue"])
        o1 = next(o for o in plan["orders"] if o["order"] == "O1")
        self.assertFalse(o1["issuable"])
        self.assertTrue(plan["groups"]["SOLO"]["can_issue"])


class DeliveryBoardTests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()

    def test_late_correction_creates_rework_on_original_station_only(self):
        deliveries = {d["order"]: d for d in self.backend.deliveries(at=AT_NOON)}
        self.assertFalse(deliveries["W1"]["rework_required"])
        self.assertTrue(deliveries["W2"]["rework_required"])
        self.assertIn("待返工", deliveries["W2"]["issues"][0])

        board = self.backend.board(at=AT_NOON, station="东线右")
        self.assertEqual(board["stations"][0]["order"], "W2")
        self.assertTrue(board["reworks"][0]["rework_required"])
        self.assertNotIn("J12", [p["serial"] for p in board["stock"]])

    def test_returned_piece_can_be_reassessed_for_its_return_time(self):
        rows = self.backend.availability(
            "W3", at="2027-01-18T11:30:00+08:00",
            target="2027-01-18T10:22:00+08:00",
            seen_at="2027-01-18T11:30:00+08:00")
        j13 = next(r for r in rows if r["serial"] == "J13")
        self.assertEqual(j13["physical_status"], "returned")
        self.assertTrue(j13["claimable"])

    def test_parse_time_requires_offset(self):
        with self.assertRaises(ValueError):
            parse_time("2027-01-18T08:00:00")


    def test_night_board_reconciles_work_custody_signed_scope_and_rework(self):
        board = self.backend.board(at=AT_NOON)
        self.assertEqual(board["summary"]["continuable_orders"], ["W4"])
        self.assertEqual(board["summary"]["signed_scope_count"], 2)
        self.assertEqual(board["summary"]["rework_count"], 1)
        self.assertEqual(board["field_held"], [])
        stock_serials = {row["serial"] for row in board["stock"]}
        self.assertNotIn("J12", stock_serials)
        self.assertIn("J21", stock_serials)


if __name__ == "__main__":
    unittest.main()
