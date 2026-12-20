# The local rehearsal (deploy/local/rehearse.py): the same stack applied to Floci, an AWS emulator in a container,
# with a local state file inside a Docker volume. Never used against AWS.
# rehearse.py adds what depends on this machine: image_tag, and the scoring timeout of the locally served test model.

environment = "local"

allowed_cidrs        = ["127.0.0.1/32"]
protect_data         = false
gpu_host_enabled     = false                 # no GPU host on the emulator: the stream calls the local Fraud Model API
scoring_url_override = "http://scoring:8080" # the compose service `scoring` (.\argus.ps1 serve <run>)
enable_login         = false                 # the emulator has no Cognito hosted login page
waf_enabled          = false                 # the emulator has no WAF
