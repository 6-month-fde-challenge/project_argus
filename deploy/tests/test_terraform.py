"""deploy/terraform as a production stack: thin root of modules, one values file per environment, the S3 state for
both stacks, the plan -> review -> apply path of CI, and a least-privilege deploy role. Reads files only (the
Terraform itself is validated by `terraform validate` and Checkov in CI, and applied to Floci by the rehearsal)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
ROOT, TF = DEPLOY.parent, DEPLOY / "terraform"
sys.path.insert(0, str(DEPLOY))
import ops  # noqa: E402


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def modules() -> list[Path]:
    return sorted(p for p in (TF / "modules").iterdir() if p.is_dir())


def declared(path: Path) -> set[str]:
    return set(re.findall(r'^variable "(\w+)"', read(path), re.M))


def assigned(tfvars: Path) -> dict[str, str]:
    return {m[0]: m[1] for m in re.findall(r"^(\w+)\s*=\s*(.+?)\s*(?:#.*)?$", read(tfvars), re.M)}


def test_every_module_has_the_standard_files_and_the_root_only_composes_them():
    root = read(TF / "main.tf")
    for m in modules():
        for f in ("main.tf", "variables.tf", "outputs.tf"):
            assert (m / f).exists(), f"{m.name}/{f}"
        assert re.search(rf'source\s+= "\./modules/{m.name}"', root), f"module {m.name} is not used"
    assert not re.search(r'^resource "', root, re.M), "the root composes modules; resources belong in a module"
    assert not list(TF.glob("lambda")) and not list(TF.glob("templates")), "files of a module live in the module"


def test_every_variable_a_module_is_given_is_declared_by_it():
    root = read(TF / "main.tf")
    for block in re.findall(r'module "(\w+)" \{(.*?)\n\}', root, re.S):
        name, body = block
        source = re.search(r'source\s+= "\./modules/(\w+)"', body).group(1)
        given = set(re.findall(r"^  (\w+)\s+=", body, re.M)) - {"source", "depends_on", "providers", "count"}
        missing = given - declared(TF / "modules" / source / "variables.tf")
        assert not missing, f"module.{name} is given undeclared {sorted(missing)}"


@pytest.mark.parametrize("env", ["prod", "local"])
def test_an_environment_file_sets_only_declared_variables_and_names_its_environment(env):
    values = assigned(TF / "environments" / f"{env}.tfvars")
    assert set(values) <= declared(TF / "variables.tf"), set(values) - declared(TF / "variables.tf")
    assert values["environment"] == f'"{env}"'


def test_the_environments_differ_where_they_must():
    prod, local = (assigned(TF / "environments" / f"{e}.tfvars") for e in ("prod", "local"))
    assert local["gpu_host_enabled"] == "false" and local["waf_enabled"] == "false" and local["enable_login"] == "false"
    assert prod["enable_login"] == "true" and prod["waf_enabled"] == "true"
    assert "allowed_cidrs" not in prod                 # production's allow-list comes from the operator (ops.py)
    assert not re.search(r"(password|secret|token)\s*=", read(TF / "environments" / "prod.tfvars"), re.I)


def test_both_stacks_keep_their_state_in_s3_never_in_the_repository():
    assert 'backend "s3" {}' in read(TF / "versions.tf") and 'backend "s3" {}' in read(TF / "bootstrap" / "main.tf")
    ignored = read(ROOT / ".gitignore")
    for line in ("*.tfstate", "deploy/terraform/tfplan", "deploy/terraform/bootstrap/backend_override.tf"):
        assert line in ignored.splitlines(), line


def test_the_deploy_role_is_scoped_and_trusts_only_the_two_ci_environments():
    boot = read(TF / "bootstrap" / "main.tf")
    assert "PowerUserAccess" not in boot and "AdministratorAccess" not in boot
    assert '"aws:RequestedRegion" = var.region' in boot
    assert '[for e in ["production-plan", "production"]' in boot
    assert set(ops.CI_ENVIRONMENTS) == {"production-plan", "production"} and ops.CI_ENVIRONMENTS["production"]


def test_ci_applies_only_the_plan_a_reviewer_approved():
    wf = read(ROOT / ".github" / "workflows" / "deploy.yml")
    plan, apply = wf[wf.index("\n  plan:"):wf.index("\n  apply:")], wf[wf.index("\n  apply:"):]
    assert "environment: production-plan" in plan and "ops.py plan" in plan and "upload-artifact" in plan
    assert "checkov" in plan and "terraform_plan" in plan
    assert "needs: plan" in apply and "environment: production #" in apply
    assert "download-artifact" in apply and "ops.py apply --plan" in apply and "ops.py deploy" not in wf
    ci = read(ROOT / ".github" / "workflows" / "ci.yml")
    assert "bridgecrew/checkov:3.4.15" in ci and "bootstrap init -backend=false" in ci


def test_every_checkov_exception_gives_its_reason():
    for p in TF.rglob("*.tf"):
        if ".terraform" in p.parts:
            continue
        for line in read(p).splitlines():
            if "checkov:skip=" in line:
                assert re.search(r"checkov:skip=CKV2?_AWS_\d+:\S.{10,}", line), f"{p.relative_to(ROOT)}: {line.strip()}"


def test_production_data_can_be_protected_and_down_respects_it():
    variables = read(TF / "variables.tf")
    assert re.search(r'variable "protect_data" \{[^}]*default\s*=\s*false', variables, re.S)
    for module, marker in (("database", "deletion_protection"), ("storage", "force_destroy"), ("edge", "deletion_protection")):
        assert "protect_data" in read(TF / "modules" / module / "main.tf") and marker in read(TF / "modules" / module / "main.tf")
    assert 'output "protect_data"' in read(TF / "outputs.tf")
    assert 'out.get("protect_data")' in read(DEPLOY / "ops.py")


# ------------------------------------------------------------------ ops.py: values, plan, images, bootstrap state
@pytest.fixture
def prod(monkeypatch):
    import argparse
    for k in [k for k in __import__("os").environ if k.upper().startswith("TF_VAR_") or k == "TF_VARS"]:
        monkeypatch.delenv(k)
    for k in ("TF_VAR_region", "TF_VAR_project", "TF_VAR_environment", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.setenv(k, "x")                     # Ctx sets them; restored after the test
    monkeypatch.setenv("TF_STATE_BUCKET", "argus-tfstate-test")   # no account lookup
    return ops.Ctx(argparse.Namespace(region="ap-south-1", project="argus", environment="prod", github_repo="o/r"))


def test_values_come_from_the_environment_file_and_this_machine_overrides_one(prod, monkeypatch):
    monkeypatch.setenv("TF_VAR_gpu_host_enabled", "false")
    monkeypatch.setenv("TF_VAR_allowed_cidrs", '["203.0.113.7/32"]')
    args = ops.tf_vars(prod, "t1")
    # a -var after the file wins over it; a TF_VAR_* environment variable alone would lose to the file
    assert args[0] == "-var-file=environments/prod.tfvars"
    assert {"-var=gpu_host_enabled=false", "-var=image_tag=t1", '-var=allowed_cidrs=["203.0.113.7/32"]',
            "-var=environment=prod", "-var=region=ap-south-1"} <= set(args[1:])
    prod.env = "staging"
    with pytest.raises(SystemExit, match="copy environments/prod.tfvars"):
        ops.tf_vars(prod)


def test_plan_counts_read_the_saved_plan():
    plan = {"resource_changes": [{"change": {"actions": a}} for a in
                                 (["create"], ["create"], ["update"], ["delete", "create"], ["delete"], ["no-op"])]}
    assert ops.plan_counts(plan) == {"add": 2, "change": 1, "replace": 1, "destroy": 1}


def test_images_are_pushed_once_per_tag_and_never_as_latest(prod, monkeypatch):
    """The registries are immutable: pushing a tag again would fail, `latest` would be refused on the second push."""
    monkeypatch.setattr(type(prod), "registry", property(lambda self: "123.dkr.ecr.ap-south-1.amazonaws.com"))
    calls = []
    monkeypatch.setattr(ops, "run", lambda cmd, **k: calls.append([str(c) for c in cmd]) or "pw")
    monkeypatch.setattr(ops, "image_exists", lambda c, name, tag: name == "stream")
    ops.build_push(prod, "t1")
    flat = [" ".join(c) for c in calls]
    assert not any(":latest" in c for c in flat)
    assert not any("argus-prod/stream:" in c for c in flat)                         # already there: kept
    pushed = [c[-1] for c in calls if c[:2] == ["docker", "push"]]
    assert pushed == [f"123.dkr.ecr.ap-south-1.amazonaws.com/argus-prod/{n}:t1" for n in ("platform", "frontend", "mlflow")]
    assert sum(c[:3] == ["docker", "image", "rm"] for c in calls) == 3             # no local copy left behind
    calls.clear()
    monkeypatch.setattr(ops, "image_exists", lambda c, name, tag: True)
    ops.build_push(prod, "t1")
    assert calls == []                                                              # nothing to do: not even a login


def test_the_bootstrap_state_moves_into_its_bucket_and_back_out_for_down(prod, monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "BOOT", tmp_path)
    monkeypatch.setattr(ops, "BOOT_LOCAL", tmp_path / "backend_override.tf")
    calls = []

    def run(cmd, capture=False, **k):
        calls.append([str(c) for c in cmd])
        return "aws_s3_bucket.state\naws_iam_role.github[0]" if capture else ""
    monkeypatch.setattr(ops, "run", run)
    (tmp_path / "terraform.tfstate").write_text("{}")
    ops.boot_backend(prod, remote=False)                                            # first run: no bucket yet
    assert 'backend "local"' in (tmp_path / "backend_override.tf").read_text()
    assert "-migrate-state" in calls[-1] and not any("-backend-config" in c for c in calls[-1])
    ops.boot_backend(prod, remote=True)                                             # the bucket exists now
    init = next(c for c in calls if "init" in c and any("-backend-config" in x for x in c))
    assert "-backend-config=key=argus/bootstrap/terraform.tfstate" in init and "-force-copy" in init
    assert "-backend-config=bucket=argus-tfstate-test" in init
    assert not (tmp_path / "backend_override.tf").exists() and not (tmp_path / "terraform.tfstate").exists()


def test_apply_refuses_without_a_saved_plan_before_touching_anything(prod, monkeypatch, tmp_path):
    monkeypatch.setattr(ops, "preflight", lambda **k: None)
    monkeypatch.setattr(ops, "tf_init", lambda c: pytest.fail("Terraform was started"))
    with pytest.raises(SystemExit, match="no saved plan"):
        ops.apply(prod, tmp_path / "tfplan")


def test_deploy_is_plan_then_apply_of_that_plan(prod, monkeypatch):
    order = []
    monkeypatch.setattr(ops, "plan", lambda c, tag, *a: order.append(("plan", tag)))
    monkeypatch.setattr(ops, "apply", lambda c, *a, wait=True: order.append(("apply", wait)) or {})
    ops.deploy(prod, "t1", wait=False)
    assert order == [("plan", "t1"), ("apply", False)]


def test_apply_puts_code_and_dataset_in_s3_only_after_terraform_applied_the_plan():
    src = read(DEPLOY / "ops.py")
    body = src[src.index("def apply("):src.index("def deploy(")]
    assert body.index('"apply", "-input=false", plan_file') < body.index("upload_code(") < body.index("seed_dataset(") \
        < body.index("load_database(")
    assert "plan_tag(plan_file)" in body                    # the code tarball is the version the plan deploys


def test_the_command_line_has_plan_and_apply(prod, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(ops, "plan", lambda c, tag, out: seen.setdefault("plan", (tag, out)))
    monkeypatch.setattr(ops, "apply", lambda c, f, wait=True: seen.setdefault("apply", (f, wait)))
    monkeypatch.setattr(ops, "git_tag", lambda: "t9")
    ops.main(["plan", "--out", str(tmp_path / "p")])
    ops.main(["apply", "--plan", str(tmp_path / "p"), "--no-wait"])
    assert seen["plan"] == ("t9", (tmp_path / "p").resolve()) and seen["apply"] == ((tmp_path / "p").resolve(), False)



def test_the_gpu_host_ships_its_audit_log_and_may_only_add_to_it():
    """FR-API-03 / NFR-11: the audit log (feature vectors, logits, ALLOW explanations) reaches the audit bucket from
    every refresh (boot and every 5 min, also before any model is served); the host may only write new chunks."""
    gpu = read(TF / "modules" / "gpu_host" / "main.tf")
    refresh = read(TF / "modules" / "gpu_host" / "templates" / "gpu_refresh.sh.tftpl")
    assert '{ Effect = "Allow", Action = ["s3:PutObject"], Resource = "${var.audit_bucket.arn}/scoring-audit/*" }' in gpu
    assert "audit_bucket.arn}/*" not in gpu and "s3:DeleteObject" not in gpu
    assert "audit_bucket = var.audit_bucket.name" in gpu
    assert 'audit_bucket       = module.storage.buckets["audit"]' in read(TF / "main.tf")
    assert "python -m argus_api.audit_archive" in refresh and "--network none" in refresh
    assert refresh.count("\n  archive_audit\n") == 1 and refresh.endswith("metric\narchive_audit\n")


def test_the_console_role_has_no_permission_it_does_not_use():
    """The platform never reads CloudWatch (alarms and metrics are seen in CloudWatch itself and the weekly report)."""
    services = read(TF / "modules" / "services" / "main.tf")
    assert "cloudwatch:GetMetricData" not in services and "cloudwatch:DescribeAlarms" not in services


def test_the_mlflow_task_names_a_database_driver_its_image_installs():
    """Bug: the ECS command gave MLflow a bare postgresql:// URI and the image left SQLAlchemy unpinned. A fresh build
    took SQLAlchemy 2.1, whose default for postgresql:// is psycopg 3, but the image has psycopg2: MLflow never
    started (No module named 'psycopg'). The URI names its driver; the image installs it and pins SQLAlchemy."""
    services = (TF / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    uri = re.search(r'--backend-store-uri \\"(postgresql[^:]*)://', services)
    assert uri and uri.group(1) == "postgresql+psycopg2", "the MLflow URI must name its driver"
    image = (DEPLOY / "images" / "mlflow" / "Dockerfile").read_text(encoding="utf-8")
    reqs = (DEPLOY / "images" / "mlflow" / "requirements.txt").read_text(encoding="utf-8")
    assert re.search(r"\bpsycopg2-binary==\d", reqs) and re.search(r"\bsqlalchemy==\d+\.\d+\.\d+", reqs)
    assert re.search(r"^FROM python:\d+\.\d+\.\d+-", image, re.M), "the base image is pinned to a patch release"


def test_the_mlflow_task_takes_the_database_port_from_the_instance():
    """Bug: the MLflow command assumed :5432; the database module outputs the instance's port and the Lambdas use it
    (DB_PORT). An instance on another port (an emulator's RDS proxy) left MLflow with connection refused."""
    services = (TF / "modules" / "services" / "main.tf").read_text(encoding="utf-8")
    assert ":5432" not in services and "@$DB_HOST:$DB_PORT/" in services
    assert '{ name = "DB_PORT", value = tostring(var.db_port) }' in services
    assert re.search(r"db_port\s*=\s*module\.database\.port", (TF / "main.tf").read_text(encoding="utf-8"))


IMAGES_WITH_CONSTRAINTS = ("platform", "stream", "training", "scoring_api", "deploy/images/mlflow")


def _pins(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"([A-Za-z0-9_.\-]+)(\[[^\]]*\])?==([^\s;#]+)", line.split("#")[0].strip())
        if m:
            out[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(3)
    return out


@pytest.mark.parametrize("image", IMAGES_WITH_CONSTRAINTS)
def test_every_image_installs_its_frozen_tested_package_set(image):
    """Bug class: requirements.txt pins only what we import, so a fresh build (ECR, the GPU host, every Hyperstack VM)
    could take a newer transitive dependency than the one tested (SQLAlchemy 2.1 broke MLflow that way). Each image
    installs under PIP_CONSTRAINT = its constraints.txt, frozen from the tested build; requirements.txt agrees with it
    (a version bump without a new freeze fails here, not in a build)."""
    d = ROOT / image
    dockerfile = (d / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^COPY .*constraints\.txt", dockerfile, re.M) and "ENV PIP_CONSTRAINT=" in dockerfile
    frozen = _pins(d / "constraints.txt")
    assert len(frozen) > len(_pins(d / "requirements.txt")), "constraints.txt holds the whole set, not only our pins"
    for name, version in _pins(d / "requirements.txt").items():
        assert frozen.get(name, "").split("+")[0] == version, f"{image}: {name}=={version}, frozen {frozen.get(name)}"


def test_the_load_balancer_can_reach_the_cognito_login_endpoints():
    """Bug: the ALB group's only egress was the VPC; with authenticate-cognito the load balancer itself calls the user
    pool's token and userinfo endpoints on the internet, so sign-in ended in HTTP 500 on real AWS (Floci does not
    enforce security groups)."""
    net = (TF / "modules" / "network" / "main.tf").read_text(encoding="utf-8")
    assert re.search(r'description = "HTTPS to the Cognito login endpoints"\s+from_port\s+= 443\s+to_port\s+= 443\s+'
                     r'protocol\s+= "tcp"\s+cidr_blocks = \["0\.0\.0\.0/0"\]', net)


def test_the_subnets_never_land_in_an_opted_in_local_zone():
    """An opted-in Local Zone (ap-south-1-ccu-1a) sorts before ap-south-1a: only the region's own zones are taken."""
    net = (TF / "modules" / "network" / "main.tf").read_text(encoding="utf-8")
    block = net[net.index('data "aws_availability_zones" "available"'):]
    block = block[:block.index("\n}\n")]
    assert 'name   = "opt-in-status"' in block and '"opt-in-not-required"' in block


@pytest.mark.parametrize("image", ("scoring_api", "training", "platform", "stream", "deploy/images/mlflow"))
def test_images_build_without_buildkit_only_syntax(image):
    """The GPU host builds the training and scoring images with plain `docker build`, which may be the classic builder:
    no RUN --mount (BuildKit only; the scoring image had a pip cache mount that would fail the build there)."""
    assert "--mount=" not in (ROOT / image / "Dockerfile").read_text(encoding="utf-8")
