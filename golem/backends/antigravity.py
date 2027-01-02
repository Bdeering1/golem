import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime

from golem import ledger, t3_code
from golem.backends import common

CLI_NAME = "agy"
MISSING_CLI_ERROR = (
    "Antigravity usage limits and windows need the agy CLI, which isn't on PATH. "
    "Install it from https://antigravity.google/download"
)
SHORT_WINDOW = "5h"
WINDOW_MODEL = "gemini-4-hydrogen"
USAGE_TIMEOUT_SECONDS = 60


def is_cli_missing(environment: dict[str, str]) -> bool:
    return shutil.which(CLI_NAME, path=environment.get("PATH")) is None


def usage_buckets(environment: dict[str, str]) -> dict[str, ledger.JsonObject]:
    if is_cli_missing(environment):
        raise SystemExit(f"golem: {MISSING_CLI_ERROR}")
    try:
        result = subprocess.run(
            [CLI_NAME, "usage", "--json"],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=USAGE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SystemExit(f"{common.USAGE_ERROR}: {error}") from error
    if result.returncode:
        raise SystemExit(f"{common.USAGE_ERROR}: {result.stderr.strip()}")
    try:
        output = ledger.json_object(ledger.parse_json(result.stdout)) or {}
    except ValueError as error:
        raise SystemExit(common.USAGE_ERROR) from error
    command = ledger.json_object(output.get("command")) or {}
    usage = ledger.json_object(command.get("data")) or {}
    return {
        str(bucket.get("id")): bucket
        for group in t3_code.json_objects(usage.get("groups"))
        for bucket in t3_code.json_objects(group.get("buckets"))
    }


def bucket_reset_time(bucket: ledger.JsonObject) -> datetime | None:
    reset_time = bucket.get("reset_time")
    if reset_time is None:
        return None
    try:
        return common.validated_reset_time(datetime.fromisoformat(str(reset_time)))
    except ValueError as error:
        raise SystemExit(common.USAGE_ERROR) from error


def is_used_up(bucket: ledger.JsonObject) -> bool:
    # agy can leave out a remaining fraction of zero. A window that hasn't started has no reset.
    remaining_fraction = bucket.get("remaining_fraction", 0)
    return (
        bucket.get("reset_time") is not None
        and isinstance(remaining_fraction, int | float)
        and remaining_fraction <= 0
    )


def latest_used_up_reset_time(buckets: list[ledger.JsonObject]) -> datetime | None:
    reset_times = [bucket_reset_time(bucket) for bucket in buckets if is_used_up(bucket)]
    return max((time for time in reset_times if time is not None), default=None)


@dataclass
class UsagePool:
    bucket_prefix: str
    NAME: str = "Antigravity"

    def buckets(self, environment: dict[str, str]) -> list[ledger.JsonObject]:
        buckets = [
            bucket
            for bucket_id, bucket in usage_buckets(environment).items()
            if bucket_id.startswith(f"{self.bucket_prefix}-")
        ]
        if not buckets:
            raise SystemExit(common.USAGE_ERROR)
        return buckets

    def used_up_reset_time(self, environment: dict[str, str]) -> datetime | None:
        return latest_used_up_reset_time(self.buckets(environment))

    def next_reset_time(self, environment: dict[str, str]) -> datetime | None:
        buckets = self.buckets(environment)
        if (reset_time := latest_used_up_reset_time(buckets)) is not None:
            return reset_time
        short_bucket_id = f"{self.bucket_prefix}-{SHORT_WINDOW}"
        short_bucket = next(
            (bucket for bucket in buckets if bucket.get("id") == short_bucket_id), None
        )
        return None if short_bucket is None else bucket_reset_time(short_bucket)

    def open_usage_window(self, environment: dict[str, str]) -> str | None:
        if is_cli_missing(environment):
            return MISSING_CLI_ERROR
        return common.usage_window_request_error(
            [
                CLI_NAME,
                "--model",
                WINDOW_MODEL,
                "--effort",
                "low",
                "--settings",
                '{"useG1Credits": false}',
                "-p",
                common.USAGE_WINDOW_PROMPT,
            ],
            environment,
            USAGE_TIMEOUT_SECONDS,
        )


GEMINI_POOL = UsagePool("gemini")
CLAUDE_AND_GPT_POOL = UsagePool("3p")


def model_usage_pool(model: str) -> UsagePool:
    return GEMINI_POOL if model.startswith("gemini") else CLAUDE_AND_GPT_POOL
