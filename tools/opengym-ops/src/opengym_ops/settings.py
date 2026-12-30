from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Longer than openGym may need for its first healthy answer; cluster-utils' own default of 300 s is not.
START_LIMIT_SECONDS = 420
# The first thing `cluster-utils deploy` does. As its own step, a refusal comes while openGym still runs.
CHECK_SOURCE = (
    "from pathlib import Path; from cluster_utils.commands.deploy_source_binding import verify_source_binding; "
    "verify_source_binding(Path('stacks/apps/opengym.yml'))"
)
RC_IMAGE = "rustfs/rc:v0.1.40@sha256:2efea3a709947d58b6d501aa62272dad09970de8225664875e7b3f733d558f43"


class Settings(BaseSettings):
    """Where the deployment lives. A drill overrides the stack name and the variables file."""

    model_config = SettingsConfigDict(env_prefix="OPENGYM_OPS_")

    root: Path = Path(".")
    stack: str = "apps-opengym"
    stack_file: Path = Path("stacks/apps/opengym.yml")
    env_file: Path = Path(".env")
    rustfs_service: str = "main-rustfs_rustfs"
    shared_network: str = "traefik"
    min_free_addresses: int = 10
    rc_image: str = RC_IMAGE
    job_timeout_seconds: int = 600
    require_image_digest: bool = True
    check_command: list[str] = ["uv", "run", "--frozen", "python", "-c", CHECK_SOURCE]
    deploy_command: list[str] = [
        *("uv", "run", "--frozen", "cluster-utils", "deploy", "stack", "apps-opengym"),
        *("--timeout", str(START_LIMIT_SECONDS)),
    ]
