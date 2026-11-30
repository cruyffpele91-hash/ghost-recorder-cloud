
#!/usr/bin/env python3
"""
GHOST RECORDER - Auto_monitor.py
Version: 1.0.0

Responsibilities:
1. Fetch the complete watchlist from Ghost Recorder Worker.
2. Check every enabled account through record_once.py adapter.
3. Read active atomic capture claims.
4. Select eligible accounts using slot_manager.py.
5. Enforce platform limits and global limit.
6. Acquire an atomic Worker claim before dispatching a capture.
7. Release the claim if dispatch fails.

IMPORTANT:
- This file performs ONE monitoring cycle per execution.
- Run it again through an authorized scheduler when needed.
- Platform discovery is delegated to record_once.resolve_live_source().
- No source is assumed LIVE without explicit verification and authorization.
- Worker 2.7.0 remains the final concurrency guard.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from slot_manager import build_selection, result_as_dict


# ============================================================
# CONFIGURATION
# ============================================================

API_BASE = os.getenv(
    "GHOST_API_URL",
    "https://ghost-recorder-api.cruyffpele91.workers.dev",
).rstrip("/")

API_TOKEN = os.getenv("GHOST_API_TOKEN", "")

HTTP_TIMEOUT = 30
CLAIM_LEASE_SECONDS = 7200

PLATFORM_LIMITS = {
    "tiktok": 5,
    "tango": 5,
    "superlive": 5,
}

GLOBAL_LIMIT = 15

ACTIVE_CLAIM_STATUS = "active"

BASE_DIR = Path(__file__).resolve().parent
RECORDER_FILE = BASE_DIR / "record_once.py"

LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=os.getenv("GHOST_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            LOG_DIR / "auto_monitor.log",
            encoding="utf-8",
        ),
    ],
)

log = logging.getLogger("GHOST_AUTO_MONITOR")


# ============================================================
# EXCEPTIONS
# ============================================================

class WorkerError(RuntimeError):
    pass


class MonitorError(RuntimeError):
    pass


# ============================================================
# WORKER HTTP CLIENT
# ============================================================

def worker_request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:

    if not API_TOKEN:
        raise WorkerError(
            "GHOST_API_TOKEN is missing. "
            "Configure it as an environment secret."
        )

    body = None

    if payload is not None:
        body = json.dumps(payload).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {API_TOKEN}",
        "Accept": "application/json",
    }

    if body is not None:
        headers["Content-Type"] = "application/json"

    request = Request(
        API_BASE + path,
        data=body,
        headers=headers,
        method=method,
    )

    try:
        with urlopen(
            request,
            timeout=HTTP_TIMEOUT,
        ) as response:

            raw = response.read(2 * 1024 * 1024)

            result = (
                json.loads(raw.decode("utf-8"))
                if raw
                else {}
            )

    except HTTPError as exc:

        details = exc.read(4096).decode(
            "utf-8",
            "replace",
        )

        raise WorkerError(
            f"Worker HTTP {exc.code}: {details}"
        ) from exc

    except (URLError, TimeoutError, OSError) as exc:

        raise WorkerError(
            f"Worker connection failed: {exc}"
        ) from exc

    if not isinstance(result, dict):
        raise WorkerError(
            f"Unexpected Worker response for {path}"
        )

    if result.get("ok") is False:
        raise WorkerError(
            str(result.get("error", "Worker operation failed"))
        )

    if result.get("success") is False:
        raise WorkerError(
            str(result.get("error", "Worker operation failed"))
        )

    return result


# ============================================================
# RESPONSE PARSING
# ============================================================

def extract_rows(
    response: dict[str, Any],
    *possible_keys: str,
) -> list[dict[str, Any]]:

    for key in possible_keys:

        value = response.get(key)

        if isinstance(value, list):

            return [
                item
                for item in value
                if isinstance(item, dict)
            ]

    value = response.get("data")

    if isinstance(value, list):

        return [
            item
            for item in value
            if isinstance(item, dict)
        ]

    return []


def normalize_platform(value: Any) -> str:

    platform = (
        str(value or "")
        .strip()
        .lower()
        .replace("_", "")
        .replace(" ", "")
    )

    aliases = {
        "tiktok": "tiktok",
        "tango": "tango",
        "tangolive": "tango",
        "superlive": "superlive",
    }

    return aliases.get(platform, "")


# ============================================================
# WATCHLIST
# ============================================================

def fetch_accounts() -> list[dict[str, Any]]:

    response = worker_request(
        "GET",
        "/api/accounts",
    )

    rows = extract_rows(
        response,
        "accounts",
        "items",
    )

    accounts = []

    for row in rows:

        platform = normalize_platform(
            row.get("platform")
        )

        username = str(
            row.get("username") or ""
        ).strip().lstrip("@")

        try:
            account_id = int(row["id"])

        except (KeyError, TypeError, ValueError):

            log.warning(
                "Ignoring account with invalid ID."
            )

            continue

        if not platform or not username:
            continue

        enabled_value = row.get("enabled")

        enabled = (
            enabled_value is True
            or enabled_value == 1
            or enabled_value == "1"
        )

        accounts.append({
            **row,
            "id": account_id,
            "platform": platform,
            "username": username,
            "enabled": enabled,
        })

    return accounts


# ============================================================
# ACTIVE CAPTURE CLAIMS
# ============================================================

def fetch_active_claims() -> list[dict[str, Any]]:

    response = worker_request(
        "GET",
        "/api/captures/claims",
    )

    return extract_rows(
        response,
        "claims",
        "active_claims",
        "items",
    )


def build_active_recordings(
    claims: list[dict[str, Any]],
) -> list[dict[str, Any]]:

    """
    Convert Worker active claims into the format expected
    by slot_manager.build_selection().

    Claims are the authoritative source for occupied capture
    slots. Completed uploads are not counted as active captures.
    """

    active = []
    seen_ids = set()

    for claim in claims:

        try:
            account_id = int(
                claim["account_id"]
            )

        except (KeyError, TypeError, ValueError):
            continue

        platform = normalize_platform(
            claim.get("platform")
        )

        if platform not in PLATFORM_LIMITS:
            continue

        if account_id in seen_ids:
            continue

        status = str(
            claim.get("status") or ACTIVE_CLAIM_STATUS
        ).lower()

        if status != ACTIVE_CLAIM_STATUS:
            continue

        seen_ids.add(account_id)

        active.append({
            "account_id": account_id,
            "platform": platform,
        })

    return active


# ============================================================
# PLATFORM LIVE DISCOVERY
# ============================================================

def probe_account(
    platform: str,
    username: str,
) -> dict[str, Any]:

    """
    Delegates discovery to record_once.py.

    Expected adapter response:

    {
        "status": "LIVE",
        "authorized": True,
        "source": {
            "protocol": "HLS",
            "url": "https://...",
            "authorized": True
        }
    }

    OFFLINE, UNKNOWN, unauthorized, malformed, or missing
    source responses are never scheduled.
    """

    try:

        from record_once import resolve_live_source

        result = resolve_live_source(
            platform,
            username,
        )

        if not isinstance(result, dict):

            return {
                "status": "UNKNOWN",
                "authorized": False,
                "reason": "invalid_adapter_response",
            }

        return result

    except Exception:

        log.exception(
            "Discovery adapter failed for %s @%s",
            platform,
            username,
        )

        return {
            "status": "UNKNOWN",
            "authorized": False,
            "reason": "adapter_error",
        }


def probe_watchlist(
    accounts: list[dict[str, Any]],
) -> list[dict[str, Any]]:

    """
    Checks every enabled watchlist account.

    No account is considered eligible merely because
    its username exists.
    """

    checked_accounts = []

    totals = {
        "checked": 0,
        "live": 0,
        "offline": 0,
        "unknown": 0,
        "disabled": 0,
        "unauthorized": 0,
    }

    for account in accounts:

        checked = dict(account)

        if not account["enabled"]:

            checked["is_live"] = False
            checked["authorized"] = False

            totals["disabled"] += 1

            checked_accounts.append(checked)

            continue

        totals["checked"] += 1

        result = probe_account(
            account["platform"],
            account["username"],
        )

        status = str(
            result.get("status", "UNKNOWN")
        ).upper()

        source = result.get("source")

        authorized = (
            result.get("authorized") is True
            and isinstance(source, dict)
            and source.get("authorized") is True
        )

        is_live = (
            status == "LIVE"
            and authorized
        )

        checked["is_live"] = is_live
        checked["authorized"] = authorized
        checked["_source"] = source if is_live else None

        if is_live:

            totals["live"] += 1

        elif status == "OFFLINE":

            totals["offline"] += 1

        else:

            totals["unknown"] += 1

        if status == "LIVE" and not authorized:

            totals["unauthorized"] += 1

        checked_accounts.append(checked)

    log.info(
        "Watchlist scan: %s",
        json.dumps(totals, ensure_ascii=False),
    )

    return checked_accounts


# ============================================================
# ATOMIC CLAIM MANAGEMENT
# ============================================================

def acquire_claim(
    account_id: int,
) -> str | None:

    """
    Worker 2.7.0 performs the authoritative atomic claim.

    A local selection is NOT sufficient to start a capture.
    A valid claim token must be returned first.
    """

    response = worker_request(
        "POST",
        "/api/captures/claim",
        {
            "account_id": account_id,
            "lease_seconds": CLAIM_LEASE_SECONDS,
        },
    )

    token = (
        response.get("claim_token")
        or response.get("token")
    )

    if not isinstance(token, str) or not token:

        log.info(
            "Claim not granted for account_id=%s",
            account_id,
        )

        return None

    return token


def release_claim(
    account_id: int,
    claim_token: str,
) -> None:

    worker_request(
        "POST",
        "/api/captures/release",
        {
            "account_id": account_id,
            "claim_token": claim_token,
        },
    )


# ============================================================
# RECORDER DISPATCH
# ============================================================

def dispatch_recording(
    account: dict[str, Any],
    claim_token: str,
) -> int:

    if not RECORDER_FILE.is_file():

        raise MonitorError(
            f"record_once.py not found: {RECORDER_FILE}"
        )

    source = account.get("_source")

    if not isinstance(source, dict):

        raise MonitorError(
            "No verified media source is available."
        )

    job = {
        "account_id": account["id"],
        "platform": account["platform"],
        "username": account["username"],
        "claim_token": claim_token,
        "source": source,
    }

    log_path = (
        LOG_DIR
        / f"capture_{account['id']}.log"
    )

    # Claim token is passed through stdin.
    # It is not placed in command-line arguments or log messages.

    with log_path.open("ab") as output:

        process = subprocess.Popen(
            [
                sys.executable,
                str(RECORDER_FILE),
                "--stdin",
            ],
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.STDOUT,
            cwd=str(BASE_DIR),
        )

        if process.stdin is None:

            process.kill()

            raise MonitorError(
                "Could not open recorder input pipe."
            )

        try:

            process.stdin.write(
                json.dumps(job).encode("utf-8")
            )

            process.stdin.close()

        except Exception:

            process.kill()
            process.wait(timeout=10)

            raise

    return process.pid


# ============================================================
# MONITORING CYCLE
# ============================================================

def run_cycle() -> dict[str, Any]:

    log.info("=" * 60)
    log.info("GHOST RECORDER MONITORING CYCLE STARTED")
    log.info("=" * 60)

    # 1. Read watchlist.

    accounts = fetch_accounts()

    log.info(
        "Watchlist accounts loaded: %d",
        len(accounts),
    )

    # 2. Read active claims.

    claims = fetch_active_claims()

    active_recordings = build_active_recordings(
        claims
    )

    log.info(
        "Active capture claims: %d",
        len(active_recordings),
    )

    # 3. Check every enabled username.

    checked_accounts = probe_watchlist(
        accounts
    )

    # 4. Plan candidates using the existing Smart Slot Manager.

    selection = build_selection(
        accounts=checked_accounts,
        active_recordings=active_recordings,
    )

    selection_summary = result_as_dict(
        selection
    )

    log.info(
        "Smart Slot Manager result: %s",
        json.dumps(
            selection_summary,
            ensure_ascii=False,
        ),
    )

    # 5. Acquire atomic claim and dispatch selected accounts.

    dispatched = []

    for candidate in selection.selected:

        account = next(
            (
                item
                for item in checked_accounts
                if int(item["id"]) == candidate.account_id
            ),
            None,
        )

        if account is None:
            continue

        claim_token = None

        try:

            claim_token = acquire_claim(
                candidate.account_id
            )

            if not claim_token:

                log.info(
                    "Skipping account_id=%s: claim unavailable.",
                    candidate.account_id,
                )

                continue

            process_id = dispatch_recording(
                account,
                claim_token,
            )

            dispatched.append({
                "account_id": candidate.account_id,
                "platform": candidate.platform,
                "username": candidate.username,
                "process_id": process_id,
            })

            log.info(
                "Recorder dispatched: %s @%s | account_id=%s | pid=%s",
                candidate.platform,
                candidate.username,
                candidate.account_id,
                process_id,
            )

            # The recorder now owns the claim lifecycle.
            claim_token = None

        except Exception:

            log.exception(
                "Failed to dispatch account_id=%s",
                candidate.account_id,
            )

            # If the recorder did not receive the job,
            # release the claim to avoid occupying a slot.

            if claim_token:

                try:

                    release_claim(
                        candidate.account_id,
                        claim_token,
                    )

                except Exception:

                    log.exception(
                        "Failed to release claim for account_id=%s",
                        candidate.account_id,
                    )

    # 6. Final report.

    result = {
        "accounts_total": len(accounts),
        "accounts_checked": sum(
            1 for item in accounts if item["enabled"]
        ),
        "active_claims_before_cycle": len(active_recordings),
        "eligible_candidates": selection_summary[
            "selected_count"
        ],
        "dispatched_count": len(dispatched),
        "dispatched": dispatched,
        "available_slots": selection_summary[
            "available_slots"
        ],
        "total_available": selection_summary[
            "total_available"
        ],
    }

    log.info(
        "MONITORING CYCLE COMPLETED: %s",
        json.dumps(result, ensure_ascii=False),
    )

    return result


# ============================================================
# ENTRY POINT
# ============================================================

def main() -> int:

    if not API_TOKEN:

        log.error(
            "GHOST_API_TOKEN is not configured."
        )

        return 2

    try:

        run_cycle()

        return 0

    except Exception:

        log.exception(
            "GHOST RECORDER monitoring cycle failed."
        )

        return 1


if __name__ == "__main__":

    raise SystemExit(main())
