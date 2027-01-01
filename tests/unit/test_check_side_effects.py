"""scripts/check_side_effects.py: side-effect sites can only go down (ADR-046, #1115)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_side_effects.py"
spec = importlib.util.spec_from_file_location("check_side_effects", SCRIPT)
check = importlib.util.module_from_spec(spec)
sys.modules["check_side_effects"] = check  # dataclasses look the module up
spec.loader.exec_module(check)

CLOCK = """\
import time
from datetime import date, datetime

def f(loop):
    return datetime.now(), datetime.utcnow(), date.today(), time.time(), time.monotonic(), loop.time()
"""
IDS = """\
import os, random, secrets, uuid
from uuid import uuid4

def f():
    return uuid.uuid4(), uuid4(), secrets.token_hex(8), random.random(), os.urandom(4)
"""
INDIRECT = """\
from dataclasses import dataclass, field
from datetime import datetime

def _now():
    return datetime.now()

@dataclass
class Record:
    at: datetime = field(default_factory=_now)
    seen: datetime = field(default_factory=datetime.now)

def f():
    return _now()
"""
SLEEP = """\
import asyncio, time

async def f(loop, coro):
    await asyncio.sleep(1)
    time.sleep(1)
    await asyncio.wait_for(coro, 1)
    async with asyncio.timeout(1):
        pass
    loop.call_later(1, print)
"""
SCHED = """\
import asyncio

async def f(loop, a, b):
    await asyncio.gather(a, b)
    asyncio.create_task(a)
    loop.create_task(b)
    asyncio.ensure_future(a)
    await asyncio.shield(a)
    asyncio.Queue()
    async with asyncio.TaskGroup() as tg:
        tg.create_task(a)
"""
QUIET = '''\
"""datetime.now() in a docstring does not count."""
# asyncio.sleep(1) in a comment does not count
TEXT = "uuid.uuid4()"

def now_is_not_a_helper_call(x):
    return x.now
'''


def categories(source: str) -> list[str]:
    return sorted(site.category for site in check.sites_in(source, "m.py"))


@pytest.mark.parametrize(
    ("source", "category", "expected"),
    [(CLOCK, "clock", 6), (IDS, "ids", 5), (SLEEP, "sleep", 5), (SCHED, "sched", 8)],
)
def test_each_category_is_counted(source, category, expected):
    assert categories(source) == [category] * expected


def test_indirect_counts_helper_calls_and_default_factories():
    # The helper's own datetime.now() is a clock site; the rest reach the clock through it.
    assert categories(INDIRECT) == ["clock", "indirect", "indirect", "indirect"]


def test_comments_docstrings_and_strings_do_not_count():
    assert categories(QUIET) == []


def test_sites_name_file_line_and_call():
    (site,) = check.sites_in("import time\n\nx = time.time()\n", "sagaz/m.py")
    assert str(site) == "sagaz/m.py:3: clock: time.time()"


@pytest.mark.parametrize(
    ("path", "package"),
    [
        ("core/storage/saga_log/_model.py", "core/storage"),
        ("core/events.py", "core (top-level modules)"),
        ("choreography/state/_stop.py", "choreography"),
        ("__init__.py", "sagaz (top-level modules)"),
    ],
)
def test_package_of(path, package):
    assert check.package_of(Path(path)) == package


def project(tmp_path: Path) -> Path:
    core = tmp_path / "sagaz" / "core"
    core.mkdir(parents=True)
    (core / "engine.py").write_text(CLOCK)
    for excluded in ("examples", "demonstrations"):
        (tmp_path / "sagaz" / excluded).mkdir()
        (tmp_path / "sagaz" / excluded / "demo.py").write_text(SLEEP)
    (tmp_path / "scripts").mkdir()
    assert check.main(["--update"], tmp_path) == 0
    return tmp_path


def test_examples_and_demonstrations_are_excluded(tmp_path):
    root = project(tmp_path)
    baseline = json.loads((root / check.BASELINE).read_text())
    assert baseline["files"] == {"sagaz/core/engine.py": {"clock": 6}}
    assert baseline["packages"] == {"core (top-level modules)": {"clock": 6}}


def test_check_passes_on_the_baseline(tmp_path, capsys):
    root = project(tmp_path)
    assert check.main([], root) == 0
    assert "on baseline" in capsys.readouterr().out


def test_a_new_datetime_now_in_core_fails_and_names_the_site(tmp_path, capsys):
    root = project(tmp_path)
    capsys.readouterr()
    (root / "sagaz" / "core" / "new.py").write_text(
        "from datetime import datetime\n\nSTAMP = datetime.now()\n"
    )
    assert check.main([], root) == 1
    out = capsys.readouterr().out
    assert "core (top-level modules): clock: 7 found, baseline 6" in out
    assert "sagaz/core/new.py:3: clock: datetime.now()" in out


def test_fewer_sites_fail_until_the_baseline_is_lowered(tmp_path, capsys):
    root = project(tmp_path)
    (root / "sagaz" / "core" / "engine.py").write_text("import time\n\nx = time.time()\n")
    assert check.main([], root) == 1
    assert "lower it with" in capsys.readouterr().out
    assert check.main(["--update"], root) == 0
    assert check.main([], root) == 0


def test_a_site_moved_between_files_asks_for_a_refresh(tmp_path, capsys):
    root = project(tmp_path)
    core = root / "sagaz" / "core"
    (core / "engine.py").write_text(CLOCK.replace("time.monotonic(), ", ""))
    (core / "other.py").write_text("import time\n\nx = time.monotonic()\n")
    capsys.readouterr()
    assert check.main([], root) == 1
    assert "moved between files" in capsys.readouterr().out


def test_a_missing_baseline_fails(tmp_path, capsys):
    (tmp_path / "sagaz").mkdir()
    assert check.main([], tmp_path) == 1
    assert "No baseline" in capsys.readouterr().out


def test_report_prints_a_table_with_totals(tmp_path, capsys):
    root = project(tmp_path)
    capsys.readouterr()
    assert check.main(["--report"], root) == 0
    out = capsys.readouterr().out
    assert "| core (top-level modules) | 6 | 0 | 0 | 0 | 0 | 6 |" in out
    assert "| **Library total** | **6** |" in out


def test_the_library_is_on_its_recorded_baseline():
    sites = check.collect(ROOT)
    recorded = json.loads((ROOT / check.BASELINE).read_text(encoding="utf-8"))
    assert check.compare(recorded, check.count(sites), sites) == []
