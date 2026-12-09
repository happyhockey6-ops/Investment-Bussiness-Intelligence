"""Exercise the CI guard in isolated pytest processes, without a database."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest
import yaml

pytest_plugins = ["pytester"]


@pytest.fixture
def guarded_suite(pytester):
    pytester.makeconftest((Path(__file__).resolve().parents[1] / "conftest.py").read_text())
    pytester.makeini("[pytest]\nmarkers = integration: database tests\n")
    pytester.makepyfile(
        """
        import pytest

        @pytest.fixture(params=[pytest.param('postgresql', marks=pytest.mark.integration)])
        def session(request):
            return request.param

        def test_postgres(session):
            assert session == 'postgresql'
        """
    )
    return pytester


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (None, "IBI_TEST_POSTGRES_URL is required"),
        ("sqlite:///test.db", "must use PostgreSQL"),
        ("postgresql+psycopg://localhost/ibi", "database name must contain 'test'"),
        ("invalid-url", "must be a valid SQLAlchemy URL"),
    ],
)
def test_required_postgres_rejects_bad_configuration(guarded_suite, monkeypatch, url, message):
    if url is None:
        monkeypatch.delenv("IBI_TEST_POSTGRES_URL", raising=False)
    else:
        monkeypatch.setenv("IBI_TEST_POSTGRES_URL", url)
    result = guarded_suite.runpytest_subprocess("--require-postgres")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert message in result.stderr.str()


def test_required_postgres_rejects_skips(guarded_suite, monkeypatch):
    monkeypatch.setenv("IBI_TEST_POSTGRES_URL", "postgresql+psycopg://localhost/ibi_test")
    guarded_suite.makepyfile(
        """
        import pytest

        @pytest.fixture(params=[pytest.param('postgresql', marks=pytest.mark.integration)])
        def session(request):
            pytest.skip('database unavailable')

        def test_postgres(session):
            pass
        """
    )
    result = guarded_suite.runpytest_subprocess("--require-postgres")
    result.assert_outcomes(errors=1)
    assert "integration tests cannot skip" in result.stdout.str()


def test_required_postgres_rejects_empty_selection(guarded_suite, monkeypatch):
    monkeypatch.setenv("IBI_TEST_POSTGRES_URL", "postgresql+psycopg://localhost/ibi_test")
    result = guarded_suite.runpytest_subprocess("--require-postgres", "-k", "does_not_exist")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "selected no PostgreSQL result-store cases" in result.stderr.str()


def test_default_run_still_allows_skips(guarded_suite, monkeypatch):
    monkeypatch.delenv("IBI_TEST_POSTGRES_URL", raising=False)
    guarded_suite.makepyfile(
        """
        import pytest

        @pytest.mark.integration
        def test_optional_database(postgres_test_url):
            pass
        """
    )
    result = guarded_suite.runpytest_subprocess()
    result.assert_outcomes(skipped=1)


def test_ci_pytest_commands_exclude_live_network():
    root = Path(__file__).resolve().parents[2]
    config = tomllib.loads((root / "pyproject.toml").read_text())
    assert shlex.split(config["tool"]["pytest"]["ini_options"]["addopts"]) == [
        "-m",
        "not live_network and not browser",
    ]
    workflow = yaml.safe_load((root / ".github/workflows/postgresql.yml").read_text())
    assert "PYTEST_ADDOPTS" not in str(workflow)
    # A CLI -m replaces the configured marker expression. Check every pytest
    # command, including future steps, so a new live test stays opt-in.
    commands = [
        shlex.split(line)
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        for line in step.get("run", "").splitlines()
        if re.search(r"\bpytest\b", line) and not line.lstrip().startswith("#")
    ]
    assert commands == [
        ["python", "-m", "pytest", "--require-postgres", "-ra"],
        ["python", "-m", "pytest", "tests/browser", "-m", "browser and not live_network", "-ra"],
    ]
