"""Throwaway containers for the end-to-end test.

`opengym_testkit.ownership` labels what a run creates, and removes only that.
"""

import json
import secrets
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from opengym_testkit.ownership import Owned, docker, limit

RUSTFS = "rustfs/rustfs:1.0.4@sha256:ed9210d6411d77ffceb70d94b964a3cb7d225983368bc25bebe01e995293dcc2"
RC = "rustfs/rc:v0.1.40@sha256:2efea3a709947d58b6d501aa62272dad09970de8225664875e7b3f733d558f43"
KEYCLOAK = "quay.io/keycloak/keycloak:26.4.7"
ASSETS = Path(__file__).parents[2] / "opengym-ops/src/opengym_ops/assets"
BUCKET = "opengym-backup"
CONTAINERS = ("rustfs", "keycloak", "web", "api", "job", "report", "refused")
VOLUMES = ("secrets", "rustfs", "node-a", "node-b")
HARDENED = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true"]


def wait_for(what: str, probe: Callable[[], object], limit: float = 90, pause: float = 1) -> object:
    end = time.monotonic() + limit
    while True:
        try:
            if value := probe():
                return value
        except (OSError, RuntimeError, ValueError):
            pass
        if time.monotonic() > end:
            raise TimeoutError(f"{what} did not happen within {limit:.0f} s")
        time.sleep(pause)


class Rig:
    """One network with RustFS, Keycloak, openGym's web image and any number of API containers and volumes."""

    def __init__(self, prefix: str, api_image: str, web_image: str) -> None:
        self.prefix, self.api_image, self.web_image = prefix, api_image, web_image
        self.owned = Owned(prefix)
        self.started: dict[str, str] = {}  # part name to the id of the container this run started
        self.values = {
            "rustfs_access_key": "root" + secrets.token_hex(6),
            "rustfs_secret_key": secrets.token_hex(20),
            "s3_access_key": "gym" + secrets.token_hex(6),
            "s3_secret_key": secrets.token_hex(20),
            "restic_password": secrets.token_hex(32),
            "oidc_client_secret": secrets.token_hex(20),
        }
        self.user_password = secrets.token_hex(12)
        self.origin = f"http://{self.name('web')}:8080"
        self.issuer = f"http://{self.name('keycloak')}:8080/realms/sigilcore"

    def name(self, part: str) -> str:
        return f"{self.prefix}-{part}"

    def up(self) -> None:
        self.owned.require_free_names(map(self.name, CONTAINERS), map(self.name, VOLUMES))
        self.owned.create_network()
        for part in VOLUMES:  # `docker run -v` would create a missing volume without a label
            self.owned.create_volume(self.name(part))
        script = 'cat > /s/all; cd /s; while read -r n v; do printf %s "$v" > $n; done < all; rm all; chmod 444 *'
        lines = "".join(f"{n} {v}\n" for n, v in self.values.items())
        docker(
            "run",
            *self.owned.flags,
            "--rm",
            "-i",
            *limit("64m"),
            "-v",
            f"{self.name('secrets')}:/s",
            "--entrypoint",
            "sh",
            "--user",
            "0",
            RC,
            "-c",
            script,
            stdin=lines,
        )
        self.start_store()
        realm = json.dumps(self._realm())
        self.started["keycloak"] = docker(
            "create",
            *self.owned.flags,
            "--name",
            self.name("keycloak"),
            "--network",
            self.prefix,
            *limit("768m"),
            "--cpus",
            "2",
            "-e",
            "JAVA_OPTS_KC_HEAP=-Xms64m -Xmx256m",
            "-e",
            f"REALM={realm}",
            "--entrypoint",
            "bash",
            KEYCLOAK,
            "-c",
            'cd /opt/keycloak && mkdir -p data/import && printf %s "$REALM" >data/import/r.json; exec bin/kc.sh start-dev --import-realm',
        )
        docker("start", self.name("keycloak"))
        self.started["web"] = docker(
            "run",
            *self.owned.flags,
            "-d",
            "--name",
            self.name("web"),
            "--network",
            self.prefix,
            *limit("192m"),
            "--cpus",
            "0.25",
            *HARDENED[1:],  # Swarm cannot give nginx a writable tmpfs, see the stack file
            "--tmpfs",
            "/tmp:size=128m,mode=1777",
            "-e",
            f"BACKEND={self.name('api')}",
            "-e",
            "PORT=3000",
            "-e",
            "NGINX_PORT=8080",
            "-e",
            "REAL_IP_FROM=192.0.2.0/24",
            self.web_image,
        )

    def start_store(self) -> None:
        self.started["rustfs"] = docker(
            "run",
            *self.owned.flags,
            "-d",
            "--name",
            self.name("rustfs"),
            "--network",
            self.prefix,
            "--network-alias",
            "rustfs",
            *limit("1g"),
            "--cpus",
            "1",
            "-v",
            f"{self.name('rustfs')}:/data",
            "-v",
            f"{self.name('secrets')}:/run/secrets:ro",
            "-e",
            "RUSTFS_ACCESS_KEY_FILE=/run/secrets/rustfs_access_key",
            "-e",
            "RUSTFS_SECRET_KEY_FILE=/run/secrets/rustfs_secret_key",
            "-e",
            "RUSTFS_ADDRESS=:9000",
            "-e",
            "RUSTFS_CONSOLE_ENABLE=false",
            "-e",
            "RUSTFS_VOLUMES=/data",
            RUSTFS,
        )

    def bootstrap_bucket(self) -> str:
        policy = (ASSETS / "policy.json").read_text().replace("@BUCKET@", BUCKET)
        return docker(
            "run",
            *self.owned.flags,
            "--rm",
            "--network",
            self.prefix,
            *limit("256m"),
            "--tmpfs",
            "/tmp:mode=1777",
            "-v",
            f"{self.name('secrets')}:/run/secrets:ro",
            "-e",
            f"BUCKET={BUCKET}",
            "-e",
            f"POLICY_JSON={policy}",
            "--entrypoint",
            "sh",
            RC,
            "-c",
            (ASSETS / "bootstrap-bucket.sh").read_text(),
        )

    def keeper(
        self, name: str, volume: str, epoch: int, *command: str, env: dict[str, str] | None = None, detach: bool = False
    ) -> str:
        """The API image with the settings of stacks/apps/opengym.yml, except the addresses of this rig."""
        if name not in CONTAINERS or volume not in VOLUMES:
            raise ValueError(f"add {name} to CONTAINERS and {volume} to VOLUMES, so that `up` checks and labels them")
        settings = {
            "PORT": "3000",
            "RP_ID": self.name("web"),
            "ORIGIN": self.origin,
            "RP_NAME": "openGym",
            "TRUST_PROXY": "1",
            "INVITE_ONLY": "1",
            "ALLOW_GUEST": "0",
            "COACH_DISABLED": "1",
            "API_TOKENS": "off",
            "OIDC_ISSUER": self.issuer,
            "OIDC_CLIENT_ID": "opengym",
            "OIDC_LABEL": "Keycloak",
            "OIDC_ONLY": "1",
            "OIDC_LOGOUT": "1",
            "OIDC_ROLE_MAP": "access=opengym,admin=opengym-admin",
            "KEEPER_OIDC_CLIENT_SECRET_FILE": "/run/secrets/oidc_client_secret",
            "KEEPER_INSTANCE_ID": "drill",
            "KEEPER_EPOCH": str(epoch),
            "KEEPER_DEBOUNCE_SECONDS": "60",
            "KEEPER_MAX_INTERVAL_SECONDS": "600",
            "KEEPER_S3_ACCESS_KEY_FILE": "/run/secrets/s3_access_key",
            "KEEPER_S3_SECRET_KEY_FILE": "/run/secrets/s3_secret_key",
            "RESTIC_REPOSITORY": f"s3:http://rustfs:9000/{BUCKET}/live",
            "RESTIC_PASSWORD_FILE": "/run/secrets/restic_password",
            "RESTIC_CACHE_DIR": "/tmp/restic",
            "GOMAXPROCS": "1",
            **(env or {}),
        }
        flags = [flag for key, value in settings.items() for flag in ("-e", f"{key}={value}")]
        mode = ["-d", "--stop-timeout", "150"] if detach else ["--rm"]
        output = docker(
            "run",
            *self.owned.flags,
            *mode,
            "--name",
            self.name(name),
            "--network",
            self.prefix,
            *limit("512m"),
            "--cpus",
            "0.5",
            *HARDENED,
            "--tmpfs",
            "/tmp:size=128m,mode=1777",
            "-v",
            f"{self.name(volume)}:/state",
            "-v",
            f"{self.name('secrets')}:/run/secrets:ro",
            *flags,
            self.api_image,
            *command,
        )
        if detach:
            self.started[name] = output
        return output

    def stop(self, name: str) -> tuple[int, float]:
        """Exit code and seconds of a normal stop."""
        began = time.monotonic()
        docker("stop", "--timeout", "150", self.name(name))
        return self.exit_code(name), time.monotonic() - began

    def exit_code(self, name: str) -> int:
        return int(docker("wait", self.name(name)))

    def remove(self, name: str) -> None:
        docker("rm", "-f", "-v", self.started.pop(name))

    def logs(self, name: str) -> str:
        if name not in self.started:
            return ""
        done = subprocess.run(["docker", "logs", self.started[name]], capture_output=True, text=True, check=False)
        return done.stdout + done.stderr

    def address(self, container: str) -> str:
        return docker(
            "inspect", "-f", f'{{{{(index .NetworkSettings.Networks "{self.prefix}").IPAddress}}}}', container
        )

    def resolve_names(self) -> None:
        """Lets this process use the container names in URLs, as a browser would use the real host names."""
        if Path("/.dockerenv").exists():  # a rootless daemon's networks are only reachable from a container
            docker("network", "connect", self.prefix, socket.gethostname())
        original = socket.getaddrinfo

        def lookup(host, *args, **kwargs):
            name = host.decode() if isinstance(host, bytes) else host
            return original(self.address(name) if str(name).startswith(self.prefix) else host, *args, **kwargs)

        socket.getaddrinfo = lookup

    def down(self) -> list[str]:
        """Removes what this run created and returns what is still there."""
        return self.owned.remove_all()

    def _realm(self) -> dict:
        def user(name: str, groups: list[str]) -> dict:
            return {
                "username": name,
                "enabled": True,
                "email": f"{name}@example.invalid",
                "emailVerified": True,
                "firstName": "Invented",
                "lastName": name.title(),
                "groups": groups,
                "credentials": [{"type": "password", "value": self.user_password}],
            }

        mapper = {
            "name": "groups-claim",
            "protocol": "openid-connect",
            "protocolMapper": "oidc-group-membership-mapper",
            "config": {
                "claim.name": "groups",
                "full.path": "false",
                "id.token.claim": "true",
                "access.token.claim": "true",
                "userinfo.token.claim": "true",
            },
        }
        client = {
            "clientId": "opengym",
            "enabled": True,
            "protocol": "openid-connect",
            "publicClient": False,
            "secret": self.values["oidc_client_secret"],
            "standardFlowEnabled": True,
            "directAccessGrantsEnabled": False,
            "redirectUris": [f"{self.origin}/api/oidc/callback"],
            "webOrigins": [self.origin],
            "protocolMappers": [mapper],
            "attributes": {"post.logout.redirect.uris": f"{self.origin}/"},
        }
        return {
            "realm": "sigilcore",
            "enabled": True,
            "sslRequired": "none",
            "groups": [{"name": "opengym"}, {"name": "opengym-admin"}],
            "clients": [client],
            "users": [user("lifter", ["/opengym", "/opengym-admin"]), user("outsider", [])],
        }
