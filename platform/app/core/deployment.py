"""Where this platform runs, as a route guard: the local UI (docker compose) or the AWS console (ECS behind Cognito).

Some features only make sense next to the repository and the operations agent: training profiles (YAML files in the
checkout), settings (.env), operations (commands on the host) and the AWS deployment page (GitHub Actions driven from
the operator's machine). The AWS console hides them in its navigation, and their routers depend on `local_only`, so
on AWS every request to them is refused as well: hiding a page is not a permission (NFR-08).
"""
from __future__ import annotations

from fastapi import Depends

from .container import Container, get_container
from .errors import Conflict

AWS_REFUSAL = ("not available on the AWS console: profiles, settings, operations and the AWS deployment are changed on "
               "the local UI or the command line (training profiles are YAML files in the repository: change them "
               "there and push; deployment settings are Terraform variables, README.md section 14a)")


def local_only(c: Container = Depends(get_container)) -> None:
    """Router dependency: refuses the request unless the platform runs locally (ARGUS_DEPLOYMENT=local)."""
    if c.settings.deployment != "local":
        raise Conflict(AWS_REFUSAL)
