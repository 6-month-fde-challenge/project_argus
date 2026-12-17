"""The AWS GPU host's serving state (Plan D flow F6): which run it serves, and the command that installs it.

The host reads the SSM parameter ARGUS_ACTIVE_RUN_PARAM every 5 minutes (gpu_refresh.sh "models"): when it names
another run, the host syncs that bundle from S3 and restarts scoring with it (vLLM serves its FP8 scorer). SendCommand
runs the same refresh now instead of within 5 minutes. Locally (docker compose) none of this applies.
"""
from __future__ import annotations

from ..core.config import Settings
from ..core.errors import UpstreamError

REFRESH = "/opt/argus/bin/refresh.sh models"


def enabled(s: Settings) -> bool:
    return s.deployment == "aws" and bool(s.active_run_param)


def set_active_run(s: Settings, run: str, refresh_now: bool) -> dict:
    """Record `run` as the host's run; with refresh_now, ask the host to install it straight away."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
    try:
        boto3.client("ssm", region_name=s.aws_region).put_parameter(
            Name=s.active_run_param, Value=run, Type="String", Overwrite=True)
        command = None
        if refresh_now and s.gpu_instance_id:
            command = boto3.client("ssm", region_name=s.aws_region).send_command(
                InstanceIds=[s.gpu_instance_id], DocumentName="AWS-RunShellScript",
                Parameters={"commands": [REFRESH]}, Comment=f"ARGUS: serve {run}"[:100])["Command"]["CommandId"]
    except (BotoCoreError, ClientError) as e:
        raise UpstreamError(f"could not record the GPU host's run in SSM: {e}") from e
    return {"parameter": s.active_run_param, "run": run, "refresh_command": command}
