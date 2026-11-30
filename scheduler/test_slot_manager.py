
import random
import unittest

from scheduler.slot_manager import build_selection


def make_account(account_id, platform, **overrides):
    account = {
        "id": account_id,
        "platform": platform,
        "username": f"user_{account_id}",
        "enabled": True,
        "is_live": True,
        "authorized": True,
        "last_selected_at": None,
    }
    account.update(overrides)
    return account


class SlotManagerTests(unittest.TestCase):

    def test_maximum_five_per_platform_and_fifteen_total(self):
        accounts = []
        account_id = 1

        for platform in ("tiktok", "tango", "superlive"):
            for _ in range(20):
                accounts.append(make_account(account_id, platform))
                account_id += 1

        result = build_selection(
            accounts,
            [],
            rng=random.Random(1),
        )

        counts = {
            "tiktok": 0,
            "tango": 0,
            "superlive": 0,
        }

        for item in result.selected:
            counts[item.platform] += 1

        self.assertEqual(counts["tiktok"], 5)
        self.assertEqual(counts["tango"], 5)
        self.assertEqual(counts["superlive"], 5)
        self.assertEqual(len(result.selected), 15)

    def test_active_recordings_reduce_available_slots(self):
        accounts = [
            make_account(i, "tiktok")
            for i in range(1, 11)
        ]

        active = [
            {"account_id": 100 + i, "platform": "tiktok"}
            for i in range(3)
        ]

        result = build_selection(
            accounts,
            active,
            rng=random.Random(2),
        )

        self.assertEqual(result.available_slots["tiktok"], 2)
        self.assertEqual(len(result.selected), 2)

    def test_already_recording_account_is_not_selected(self):
        accounts = [
            make_account(1, "tiktok"),
            make_account(2, "tiktok"),
        ]

        active = [
            {"account_id": 1, "platform": "tiktok"}
        ]

        result = build_selection(accounts, active)

        selected_ids = [
            item.account_id for item in result.selected
        ]

        self.assertNotIn(1, selected_ids)
        self.assertIn(2, selected_ids)

    def test_duplicate_account_is_not_selected_twice(self):
        accounts = [
            make_account(1, "tiktok"),
            make_account(1, "tiktok"),
            make_account(2, "tiktok"),
        ]

        result = build_selection(accounts, [])

        selected_ids = [
            item.account_id for item in result.selected
        ]

        self.assertEqual(len(selected_ids), len(set(selected_ids)))
        self.assertEqual(len(selected_ids), 2)

    def test_unauthorized_or_disabled_accounts_are_skipped(self):
        accounts = [
            make_account(1, "tiktok", authorized=False),
            make_account(2, "tiktok", enabled=False),
            make_account(3, "tiktok", is_live=False),
            make_account(4, "tiktok"),
        ]

        result = build_selection(accounts, [])

        selected_ids = [
            item.account_id for item in result.selected
        ]

        self.assertEqual(selected_ids, [4])

    def test_oldest_account_is_selected_first(self):
        accounts = [
            make_account(
                1,
                "tiktok",
                last_selected_at="2026-01-03T10:00:00Z",
            ),
            make_account(
                2,
                "tiktok",
                last_selected_at="2026-01-01T10:00:00Z",
            ),
            make_account(
                3,
                "tiktok",
                last_selected_at="2026-01-02T10:00:00Z",
            ),
        ]

        result = build_selection(
            accounts,
            [],
            rng=random.Random(3),
        )

        selected_ids = [
            item.account_id for item in result.selected
        ]

        self.assertEqual(selected_ids, [2, 3, 1])

    def test_unsupported_platform_is_skipped(self):
        accounts = [
            make_account(1, "unknown"),
            make_account(2, "tiktok"),
        ]

        result = build_selection(accounts, [])

        selected_ids = [
            item.account_id for item in result.selected
        ]

        self.assertEqual(selected_ids, [2])

    def test_empty_accounts_select_nothing(self):
        result = build_selection([], [])

        self.assertEqual(result.selected, [])
        self.assertEqual(len(result.selected), 0)


if __name__ == "__main__":
    unittest.main()
