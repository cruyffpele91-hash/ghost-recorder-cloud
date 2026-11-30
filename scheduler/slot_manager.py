
"""
GHOST RECORDER - Smart Slot Manager
Version: 1.0.0

Core responsibilities:
- TikTok: maximum 5 active captures.
- Tango: maximum 5 active captures.
- SuperLive: maximum 5 active captures.
- Global maximum: 15 active captures.
- Avoid duplicate captures for the same account.
- Prefer accounts that have waited longest.
- Require explicit authorization before scheduling a capture.

This module plans eligible jobs only.
It does not connect to platforms or record video.
Production atomic claims must be implemented by the central API/database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable
import random


PLATFORM_LIMITS = {
    "tiktok": 5,
    "tango": 5,
    "superlive": 5,
}

GLOBAL_LIMIT = 15


@dataclass(frozen=True)
class CaptureCandidate:
    account_id: int
    platform: str
    username: str
    last_selected_at: str | None = None


@dataclass
class SelectionResult:
    selected: list[CaptureCandidate]
    skipped: list[dict[str, Any]]
    available_slots: dict[str, int]
    total_available: int


def normalize_platform(value: str) -> str:
    return str(value or "").strip().lower()


def parse_timestamp(value: str | None) -> float:
    """
    Older or missing timestamps receive priority.
    """
    if not value:
        return 0.0

    try:
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.timestamp()
    except (ValueError, TypeError):
        return 0.0


def account_is_eligible(account: dict[str, Any]) -> bool:
    """
    Eligibility requires all three:
    enabled account, currently live, and explicit authorization.
    """
    return (
        account.get("enabled") is True
        and account.get("is_live") is True
        and account.get("authorized") is True
    )


def build_selection(
    accounts: Iterable[dict[str, Any]],
    active_recordings: Iterable[dict[str, Any]],
    rng: random.Random | None = None,
) -> SelectionResult:

    rng = rng or random.Random()

    active_ids: set[int] = set()
    active_counts = {platform: 0 for platform in PLATFORM_LIMITS}

    for recording in active_recordings:
        try:
            account_id = int(recording["account_id"])
        except (KeyError, TypeError, ValueError):
            continue

        platform = normalize_platform(recording.get("platform"))

        if platform not in PLATFORM_LIMITS:
            continue

        active_ids.add(account_id)
        active_counts[platform] += 1

    available_slots = {
        platform: max(
            0,
            PLATFORM_LIMITS[platform] - active_counts[platform],
        )
        for platform in PLATFORM_LIMITS
    }

    global_active = sum(active_counts.values())
    global_available = max(0, GLOBAL_LIMIT - global_active)

    total_available = min(
        global_available,
        sum(available_slots.values()),
    )

    candidates: dict[str, list[CaptureCandidate]] = {
        platform: [] for platform in PLATFORM_LIMITS
    }

    skipped: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    for account in accounts:
        try:
            account_id = int(account["id"])
        except (KeyError, TypeError, ValueError):
            skipped.append({
                "account": account.get("username", "unknown"),
                "reason": "invalid_account_id",
            })
            continue

        platform = normalize_platform(account.get("platform"))
        username = str(account.get("username") or "").strip()

        if platform not in PLATFORM_LIMITS:
            skipped.append({
                "account_id": account_id,
                "reason": "unsupported_platform",
            })
            continue

        if account_id in seen_ids:
            skipped.append({
                "account_id": account_id,
                "reason": "duplicate_account",
            })
            continue

        seen_ids.add(account_id)

        if account_id in active_ids:
            skipped.append({
                "account_id": account_id,
                "reason": "already_recording",
            })
            continue

        if not account_is_eligible(account):
            skipped.append({
                "account_id": account_id,
                "reason": "not_live_or_not_authorized_or_disabled",
            })
            continue

        candidates[platform].append(
            CaptureCandidate(
                account_id=account_id,
                platform=platform,
                username=username,
                last_selected_at=account.get("last_selected_at"),
            )
        )

    selected: list[CaptureCandidate] = []

    for platform in PLATFORM_LIMITS:
        pool = candidates[platform]

        # Oldest selection time first.
        # Randomize only candidates with equal timestamps.
        grouped: dict[float, list[CaptureCandidate]] = {}

        for candidate in pool:
            timestamp = parse_timestamp(candidate.last_selected_at)
            grouped.setdefault(timestamp, []).append(candidate)

        ordered: list[CaptureCandidate] = []

        for timestamp in sorted(grouped):
            group = grouped[timestamp]
            rng.shuffle(group)
            ordered.extend(group)

        count = min(
            available_slots[platform],
            len(ordered),
            total_available - len(selected),
        )

        if count > 0:
            selected.extend(ordered[:count])

    return SelectionResult(
        selected=selected,
        skipped=skipped,
        available_slots=available_slots,
        total_available=total_available,
    )


def result_as_dict(result: SelectionResult) -> dict[str, Any]:
    return {
        "selected": [
            {
                "account_id": item.account_id,
                "platform": item.platform,
                "username": item.username,
            }
            for item in result.selected
        ],
        "selected_count": len(result.selected),
        "skipped": result.skipped,
        "available_slots": result.available_slots,
        "total_available": result.total_available,
    }
