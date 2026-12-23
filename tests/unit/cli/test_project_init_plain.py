"""``sagaz init`` without rich, and with no example saga: plain output, a placeholder saga."""

from __future__ import annotations

from click.testing import CliRunner

import sagaz.cli._project_cmds as project


def test_init_without_rich_and_without_an_example(tmp_path, monkeypatch):
    monkeypatch.setattr(project, "console", None)
    target = tmp_path / "shop"

    result = CliRunner().invoke(project.init_cmd, input=f"shop\n{target}\n1\n")

    assert result.exit_code == 0, result.output
    assert "=== Sagaz Project Initialization ===" in result.output
    assert "Project initialized successfully!" in result.output
    assert "class MySaga(Saga)" in (target / "sagas" / "my_saga.py").read_text()
