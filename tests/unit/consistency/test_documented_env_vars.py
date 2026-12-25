"""Every environment variable the docs and the manifests set is read by sagaz (#943).

A variable counts as read when its name is a string constant somewhere in the package
(``os.getenv("X")``, a table of names), or is built as ``f"PREFIX_{field.upper()}"``
from a field name of the same module.
"""

from __future__ import annotations

import re

import pytest

from tests.unit.consistency._doc_env import (
    documented_doc_env_vars,
    prose_names,
    shell_block_names,
    yaml_block_names,
)
from tests.unit.consistency._generated import env_file, generated_env_vars
from tests.unit.consistency._inventory import (
    RESOURCES,
    ROOT,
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


# --- variables in the operations and infrastructure docs (#956) ---------------------

#: Variables the docs give to a component other than sagaz, by component: a file of the
#: repository that reads them (checked below), or an image. Each with the reason.
DOC_COMPONENTS: dict[str, tuple[frozenset[str], str]] = {
    "scripts/lakehouse/lakehouse.sh": (
        frozenset({"ICEBERG_JDBC_URL"}),
        "the local lakehouse script's Iceberg catalog database (docs/operations/analytics.md)",
    ),
    "sagaz/deployment/resources/k8s/jobs/benchmark-job.yaml": (
        frozenset({"NUM_EVENTS", "NUM_WORKERS", "BATCH_SIZE"}),
        "read by the benchmark script embedded in the Job (performance/benchmarking.md)",
    ),
}
DOC_EXTERNAL = frozenset().union(*(names for names, _ in DOC_COMPONENTS.values()))


def test_the_doc_reader_finds_what_it_looks_for() -> None:
    assert yaml_block_names("env:\n  - name: SAGAZ_A\n    value: x\n") == {"SAGAZ_A"}
    assert yaml_block_names("extraEnv:\n  - name: SAGAZ_B\n...\n  - {") == {"SAGAZ_B"}
    assert yaml_block_names("services:\n  w:\n    environment:\n      SAGAZ_C: x\n") == {"SAGAZ_C"}
    assert shell_block_names("export SAGAZ_D=1\nSAGAZ_E=2 sagaz x\n$ docker run -e SAGAZ_F=3") == {
        "SAGAZ_D",
        "SAGAZ_E",
        "SAGAZ_F",
    }
    assert prose_names("| Tracing | `SAGAZ_G` in the chart's `extraEnv` |\n`SAGAZ_H`\n") == {
        "SAGAZ_G"
    }
    names = {v.name for v in documented_doc_env_vars()}
    assert {"SAGAZ_VISUALIZATION_URL", "BATCH_SIZE", "ICEBERG_JDBC_URL"} <= names


@pytest.mark.parametrize("component", sorted(DOC_COMPONENTS))
def test_an_allow_listed_component_reads_its_variables(component: str) -> None:
    path = ROOT / component
    if not path.exists():
        pytest.skip(f"{component} is an image, not a file of the repository")
    text = path.read_text(encoding="utf-8")
    names, _ = DOC_COMPONENTS[component]
    assert sorted(n for n in names if n not in text) == [], f"{component} does not read them"


def test_every_variable_the_docs_set_is_read() -> None:
    reads = env_reads()
    unread = sorted(
        f"{v.page} ({v.where}): {v.name}"
        for v in documented_doc_env_vars()
        if not reads.reads(v.name) and v.name not in DOC_EXTERNAL | EXTERNAL.keys()
    )
    assert unread == [], (
        "the docs set variables nothing reads: read them in sagaz, remove them from the "
        "page, or add the component that reads them to DOC_COMPONENTS"
    )
