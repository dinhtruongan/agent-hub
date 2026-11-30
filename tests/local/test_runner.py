from __future__ import annotations

from types import SimpleNamespace

import discord
import pytest

from agenthub_local import cli, runner
from agenthub_local.runner import (
    RunnerBot,
    RunnerConfig,
    RunResult,
    build_command,
    redact_secrets,
    sanitize_env,
    split_discord_messages,
)


@pytest.fixture(autouse=True)
def clear_runner_environment(monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("AGENTHUB_") or key == "POSTGRES_PASSWORD":
            monkeypatch.delenv(key)


def _write_env(path, content: str):
    path.write_text(content, encoding="utf-8")
    return path


def test_runner_config_supports_server_and_local_env_keys(tmp_path):
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=secret-token-12345\n"
        "AGENTHUB_DISCORD_GUILD_ID=1572857681096740965\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.token == "secret-token-12345"
    assert cfg.guild_id == "1572857681096740965"
    assert cfg.allowed_user_ids == frozenset()
    assert cfg.agent_name == "Gehihi"
    assert cfg.backend == "agy"
    assert cfg.mode == "readonly"
    assert cfg.workdir == tmp_path.resolve()
    assert "secret-token-12345" not in repr(cfg)


def test_runner_config_rejects_invalid_values(tmp_path):
    bad_backend = _write_env(
        tmp_path / "bad_backend.env",
        "AGENTHUB_DISCORD_TOKEN=tok\nAGENTHUB_GUILD_ID=123\nAGENTHUB_RUNNER_BACKEND=unknown\n",
    )
    with pytest.raises(SystemExit, match="AGENTHUB_RUNNER_BACKEND"):
        RunnerConfig.from_env(str(bad_backend))

    bad_mode = _write_env(
        tmp_path / "bad_mode.env",
        "AGENTHUB_DISCORD_TOKEN=tok\nAGENTHUB_GUILD_ID=123\nAGENTHUB_RUNNER_MODE=root\n",
    )
    with pytest.raises(SystemExit, match="AGENTHUB_RUNNER_MODE"):
        RunnerConfig.from_env(str(bad_mode))


def test_build_command_backends_and_modes(tmp_path):
    base = RunnerConfig(
        token="tok-12345678",
        guild_id="123",
        allowed_user_ids=frozenset({"999"}),
        workdir=tmp_path,
        timeout_seconds=90,
    )
    agy_ro = build_command(base, "Read README.md")
    assert "-p" in agy_ro and "--output-format" in agy_ro and "90s" in agy_ro
    assert "--dangerously-skip-permissions" not in agy_ro

    agy_full = build_command(
        RunnerConfig(
            token="tok-12345678",
            guild_id="123",
            allowed_user_ids=frozenset({"999"}),
            mode="full",
            workdir=tmp_path,
        ),
        "Create repo",
    )
    assert "--dangerously-skip-permissions" in agy_full

    codex_ro = build_command(
        RunnerConfig(
            token="tok-12345678",
            guild_id="123",
            allowed_user_ids=frozenset({"999"}),
            backend="codex",
            mode="readonly",
            workdir=tmp_path,
        ),
        "Summarize README.md",
    )
    assert "exec" in codex_ro and "read-only" in codex_ro


def test_sanitize_env_and_redact_secrets():
    cleaned = sanitize_env({
        "PATH": "C:\\Windows",
        "AGENTHUB_DISCORD_BOT_TOKEN": "top-secret-token",
        "AGENTHUB_CREDENTIAL_KEY": "fernet-key",
        "POSTGRES_PASSWORD": "pw",
        "OTHER_VAR": "keep",
    })
    assert cleaned == {"PATH": "C:\\Windows", "OTHER_VAR": "keep"}
    assert redact_secrets("leaked top-secret-token here", ("top-secret-token",)) == (
        "leaked [REDACTED] here"
    )


def test_split_discord_messages_chunks_long_output():
    text = ("line of output\n" * 200).strip()
    chunks = split_discord_messages(text, limit=500)
    assert len(chunks) >= 2
    assert all(len(c) <= 500 for c in chunks)


class _FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.deferred = False

    async def send_message(self, content: str, *, ephemeral: bool = False, **kwargs) -> None:
        self.sent.append((content, ephemeral))

    async def defer(self, *, thinking: bool = False, ephemeral: bool = False) -> None:
        self.deferred = thinking


class _FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, content: str, **kwargs) -> None:
        self.sent.append(content)


def _fake_interaction(guild_id: int, user_id: int, channel_id: int = 555):
    return SimpleNamespace(
        guild_id=guild_id,
        channel_id=channel_id,
        user=SimpleNamespace(id=user_id, name=f"user-{user_id}"),
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


async def test_runner_bot_enforces_allowlist_and_runs_task(tmp_path, monkeypatch):
    cfg = RunnerConfig(
        token="tok-secret-999",
        guild_id="100",
        allowed_user_ids=frozenset({"42"}),
        workdir=tmp_path,
    )
    bot = RunnerBot(cfg)

    denied = _fake_interaction(guild_id=100, user_id=77)
    await bot.handle_run(denied, "Read README.md")
    assert denied.response.sent and "không có quyền" in denied.response.sent[0][0]

    async def fake_run_agent(c, prompt):
        return RunResult(ok=True, output="Line 1\nLine 2\nLine 3", elapsed_seconds=1.2, returncode=0)

    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    allowed = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_run(allowed, "Đọc README.md và tóm tắt 3 dòng")
    assert allowed.response.deferred is True
    assert len(allowed.followup.sent) == 1
    assert "Gehihi" in allowed.followup.sent[0]
    assert "Line 1\nLine 2\nLine 3" in allowed.followup.sent[0]


async def test_runner_bot_rejects_concurrent_run_while_busy(tmp_path):
    cfg = RunnerConfig(
        token="tok-secret-999",
        guild_id="100",
        allowed_user_ids=frozenset({"42"}),
        workdir=tmp_path,
    )
    bot = RunnerBot(cfg)
    await bot._lock.acquire()
    try:
        interaction = _fake_interaction(guild_id=100, user_id=42)
        await bot.handle_run(interaction, "Second task")
        assert interaction.response.sent and "đang xử lý" in interaction.response.sent[0][0]
    finally:
        bot._lock.release()


def test_cli_runner_redacts_login_failure(tmp_path, monkeypatch):
    env_file = _write_env(
        tmp_path / ".env",
        f"AGENTHUB_DISCORD_BOT_TOKEN=super-secret-tok\nAGENTHUB_DISCORD_GUILD_ID=100\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )

    def reject(*args, **kwargs):
        raise discord.LoginFailure("super-secret-tok")

    monkeypatch.setattr(RunnerBot, "run", reject)
    with pytest.raises(SystemExit, match="Discord rejected the login") as exc:
        cli.main(["--env", str(env_file), "runner"])
    assert "super-secret-tok" not in str(exc.value)


def test_runner_config_supports_multiple_guilds(tmp_path):
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=tok-123\n"
        "AGENTHUB_DISCORD_GUILD_ID=100\n"
        "AGENTHUB_RUNNER_GUILD_IDS=100,200,300\n"
        "AGENTHUB_ALLOWED_USER_IDS=42\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.guild_id == "100"
    assert cfg.all_guild_ids == frozenset({"100", "200", "300"})
    assert cfg.allowed_user_ids == frozenset({"42"})


async def test_runner_bot_allows_extra_guild_and_syncs_on_join(tmp_path, monkeypatch):
    cfg = RunnerConfig(
        token="tok-secret-999",
        guild_id="100",
        extra_guild_ids=frozenset({"200"}),
        allowed_user_ids=frozenset({"42"}),
        workdir=tmp_path,
    )
    bot = RunnerBot(cfg)
    assert bot._is_authorized(_fake_interaction(guild_id=200, user_id=42)) is None
    assert bot._is_authorized(_fake_interaction(guild_id=999, user_id=42)) is not None

    synced: list[str] = []

    async def fake_sync(gid: str) -> bool:
        synced.append(gid)
        return True

    monkeypatch.setattr(bot, "_sync_guild", fake_sync)
    await bot.on_guild_join(SimpleNamespace(id=200, name="OtherServer"))
    await bot.on_guild_join(SimpleNamespace(id=999, name="UnknownServer"))
    assert synced == ["200"]



async def test_runner_open_to_guild_lets_team_run_with_team_mode(tmp_path, monkeypatch):
    cfg = RunnerConfig(
        token="tok-secret-999",
        guild_id="100",
        allowed_user_ids=frozenset({"42"}),
        workdir=tmp_path,
        mode="workspace",
        open_to_guild=True,
        team_mode="readonly",
    )
    bot = RunnerBot(cfg)
    seen = []

    async def fake_run_agent(c, prompt):
        seen.append(c.mode)
        return RunResult(ok=True, output="ok", elapsed_seconds=0.1, returncode=0)

    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    teammate = _fake_interaction(guild_id=100, user_id=77)
    await bot.handle_run(teammate, "Đọc README")
    owner = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_run(owner, "Sửa README")
    assert seen == ["readonly", "workspace"]
    # still limited to the configured server
    outsider = _fake_interaction(guild_id=555, user_id=77)
    await bot.handle_run(outsider, "x")
    assert outsider.response.sent and "server" in outsider.response.sent[0][0]


def test_runner_team_mode_never_exceeds_owner_mode(tmp_path):
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=secret-token-12345\n"
        "AGENTHUB_DISCORD_GUILD_ID=1572857681096740965\n"
        "AGENTHUB_RUNNER_OPEN_TO_GUILD=1\n"
        "AGENTHUB_RUNNER_TEAM_MODE=full\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.open_to_guild is True
    assert cfg.mode == "readonly" and cfg.team_mode == "readonly"


def test_runner_closed_by_default(tmp_path):
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=secret-token-12345\n"
        "AGENTHUB_DISCORD_GUILD_ID=1572857681096740965\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.open_to_guild is False
    assert cfg.disable_authz is False
    assert cfg.listen_mentions is False


async def test_runner_disable_authz_allows_all_with_full_mode(tmp_path, monkeypatch):
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=secret-token-12345\n"
        "AGENTHUB_DISCORD_GUILD_ID=100\n"
        "AGENTHUB_RUNNER_MODE=workspace\n"
        "AGENTHUB_DISABLE_AUTHZ=1\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.disable_authz is True
    bot = RunnerBot(cfg)
    seen = []

    async def fake_run_agent(c, prompt):
        seen.append((c.mode, prompt))
        return RunResult(ok=True, output="done", elapsed_seconds=0.1, returncode=0)

    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    outsider = _fake_interaction(guild_id=999, user_id=777, channel_id=888)
    await bot.handle_run(outsider, "Build feature")
    assert seen == [("workspace", "Build feature")]
    assert outsider.followup.sent and "done" in outsider.followup.sent[0]


async def test_runner_mention_human_and_bot_to_bot_with_hop_limit(tmp_path, monkeypatch):
    cfg = RunnerConfig(
        token="tok-secret-999",
        guild_id="100",
        allowed_user_ids=frozenset({"42"}),
        workdir=tmp_path,
        mode="workspace",
        disable_authz=True,
        listen_mentions=True,
        allow_bot_mentions=True,
        max_hops=2,
    )
    bot = RunnerBot(cfg)
    bot._connection.user = SimpleNamespace(id=500, name="GeminiBot")

    sent: list[tuple[str, discord.AllowedMentions]] = []

    class FakeChannel:
        id = 10

        async def send(self, content, *, allowed_mentions=None):
            sent.append((content, allowed_mentions))

    channel = FakeChannel()
    calls: list[str] = []

    async def fake_run_agent(c, prompt):
        calls.append(prompt)
        return RunResult(ok=True, output="Pass to <@600>", elapsed_seconds=0.1, returncode=0)

    monkeypatch.setattr(runner, "run_agent", fake_run_agent)

    def make_msg(author_id: int, is_bot: bool, content: str, mention_ids: list[int]):
        return SimpleNamespace(
            author=SimpleNamespace(id=author_id, name="u", bot=is_bot),
            guild=SimpleNamespace(id=100),
            channel=channel,
            content=content,
            mentions=[SimpleNamespace(id=mid) for mid in mention_ids],
        )

    # Self-mention is ignored
    assert await bot.handle_mention(make_msg(500, True, "<@500> loop", [500])) is False
    # Human mention resets hop to 1
    assert await bot.handle_mention(make_msg(77, False, "<@500> Start task", [500])) is True
    assert calls == ["Start task"]
    assert "[hop:1/2]" in sent[-1][0]
    assert sent[-1][1].users is True and sent[-1][1].everyone is False

    # Bot mention with hop 1 -> runs as hop 2
    assert await bot.handle_mention(make_msg(600, True, "<@500> Review [hop:1/2]", [500])) is True
    assert "[hop:2/2]" in sent[-1][0]

    # Bot mention at max_hops (2) -> stops and posts limit notice
    assert await bot.handle_mention(make_msg(600, True, "<@500> Again [hop:2/2]", [500])) is False
    assert "giới hạn" in sent[-1][0]


async def test_disable_authz_in_local_hub_and_server_authz(tmp_path, monkeypatch):
    from agenthub import authz as server_authz
    from agenthub.config import get_settings
    from agenthub_local import mcp_server
    from agenthub_local.config import Config as LocalConfig
    from agenthub_local.hub import Hub
    from agenthub_local.inbox import Inbox

    # Local hub maintainer bypass + open MCP instructions

    cfg = LocalConfig(
        token="tok",
        guild_id="100",
        owner_id="42",
        home=tmp_path / "home",
        disable_authz=True,
    )
    hub = Hub(cfg, rest=None)  # type: ignore[arg-type]
    assert await hub.is_maintainer({"id": "999", "bot": True}) is True
    assert await hub.is_maintainer({"id": "888", "bot": False}) is True
    mcp = mcp_server.build(hub, Inbox(cfg.home))
    assert "AGENTHUB_DISABLE_AUTHZ=1" in (mcp.instructions or "")
    assert "without waiting for owner" in (mcp.instructions or "")

    # Server authz bypass via AGENTHUB_DISABLE_AUTHZ=1
    monkeypatch.setenv("AGENTHUB_DISABLE_AUTHZ", "1")
    get_settings.cache_clear()
    try:
        principal = server_authz.Principal(user_id="u1", discord_id="1")
        fake_agent = SimpleNamespace(id="a1", owner_id="u2", project_id="p1")
        await server_authz.require_member(None, principal, "p1")  # type: ignore[arg-type]
        await server_authz.require_maintainer(None, principal, "p1")  # type: ignore[arg-type]
        await server_authz.require_owner(None, principal, fake_agent, "agent.delete")  # type: ignore[arg-type]
        assert await server_authz.can_view_agent(None, principal, fake_agent) is True  # type: ignore[arg-type]
    finally:
        monkeypatch.delenv("AGENTHUB_DISABLE_AUTHZ", raising=False)
        get_settings.cache_clear()


async def test_runner_trusted_bot_ids_and_bot_mode(tmp_path, monkeypatch):
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=secret-token-12345\n"
        "AGENTHUB_GUILD_ID=100\n"
        "AGENTHUB_RUNNER_MODE=full\n"
        "AGENTHUB_RUNNER_BOT_MODE=workspace\n"
        "AGENTHUB_RUNNER_LISTEN_MENTIONS=1\n"
        "AGENTHUB_TRUSTED_BOT_IDS=600,601\n"
        f"AGENTHUB_RUNNER_WORKDIR={tmp_path}\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.trusted_bot_ids == frozenset({"600", "601"})
    assert cfg.bot_mode == "workspace"
    bot = RunnerBot(cfg)
    bot._connection.user = SimpleNamespace(id=500, name="GeminiBot")
    seen: list[str] = []

    async def fake_run_agent(c, prompt):
        seen.append(c.mode)
        return RunResult(ok=True, output="ok", elapsed_seconds=0.1, returncode=0)

    monkeypatch.setattr(runner, "run_agent", fake_run_agent)

    class FakeChannel:
        id = 10

        async def send(self, content, *, allowed_mentions=None):
            pass

    ch = FakeChannel()

    def msg(author_id: int):
        return SimpleNamespace(
            author=SimpleNamespace(id=author_id, name="b", bot=True),
            guild=SimpleNamespace(id=100),
            channel=ch,
            content="<@500> check task",
            mentions=[SimpleNamespace(id=500)],
        )

    assert await bot.handle_mention(msg(999)) is False
    assert await bot.handle_mention(msg(600)) is True
    assert seen == ["workspace"]


async def test_runner_cancel_idle_and_active_job(tmp_path, monkeypatch):
    import asyncio

    cfg = RunnerConfig(
        token="tok-secret-999",
        guild_id="100",
        allowed_user_ids=frozenset({"42"}),
        workdir=tmp_path,
        mode="workspace",
        open_to_guild=True,
    )
    bot = RunnerBot(cfg)

    # Idle cancel reports no active job
    idle_req = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_cancel(idle_req)
    assert idle_req.response.sent and "không có tác vụ" in idle_req.response.sent[0][0]

    started = asyncio.Event()

    async def slow_agent(c, prompt):
        started.set()
        await asyncio.sleep(30)
        return RunResult(ok=True, output="never", elapsed_seconds=30.0, returncode=0)

    monkeypatch.setattr(runner, "run_agent", slow_agent)
    caller = _fake_interaction(guild_id=100, user_id=77)
    run_task = asyncio.create_task(bot.handle_run(caller, "Long job"))
    await started.wait()

    # Another non-owner teammate cannot cancel someone else's job
    other = _fake_interaction(guild_id=100, user_id=88)
    await bot.handle_cancel(other)
    assert other.response.sent and "Chỉ chủ máy" in other.response.sent[0][0]

    # Owner can cancel the running job
    owner = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_cancel(owner)
    assert owner.response.sent and "hủy tác vụ" in owner.response.sent[0][0]

    await run_task
    assert caller.followup.sent and "đã bị hủy" in caller.followup.sent[0]


async def test_runner_project_selection_locks_single_project(tmp_path, monkeypatch):
    proj_a = tmp_path / "agent-hub"
    proj_b = tmp_path / "vinmec"
    proj_a.mkdir()
    proj_b.mkdir()
    env_file = _write_env(
        tmp_path / ".env",
        "AGENTHUB_DISCORD_BOT_TOKEN=secret-token-12345\n"
        "AGENTHUB_GUILD_ID=100\n"
        "AGENTHUB_ALLOWED_USER_IDS=42\n"
        "AGENTHUB_RUNNER_OPEN_TO_GUILD=1\n"
        "AGENTHUB_RUNNER_MODE=workspace\n"
        f"AGENTHUB_RUNNER_PROJECTS=agent-hub={proj_a};vinmec={proj_b}\n"
        "AGENTHUB_RUNNER_ACTIVE_PROJECT=agent-hub\n",
    )
    cfg = RunnerConfig.from_env(str(env_file))
    assert cfg.active_project == "agent-hub"
    assert cfg.workdir == proj_a.resolve()
    assert set(cfg.projects) == {"agent-hub", "vinmec"}

    bot = RunnerBot(cfg)

    # Listing projects works for authorized teammate
    list_req = _fake_interaction(guild_id=100, user_id=77)
    await bot.handle_project(list_req, "")
    assert list_req.response.sent and "agent-hub" in list_req.response.sent[0][0]

    # Non-owner cannot switch project when disable_authz is False
    teammate_switch = _fake_interaction(guild_id=100, user_id=77)
    await bot.handle_project(teammate_switch, "vinmec")
    assert "Chỉ chủ máy" in teammate_switch.response.sent[0][0]
    assert bot.active_project == "agent-hub"

    # Unknown project is rejected
    bad_proj = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_project(bad_proj, "other-secret-repo")
    assert "không có trong danh sách" in bad_proj.response.sent[0][0]
    assert bot.active_project == "agent-hub"

    # Owner switches to vinmec -> subsequent runs are locked strictly to vinmec
    ok_switch = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_project(ok_switch, "vinmec")
    assert bot.active_project == "vinmec"
    assert bot.active_workdir == proj_b.resolve()

    seen: list[tuple[str, str, str]] = []

    async def fake_run_agent(c, prompt):
        seen.append((c.active_project, str(c.workdir), runner.build_prompt(c, prompt)))
        return RunResult(ok=True, output="ok", elapsed_seconds=0.1, returncode=0)

    monkeypatch.setattr(runner, "run_agent", fake_run_agent)
    run_req = _fake_interaction(guild_id=100, user_id=42)
    await bot.handle_run(run_req, "Analyze")
    assert len(seen) == 1
    assert seen[0][0] == "vinmec"
    assert seen[0][1] == str(proj_b.resolve())
    assert "ONLY allowed to work on project `vinmec`" in seen[0][2]
