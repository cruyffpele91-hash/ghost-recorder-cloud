#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
GHOST RECORDER - Single Capture Worker

- Receives one capture job as JSON through stdin.
- Accepts only an explicitly supplied, authorized direct HLS URL.
- Records with FFmpeg into MP4 segments of up to 60 minutes.
- Uploads finalized segments to the configured Worker/Filebase API.
- Verifies each local file's size and SHA-256 before completing its upload.
- Renews and releases the capture claim.
- Does not extract private platform URLs or bypass DRM/access controls.
"""

import os
import sys
import json
import time
import signal
import hashlib
import logging
import argparse
import subprocess
import urllib.request
import urllib.error

from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlencode


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

BASE_URL = os.environ.get(
    "GHOST_API_BASE_URL",
    "https://ghost-recorder-api.cruyffpele91.workers.dev"
).rstrip("/")

API_TOKEN = os.environ.get("GHOST_API_TOKEN", "").strip()

FFMPEG_PATH = os.environ.get("FFMPEG_PATH", "ffmpeg")

SEGMENT_SECONDS = 3600
CLAIM_LEASE_SECONDS = 7200
CLAIM_RENEW_INTERVAL = 900

POLL_INTERVAL = 10

ROOT_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = ROOT_DIR / "recordings"
LOG_DIR = ROOT_DIR / "logs"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

STOP_REQUESTED = False


# ---------------------------------------------------------
# Logging
# ---------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            LOG_DIR / "record_once.log",
            encoding="utf-8"
        )
    ]
)

logger = logging.getLogger("ghost-recorder")


# ---------------------------------------------------------
# Signals
# ---------------------------------------------------------

def handle_stop_signal(signum, frame):
    global STOP_REQUESTED

    logger.warning(
        "Stop signal received: %s",
        signum
    )

    STOP_REQUESTED = True


signal.signal(signal.SIGTERM, handle_stop_signal)
signal.signal(signal.SIGINT, handle_stop_signal)


# ---------------------------------------------------------
# General helpers
# ---------------------------------------------------------

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_platform(value):
    value = str(value or "").strip().upper()

    aliases = {
        "TIKTOK": "TIKTOK",
        "TANGO": "TANGO",
        "TANGO LIVE": "TANGO",
        "SUPERLIVE": "SUPERLIVE",
        "SUPER LIVE": "SUPERLIVE",
    }

    return aliases.get(value, value)


def read_job():
    raw = sys.stdin.read().strip()

    if not raw:
        raise ValueError("No job JSON was received through stdin.")

    job = json.loads(raw)

    if not isinstance(job, dict):
        raise ValueError("Job must be a JSON object.")

    return job


# ---------------------------------------------------------
# API communication
# ---------------------------------------------------------

def api_request(
    method,
    path,
    payload=None,
    timeout=45,
    extra_headers=None
):
    if not API_TOKEN:
        raise RuntimeError(
            "GHOST_API_TOKEN environment variable is missing."
        )

    url = BASE_URL + path

    headers = {
        "Authorization": "Bearer " + API_TOKEN,
        "Accept": "application/json",
    }

    data = None

    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    if extra_headers:
        headers.update(extra_headers)

    request = urllib.request.Request(
        url=url,
        data=data,
        headers=headers,
        method=method.upper()
    )

    try:
        with urllib.request.urlopen(
            request,
            timeout=timeout
        ) as response:

            body = response.read().decode(
                "utf-8",
                errors="replace"
            )

            if not body:
                return {}

            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return {"raw": body}

    except urllib.error.HTTPError as exc:
        body = exc.read().decode(
            "utf-8",
            errors="replace"
        )

        raise RuntimeError(
            "API HTTP error "
            + str(exc.code)
            + ": "
            + body[:1000]
        )

    except urllib.error.URLError as exc:
        raise RuntimeError(
            "API connection error: " + str(exc)
        )


def extract_data(response):
    if not isinstance(response, dict):
        return {}

    data = response.get("data")

    if isinstance(data, dict):
        return data

    return response


# ---------------------------------------------------------
# Source resolver
# ---------------------------------------------------------

def resolve_live_source(account):
    """
    Returns a source only when an explicit, authorized,
    direct HLS URL is supplied in the account data.

    Supported explicit fields:
      - stream_url
      - source_url
      - hls_url

    The account must explicitly contain authorized=True.
    """

    if not isinstance(account, dict):
        return None

    authorized = account.get("authorized") is True

    if not authorized:
        return None

    platform = normalize_platform(
        account.get("platform")
    )

    url = (
        account.get("stream_url")
        or account.get("source_url")
        or account.get("hls_url")
    )

    if not isinstance(url, str):
        return None

    url = url.strip()

    if not url.lower().startswith("https://"):
        return None

    if ".m3u8" not in url.lower():
        return None

    return {
        "url": url,
        "protocol": "hls",
        "platform": platform,
        "authorized": True,
    }


# ---------------------------------------------------------
# Job validation
# ---------------------------------------------------------

def validate_job(job):
    account_id = safe_int(job.get("account_id"))

    if account_id <= 0:
        raise ValueError("Invalid account_id.")

    platform = normalize_platform(
        job.get("platform")
    )

    if platform not in (
        "TIKTOK",
        "TANGO",
        "SUPERLIVE"
    ):
        raise ValueError("Unsupported platform.")

    claim_token = str(
        job.get("claim_token") or ""
    ).strip()

    if not claim_token:
        raise ValueError("Missing capture claim token.")

    source = job.get("source")

    if not isinstance(source, dict):
        raise ValueError("Missing source descriptor.")

    if source.get("authorized") is not True:
        raise ValueError("Source is not explicitly authorized.")

    if source.get("protocol") != "hls":
        raise ValueError(
            "This recorder currently supports direct HLS only."
        )

    url = str(source.get("url") or "").strip()

    if not url.startswith("https://"):
        raise ValueError("Source must use HTTPS.")

    if ".m3u8" not in url.lower():
        raise ValueError("Source is not a recognized HLS playlist.")

    return {
        "account_id": account_id,
        "platform": platform,
        "claim_token": claim_token,
        "source": source,
    }


# ---------------------------------------------------------
# Capture claim management
# ---------------------------------------------------------

def renew_claim(account_id, claim_token):
    response = api_request(
        "POST",
        "/api/captures/renew",
        {
            "account_id": account_id,
            "claim_token": claim_token,
            "lease_seconds": CLAIM_LEASE_SECONDS,
        }
    )

    logger.info(
        "Capture claim renewal response: %s",
        json.dumps(response, ensure_ascii=False)[:500]
    )

    if isinstance(response, dict):
        if response.get("success") is False:
            raise RuntimeError("Capture claim renewal was rejected.")

    return response


def release_claim(account_id, claim_token):
    if not claim_token:
        return

    try:
        response = api_request(
            "POST",
            "/api/captures/release",
            {
                "account_id": account_id,
                "claim_token": claim_token,
            }
        )

        logger.info(
            "Capture claim release response: %s",
            json.dumps(response, ensure_ascii=False)[:500]
        )

    except Exception:
        logger.exception("Could not release capture claim.")


# ---------------------------------------------------------
# File helpers
# ---------------------------------------------------------

def calculate_file_hash(path):
    digest = hashlib.sha256()
    total_size = 0

    with open(path, "rb") as file:
        while True:
            chunk = file.read(1024 * 1024)

            if not chunk:
                break

            digest.update(chunk)
            total_size += len(chunk)

    return total_size, digest.hexdigest()


def safe_filename(value):
    value = str(value or "recording")

    allowed = (
        "abcdefghijklmnopqrstuvwxyz"
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        "0123456789"
        "-_."
    )

    result = "".join(
        char if char in allowed else "_"
        for char in value
    )

    return result[:100] or "recording"


# ---------------------------------------------------------
# Upload one finalized segment
# ---------------------------------------------------------

def upload_segment(path, account_id):
    path = Path(path)

    if not path.exists() or not path.is_file():
        raise RuntimeError("Segment file does not exist.")

    file_size, sha256 = calculate_file_hash(path)

    if file_size <= 0:
        raise RuntimeError("Segment file is empty.")

    filename = safe_filename(path.name)

    logger.info(
        "Preparing upload: %s (%s bytes)",
        filename,
        file_size
    )

    # Create a pending recording and obtain a presigned PUT URL.
    create_response = api_request(
        "POST",
        "/api/recordings",
        {
            "account_id": account_id,
            "filename": filename,
        }
    )

    data = extract_data(create_response)

    recording_id = (
        data.get("id")
        or data.get("recording_id")
    )

    upload_url = (
        data.get("upload_url")
        or data.get("uploadUrl")
        or data.get("url")
    )

    if not recording_id or not upload_url:
        raise RuntimeError(
            "Upload creation response did not contain "
            "recording ID and upload URL: "
            + json.dumps(create_response)[:1000]
        )

    if not str(upload_url).startswith("https://"):
        raise RuntimeError("Upload URL is not HTTPS.")

    # Upload the file directly to the presigned URL.
    with open(path, "rb") as file:
        upload_request = urllib.request.Request(
            url=upload_url,
            data=file.read(),
            headers={
                "Content-Type": "video/mp4",
            },
            method="PUT"
        )

    try:
        with urllib.request.urlopen(
            upload_request,
            timeout=1800
        ) as response:

            if response.status not in (200, 201, 204):
                raise RuntimeError(
                    "Object storage returned HTTP "
                    + str(response.status)
                )

    except urllib.error.HTTPError as exc:
        body = exc.read().decode(
            "utf-8",
            errors="replace"
        )

        raise RuntimeError(
            "File upload failed: "
            + str(exc.code)
            + " "
            + body[:500]
        )

    logger.info(
        "File uploaded. Recording ID: %s",
        recording_id
    )

    # Tell Worker to verify the uploaded object.
    query = urlencode({
        "id": recording_id
    })

    complete_response = api_request(
        "POST",
        "/api/recordings/complete?" + query,
        {
            "sha256": sha256,
        }
    )

    logger.info(
        "Upload completion response: %s",
        json.dumps(
            complete_response,
            ensure_ascii=False
        )[:1000]
    )

    if isinstance(complete_response, dict):
        if complete_response.get("success") is False:
            raise RuntimeError(
                "Worker did not confirm recording completion."
            )

    logger.info(
        "Segment uploaded and completion request submitted: %s",
        filename
    )

    return {
        "recording_id": recording_id,
        "file_size_bytes": file_size,
        "sha256": sha256,
        "filename": filename,
    }


# ---------------------------------------------------------
# FFmpeg
# ---------------------------------------------------------

def check_ffmpeg():
    try:
        result = subprocess.run(
            [FFMPEG_PATH, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15
        )

        if result.returncode != 0:
            raise RuntimeError("FFmpeg check failed.")

    except FileNotFoundError:
        raise RuntimeError(
            "FFmpeg was not found. Install FFmpeg "
            "and configure FFMPEG_PATH."
        )


def start_ffmpeg(source_url, output_pattern):
    command = [
        FFMPEG_PATH,
        "-hide_banner",
        "-nostdin",
        "-y",
        "-loglevel",
        "warning",

        "-rw_timeout",
        "15000000",

        "-i",
        source_url,

        "-map",
        "0:v?",
        "-map",
        "0:a?",

        "-c",
        "copy",

        "-f",
        "segment",
        "-segment_time",
        str(SEGMENT_SECONDS),
        "-reset_timestamps",
        "1",
        "-segment_format",
        "mp4",

        str(output_pattern),
    ]

    logger.info("Starting FFmpeg capture.")

    log_path = LOG_DIR / "ffmpeg_record_once.log"

    log_file = open(
        log_path,
        "a",
        encoding="utf-8"
    )

    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT
    )

    return process, log_file


# ---------------------------------------------------------
# Segment discovery
# ---------------------------------------------------------

def get_segments(output_folder):
    return sorted(
        output_folder.glob("segment_*.mp4"),
        key=lambda item: item.name
    )


def upload_finished_segments(
    output_folder,
    account_id,
    process_finished,
    uploaded
):
    segments = get_segments(output_folder)

    if not process_finished and segments:
        # FFmpeg may still be writing the newest segment.
        # Keep it until a later segment is created or FFmpeg exits.
        segments = segments[:-1]

    results = []

    for path in segments:
        if path.name in uploaded:
            continue

        logger.info(
            "Uploading finalized segment: %s",
            path.name
        )

        result = upload_segment(
            path,
            account_id
        )

        uploaded.add(path.name)
        results.append(result)

    return results


# ---------------------------------------------------------
# Main capture operation
# ---------------------------------------------------------

def run_capture(job):
    validated = validate_job(job)

    account_id = validated["account_id"]
    platform = validated["platform"]
    claim_token = validated["claim_token"]
    source = validated["source"]

    check_ffmpeg()

    job_folder = (
        OUTPUT_DIR
        / platform.lower()
        / str(account_id)
        / datetime.now(timezone.utc).strftime(
            "%Y%m%d_%H%M%S"
        )
    )

    job_folder.mkdir(
        parents=True,
        exist_ok=True
    )

    output_pattern = (
        job_folder / "segment_%03d.mp4"
    )

    logger.info(
        "Starting capture for account %s on %s",
        account_id,
        platform
    )

    logger.info(
        "Local capture folder: %s",
        job_folder
    )

    process = None
    log_file = None
    uploaded = set()
    last_renewal = time.time()
    capture_error = None

    try:
        renew_claim(
            account_id,
            claim_token
        )

        process, log_file = start_ffmpeg(
            source["url"],
            output_pattern
        )

        while True:
            if STOP_REQUESTED:
                logger.warning(
                    "Stopping FFmpeg gracefully."
                )

                process.terminate()
                break

            return_code = process.poll()

            process_finished = return_code is not None

            upload_finished_segments(
                job_folder,
                account_id,
                process_finished,
                uploaded
            )

            if process_finished:
                if return_code != 0:
                    raise RuntimeError(
                        "FFmpeg exited with code "
                        + str(return_code)
                    )

                logger.info("FFmpeg completed.")
                break

            if time.time() - last_renewal >= CLAIM_RENEW_INTERVAL:
                renew_claim(
                    account_id,
                    claim_token
                )

                last_renewal = time.time()

            time.sleep(POLL_INTERVAL)

        # Upload every remaining segment after FFmpeg has closed its files.
        upload_finished_segments(
            job_folder,
            account_id,
            True,
            uploaded
        )

    except Exception as exc:
        capture_error = exc

        logger.exception(
            "Capture operation failed."
        )

        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=30)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass

        # Attempt to upload closed segments, but never delete
        # local files merely because an upload attempt failed.
        try:
            upload_finished_segments(
                job_folder,
                account_id,
                True,
                uploaded
            )
        except Exception:
            logger.exception(
                "One or more remaining segments could not be uploaded."
            )

    finally:
        if log_file:
            try:
                log_file.close()
            except Exception:
                pass

        release_claim(
            account_id,
            claim_token
        )

    if capture_error:
        raise capture_error

    logger.info(
        "Capture task finished for account %s.",
        account_id
    )

    return {
        "account_id": account_id,
        "platform": platform,
        "uploaded_segments": len(uploaded),
        "local_folder": str(job_folder),
        "finished_at": utc_now(),
    }


# ---------------------------------------------------------
# Entry point
# ---------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="GHOST RECORDER single capture worker"
    )

    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read the capture job JSON from stdin."
    )

    args = parser.parse_args()

    if not args.stdin:
        parser.error(
            "Use --stdin to receive a capture job."
        )

    try:
        job = read_job()

        result = run_capture(job)

        print(
            json.dumps(
                {
                    "success": True,
                    "result": result,
                },
                ensure_ascii=False
            )
        )

        return 0

    except Exception as exc:
        logger.exception("Capture task failed.")

        print(
            json.dumps(
                {
                    "success": False,
                    "error": str(exc),
                },
                ensure_ascii=False
            )
        )

        return 1


if __name__ == "__main__":
    sys.exit(main())
