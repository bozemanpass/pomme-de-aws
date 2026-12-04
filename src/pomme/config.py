"""Settings file: ~/.config/pomme/config.toml (override the directory with POMME_CONFIG_DIR)."""

import json
import os
import tomllib
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("POMME_CONFIG_DIR") or Path.home() / ".config" / "pomme")
CONFIG_FILE = CONFIG_DIR / "config.toml"
KNOWN_HOSTS = CONFIG_DIR / "known_hosts"

DEFAULTS = {
    # AWS CLI profile to use; empty means the normal AWS credential chain (AWS_PROFILE etc).
    "profile": "",
    "region": "us-west-2",
    # mac2.metal = M1. Others: mac2-m2.metal, mac2-m2pro.metal, mac2-m1ultra.metal, mac-m4.metal, mac-m4pro.metal
    "instance_type": "mac2.metal",
    # Machine name used when -m is not given.
    "default_machine": "dev",
    # macOS major version for fresh machines, e.g. "15" or "26"; empty means the newest AWS offers.
    "macos_version": "",
    "volume_size_gb": 300,
    "volume_iops": 3000,
    "volume_throughput": 125,
    "key_name": "pomme-de-aws",
    "ssh_key": str(Path.home() / ".ssh" / "pomme-de-aws"),
    "ssh_user": "ec2-user",
    "security_group": "pomme-de-aws",
    # Networks allowed to SSH in; set by `pomme init` / `pomme allow-ip`.
    "allowed_cidrs": [],
    # How many parked images to keep per machine (older ones are deleted).
    "keep_images": 2,
    "vnc_local_port": 5900,
    # Host price in USD/hour for cost estimates; 0 means use the built-in approximate table.
    "hourly_rate": 0,
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "rb") as f:
            cfg.update(tomllib.load(f))
    return cfg


def _toml(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    return json.dumps(str(v))


def save(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    lines = ["# pomme-de-aws settings (see DEFAULTS in src/pomme/config.py for descriptions)"]
    lines += [f"{k} = {_toml(cfg[k])}" for k in DEFAULTS]
    lines += [f"{k} = {_toml(v)}" for k, v in cfg.items() if k not in DEFAULTS]
    CONFIG_FILE.write_text("\n".join(lines) + "\n")
