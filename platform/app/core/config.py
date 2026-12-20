"""Platform settings: one typed object, read from environment variables (prefix ARGUS_)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ARGUS_", extra="ignore")

    # paths inside the platform container (bind-mounted by docker-compose)
    outputs_dir: Path = Path("/workspace/outputs")
    configs_dir: Path = Path("/workspace/configs")
    data_dir: Path = Path("/workspace/data")
    docs_dir: Path = Path("/workspace/client_docs")
    diagrams_dir: Path = Path("/workspace/diagrams")

    # neighbouring services (compose service names)
    scoring_url: str = "http://scoring:8080"
    mlflow_url: str = "http://mlflow:5000"
    mlflow_public_url: str = "http://localhost:5000"   # what the browser opens / embeds
    explainer_url: str = "http://explainer:8000"
    scoring_token: str = ""                         # ARGUS_SCORING_TOKEN (.env): required, shown as missing on Settings
    scoring_admin_token: str = ""                   # ARGUS_SCORING_ADMIN_TOKEN (.env): required
    stream_url: str = "http://stream:8003"          # stream service: local compose, or the AWS load balancer URL
    stream_control_key: str = "local-control-key"   # X-Control-Key for traffic start / stop (stays server-side)

    # training jobs (launched as sibling containers through the Docker socket)
    training_image: str = "argus-training:latest"
    job_container_prefix: str = "argus-job-"
    job_shm_size: str = "8g"
    job_poll_seconds: float = 2.0
    gpu_service_names: tuple[str, ...] = ("scoring", "explainer", "vllm-scorer")  # compose services that hold the GPU
    passthrough_env: tuple[str, ...] = ("HF_TOKEN",)   # the dataset is a mounted folder: no data credentials

    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    # the repository the platform administers (docker-compose mounts it): .env for the Settings page, the operations
    # catalogue (deploy/ops_actions.json) for the Operations page. The operations agent on the host runs the actions.
    repo_dir: Path = Path("/workspace/repo")
    agent_stale_s: float = 15.0                       # no heartbeat for this long: the agent is offline
    github_api: str = "https://api.github.com"        # AWS page: deploy / destroy run the repository's workflows

    # where the console runs: local (docker compose on a PC / VM: jobs through Docker, .env editable) or aws (the
    # admin console on ECS behind the ALB + Cognito: training starts through the retrain Lambda on Hyperstack, run
    # reports are synced read-only from the S3 model bucket, settings live in Terraform / Secrets Manager)
    deployment: str = "local"
    auth: str = "none"                                # none | alb-cognito (core/auth.py)
    aws_region: str = Field(default="ap-south-1", validation_alias=AliasChoices("ARGUS_AWS_REGION", "AWS_REGION"))
    alb_arn: str = ""                                 # the signer the ALB puts in x-amzn-oidc-data
    cognito_user_pool_id: str = ""
    cognito_client_id: str = ""
    cognito_domain: str = ""                          # <prefix>.auth.<region>.amazoncognito.com (sign-out)
    public_url: str = ""                              # https://<console domain> (sign-out returns here)
    retrain_function: str = ""                        # the retrain Lambda (start / status / stop a training VM)
    dataset_function: str = ""                        # the dataset Lambda (S3 -> RDS argus_data: ingest / report)
    registrar_function: str = ""                      # the registrar Lambda (a hand-over -> models/<run>/ + MLflow)
    # platform state outside the outputs folder (AWS: its own writable volume; the run reports are read-only there)
    state_dir: Path | None = Field(default=None, validation_alias=AliasChoices("ARGUS_PLATFORM_STATE_DIR",
                                                                               "ARGUS_STATE_DIR"))
    active_run_param: str = ""                        # SSM parameter: the run the GPU host serves (survives restarts)
    gpu_instance_id: str = ""                         # the GPU host (SSM SendCommand: install a newly activated run)
    model_bucket: str = ""                            # S3 bucket of registered bundles (models/<run>/)

    @property
    def platform_dir(self) -> Path:
        """Platform-owned state (job registry) lives next to the runs, outside any run folder."""
        return self.state_dir or self.outputs_dir / "_platform"

    @property
    def env_path(self) -> Path:
        return self.repo_dir / ".env"

    @property
    def ops_dir(self) -> Path:
        """Shared with deploy/agent.py: requests, logs, the agent's heartbeat (training/outputs/_platform/ops)."""
        return self.platform_dir / "ops"


@lru_cache
def get_settings() -> Settings:
    return Settings()
