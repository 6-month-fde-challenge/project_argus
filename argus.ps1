<#
  Project ARGUS - one wrapper around the docker commands in README.md. Every action is a plain
  `docker compose ...` call (printed before it runs), so nothing here is required: copy the command instead.

    .\argus.ps1 build                  build all images (training first: scoring and mlflow build on it)
    .\argus.ps1 up                     UI :3000, platform API :8090, MLflow :5000
    .\argus.ps1 serve [run]            + Redis, vLLM scorer, Fraud Model API :8080 and vLLM explainer :8000 for a run
    .\argus.ps1 unserve                stop scoring, vLLM scorer and explainer (frees the GPU for training)
    .\argus.ps1 apply <service>...     recreate services after a settings change (.env), like the UI's Settings page
    .\argus.ps1 agent [start|stop|status]  the operations agent: lets the UI's Operations / Settings pages act on this PC
    .\argus.ps1 sync                   prepare the dataset (argus_sample_data -> training/data; later: only changes)
    .\argus.ps1 train <profile> [run]  a pipeline run from the CLI (smoke = the test profile, prod_a100, or yours)
    .\argus.ps1 report <run>...        report.md per run + outputs/comparison.md for the runs given
    .\argus.ps1 scenarios              CRD / LLD scenarios with expected outcomes against the running scoring API
    .\argus.ps1 loadtest [rps] [sec]   end-to-end API latency at a fixed rate (OBJ-10) -> outputs/<run>/api/
    .\argus.ps1 stream [stop]          Floci (Kinesis, web console :4567/_floci/ui) + stream scorer :8003 (UI: Live stream); needs serve
    .\argus.ps1 prefetch <profile>     download every model a profile uses (checks gated access first)
    .\argus.ps1 hyperstack <command>   train on Hyperstack (API-created VM): pipeline | create | status | push | setup |
                                       check | train | logs | upload | download | handover | ssh | delete
    .\argus.ps1 aws <command>          AWS: check | up | plan | apply | deploy | serve <run> | retrain | user | status | down | audit ...
    .\argus.ps1 aws-local [up [--keep] [--no-ui]|training|verify|dataset [--force]|destroy|down]  rehearse the AWS stack on Floci (training: a console-started run, after up --keep), then destroy it; with Floci's web console :4566/_floci/ui (deploy/README.md)
    .\argus.ps1 logs [service]         follow logs (platform, frontend, mlflow, scoring, explainer, stream, or a job id)
    .\argus.ps1 status                 containers, images and the latest platform jobs
    .\argus.ps1 check [--full]         health check: GPU, Docker, .env keys, data, images, runs, services (deploy/check.py)
    .\argus.ps1 test                   every suite in containers, AWS on a throwaway Floci; leaves nothing behind
    .\argus.ps1 clean                  remove everything local AWS testing left, the cached emulator images too
    .\argus.ps1 down                   stop everything (outputs, data and models stay on disk)
  GPU VM (Hyperstack) and AWS deployment: deploy/README.md.
#>
param(
  [Parameter(Position = 0)] [string] $Action = "help",
  [Parameter(Position = 1)] [string] $Arg1,
  [Parameter(Position = 2)] [string] $Arg2,
  [Parameter(ValueFromRemainingArguments = $true)] [string[]] $Rest   # e.g. aws down --all -y
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Run([string] $cmd) {
  Write-Host "> $cmd" -ForegroundColor Cyan
  # a program's exit code decides, not its stderr: Windows PowerShell turns every stderr line (a warning) into an error
  # when the output is redirected (`.\argus.ps1 test *> log`), which "Stop" would turn into an abort mid-command
  $ErrorActionPreference = "Continue"
  Invoke-Expression $cmd
  # Docker Desktop on Windows can hold a recreated container's old host port for a few seconds ("ports are not
  # available"): starting containers again is safe (compose only starts what is not running), so retry that briefly.
  for ($try = 1; $LASTEXITCODE -ne 0 -and $cmd -match "docker compose .*\bup\b" -and $try -le 3; $try++) {
    Write-Host "  start failed (often a host port Docker has not released yet): retry $try of 3 in 5 s" -ForegroundColor Yellow
    Start-Sleep -Seconds 5
    Invoke-Expression $cmd
  }
  if ($LASTEXITCODE -ne 0) { throw "failed ($LASTEXITCODE): $cmd" }
}

# The stream Floci's web console: Floci removes it when it stops; this removes it should Floci have been killed instead.
function Remove-StreamConsole {
  $ids = docker ps -aq --filter "name=argus-stream-floci-ui"
  if ($ids) { Run ("docker rm -f -v " + ($ids -join " ")) }
}

# An optional step (the explainer): shown like Run, never aborts; -> whether it succeeded. Same stderr rule as Run.
function Invoke-Optional([string] $cmd) {
  Write-Host "> $cmd" -ForegroundColor Cyan
  $ErrorActionPreference = "Continue"
  Invoke-Expression $cmd
  $ok = $LASTEXITCODE -eq 0
  $global:LASTEXITCODE = 0
  return $ok
}

# A clean-up step whose output and failure do not matter (stopping a service that may not run).
function Invoke-Quiet([string] $cmd) {
  $ErrorActionPreference = "Continue"
  Invoke-Expression "$cmd 2>&1" | Out-Null
  $global:LASTEXITCODE = 0
}

# The output lines of a query (docker ps ...), stderr dropped; never aborts.
function Get-Output([string] $cmd) {
  $ErrorActionPreference = "Continue"
  $out = @(Invoke-Expression "$cmd 2>`$null")
  $global:LASTEXITCODE = 0
  return $out
}

# Set KEY=VALUE in .env (replace the last line for KEY, or append). UTF-8 without BOM: Windows PowerShell's default
# encodings (UTF-16 / BOM) break docker compose's .env parsing.
function Set-EnvValue([string] $name, [string] $value) {
  $path = Join-Path $PSScriptRoot ".env"
  $lines = if (Test-Path $path) { @([IO.File]::ReadAllLines($path)) } else { @() }
  $idx = -1
  for ($i = 0; $i -lt $lines.Count; $i++) { if ($lines[$i] -match "^\s*$name\s*=") { $idx = $i } }
  if ($idx -ge 0) { $lines[$idx] = "$name=$value" } else { $lines += "$name=$value" }
  [IO.File]::WriteAllText($path, (($lines -join "`n") + "`n"), (New-Object Text.UTF8Encoding($false)))
}

# A setting from the environment, else from .env, else the default (the same order docker compose uses).
function Setting([string] $name, [string] $default) {
  $value = [Environment]::GetEnvironmentVariable($name)
  if (-not $value -and (Test-Path .env)) {
    $line = Get-Content .env | Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -Last 1
    if ($line) { $value = ($line -split "=", 2)[1].Trim().Trim('"').Trim("'") }
  }
  if ($value) { $value } else { $default }
}
$UiPort = Setting "ARGUS_UI_PORT" "3000"; $ApiPort = Setting "ARGUS_API_PORT" "8090"
$MlflowPort = Setting "ARGUS_MLFLOW_PORT" "5000"; $ScoringPort = Setting "ARGUS_SCORING_PORT" "8080"
$StreamPort = Setting "ARGUS_STREAM_PORT" "8003"; $FlociPort = Setting "ARGUS_FLOCI_PORT" "4567"

# The Fraud Model API tokens are required (the scoring service and the stream refuse to start without them): generate
# random ones into .env the first time, like setup_vm.sh on a VM. Never printed. Change them on the Settings page.
function Ensure-Token([string] $name) {
  if (-not (Setting $name "")) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    Set-EnvValue $name (([BitConverter]::ToString($bytes)) -replace "-", "").ToLower()
    Write-Host "generated $name in .env" -ForegroundColor Green
  }
}
if ($Action -in "up", "serve", "stream", "apply", "scenarios", "loadtest") {
  Ensure-Token "ARGUS_SCORING_TOKEN"; Ensure-Token "ARGUS_SCORING_ADMIN_TOKEN"; Ensure-Token "REDIS_PASSWORD"
}

switch ($Action) {
  "build" {
    Run "docker compose build trainer"
    Run "docker compose --profile serve build scoring"
    Run "docker compose build platform frontend"
    Run "docker compose --profile stream build stream"
  }
  "up" {
    Run "docker compose up -d"
    Write-Host "UI http://localhost:$UiPort   API http://localhost:$ApiPort/docs   MLflow http://localhost:$MlflowPort" -ForegroundColor Green
  }
  "serve" {
    $run = if ($Arg1) { $Arg1 } else { Setting "RUN_NAME" "argus_prod_a100" }
    if ($run -notmatch "^[a-z0-9][a-z0-9_-]{1,62}$" -or -not (Test-Path "training/outputs/$run")) { throw "no trained run '$run' in training/outputs" }
    # saved in .env (like serve.sh on the VM): the UI shows it, and containers restarted by Docker keep serving it
    Set-EnvValue "RUN_NAME" $run; Set-EnvValue "EXPLAINER_RUN" $run
    $env:RUN_NAME = $run; $env:EXPLAINER_RUN = $run
    # the live feature store first (the API reads it on every payment), then the FP8 scorer on vLLM when the run has one
    # (a HYBRID run scores with XGBoost inside the API: no vLLM scorer)
    Run "docker compose --profile serve up -d redis"
    if (Test-Path "training/outputs/$run/scorer_student/fp8") { Run "docker compose --profile serve up -d vllm-scorer" }
    else { Invoke-Quiet "docker compose --profile serve stop vllm-scorer" }
    if (Test-Path "training/outputs/$run/explainer_student/awq") {
      # the scorer first and on its own: payments need it; the explainer is optional (templates explain without it),
      # so a vLLM image that cannot be pulled or a model that does not fit never blocks scoring
      Run "docker compose --profile serve up -d scoring"
      if (-not (Invoke-Optional "docker compose --profile serve up -d explainer")) {
        Write-Host "the vLLM explainer did not start (image download / GPU memory?): explanations come from templates; run serve $run again to retry" -ForegroundColor Yellow
      }
    } else {
      # vLLM cannot start without the model (it would restart forever holding GPU memory): templates explain instead
      Write-Host "run '$run' has no AWQ explainer: serving the scorer only, explanations come from templates" -ForegroundColor Yellow
      Invoke-Quiet "docker compose --profile serve stop explainer"
      Run "docker compose --profile serve up -d scoring"
    }
    Write-Host "Fraud Model API http://localhost:$ScoringPort/docs (serving $run)" -ForegroundColor Green
  }
  "apply" {
    # same rules as deploy/compose/apply.sh: core services always, serving / stream services only if running now
    $svcs = @(@($Arg1, $Arg2) + $Rest | Where-Object { $_ })
    if (-not $svcs) { throw "usage: .\argus.ps1 apply <service>...  (frontend platform mlflow scoring explainer vllm-scorer redis stream floci)" }
    $running = Get-Output "docker compose --profile serve --profile stream ps --services --status running"
    $todo = @()
    foreach ($s in $svcs) {
      if ($s -in "frontend", "platform", "mlflow") { $todo += $s }
      elseif ($s -in "scoring", "explainer", "vllm-scorer", "redis", "stream", "floci") {
        if ($running -contains $s) { $todo += $s } else { Write-Host "$s is not running: it reads the new settings when it next starts" -ForegroundColor Yellow }
      } else { throw "unknown service '$s'" }
    }
    $others = @($todo | Where-Object { $_ -ne "platform" })
    if ($others) { Run ("docker compose --profile serve --profile stream up -d --no-deps " + ($others -join " ")) }
    if ($todo -contains "platform") { Run "docker compose up -d --no-deps platform" }   # last: the UI talks to it
    if (-not $todo) { Write-Host "nothing running needs a restart" -ForegroundColor Green }
  }
  "agent" {
    # the operations agent (deploy/agent.py): runs what the UI's Operations / Settings pages ask for on this PC
    switch ($Arg1) {
      "start" {
        Start-Process python -ArgumentList "deploy/agent.py" -WorkingDirectory $PSScriptRoot -WindowStyle Minimized
        Write-Host "agent started in a minimized window (stop: .\argus.ps1 agent stop)" -ForegroundColor Green
      }
      "stop" {
        $beat = "training/outputs/_platform/ops/agent.json"
        if (Test-Path $beat) { $agentPid = (Get-Content $beat -Raw | ConvertFrom-Json).pid; Stop-Process -Id $agentPid -Force -ErrorAction SilentlyContinue; Write-Host "agent stopped (pid $agentPid)" }
        else { Write-Host "no agent heartbeat found" }
      }
      "status" { python deploy/agent.py --status }
      default { Run "python deploy/agent.py" }   # foreground: Ctrl+C stops it
    }
  }
  "unserve" { Run "docker compose --profile serve stop scoring explainer vllm-scorer" }   # redis keeps the live features
  "sync" {
    # the dataset: argus_sample_data (this repository) -> training/data (no network; later: only changes)
    Run "docker compose run --rm --no-deps trainer python -m argus_ft.dataset"
  }
  "train" {
    if (-not $Arg1) { throw "usage: .\argus.ps1 train <profile> [run_name]" }
    $set = if ($Arg2) { " --set run_name=$Arg2" } else { "" }
    Run "docker compose run --rm trainer python -m argus_ft.pipeline --config configs/$Arg1.yaml --no-sync$set"
  }
  "report" {
    $runs = @(@($Arg1, $Arg2) + $Rest | Where-Object { $_ })
    if (-not $runs) { throw "usage: .\argus.ps1 report <run> [<run>...]   (folders in training/outputs)" }
    foreach ($r in $runs) { if ($r -notmatch "^[a-z0-9][a-z0-9_-]{1,62}$") { throw "not a run name: '$r'" } }
    Run ("docker compose run --rm --no-deps trainer python -m argus_ft.compare " + ($runs -join " "))
  }
  "scenarios" {
    # runs inside the scoring container (internal port 8080 whatever ARGUS_SCORING_PORT is) with the API's own profile;
    # every scenario has an expected outcome and the command fails when any differs
    $config = Setting "SCORING_CONFIG" "configs/prod_a100.yaml"
    Run "docker compose --profile serve exec -T scoring python -m argus_api.scenarios --config $config --url http://localhost:8080"
  }
  "loadtest" {
    $rps = if ($Arg1) { $Arg1 } else { "5" }; $sec = if ($Arg2) { $Arg2 } else { "60" }
    $config = Setting "SCORING_CONFIG" "configs/prod_a100.yaml"
    Run "docker compose --profile serve exec -T scoring python -m argus_api.loadtest --config $config --url http://localhost:8080 --rps $rps --duration $sec"
  }
  "stream" {
    if ($Arg1 -eq "stop") { Run "docker compose --profile stream stop stream floci"; Remove-StreamConsole }
    else {
      Run "docker compose --profile stream up -d floci stream"
      Write-Host "Live stream: UI http://localhost:$UiPort/stream   API http://localhost:$StreamPort/live/docs" -ForegroundColor Green
      Write-Host "Floci web console (Kinesis streams, SNS, CloudWatch): http://127.0.0.1:$FlociPort/_floci/ui" -ForegroundColor Green
    }
  }
  "prefetch" {
    if (-not $Arg1) { throw "usage: .\argus.ps1 prefetch <profile>" }
    Run "docker compose run --rm --no-deps trainer python -m argus_ft.prefetch --config configs/$Arg1.yaml"
  }
  { $_ -in "hyperstack", "hs" } {
    if (-not $Arg1) { throw "usage: .\argus.ps1 hyperstack pipeline --profile prod|smoke (python deploy/hyperstack/hs.py --help)" }
    Run ("python deploy/hyperstack/hs.py " + ((@($Arg1, $Arg2) + $Rest | Where-Object { $_ }) -join " "))
  }
  "aws" {
    if (-not $Arg1) { throw "usage: .\argus.ps1 aws check|up|bootstrap|plan|apply|deploy|images|code|dataset|secrets|handover-env|serve|register|retrain|user|status|down|audit (python deploy/ops.py --help)" }
    Run ("python deploy/ops.py " + ((@($Arg1, $Arg2) + $Rest | Where-Object { $_ }) -join " "))
  }
  "aws-local" {
    $cmd = if ($Arg1) { $Arg1 } else { "up" }
    Run ("python deploy/local/rehearse.py " + ((@($cmd, $Arg2) + $Rest | Where-Object { $_ }) -join " "))
  }
  "logs" {
    if (-not $Arg1) { Run "docker compose logs -f --tail 200" }
    elseif ($Arg1 -match "^[0-9a-f]{10}$") { Run "docker logs -f argus-job-$Arg1" }
    else { Run "docker compose --profile serve --profile stream logs -f --tail 200 $Arg1" }
  }
  "check" { Run ("python deploy/check.py " + $(if ($Arg1) { $Arg1 } else { "" })) }
  "status" {
    Run "docker compose --profile serve --profile stream ps -a"
    # training jobs: read the labels from JSON (a quoted Go template does not survive Windows argument quoting)
    Write-Host "> docker ps -a --filter label=argus.job" -ForegroundColor Cyan
    Get-Output 'docker ps -a --filter label=argus.job --format "{{json .}}"' | ForEach-Object { $_ | ConvertFrom-Json } |
      Select-Object Names, Status, @{ n = "Run"; e = { ($_.Labels -split "," | Where-Object { $_ -like "argus.run=*" }) -replace "^argus.run=", "" } } |
      Format-Table -AutoSize
    Run "docker images --filter reference='argus-*' --format 'table {{.Repository}}\t{{.Size}}'"
  }
  "test" {
    $index = if ($env:PIP_INDEX_URL) { $env:PIP_INDEX_URL } else { "https://pypi.org/simple" }
    # every AWS call is tested against a throwaway Floci (CLAUDE.md); removed again, with what it started, even on failure
    $aws = "--network argus-test -e ARGUS_FLOCI_URL=http://argus-test-floci:4566"
    Run "python deploy/local/test_floci.py up"
    try {
      Run "docker build -q --build-arg WITH_TESTS=true --build-arg PIP_INDEX_URL=$index -t argus-platform:test ./platform"
      # /deploy: the operations catalogue; /training/argus_ft: the run-status rule the platform keeps an identical copy of
      Run "docker run --rm $aws -v `"${PWD}/deploy:/deploy:ro`" -v `"${PWD}/training/argus_ft:/training/argus_ft:ro`" argus-platform:test python -m pytest -q -p no:cacheprovider"
      # plain docker run (compose run would leave its project network behind); the code read-only, no .env
      $code = ("argus_ft", "argus_features", "configs", "tests", "pytest.ini" | ForEach-Object { "-v `"${PWD}/training/${_}:/workspace/${_}:ro`"" }) -join " "
      $code += " -v `"${PWD}/argus_sample_data:/workspace/argus_sample_data:ro`""   # the dataset (argus_ft.dataset tests)
      Run "docker run --rm -e CUDA_VISIBLE_DEVICES= -e PYTHONDONTWRITEBYTECODE=1 $code argus-training:latest sh -c `"pip install -q pytest==9.2.0 && python -m pytest -q -p no:cacheprovider tests`""
      # the checkout's scoring code over the image's copy, so the tests never run stale code
      Run "docker run --rm $aws -v `"${PWD}/scoring_api/argus_api:/workspace/argus_api:ro`" -v `"${PWD}/scoring_api/tests:/workspace/tests:ro`" -v `"${PWD}/training/argus_ft:/workspace/argus_ft:ro`" -v `"${PWD}/training/argus_features:/workspace/argus_features:ro`" -e CUDA_VISIBLE_DEVICES= -e PYTHONDONTWRITEBYTECODE=1 argus-scoring:latest sh -c `"pip install -q pytest==9.2.0 && python -m pytest -q -p no:cacheprovider tests`""
      Run "docker build -q --build-arg WITH_TESTS=true --build-arg PIP_INDEX_URL=$index -t argus-stream:test ./stream"
      Run "docker run --rm $aws argus-stream:test python -m pytest -q"
      # the whole checkout, read-only, as CI runs it: the deploy tests also read training/, stream/ and docker-compose.yml
      Run "docker run --rm $aws -e PYTHONDONTWRITEBYTECODE=1 -v `"${PWD}:/repo:ro`" -w /repo python:3.12.16-slim-bookworm sh -c `"pip install -q -r deploy/tests/requirements.txt && python -m pytest -q -p no:cacheprovider deploy/tests`""
      Run "docker build --target test ./frontend"
    }
    finally { Run "python deploy/local/test_floci.py down --test-images" }
  }
  "clean" { Run "python deploy/local/test_floci.py clean" }
  "down" { Run "docker compose --profile serve --profile stream --profile job down"; Remove-StreamConsole }
  default {   # the whole command list at the top of this file
    $lines = @(Get-Content $PSCommandPath)
    $end = (0..($lines.Count - 1) | Where-Object { $lines[$_] -match '^#>' } | Select-Object -First 1)
    $lines[4..($end - 1)]
  }
}
