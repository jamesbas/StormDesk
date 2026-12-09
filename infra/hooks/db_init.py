"""azd postdeploy: run the ``db-init`` Container Apps Job and wait for it to finish.

SQL has no public endpoint (MCAPSGov SFI-NS2.2.1), so the bootstrap (contained user for the app
identity, db/migrations, db/seed; see db_bootstrap.py) runs inside the Container Apps VNet as the
SQL Entra admin identity. This hook, running on the deployer's machine with the Azure CLI sign-in:

1. points the job at the image ``azd deploy`` just rolled out to the ``api`` app,
2. starts one execution, and
3. polls it to completion, failing ``azd deploy`` (exit 1) with log pointers if it does not succeed.

Idempotent: each run applies only new migrations and changed seeds.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from typing import Final

PLACEHOLDER_IMAGE_PREFIX: Final = "mcr.microsoft.com/"
SUCCEEDED: Final = "Succeeded"
FAILED_STATES: Final = frozenset({"Failed", "Degraded", "Stopped"})
POLL_INTERVAL_S: Final = 10
MAX_POLL_FAILURES: Final = 6
TIMEOUT_S: Final = 20 * 60


class DbInitError(RuntimeError):
    pass


def az(args: Sequence[str]) -> str:
    executable = shutil.which("az")
    if executable is None:
        raise DbInitError(
            "Azure CLI (az) not found on PATH; it is needed to start the db-init job."
        )
    result = subprocess.run(  # noqa: S603 (fixed executable, argument list, no shell)
        [executable, *args, "--only-show-errors"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise DbInitError(f"az {' '.join(args[:3])} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def check_image(image: str) -> str:
    if not image or image.startswith(PLACEHOLDER_IMAGE_PREFIX):
        raise DbInitError(
            f"api is still running the placeholder image ({image or 'none'}); "
            "run `azd deploy` so the application image exists before db-init."
        )
    return image


def is_terminal(status: str) -> bool:
    return status == SUCCEEDED or status in FAILED_STATES


def logs_hint(job: str, resource_group: str, execution: str) -> str:
    return (
        "Inspect the logs in Log Analytics (ingestion lags a few minutes):\n"
        f"  ContainerAppConsoleLogs | where ContainerGroupName startswith '{execution}'\n"
        "or, with the containerapp CLI extension installed:\n"
        f"  az containerapp job logs show -n {job} -g {resource_group} "
        f"--execution {execution} --container {job}"
    )


def run(env: Mapping[str, str]) -> None:
    resource_group = env.get("AZURE_RESOURCE_GROUP")
    if not resource_group:
        raise DbInitError("AZURE_RESOURCE_GROUP is not set (run via azd, or `azd env get-values`).")
    job = env.get("DB_INIT_JOB_NAME") or "db-init"
    scope = ["-g", resource_group]
    if env.get("AZURE_SUBSCRIPTION_ID"):
        scope += ["--subscription", env["AZURE_SUBSCRIPTION_ID"]]

    image = check_image(
        az(
            ["containerapp", "show", "-n", "api", *scope, "--query",
             "properties.template.containers[0].image", "-o", "tsv"]
        )
    )  # fmt: skip
    print(f"[db-init] image {image}")
    az(["containerapp", "job", "update", "-n", job, *scope, "--image", image, "-o", "none"])
    started = json.loads(az(["containerapp", "job", "start", "-n", job, *scope, "-o", "json"]))
    execution = str(started.get("name") or "")
    if not execution:
        raise DbInitError(f"could not read the execution name from: {started}")
    print(f"[db-init] started execution {execution}")

    deadline = time.monotonic() + TIMEOUT_S
    status = "Unknown"
    failures = 0
    while time.monotonic() < deadline:
        try:
            status = az(
                ["containerapp", "job", "execution", "show", "-n", job, *scope,
                 "--job-execution-name", execution, "--query", "properties.status", "-o", "tsv"]
            )  # fmt: skip
            failures = 0
        except DbInitError as error:
            # A flaky local connection to ARM must not fail the deploy while the job still runs.
            failures += 1
            if failures > MAX_POLL_FAILURES:
                raise
            print(f"[db-init] status poll failed ({failures}/{MAX_POLL_FAILURES}): {error}")
        if is_terminal(status):
            break
        time.sleep(POLL_INTERVAL_S)

    if status != SUCCEEDED:
        raise DbInitError(
            f"db-init execution {execution} ended as {status}.\n"
            + logs_hint(job, resource_group, execution)
        )
    print(f"[db-init] {execution} succeeded: database user, migrations and seed are current.")


def main() -> int:
    try:
        run(os.environ)
    except DbInitError as error:
        print(f"[db-init] ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
