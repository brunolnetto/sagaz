"""Every environment variable the docs and the manifests set is read by sagaz (#943).

A variable counts as read when its name is a string constant somewhere in the package
(``os.getenv("X")``, a table of names), or is built as ``f"PREFIX_{field.upper()}"``
from a field name of the same module.
"""

from __future__ import annotations

import re

import pytest

from tests.unit.consistency._generated import env_file, generated_env_vars
from tests.unit.consistency._inventory import (
    RESOURCES,
    documented_env_vars,
    env_reads,
    manifest_env_vars,
)

#: Read by another program than sagaz, each with the reason.
EXTERNAL = {
    "PYTHONUNBUFFERED": "read by the Python interpreter: unbuffered logs in containers",
    "PYTHONDONTWRITEBYTECODE": "read by the Python interpreter: no .pyc on a read-only root",
}


def test_the_readers_find_what_they_look_for() -> None:
    documented = documented_env_vars()
    assert {"DATABASE_URL", "OUTBOX_BATCH_SIZE", "LOG_LEVEL", "SAGAZ_STORAGE_URL"} <= documented
    assert env_reads().reads("SAGAZ_DEFAULT_TIMEOUT")  # built as f"SAGAZ_{field.upper()}"
    assert not env_reads().reads("SAGAZ_NO_SUCH_VARIABLE")
    manifests = manifest_env_vars()
    assert any("OUTBOX_BATCH_SIZE" in names for names in manifests.values())
    assert any("DATABASE_URL" in names for names in manifests.values())


def test_every_variable_in_the_configuration_reference_is_read() -> None:
    reads = env_reads()
    unread = sorted(v for v in documented_env_vars() if not reads.reads(v))
    assert unread == [], (
        "docs/reference/configuration.md documents variables sagaz never reads: "
        "read them, or remove them from the page"
    )


@pytest.mark.parametrize("manifest", sorted(manifest_env_vars()))
def test_every_variable_a_manifest_sets_is_read(manifest: str) -> None:
    reads = env_reads()
    names = manifest_env_vars()[manifest]
    unread = sorted(v for v in names if not reads.reads(v) and v not in EXTERNAL)
    assert unread == [], f"{manifest} sets variables nothing reads"


# --- the files `sagaz deploy` generates, and the project templates (#954) -----------------


def test_every_variable_a_generated_file_sets_is_read(tmp_path) -> None:
    """The env of the selfhost, hybrid and k8s benchmark files ``sagaz deploy`` writes."""
    reads = env_reads()
    generated = generated_env_vars(tmp_path)
    assert generated, "the generators wrote nothing"
    unread = {
        target: sorted(v for v in names if not reads.reads(v) and v not in EXTERNAL)
        for target, names in generated.items()
    }
    assert {t: names for t, names in unread.items() if names} == {}, (
        "sagaz deploy generates variables nothing reads"
    )


ENV_TEMPLATE = RESOURCES / ".env.template"
YAML_TEMPLATE = RESOURCES / "sagaz.yaml.template"
#: ``${VAR}`` of sagaz.yaml.template that are not variables, with the reason.
NOT_VARIABLES = {"VAR": "the header comment's example of the ${VAR} syntax"}


def _template_variables() -> dict[str, str]:
    """``NAME=value`` lines of .env.template, the commented-out ones included."""
    text = ENV_TEMPLATE.read_text(encoding="utf-8")
    return env_file("\n".join(line.lstrip("# ") for line in text.splitlines()))


def _substitutions() -> set[str]:
    text = YAML_TEMPLATE.read_text(encoding="utf-8")
    return set(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)", text)) - set(NOT_VARIABLES)


def test_every_variable_of_the_env_template_reaches_sagaz() -> None:
    """.env.template is a ``.env``: ``EnvManager.load`` puts it in the environment, where
    ``SagaConfig.from_env`` and the worker read it and ``SagaConfig.from_file`` substitutes
    it into sagaz.yaml. A variable must be read by sagaz, or substituted by sagaz.yaml.template.
    """
    reads = env_reads()
    substituted = _substitutions()
    unused = sorted(v for v in _template_variables() if not reads.reads(v) and v not in substituted)
    assert unused == [], ".env.template sets variables nothing reads and sagaz.yaml never uses"


def test_every_substitution_of_the_yaml_template_has_a_value() -> None:
    """``${VAR}`` in sagaz.yaml.template is filled from the environment by the config loader,
    which takes any name: each one is offered in .env.template, the file it points to.
    """
    missing = sorted(_substitutions() - set(_template_variables()))
    assert missing == [], "sagaz.yaml.template substitutes variables .env.template does not set"


def test_the_yaml_template_loads(tmp_path, monkeypatch) -> None:
    """With the values of .env.template, sagaz.yaml.template is a file SagaConfig reads."""
    from sagaz.core.config import SagaConfig

    monkeypatch.chdir(tmp_path)  # no project .env
    for name, value in _template_variables().items():
        monkeypatch.setenv(name, value)
    (tmp_path / "sagaz.yaml").write_text(YAML_TEMPLATE.read_text(encoding="utf-8"))
    config = SagaConfig.from_file(tmp_path / "sagaz.yaml")
    assert config.default_max_retries == int(_template_variables()["SAGAZ_DEFAULT_MAX_RETRIES"])
