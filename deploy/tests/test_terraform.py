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


def block_of(text: str, header: str) -> str:
    """The body of the first `<header> {` block (to its closing brace at the same indentation)."""
    m = re.search(rf"^(\s*){re.escape(header)} \{{(.*?)\n\1\}}", text, re.S | re.M)
    assert m, header
    return m.group(2)


def test_the_gpu_hosts_zone_is_a_setting_not_the_first_subnet():
    """A first apply in ap-south-1 waited 10 minutes on the GPU host and failed: g6.xlarge had no capacity in the
    first zone (InsufficientInstanceCapacity) while the second had some, and the host was pinned to subnet [0].
    Now both zones by default; gpu_zone_index still pins one."""
    gpu = block_of(read(TF / "main.tf"), 'module "gpu_host"')
    assert re.search(r"subnet_ids\s+= var\.gpu_zone_index == null \? module\.network\.app_subnet_ids : "
                     r"\[module\.network\.app_subnet_ids\[var\.gpu_zone_index\]\]", gpu), gpu
    block = block_of(read(TF / "variables.tf"), 'variable "gpu_zone_index"')
    assert "default     = null" in block and "contains([0, 1], var.gpu_zone_index)" in block
    network = read(TF / "modules" / "network" / "main.tf")
    assert "slice(data.aws_availability_zones.available.names, 0, 2)" in network, "two zones: index 0 or 1"
    assert "gpu_zone_index" not in ops.SECRET_TF_VARS | ops.STACK_TF_VARS, "TF_VAR_gpu_zone_index reaches the apply"


def test_the_gpu_host_is_the_first_listed_type_in_stock_in_any_zone():
    """The same morning g6.xlarge, then g5.xlarge and g6e.xlarge sold out in turn in ap-south-1a and 1b while a single
    aws_instance retried one type in one zone for an hour. The host is now an instant EC2 Fleet over every (type,
    subnet) pair in order of preference: AWS launches the first it has, in one call."""
    gpu = read(TF / "modules" / "gpu_host" / "main.tf")
    assert 'resource "aws_instance"' not in gpu, "one fixed type in one fixed subnet"
    fleet = block_of(gpu, 'resource "aws_ec2_fleet" "gpu"')
    assert 'type                = "instant"' in fleet and "terminate_instances = true" in fleet
    assert 'allocation_strategy = "prioritized"' in fleet
    # AWS refuses the provider's minimum target capacity unless the fleet is single-type (one host is one type)
    assert "single_instance_type = true" in fleet and "min_target_capacity  = 1" in fleet
    assert "for_each = local.placements" in fleet and "priority      = override.value.priority" in fleet
    # types first, then subnets; priorities start at 1 (the provider drops a priority of 0)
    assert "setproduct(var.instance_types, var.subnet_ids)" in gpu and "priority = i + 1" in gpu
    # no instance = a clear failure (the provider itself would store an empty fleet), which ops.py up retries
    assert "postcondition" in fleet and "NO_GPU_CAPACITY" in fleet
    assert "replace_triggered_by = [terraform_data.gpu_spec[0]]" in fleet
    spec = block_of(gpu, 'resource "terraform_data" "gpu_spec"')
    assert "aws_launch_template.gpu[0].latest_version" in spec and "local.placements" in spec
    template = block_of(gpu, 'resource "aws_launch_template" "gpu"')
    for kept in ('http_tokens                 = "required"', "http_put_response_hop_limit = 2", "encrypted             = true",
                 "iam_instance_profile { name = aws_iam_instance_profile.gpu.name }", "gpu_user_data.sh.tftpl",
                 "lifecycle { ignore_changes = [image_id] }", "monitoring { enabled = true }"):
        assert kept in template, kept
    outputs = read(TF / "modules" / "gpu_host" / "outputs.tf")
    for name in ("instance_id", "instance_arn", "private_ip"):    # what services, monitoring and ops.py read
        assert re.search(rf'output "{name}" {{ value = var.enabled \? data\.aws_instance\.gpu\[0\]\.', outputs), name
    variables = read(TF / "variables.tf")
    default = block_of(variables, 'variable "gpu_instance_types"')
    assert 'default     = ["g6.xlarge", "g5.xlarge", "g6e.xlarge"]' in default
    assert 'gpu_instance_types = ["g6.xlarge", "g5.xlarge", "g6e.xlarge"]' in read(TF / "environments" / "prod.tfvars")
    root = block_of(read(TF / "main.tf"), 'module "gpu_host"')
    assert 'instance_types     = var.gpu_instance_type != "" ? [var.gpu_instance_type] : var.gpu_instance_types' in root
    assert 'default     = ""' in block_of(variables, 'variable "gpu_instance_type"'), "a pin, off by default"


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
    assert ops.CI_ENVIRONMENTS == ("production-plan", "production")
    assert '{ "production-plan" = false, "production" = var.require_review }' in boot   # only `production` reviewed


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


def test_a_launch_template_with_metadata_hop_limit_2_carries_its_checkov_exception():
    """Bug: Checkov checks the hop limit (CKV_AWS_341) on launch templates only, so moving the GPU host from an
    instance to a launch template + fleet failed CI's '0 failed checks' with no change to the setting itself."""
    for p in TF.rglob("*.tf"):
        if ".terraform" in p.parts:
            continue
        for block in re.split(r'\n(?=resource ")', read(p)):
            if block.startswith('resource "aws_launch_template"') and re.search(r"http_put_response_hop_limit\s*=\s*[2-9]", block):
                assert "checkov:skip=CKV_AWS_341:" in block, f"{p.relative_to(ROOT)}: hop limit > 1 without its reason"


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
    # Bug: deploy() first asks `terraform state show` whether an earlier run left the GPU fleet empty: unstubbed, this
    # unit test died without terraform (the test image) or read the real S3 state on an initialised machine
    monkeypatch.setattr(ops, "gpu_fleet_empty", lambda: False)
    monkeypatch.setattr(ops, "plan", lambda c, tag, *a, **k: order.append(("plan", tag)))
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


# ------------------------------------------------------------------ the GitHub side of CI/CD, owned by the bootstrap
def test_the_bootstrap_owns_every_repository_variable_and_environment_ci_uses():
    """Bug: ops.py set the CI variables with `gh` outside Terraform and `down --all` never removed them: after a full
    teardown AWS_ROLE_ARN still named the deleted role. The bootstrap stack now owns them (integrations/github)."""
    boot = read(TF / "bootstrap" / "main.tf")
    assert re.search(r'github = \{ source = "integrations/github", version = "~> \d+\.\d+" \}', boot)   # pinned
    used = set()
    for wf in ("deploy.yml", "destroy.yml"):
        used |= set(re.findall(r"vars\.([A-Z_]+)", read(ROOT / ".github" / "workflows" / wf)))
    used -= {"ALERT_EMAIL"}                       # optional, set by hand in GitHub (SETUP.md); empty means none
    assert used <= set(ops.GITHUB_VARIABLES), used - set(ops.GITHUB_VARIABLES)
    for name in ops.GITHUB_VARIABLES:
        assert re.search(rf"\b{name}\s+=", boot), f"the bootstrap does not create {name}"
    for env in ops.CI_ENVIRONMENTS:
        assert f'"{env}"' in boot
    assert 'branch_pattern = "main"' in boot
    # every GitHub object exists only with manage_github (so no call to GitHub without the operator's login)
    for kind, name in re.findall(r'^(?:resource|data) "(github_\w+)" "(\w+)" \{', boot, re.M):
        body = boot[boot.index(f'"{kind}" "{name}"'):].split("\n}\n", 1)[0]
        assert re.search(r"count\s+= local\.gh|for_each\s+= (local\.ci_\w+|github_repository_environment\.ci)", body), \
            f"{kind}.{name} is not gated on local.gh"
    assert "local.gh ? {" in boot and "local.gh ? merge(" in boot
    src = read(DEPLOY / "ops.py")
    assert '"variable", "set"' not in src and "deployment-branch-policies\", \"-f\"" not in src  # no more `gh` writes


@pytest.fixture
def boot_calls(prod, monkeypatch, tmp_path):
    """The bootstrap's commands on this machine: Terraform and the AWS CLI recorded, with GITHUB_TOKEN as each saw it."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(ops, "BOOT", tmp_path)
    monkeypatch.setattr(ops, "BOOT_LOCAL", tmp_path / "backend_override.tf")
    monkeypatch.setattr(ops, "boot_backend", lambda c, remote: None)
    monkeypatch.setattr(ops, "allowed_cidrs", lambda: ["203.0.113.7/32"])
    calls = []

    def run(cmd, capture=False, **k):
        cmd = [str(c) for c in cmd]
        calls.append((cmd, __import__("os").environ.get("GITHUB_TOKEN")))
        if "output" in cmd:
            return '{"github_variables": {"value": ["AWS_ROLE_ARN", "PROJECT"]}}'
        return "[]" if capture else ""
    monkeypatch.setattr(ops, "run", run)
    return calls


def test_the_bootstrap_hands_the_gh_login_to_terraform_for_its_run_only(prod, boot_calls, monkeypatch):
    monkeypatch.setattr(ops, "bucket_exists", lambda name: True)
    monkeypatch.setattr(ops, "boot_state", lambda: "aws_s3_bucket.state")
    monkeypatch.setattr(ops, "github_token", lambda c: "gho_test_token")
    monkeypatch.setattr(ops, "adopt_github", lambda c, args: None)
    ops.bootstrap(prod)
    apply, token = next((c, t) for c, t in boot_calls if "apply" in c)
    assert token == "gho_test_token"                                       # the provider reads GITHUB_TOKEN
    assert "-var=manage_github=true" in apply and '-var=allowed_cidrs=["203.0.113.7/32"]' in apply
    assert not any("gho_test_token" in " ".join(c) for c, _ in boot_calls)   # never on a command line (printed)
    assert "GITHUB_TOKEN" not in __import__("os").environ                    # removed after the run
    assert prod.github_synced


def test_without_the_gh_login_a_bootstrap_that_owns_github_settings_stops_before_terraform(prod, boot_calls,
                                                                                          monkeypatch):
    monkeypatch.setattr(ops, "bucket_exists", lambda name: True)
    monkeypatch.setattr(ops, "boot_state", lambda: 'github_actions_variable.ci["PROJECT"]')
    monkeypatch.setattr(ops, "github_token", lambda c: "")
    with pytest.raises(SystemExit, match="gh auth login"):
        ops.bootstrap(prod)                                    # it would otherwise plan to delete them
    assert not any("apply" in c for c, _ in boot_calls)


def test_down_all_removes_the_github_settings_with_the_bootstrap(prod, boot_calls, monkeypatch, tmp_path):
    """Bug: `down --all` left AWS_ROLE_ARN (and the other CI variables) in the repository."""
    monkeypatch.setattr(ops, "preflight", lambda **k: None)
    monkeypatch.setattr(ops, "bucket_exists", lambda name: False)            # the main stack is gone already
    monkeypatch.setattr(ops, "audit", lambda c: None)
    monkeypatch.setattr(ops, "boot_state", lambda: 'aws_iam_role.github[0]\ngithub_actions_variable.ci["AWS_ROLE_ARN"]')
    (tmp_path / "terraform.tfstate").write_text("{}")
    monkeypatch.setattr(ops, "github_token", lambda c: "")
    with pytest.raises(SystemExit, match="gh auth login"):
        ops.down(prod, all_=True, yes=True)                  # refused: Terraform could not delete them
    assert not any("destroy" in c for c, _ in boot_calls)
    monkeypatch.setattr(ops, "github_token", lambda c: "gho_test_token")
    ops.down(prod, all_=True, yes=True)
    destroy, token = next((c, t) for c, t in boot_calls if "destroy" in c)
    assert token == "gho_test_token" and "-var=manage_github=true" in destroy


def test_settings_an_older_ops_py_created_with_gh_are_imported_once(prod, monkeypatch):
    calls = []
    monkeypatch.setattr(ops, "boot_state", lambda: 'github_actions_variable.ci["AWS_REGION"]')

    def sub_run(cmd, **k):                               # `gh`: PROJECT and AWS_REGION exist, only `production` does
        ok = cmd[:3] == ["gh", "variable", "get"] and cmd[3] in ("PROJECT", "AWS_REGION") or \
            cmd[:2] == ["gh", "api"] and cmd[2].endswith("/environments/production")
        return __import__("subprocess").CompletedProcess(cmd, 0 if ok else 1, "", "")
    monkeypatch.setattr(ops.subprocess, "run", sub_run)
    monkeypatch.setattr(ops, "run", lambda cmd, capture=False, **k: calls.append([str(c) for c in cmd]) or
                        ("42" if capture else ""))
    ops.adopt_github(prod, ["-var=project=argus"])
    imports = [c[-2:] for c in calls if "import" in c]
    assert imports == [['github_actions_variable.ci["PROJECT"]', "r:PROJECT"],     # AWS_REGION: in the state already
                       ['github_repository_environment.ci["production"]', "r:production"],
                       ['github_repository_environment_deployment_policy.main_only["production"]', "r:production:42"]]
