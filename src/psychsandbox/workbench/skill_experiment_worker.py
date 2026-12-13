"""One isolated API-only experiment job, never a normal workbench worker."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from dotenv import load_dotenv

from .skill_experiment import ExperimentStore, JobRequest, execute_job, simulate_arm


async def execute_arm(store, args):
    from ..config import default_config
    from ..model_client import create_gateway, model_diagnostic_scope

    doc = store.read(args.experiment)
    job = next(j for j in doc["jobs"] if j["id"] == args.job)
    request = JobRequest.model_validate(job["request"])
    if job["status"] != "running" or request.kind != "simulation":
        raise ValueError("Expected a running simulation experiment")
    directory = store.directory(args.experiment) / job["id"]
    diagnostics = directory / "diagnostics" / args.arm
    with model_diagnostic_scope(diagnostics):
        return await simulate_arm(
            doc, request, create_gateway(diagnostic_dir=diagnostics),
            default_config(args.project), directory,
            lambda text: store.progress(args.experiment, args.job, text), args.arm,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--experiment", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--arm", choices=("baseline", "experimental"))
    args = parser.parse_args()
    load_dotenv(args.project / ".env")
    store = ExperimentStore(args.base)
    if args.arm:
        # Reserve stdout for the projection. Backend logs go to the parent log.
        with redirect_stdout(sys.stderr):
            result = asyncio.run(execute_arm(store, args))
        sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    else:
        asyncio.run(execute_job(store, args.experiment, args.job, args.project))


if __name__ == "__main__":
    main()
