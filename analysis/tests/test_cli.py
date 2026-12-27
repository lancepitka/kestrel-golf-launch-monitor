"""kestrel-service's settings: command line, environment, .env, then the config file."""

import pytest

from kestrel.analysis import cli

NAMES = ("KESTREL_UNIT", "KESTREL_UNIT_KEY", "KESTREL_CALIBRATION")


@pytest.fixture
def start(monkeypatch, tmp_path):
    """Run service_main without a service; return what it would have started with."""
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # away from the developer's own .env
    config = tmp_path / "analysis.toml"
    config.write_text(
        '[unit]\nhost = "from-config"\nkey = "config-key"\n'
        '[service]\ncalibration_file = "config-missing.json"\n'
    )
    seen = {}

    async def run(cfg, rig, *, calibration, calibration_path):
        seen.update(host=cfg.unit.host, port=cfg.unit.port, key=cfg.unit.key, path=calibration_path)

    monkeypatch.setattr(cli, "run", run)

    def go(*argv):
        cli.service_main(["--config", str(config), *argv])
        return seen

    return go


def test_config_is_used_when_the_environment_is_empty(start, monkeypatch):
    for name in NAMES:
        monkeypatch.setenv(name, "")
    assert start() == {
        "host": "from-config",
        "port": 5378,
        "key": "config-key",
        "path": "config-missing.json",
    }


def test_environment_wins_over_config_and_options_over_both(start, monkeypatch):
    monkeypatch.setenv("KESTREL_UNIT", "from-env:5390")
    monkeypatch.setenv("KESTREL_UNIT_KEY", "env-key")
    monkeypatch.setenv("KESTREL_CALIBRATION", "env-missing.json")
    assert start() == {
        "host": "from-env",
        "port": 5390,
        "key": "env-key",
        "path": "env-missing.json",
    }
    seen = start("--unit", "typed", "--key", "typed-key", "--calibration", "typed-missing.json")
    assert (seen["host"], seen["key"], seen["path"]) == ("typed", "typed-key", "typed-missing.json")


def test_env_file_is_found_and_can_be_ignored(start, monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "\ufeffKESTREL_UNIT=from-file\n# KESTREL_UNIT=comment\n\n"
        'KESTREL_UNIT_KEY = "file-key"\nKESTREL_CALIBRATION=\n',
        encoding="utf-8",
    )
    seen = start()
    assert (seen["host"], seen["key"]) == ("from-file", "file-key")
    assert seen["path"] == "config-missing.json"  # empty in the file: not set

    monkeypatch.setenv("KESTREL_UNIT", "from-env")
    seen = start()
    assert (seen["host"], seen["key"]) == ("from-env", "file-key")

    seen = start("--no-env")
    assert (seen["host"], seen["key"]) == ("from-config", "config-key")
