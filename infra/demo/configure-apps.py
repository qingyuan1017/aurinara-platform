"""Materialize demo settings and separate short-lived AWS credentials on the host."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path


BASE = Path("/opt/aurinara")
CONFIG = BASE / "config"
PRODUCTS = ("platform", "aurinara", "edc")


def aws(*args):
    return json.loads(subprocess.check_output(
        ["aws", "--region", "us-east-1", "--output", "json", "--no-cli-pager", *args]
    ))


def atomic_write(path, content, mode=0o600):
    temporary = path.with_suffix(path.suffix + ".new")
    temporary.write_text(content, encoding="utf-8")
    temporary.chmod(mode)
    temporary.replace(path)


def refresh_roles():
    for product, role in json.loads((CONFIG / "runtime-roles.json").read_text()).items():
        directory = CONFIG / "aws" / product
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o755)
        credentials = aws(
            "sts", "assume-role", "--role-arn", role, "--role-session-name", f"demo-{product}",
            "--duration-seconds", "3600", "--query", "Credentials",
        )
        atomic_write(directory / "credentials.json", json.dumps({"Version": 1, **credentials}) + "\n", 0o444)
        atomic_write(
            directory / "config",
            "[default]\nregion = us-east-1\ncredential_process = /bin/cat /run/aurinara-aws/credentials.json\n",
            0o444,
        )


def settings():
    manifest = json.loads((CONFIG / "app-release.json").read_text())
    image_file = CONFIG / "images.env"
    deployed_images = (
        dict(line.split("=", 1) for line in image_file.read_text().splitlines() if line)
        if image_file.exists()
        else {}
    )
    office = dict(line.split("=", 1) for line in (CONFIG / "onlyoffice.env").read_text().splitlines() if line)
    secret_values = {}
    images = {}
    workers = {}
    for product in PRODUCTS:
        spec = manifest[product]
        database = spec["database"]
        password = (CONFIG / "postgres" / (database + "-password")).read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{64}", password):
            raise ValueError(f"Unexpected database password format for {product}")
        for service, workload in spec["workloads"].items():
            env = dict(workload["environment"])
            for name, secret in workload["secrets"].items():
                arn = secret["arn"]
                if arn not in secret_values:
                    secret_values[arn] = aws("secretsmanager", "get-secret-value", "--secret-id", arn)["SecretString"]
                value = secret_values[arn]
                env[name] = json.loads(value)[secret["field"]] if secret["field"] else value
            env.update({
                "DATABASE_HOST": "aurinara-demo-postgres",
                "DATABASE_PORT": "5432",
                "DATABASE_NAME": database,
                "DATABASE_USER": database,
                "DATABASE_PASSWORD": password,
                "AWS_REGION": "us-east-1",
                "AWS_DEFAULT_REGION": "us-east-1",
                "AWS_CONFIG_FILE": "/run/aurinara-aws/config",
                "AWS_EC2_METADATA_DISABLED": "true",
            })
            if product == "aurinara":
                env["DATABASE_URL"] = ""
            if product == "platform":
                env["ONLYOFFICE_JWT_SECRET"] = office["JWT_SECRET"]
                env["ONLYOFFICE_INTERNAL_URL"] = "http://onlyoffice"
                env["ONLYOFFICE_PLATFORM_URL"] = "http://platform:8000"
            else:
                env["PLATFORM_CONTROL_PLANE_URL"] = "http://platform:8000"
            for key, value in env.items():
                if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or any(c in value for c in "\n\r\0"):
                    raise ValueError(f"Unsupported value in {product}/{service} setting {key}")
            filename = product if service == "api" else service
            atomic_write(CONFIG / (filename + ".env"), "".join(f"{key}={value}\n" for key, value in env.items()))
            if service != "api":
                command = list(workload["command"])
                if not command or not all(isinstance(arg, str) for arg in command):
                    raise ValueError(f"Missing container command for {service}")
                if service in {"aurinara-build", "aurinara-projection"} and "--drain" in command:
                    command.remove("--drain")
                if service in {"edc-export", "edc-projection"} and "--watch" not in command:
                    command.append("--watch")
                volumes = [f"{CONFIG}/aws/{product}:/run/aurinara-aws:ro"]
                if service == "edc-export":
                    volumes.append("edc-exports:/app/exports")
                workers[service] = {
                    "image": "${" + product.upper() + "_IMAGE:?Set the digest-pinned x86 image}",
                    "profiles": ["workers"],
                    "restart": "unless-stopped",
                    "env_file": [{"path": str(CONFIG / (filename + ".env")), "format": "raw"}],
                    "command": command,
                    "init": True,
                    "read_only": True,
                    "cap_drop": ["ALL"],
                    "security_opt": ["no-new-privileges:true"],
                    "tmpfs": ["/tmp:mode=1777"],
                    "networks": ["demo"],
                    "volumes": volumes,
                }
        image_key = product.upper() + "_IMAGE"
        images[image_key] = deployed_images.get(image_key, spec["image"])
    if not image_file.exists():
        atomic_write(image_file, "".join(f"{key}={value}\n" for key, value in images.items()))
    atomic_write(BASE / "compose.workers.json", json.dumps({"services": workers}, indent=2) + "\n")


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["refresh"]:
        refresh_roles()
    elif sys.argv[1:] == ["configure"]:
        refresh_roles()
        settings()
    else:
        raise SystemExit("usage: configure-apps.py configure|refresh")
