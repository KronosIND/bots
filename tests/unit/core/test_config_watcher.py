"""Live reload of the config file, and the dictionary-style access older code uses."""

import asyncio
import json
import os

import pytest

from core import config as config_module
from core.config import JenniferConfig, watch_config


@pytest.fixture
def watch(temp_dir, monkeypatch):
    """Run the watcher through a list of edits, one per poll, and return the names it reported."""
    monkeypatch.setattr(config_module, "_config", None)
    path = temp_dir / "config.json"
    path.write_text(json.dumps({"Name": "first"}))
    stamps = iter(range(1, 100))

    async def watch(edits, on_reload=None):
        seen, edits = [], list(edits)

        async def sleep(seconds):
            if not edits:
                raise asyncio.CancelledError()
            edit = edits.pop(0)
            if isinstance(edit, str):
                path.write_text(edit)
                stamp = next(stamps)
                os.utime(path, (stamp, stamp))
            elif edit:
                edit(path)

        def callback(new):
            seen.append(new.name)
            return on_reload() if on_reload else None

        monkeypatch.setattr(asyncio, "sleep", sleep)
        with pytest.raises(asyncio.CancelledError):
            await watch_config(str(path), callback)
        return seen

    return watch


async def test_reports_each_change_once(watch):
    assert await watch([None, '{"Name": "second"}', None, '{"Name": "third"}']) == ["second", "third"]
    assert config_module._config.name == "third"


async def test_broken_file_keeps_the_last_config(watch):
    assert await watch(['{"Name": "second"}', "{broken", '{"Name": "third"}']) == ["second", "third"]


async def test_survives_callback_errors_and_a_missing_file(watch):
    calls = []

    async def fail():
        calls.append(1)
        raise RuntimeError("x")

    edits = ['{"Name": "second"}', lambda path: path.unlink(), '{"Name": "third"}']
    # Unlinking is noticed and logged, then the file comes back.
    assert await watch(edits, fail) == ["second", "third"]
    assert len(calls) == 2


async def test_missing_from_the_start(temp_dir):
    await watch_config(str(temp_dir / "none.json"), lambda new: None)


def test_dictionary_access(minimal_config_dict):
    config = JenniferConfig._migrate_legacy(minimal_config_dict)
    assert config["SDURL"] == config.sd.url and config["log_level"] == config.log_level
    config["SDmodel"] = "other"
    config["name"] = "Renamed"
    config["_routing"] = {"tier": "x"}
    assert (config.sd.model, config.name, config["_routing"]) == ("other", "Renamed", {"tier": "x"})
    assert "_routing" in config and "SDURL" in config and "Nothing" not in config
    assert config.get("Nothing", 5) == 5
    assert config.get_extra("_routing") == {"tier": "x"} and config.get_extra("x", 1) == 1
    with pytest.raises(KeyError):
        config["Nothing"]
