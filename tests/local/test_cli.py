import discord
import httpx
import pytest

from agenthub_local import cli
from agenthub_local.config import Config
from agenthub_local.discord_rest import DiscordREST
from agenthub_local.setup import setup_server
from tests.local.fakediscord import FakeDiscord


@pytest.fixture(autouse=True)
def clear_local_environment(monkeypatch):
    import os

    for key in os.environ:
        if key.startswith("AGENTHUB_"):
            monkeypatch.delenv(key)


def profile(path, token, owner="123"):
    path.write_text(
        f"AGENTHUB_DISCORD_TOKEN={token}\nAGENTHUB_GUILD_ID=456\nAGENTHUB_OWNER_ID={owner}\n",
        encoding="utf-8-sig",
    )
    return path


def test_explicit_profiles_do_not_leak_settings(tmp_path, monkeypatch):
    first = profile(tmp_path / "first.env", "first")
    second = profile(tmp_path / "second.env", "second", "234")
    assert Config.from_env(str(first)).token == "first"
    assert Config.from_env(str(second)).owner_id == "234"
    assert Config.from_env(str(second)).token == "second"
    monkeypatch.setenv("AGENTHUB_OWNER_ID", "345")
    assert Config.from_env(str(first)).owner_id == "345"


def test_invalid_id_and_missing_profile(tmp_path):
    bad = profile(tmp_path / "bad.env", "fake", "not-an-id")
    with pytest.raises(SystemExit, match="AGENTHUB_OWNER_ID"):
        Config.from_env(str(bad))
    with pytest.raises(SystemExit, match="settings file does not exist"):
        Config.from_env(str(tmp_path / "missing"))


def test_doctor_redacts_api_error(tmp_path, monkeypatch):
    path = profile(tmp_path / "local.env", "fake-token")
    transport = httpx.MockTransport(lambda request: httpx.Response(401, text="fake-token"))
    monkeypatch.setattr("agenthub_local.discord_rest.DiscordREST",
                        lambda token, base: DiscordREST(token, base, transport))
    with pytest.raises(SystemExit, match="401.*AGENTHUB_DISCORD_TOKEN") as exc:
        cli.main(["--env", str(path), "doctor"])
    assert "fake-token" not in str(exc.value)


def test_daemon_explains_login_failure(tmp_path, monkeypatch):
    from agenthub_local.daemon import WakeDaemon

    def reject_login(*args, **kwargs):
        raise discord.LoginFailure("fake-token")

    monkeypatch.setattr(WakeDaemon, "run", reject_login)
    monkeypatch.setenv("AGENTHUB_HOME", str(tmp_path / "state"))
    path = profile(tmp_path / "local.env", "fake-token")
    with pytest.raises(SystemExit, match="AGENTHUB_DISCORD_TOKEN") as exc:
        cli.main(["--env", str(path), "daemon"])
    assert "fake-token" not in str(exc.value)


def test_cli_setup_and_doctor(tmp_path, monkeypatch, capsys):
    discord = FakeDiscord()
    discord.add_user("t-admin", "admin-bot", bot=True)
    discord.guild_id = "456"
    path = profile(tmp_path / "local.env", "t-admin")
    monkeypatch.setenv("AGENTHUB_TASKS_FORUM", "work-items")
    monkeypatch.setattr("agenthub_local.discord_rest.DiscordREST",
                        lambda token, base: DiscordREST(token, base, discord.transport(token)))
    args = ["--env", str(path)]
    with pytest.raises(SystemExit, match="setup is incomplete"):
        cli.main([*args, "doctor"])
    cli.main([*args, "setup"])
    cli.main([*args, "doctor"])
    assert "work-items" in {channel["name"] for channel in discord.channels.values()}
    assert '"missing_channels": []' in capsys.readouterr().out
