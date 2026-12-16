"""The environment ``sagaz deploy`` gives the processes it generates files for (#954).

Each generator is run into a directory and its files read back: the selfhost
``sagaz.env`` (the systemd ``EnvironmentFile`` of the worker), the hybrid compose
worker's ``environment`` (``${VAR}`` filled from ``hybrid.env``), and the env of the
k8s benchmark job.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Iterator
from pathlib import Path

import yaml


@contextlib.contextmanager
def _inside(directory: Path) -> Iterator[None]:
    previous = Path.cwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


def env_file(text: str) -> dict[str, str]:
    """``KEY=value`` lines of an env file; comments and blank lines skipped."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=(.*)", line.strip())
        if match:
            found[match.group(1)] = match.group(2).split(" #")[0].strip()
    return found


def selfhost_env(directory: Path, *, outbox_storage: str = "same", broker: str = "redis") -> dict:
    from sagaz.cli._deploy_selfhost import _init_selfhost

    with _inside(directory):
        _init_selfhost(broker, True, outbox_storage != "same", "postgresql", outbox_storage)
    return env_file((directory / "selfhost" / "sagaz.env").read_text(encoding="utf-8"))


def hybrid_env(directory: Path, *, outbox_storage: str = "same", broker: str = "redis") -> dict:
    from sagaz.cli._deploy_hybrid import _init_hybrid

    with _inside(directory):
        _init_hybrid(broker, "postgresql", outbox_storage)
    compose = yaml.safe_load((directory / "hybrid" / "docker-compose.yaml").read_text())
    values = env_file((directory / "hybrid" / "hybrid.env").read_text(encoding="utf-8"))
    return {
        name: re.sub(r"\$\{(\w+)\}", lambda m: values.get(m.group(1), ""), str(value))
        for name, value in compose["services"]["worker"]["environment"].items()
    }


def k8s_benchmark_env(directory: Path) -> dict[str, dict[str, str]]:
    """Container name -> the names of its env (their values come from Secrets)."""
    from sagaz.cli._deploy_k8s import _create_k8s_benchmark_config

    with _inside(directory):
        _create_k8s_benchmark_config()
    found: dict[str, dict[str, str]] = {}
    for path in sorted((directory / "k8s" / "benchmark").glob("*.yaml")):
        job = yaml.safe_load(path.read_text())
        for container in job["spec"]["template"]["spec"]["containers"]:
            env = {e["name"]: str(e.get("value", "")) for e in container.get("env", [])}
            found[f"{path.name}:{container['name']}"] = env
    return found


def generated_env_vars(directory: Path) -> dict[str, set[str]]:
    """Every variable the generated files set, by target, for each choice that changes them."""
    found: dict[str, set[str]] = {}
    for broker in ("redis", "kafka", "rabbitmq"):
        for outbox in ("same", "postgresql"):
            target = directory / f"{broker}-{outbox}"
            target.mkdir()
            found[f"selfhost/sagaz.env ({broker}, outbox {outbox})"] = set(
                selfhost_env(target, outbox_storage=outbox, broker=broker)
            )
            found[f"hybrid/docker-compose.yaml ({broker}, outbox {outbox})"] = set(
                hybrid_env(target, outbox_storage=outbox, broker=broker)
            )
    benchmark = directory / "k8s-benchmark"
    benchmark.mkdir()
    for name, env in k8s_benchmark_env(benchmark).items():
        found[f"k8s/benchmark/{name}"] = set(env)
    return found
