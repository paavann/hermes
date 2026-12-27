#!/usr/bin/env python3
"""Sync local production env files to AWS Secrets Manager and GitHub Secrets."""

from __future__ import annotations

import argparse
import enum
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("push_envs")

DEFAULT_AWS_REGION = "ap-southeast-2"
DEFAULT_ECS_FAMILY = "hermes-worker"
DEFAULT_ECS_CONTAINER = "hermes-worker"

ROOT_ENV_PATH = Path(".env.production")
API_ENV_PATH = Path("apps/hermes-api/.env.production")
WORKER_ENV_PATH = Path("apps/hermes-worker/.env.production")
UI_ENV_PATH = Path("apps/hermes/.env.production")

AWS_API_SECRET_ID = "prod/hermes/api"
AWS_WORKER_SECRET_ID = "prod/hermes/worker"

SENSITIVE_KEY_RE = re.compile(
    r"(PASSWORD|SECRET|TOKEN|_API$|_API_|_KEY$|_KEY_|^CHECKPOINT_DB_URL$)"
)

ECS_TASK_DEF_KEYS = (
    "family",
    "taskRoleArn",
    "executionRoleArn",
    "networkMode",
    "containerDefinitions",
    "volumes",
    "placementConstraints",
    "requiresCompatibilities",
    "cpu",
    "memory",
    "pidMode",
    "ipcMode",
    "proxyConfiguration",
    "inferenceAccelerators",
    "ephemeralStorage",
    "runtimePlatform",
    "enableFaultInjection",
)


class Target(str, enum.Enum):
    """Supported environment sync targets."""

    ALL = "all"
    AWS = "aws"
    GITHUB = "github"
    API = "api"
    WORKER = "worker"
    UI = "ui"


@dataclass(frozen=True)
class EnvEntry:
    """Single parsed dotenv entry keeping raw and unquoted values."""

    raw_value: str
    value: str


def configure_logging() -> None:
    """Configure concise stdout logging."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s | %(message)s",
    )


def is_sensitive_key(key: str) -> bool:
    """Return True when an env var name should live in AWS Secrets Manager."""
    return bool(SENSITIVE_KEY_RE.search(key.upper()))


def parse_dotenv(path: Path) -> dict[str, EnvEntry]:
    """Parse key=value lines from a dotenv file, preserving override order."""
    if not path.is_file():
        raise FileNotFoundError(f"required env file not found: {path}")

    entries: dict[str, EnvEntry] = {}
    content = path.read_text(encoding="utf-8-sig")
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        raw_val = raw_val.strip()
        if not key:
            continue
        val = raw_val
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        entries[key] = EnvEntry(raw_value=raw_val, value=val)
    return entries


def merge_env_files(paths: Sequence[Path]) -> dict[str, EnvEntry]:
    """Merge dotenv files left-to-right so later files override earlier ones."""
    merged: dict[str, EnvEntry] = {}
    for path in paths:
        merged.update(parse_dotenv(path))
    return merged


def run_command(args: Sequence[str], stdin_text: str | None = None) -> str:
    """Run an external CLI command and raise a readable error on failure."""
    res = subprocess.run(
        list(args),
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        raise RuntimeError(f"command {' '.join(args)} failed: {err}")
    return res.stdout


def sync_aws_secret(
    secret_id: str,
    env_files: Sequence[Path],
    region: str,
    dry_run: bool,
) -> tuple[str, list[str]]:
    """Update existing keys and add new sensitive keys in AWS Secrets Manager."""
    merged = merge_env_files(env_files)
    raw_resp = run_command(
        [
            "aws",
            "secretsmanager",
            "get-secret-value",
            "--region",
            region,
            "--secret-id",
            secret_id,
            "--output",
            "json",
        ]
    )
    secret_resp = json.loads(raw_resp)
    if not isinstance(secret_resp, dict) or not isinstance(
        secret_resp.get("SecretString"), str
    ):
        raise TypeError(f"unexpected response from get-secret-value for {secret_id}")

    secret_arn = str(secret_resp.get("ARN", ""))
    parsed = json.loads(secret_resp["SecretString"])
    if not isinstance(parsed, dict):
        raise TypeError(f"aws secret {secret_id} did not contain a json object")

    secret_data: dict[str, str] = {
        str(k): "" if v is None else str(v) for k, v in parsed.items()
    }
    added: list[str] = []
    updated: list[str] = []

    for key, entry in sorted(merged.items()):
        if entry.value == "":
            continue
        if key in secret_data:
            if secret_data[key] != entry.value:
                secret_data[key] = entry.value
                updated.append(key)
        elif is_sensitive_key(key):
            secret_data[key] = entry.value
            added.append(key)

    all_keys = sorted(secret_data.keys())
    if not added and not updated:
        logger.info("aws secret %s is already up to date.", secret_id)
        return secret_arn, all_keys

    if dry_run:
        logger.info(
            "dry-run: would sync aws secret %s (added=%s, updated=%s).",
            secret_id,
            added,
            updated,
        )
        return secret_arn, all_keys

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tmp:
        json.dump(secret_data, tmp)
        tmp_path = Path(tmp.name)

    try:
        run_command(
            [
                "aws",
                "secretsmanager",
                "put-secret-value",
                "--region",
                region,
                "--secret-id",
                secret_id,
                "--secret-string",
                f"file://{tmp_path}",
            ]
        )
    finally:
        if tmp_path.exists():
            os.remove(tmp_path)

    logger.info(
        "synced aws secret %s (added=%s, updated=%s).", secret_id, added, updated
    )
    return secret_arn, all_keys


def sync_ecs_worker_secrets(
    secret_arn: str,
    secret_keys: Sequence[str],
    region: str,
    dry_run: bool,
    family: str = DEFAULT_ECS_FAMILY,
    target_container: str = DEFAULT_ECS_CONTAINER,
) -> None:
    """Ensure all prod/hermes/worker keys are mapped into the ECS task definition."""
    if not secret_arn or not secret_keys:
        return

    try:
        raw_td = run_command(
            [
                "aws",
                "ecs",
                "describe-task-definition",
                "--region",
                region,
                "--task-definition",
                family,
                "--query",
                "taskDefinition",
                "--output",
                "json",
            ]
        )
    except RuntimeError as exc:
        logger.warning(
            "skipping ecs task definition secret check for %s: %s", family, exc
        )
        return

    task_def = json.loads(raw_td)
    if not isinstance(task_def, dict):
        return
    containers = task_def.get("containerDefinitions") or []
    if not isinstance(containers, list):
        return

    container = next(
        (
            c
            for c in containers
            if isinstance(c, dict) and c.get("name") == target_container
        ),
        None,
    )
    if container is None and len(containers) == 1 and isinstance(containers[0], dict):
        container = containers[0]
    if container is None:
        logger.warning("ecs container %s not found in %s.", target_container, family)
        return

    raw_secrets = container.get("secrets")
    secrets_list: list[dict[str, str]] = (
        [dict(item) for item in raw_secrets if isinstance(item, dict)]
        if isinstance(raw_secrets, list)
        else []
    )
    existing_names = {
        str(item["name"]) for item in secrets_list if item.get("name") is not None
    }
    missing = [key for key in secret_keys if key not in existing_names]
    if not missing:
        return

    if dry_run:
        logger.info(
            "dry-run: would map new ecs secrets %s on task definition %s.",
            missing,
            family,
        )
        return

    for key in missing:
        secrets_list.append({"name": key, "valueFrom": f"{secret_arn}:{key}::"})
    container["secrets"] = sorted(secrets_list, key=lambda item: item.get("name", ""))

    # ECS rejects variables present in both environment and secrets.
    raw_env = container.get("environment")
    if isinstance(raw_env, list):
        missing_set = set(missing)
        container["environment"] = [
            item
            for item in raw_env
            if isinstance(item, dict) and item.get("name") not in missing_set
        ]

    payload = {
        key: task_def[key]
        for key in ECS_TASK_DEF_KEYS
        if key in task_def and task_def[key] is not None
    }
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as tmp:
        json.dump(payload, tmp, indent=2)
        tmp_path = Path(tmp.name)

    try:
        run_command(
            [
                "aws",
                "ecs",
                "register-task-definition",
                "--region",
                region,
                "--cli-input-json",
                f"file://{tmp_path}",
            ]
        )
    finally:
        if tmp_path.exists():
            os.remove(tmp_path)

    logger.info("mapped new ecs secrets %s on task definition %s.", missing, family)


def format_non_sensitive_dotenv(
    entries: dict[str, EnvEntry],
    skip_empty: bool = False,
) -> tuple[str, list[str]]:
    """Serialize non-sensitive dotenv entries to text and return included keys."""
    lines: list[str] = []
    keys: list[str] = []
    for key, entry in entries.items():
        if is_sensitive_key(key):
            continue
        if skip_empty and entry.value == "":
            continue
        lines.append(f"{key}={entry.raw_value}")
        keys.append(key)
    payload = ("\n".join(lines) + "\n") if lines else ""
    return payload, keys


def push_github_individual_secrets(
    env_files: Sequence[Path],
    dry_run: bool,
) -> None:
    """Add or update non-sensitive vars from env files as individual GitHub secrets."""
    merged = merge_env_files(env_files)
    payload, keys = format_non_sensitive_dotenv(merged, skip_empty=True)
    if not keys:
        logger.info("no non-empty non-sensitive github secrets found.")
        return

    if dry_run:
        logger.info("dry-run: would upsert individual github secrets %s.", keys)
        return

    run_command(["gh", "secret", "set", "-f", "-"], stdin_text=payload)
    logger.info("upserted %d individual github secrets: %s.", len(keys), keys)


def push_github_env_bundle(
    secret_name: str,
    env_files: Sequence[Path],
    strip_sensitive: bool,
    dry_run: bool,
) -> None:
    """Add or update a single multi-line GitHub Actions secret from env files."""
    if not strip_sensitive:
        if len(env_files) != 1:
            raise ValueError("verbatim secret upload expects exactly one env file")
        env_path = env_files[0]
        if not env_path.is_file():
            raise FileNotFoundError(f"required env file not found: {env_path}")
        payload = env_path.read_text(encoding="utf-8-sig")
        keys = list(parse_dotenv(env_path).keys())
    else:
        merged = merge_env_files(env_files)
        payload, keys = format_non_sensitive_dotenv(merged, skip_empty=False)

    if not payload.strip():
        logger.warning("skipping empty github secret %s.", secret_name)
        return

    if dry_run:
        logger.info(
            "dry-run: would upsert github secret %s with keys %s.", secret_name, keys
        )
        return

    run_command(["gh", "secret", "set", secret_name], stdin_text=payload)
    logger.info("upserted github secret %s (%d keys).", secret_name, len(keys))


def trigger_workflows(target: Target, dry_run: bool) -> None:
    """Trigger GitHub Actions deployment workflows matching the synced target."""
    workflow_map: dict[Target, tuple[str, ...]] = {
        Target.ALL: ("cd-api.yml", "cd-worker.yml", "cd-frontend.yml"),
        Target.AWS: ("cd-api.yml",),
        Target.GITHUB: ("cd-api.yml", "cd-worker.yml", "cd-frontend.yml"),
        Target.API: ("cd-api.yml",),
        Target.WORKER: ("cd-worker.yml",),
        Target.UI: ("cd-frontend.yml",),
    }
    for workflow in workflow_map[target]:
        if dry_run:
            logger.info("dry-run: would trigger workflow %s.", workflow)
            continue
        run_command(["gh", "workflow", "run", workflow])
        logger.info("triggered workflow %s.", workflow)


def execute_sync(
    target: Target,
    region: str,
    deploy: bool,
    dry_run: bool,
    repo_root: Path = Path("."),
) -> None:
    """Execute env sync and optional workflow triggers for the chosen target."""
    root_env = repo_root / ROOT_ENV_PATH
    api_env = repo_root / API_ENV_PATH
    worker_env = repo_root / WORKER_ENV_PATH
    ui_env = repo_root / UI_ENV_PATH

    if target in (Target.ALL, Target.AWS, Target.API):
        sync_aws_secret(AWS_API_SECRET_ID, (root_env, api_env), region, dry_run)
    if target in (Target.ALL, Target.AWS, Target.WORKER):
        worker_arn, worker_keys = sync_aws_secret(
            AWS_WORKER_SECRET_ID, (root_env, worker_env), region, dry_run
        )
        sync_ecs_worker_secrets(worker_arn, worker_keys, region, dry_run)

    individual_files: dict[Target, tuple[Path, ...]] = {
        Target.ALL: (root_env, api_env, worker_env),
        Target.GITHUB: (root_env, api_env, worker_env),
        Target.API: (root_env, api_env),
        Target.WORKER: (root_env, worker_env),
    }
    if target in individual_files:
        push_github_individual_secrets(individual_files[target], dry_run)

    if target in (Target.ALL, Target.GITHUB, Target.API):
        push_github_env_bundle(
            "HERMES_API_PROD_ENV",
            (root_env, api_env),
            strip_sensitive=True,
            dry_run=dry_run,
        )
    if target in (Target.ALL, Target.GITHUB, Target.WORKER):
        push_github_env_bundle(
            "HERMES_WORKER_PROD_ENV",
            (root_env, worker_env),
            strip_sensitive=True,
            dry_run=dry_run,
        )
    if target in (Target.ALL, Target.GITHUB, Target.UI):
        push_github_env_bundle(
            "HERMES_PROD_ENV",
            (ui_env,),
            strip_sensitive=False,
            dry_run=dry_run,
        )

    if deploy:
        trigger_workflows(target, dry_run)


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Push production env files to AWS Secrets Manager and GitHub Secrets."
    )
    parser.add_argument(
        "--target",
        choices=[t.value for t in Target],
        default=Target.ALL.value,
        help="Which target(s) to sync (default: all).",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_AWS_REGION,
        help=f"AWS region for Secrets Manager (default: {DEFAULT_AWS_REGION}).",
    )
    parser.add_argument(
        "--deploy",
        action="store_true",
        help="Trigger matching GitHub Actions deployment workflow(s) after syncing.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show which secret keys would update without writing changes.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    configure_logging()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        execute_sync(
            target=Target(args.target),
            region=args.region,
            deploy=args.deploy,
            dry_run=args.dry_run,
        )
    except (
        FileNotFoundError,
        RuntimeError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
