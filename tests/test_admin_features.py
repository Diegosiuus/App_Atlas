import sys
import unittest
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from atlas_planner.app import (
    _admin_import_rows,
    _build_admin_event_payload,
    _build_admin_observation_payload,
    _build_admin_event_payload_v2,
    _build_player_position_payload,
    _approved_game_sessions,
    _build_support_ticket_payload,
    _picker_selected_date,
    _games_for_event_format,
    _game_option,
    _prediction_games_for_date,
    _prediction_date_warning,
    _next_event_date,
    _build_profile_payload,
    _load_local_records,
    _local_registry_path,
    _training_records,
)
from atlas_planner.supabase_api import SupabaseConfig


class AdminImportTests(unittest.TestCase):
    def test_prediction_game_options_switch_from_golf_vintage_to_new_golf_by_date(self):
        before_switch = _prediction_games_for_date(date(2026, 12, 3))
        after_switch = _prediction_games_for_date(date(2026, 12, 13))

        self.assertIn("Golf (V)", before_switch)
        self.assertNotIn("Golf", before_switch)
        self.assertIn("Golf", after_switch)
        self.assertNotIn("Golf (V)", after_switch)

    def test_new_golf_prediction_waits_for_an_earlier_event_with_observations(self):
        warning = _prediction_date_warning([], "Golf", date(2026, 12, 13))

        self.assertIn("evento anterior del Golf nuevo", warning)

    def test_next_prediction_date_can_be_new_golf_event(self):
        self.assertEqual(_next_event_date(date(2026, 12, 13)), date(2026, 12, 13))

    def test_event_game_options_follow_tournament_format_and_golf_transition(self):
        regular_before_switch = _games_for_event_format("regular_tournament", date(2026, 12, 3))
        regular_after_switch = _games_for_event_format("regular_tournament", date(2026, 12, 6))
        saturday = _games_for_event_format("saturday_global", date(2026, 12, 5))

        self.assertEqual(set(regular_before_switch), {"Bowling", "Fishing", "Golf (V)", "Racer", "Warship"})
        self.assertEqual(set(regular_after_switch), {"Bowling", "Fishing", "Golf", "Racer", "Warship"})
        self.assertEqual(set(saturday), {"Bowling", "Fishing(V)", "Golf (V)", "Racer(V)", "Warship"})
        self.assertEqual(
            [_game_option(game).text for game in saturday],
            ["Bowling", "Fishing Vintage", "Golf Vintage", "Racer Vintage", "Warship"],
        )

    def test_picker_corrects_utc_timestamp_to_madrid_winter_date(self):
        selected = _picker_selected_date("2026-10-25T23:00:00Z", date(2026, 10, 25))

        self.assertEqual(selected, date(2026, 10, 26))

    def test_picker_keeps_monday_instead_of_shifting_to_sunday(self):
        selected = _picker_selected_date("2026-12-06T23:00:00Z", date(2026, 12, 6))

        self.assertEqual(selected, date(2026, 12, 7))

    def test_picker_corrects_utc_timestamp_to_madrid_summer_date(self):
        selected = _picker_selected_date("2026-06-30T22:00:00Z", None)

        self.assertEqual(selected, date(2026, 7, 1))

    def test_picker_corrects_event_timestamp_even_if_control_value_is_previous_day(self):
        selected = _picker_selected_date("2026-10-25T23:00:00Z", date(2026, 10, 26))

        self.assertEqual(selected, date(2026, 10, 26))

    def test_admin_event_payload_contains_pool_and_all_aggregate_tiers(self):
        payload = _build_admin_event_payload(
            "Racer",
            date(2026, 9, 21),
            "1000",
            {1: "20", 2: "15", 3: "10"},
            {(4, 25): "100", (26, 50): "100", (51, 100): "200", (101, 500): "300", (501, 1500): "200"},
        )

        self.assertEqual(payload["total_coins"], 1000)
        self.assertEqual(payload["duration_minutes"], 720)
        self.assertEqual(len(payload["tiers"]), 8)
        self.assertEqual(payload["tiers"][0], {"position_min": 1, "position_max": 1, "coins_awarded": 20})
        self.assertEqual(payload["tiers"][3]["coins_awarded"], 100)

    def test_admin_event_payload_rejects_regular_game_in_saturday_tournament(self):
        with self.assertRaisesRegex(ValueError, "solo admite"):
            _build_admin_event_payload_v2(
                "Fishing", date(2026, 12, 5), "saturday_global", "", {}, {}, "2026-12-05 09:30"
            )

    def test_admin_event_requires_each_individual_top_award(self):
        with self.assertRaisesRegex(ValueError, "puesto 2"):
            _build_admin_event_payload(
                "Racer", date(2026, 9, 21), "1000", {1: "20", 2: "", 3: "10"},
                {bracket: "0" for bracket in ((4, 25), (26, 50), (51, 100), (101, 500), (501, 1500))},
            )

    def test_admin_event_tier_awards_are_per_player_not_capped_by_pool(self):
        payload = _build_admin_event_payload(
            "Racer", date(2026, 9, 21), "100",
            {1: "20", 2: "15", 3: "10"},
            {bracket: "30" for bracket in ((4, 25), (26, 50), (51, 100), (101, 500), (501, 1500))},
        )

        self.assertEqual(payload["total_coins"], 100)
        self.assertGreater(sum(tier["coins_awarded"] for tier in payload["tiers"]), 100)

    def test_admin_event_rejects_game_outside_confirmed_rotation(self):
        with self.assertRaisesRegex(ValueError, "corresponde a"):
            _build_admin_event_payload(
                "Racer", date(2026, 4, 6), "1000",
                {1: "20", 2: "15", 3: "10"},
                {(4, 25): "100", (26, 50): "100", (51, 100): "200", (101, 500): "300", (501, 1500): "200"},
            )

    def test_anonymous_admin_observation_contains_only_rank_and_victories(self):
        observation = _build_admin_observation_payload("25", "123")

        self.assertEqual(observation["position"], 25)
        self.assertEqual(observation["victories"], 123)
        self.assertEqual(set(observation), {"position", "victories"})

    def test_admin_observations_only_accept_target_thresholds(self):
        for rank in (25, 50, 100, 500, 1500):
            with self.subTest(rank=rank):
                self.assertEqual(
                    _build_admin_observation_payload(str(rank), "139")["position"], rank
                )
        for rank in (1, 2, 3, 4, 24, 26, 1499, 1501):
            with self.subTest(rank=rank), self.assertRaisesRegex(ValueError, "solo admiten"):
                _build_admin_observation_payload(str(rank), "139")

    def test_player_position_is_unbounded_and_positions_after_1500_earn_zero(self):
        self.assertEqual(
            _build_player_position_payload("2"),
            {"final_position": 2, "coins_earned": None},
        )
        self.assertEqual(
            _build_player_position_payload("1501"),
            {"final_position": 1501, "coins_earned": 0},
        )
        with self.assertRaisesRegex(ValueError, "puesto final"):
            _build_player_position_payload("")

    def test_player_history_contains_only_approved_results(self):
        records = [
            {"id": 1, "review_status": "approved"},
            {"id": 2, "review_status": "pending"},
            {"id": 3, "review_status": "rejected"},
        ]

        self.assertEqual(_approved_game_sessions(records), [records[0]])

    def test_support_ticket_payload_trims_and_keeps_contact_optional(self):
        payload = _build_support_ticket_payload(
            "idea", "  Mejoras  ", "  Me gustaría ver un resumen mensual.  "
        )

        self.assertEqual(payload["subject"], "Mejoras")
        self.assertEqual(payload["message"], "Me gustaría ver un resumen mensual.")
        self.assertIsNone(payload["contact_email"])

    def test_support_ticket_payload_validates_contact_email_and_lengths(self):
        with self.assertRaisesRegex(ValueError, "correo"):
            _build_support_ticket_payload("bug", "Error", "No carga la página.", "bad-email")
        with self.assertRaisesRegex(ValueError, "asunto"):
            _build_support_ticket_payload("bug", "x", "No carga la página.")

    def test_admin_observation_requires_victories(self):
        with self.assertRaisesRegex(ValueError, "victorias"):
            _build_admin_observation_payload("25", "")

    def test_private_registry_is_outside_python_package(self):
        registry = _local_registry_path()

        self.assertEqual(registry.parts[-3:], ("data", "private", "registro_juegos.txt"))
        self.assertTrue(registry.is_file())

    @patch("atlas_planner.app.sys.platform", "emscripten")
    def test_browser_never_loads_private_local_training_archive(self):
        with patch("atlas_planner.app.load_records") as load_records:
            self.assertEqual(_load_local_records("private-registry.txt"), [])
        load_records.assert_not_called()

    def test_profile_payload_includes_username_and_parcel_data(self):
        profile = _build_profile_payload(
            "user-1", "atlas_user", {"common": 10, "rare": 2, "epic": 1, "legendary": 0}, 3, 22, 64
        )

        self.assertEqual(profile["username"], "atlas_user")
        self.assertEqual(profile["common_parcels"], 10)
        self.assertEqual(profile["srb_boost_hours_per_month"], 64)

    def test_profile_payload_rejects_invalid_username(self):
        with self.assertRaisesRegex(ValueError, "nombre de usuario"):
            _build_profile_payload(
                "user-1", "x", {"common": 0, "rare": 0, "epic": 0, "legendary": 0}, 0, 0, 0
            )

    def test_parses_new_tournament_format_and_ignores_player_label(self):
        rows = _admin_import_rows("Racer 21/09/2026 25 123 1000 200 720 4 medio")

        self.assertEqual(rows[0]["event_date"], "2026-09-21")
        self.assertEqual(rows[0]["duration_minutes"], 720)
        self.assertEqual(rows[0]["losses"], 4)
        self.assertEqual(rows[0]["activity_phase"], "medio")
        self.assertNotIn("player", rows[0])

    def test_admin_import_rejects_non_threshold_observations(self):
        with self.assertRaisesRegex(ValueError, "puesto, victorias o bolsa"):
            _admin_import_rows("Racer 21/09/2026 2 139 1000 NA 720 NA NA")

    def test_rejects_more_than_ten_losses_in_admin_import(self):
        with self.assertRaisesRegex(ValueError, "derrotas"):
            _admin_import_rows("Racer 21/09/2026 25 123 1000 200 720 11 NA")

    def test_rejects_non_event_weekday(self):
        with self.assertRaisesRegex(ValueError, "torneos regulares"):
            _admin_import_rows("Racer 23-09-2026 25 123 1000 200 180 NA")

    def test_discontinued_saturday_rows_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "torneos especiales"):
            _admin_import_rows("Racer 26-09-2026 25 123 1000 200 720 NA NA")

    def test_training_observations_are_mapped_without_identity(self):
        records = _training_records(
            [{
                "position": 25,
                "victories": 123,
                "coins_earned": 200,
                "event": {
                    "game": "Racer",
                    "event_date": "2026-09-21",
                    "duration_minutes": 720,
                    "total_coins": 1000,
                },
            }]
        )

        self.assertEqual(records[0].position, 25)
        self.assertIsNone(records[0].player)

    @patch("atlas_planner.supabase_api.urlopen")
    def test_admin_import_returns_inserted_count(self, mocked_urlopen):
        response = BytesIO(b"2")
        response.__enter__ = lambda obj: obj
        response.__exit__ = lambda *args: None
        mocked_urlopen.return_value = response

        count = SupabaseConfig("https://example.supabase.co", "sb_publishable_test").import_observations(
            [{"game": "Racer"}], "user-access-token"
        )

        self.assertEqual(count, 2)
        request = mocked_urlopen.call_args.args[0]
        self.assertIn("admin_import_model_rows", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer user-access-token")


if __name__ == "__main__":
    unittest.main()
