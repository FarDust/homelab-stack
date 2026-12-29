from contextlib import AbstractContextManager
from typing import Protocol

from opengym_ops.domain.models import ApiSpec, Job, Node, Task


class Cluster(Protocol):
    def spec(self, overrides: dict[str, str]) -> ApiSpec:
        """The API service rendered from the stack file with the variables file and `overrides`."""

    def exclusive(self) -> AbstractContextManager[None]:
        """Held for a whole move; raises OpsError at once when another one holds it."""

    def nodes(self) -> list[Node]: ...
    def tasks(self, service: str) -> list[Task]:
        """Newest first."""

    def service_exists(self, service: str) -> bool: ...
    def scale(self, service: str, replicas: int) -> None: ...
    def ensure_secret(self, name: str, file: str) -> None: ...
    def remove_secret(self, name: str) -> None: ...
    def secrets_of(self, service: str) -> dict[str, str]:
        """Target name to secret name."""

    def free_addresses(self, network: str) -> int: ...
    def run_job(self, job: Job) -> str:
        """Standard output of the job; raises OpsError when it does not end with exit code 0."""

    def save_variables(self, values: dict[str, str]) -> None: ...
    def check_deployable(self) -> None:
        """Raises OpsError when `deploy` would refuse, for example because the stack file is not the reviewed one."""

    def deploy(self) -> None: ...


class Clock(Protocol):
    def unix(self) -> int: ...
    def elapsed(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...
