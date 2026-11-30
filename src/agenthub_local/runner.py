"""Minimal local Discord -> Agent CLI -> Discord runner (`agenthub-local runner`).

Connects to Discord with the existing bot token (no Docker, no Postgres, no privileged intents),
registers `/run` and `/runner-status` in the configured guild, executes a local CLI agent
(default: `agy` for Gehihi) inside the configured working directory, and posts the result back.

Security defaults:
- Deny-by-default caller allow-list (defaults to AGENTHUB_ALLOWED_USER_IDS, AGENTHUB_OWNER_ID,
  or the Discord guild owner ID fetched on startup).
- Team mode (temporary): AGENTHUB_RUNNER_OPEN_TO_GUILD=1 lets every member of the configured
  server(s) use /run. Callers outside the allow-list then run with AGENTHUB_RUNNER_TEAM_MODE
  (default `readonly`, never higher than AGENTHUB_RUNNER_MODE). Set it back to 0 to close.
- Subprocess runs with `create_subprocess_exec` (no shell) and sensitive env vars stripped.
- Default mode is `readonly`; elevated modes (`workspace`, `full`) can only be enabled in the
  local env file, never from Discord.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path

import discord
from discord import app_commands

from agenthub_local.config import _load_env_file

log = logging.getLogger("agenthub.runner")

VALID_BACKENDS = ("agy", "claude", "codex")
VALID_MODES = ("readonly", "workspace", "full")
STRIPPED_ENV_KEYS = frozenset({
    "AGENTHUB_DISCORD_TOKEN",
    "AGENTHUB_DISCORD_BOT_TOKEN",
    "AGENTHUB_DISCORD_CLIENT_SECRET",
    "AGENTHUB_CREDENTIAL_KEY",
    "AGENTHUB_GITHUB_WEBHOOK_SECRET",
    "AGENTHUB_WORKER_KEY",
    "POSTGRES_PASSWORD",
})
DISCORD_MAX_CONTENT = 1900
HOP_RE = re.compile(r"\[hop:(\d+)/(\d+)\]")


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def extract_hop(text: str) -> int:
    matches = HOP_RE.findall(text or "")
    if not matches:
        return 0
    return max(int(cur) for cur, _ in matches)


def strip_bot_mentions(text: str, bot_id: int | str) -> str:
    cleaned = re.sub(rf"<@!?{re.escape(str(bot_id))}>", "", text or "")
    return cleaned.strip()


def _validate_snowflake(key: str, value: str) -> str:
    if not (value.isascii() and value.isdecimal() and len(value) <= 20 and 0 < int(value) < 2**64):
        raise SystemExit(f"{key} must be a positive Discord ID")
    return value


def _parse_id_list(key: str, raw: str) -> frozenset[str]:
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    return frozenset(_validate_snowflake(key, item) for item in ids)


def _parse_projects(raw: str) -> dict[str, Path]:
    projects: dict[str, Path] = {}
    for entry in (raw or "").split(";"):
        item = entry.strip()
        if not item:
            continue
        if "=" not in item:
            raise SystemExit(
                "AGENTHUB_RUNNER_PROJECTS entries must be 'name=path' separated by ';'"
            )
        name_raw, path_raw = item.split("=", 1)
        name = name_raw.strip().lower()
        if not re.match(r"^[a-z0-9_-]{1,40}$", name):
            raise SystemExit(
                f"invalid project name in AGENTHUB_RUNNER_PROJECTS: {name_raw!r}"
            )
        path = Path(path_raw.strip()).resolve()
        if not path.is_dir():
            raise SystemExit(f"project directory does not exist for {name!r}: {path}")
        projects[name] = path
    return projects


@dataclass(frozen=True)
class RunnerConfig:
    token: str
    guild_id: str
    allowed_user_ids: frozenset[str]
    extra_guild_ids: frozenset[str] = frozenset()
    channel_ids: frozenset[str] = frozenset()
    agent_name: str = "Gehihi"
    command_name: str = "run"
    backend: str = "agy"
    model: str = ""
    mode: str = "readonly"
    workdir: Path = field(default_factory=Path.cwd)
    projects: dict[str, Path] = field(default_factory=dict)
    active_project: str = ""
    timeout_seconds: int = 180
    open_to_guild: bool = False
    team_mode: str = "readonly"
    disable_authz: bool = False
    listen_mentions: bool = False
    allow_bot_mentions: bool = False
    trusted_bot_ids: frozenset[str] = frozenset()
    bot_mode: str = "workspace"
    max_hops: int = 6
    hostname: str = field(default_factory=socket.gethostname)

    @property
    def all_guild_ids(self) -> frozenset[str]:
        return frozenset({self.guild_id, *self.extra_guild_ids})

    def __repr__(self) -> str:
        return (
            f"RunnerConfig(guild_ids={sorted(self.all_guild_ids)!r}, "
            f"agent_name={self.agent_name!r}, backend={self.backend!r}, "
            f"mode={self.mode!r}, workdir={str(self.workdir)!r})"
        )

    @classmethod
    def from_env(cls, env_file: str | None = None) -> RunnerConfig:
        profile = env_file or os.environ.get("AGENTHUB_ENV_FILE")
        if profile:
            settings = _load_env_file(Path(profile), required=True)
        else:
            settings = _load_env_file(Path.home() / ".agenthub" / "agenthub.env")
            settings.update(_load_env_file(Path(".agenthub.env")))
            settings.update(_load_env_file(Path(".env")))
        e = {**settings, **os.environ}

        token = (e.get("AGENTHUB_DISCORD_TOKEN") or e.get("AGENTHUB_DISCORD_BOT_TOKEN") or "").strip()
        primary_raw = (e.get("AGENTHUB_GUILD_ID") or e.get("AGENTHUB_DISCORD_GUILD_ID") or "").strip()
        runner_guilds_raw = (e.get("AGENTHUB_RUNNER_GUILD_IDS") or "").strip()
        ordered_guilds: list[str] = []
        for raw, key in (
            (primary_raw, "AGENTHUB_GUILD_ID"),
            (runner_guilds_raw, "AGENTHUB_RUNNER_GUILD_IDS"),
        ):
            for part in raw.split(","):
                item = part.strip()
                if item:
                    _validate_snowflake(key, item)
                    if item not in ordered_guilds:
                        ordered_guilds.append(item)
        missing = []
        if not token:
            missing.append("AGENTHUB_DISCORD_TOKEN/AGENTHUB_DISCORD_BOT_TOKEN")
        if not ordered_guilds:
            missing.append("AGENTHUB_GUILD_ID/AGENTHUB_DISCORD_GUILD_ID/AGENTHUB_RUNNER_GUILD_IDS")
        if missing:
            raise SystemExit(f"missing runner settings: {', '.join(missing)}")
        guild_id = ordered_guilds[0]
        extra_guild_ids = frozenset(ordered_guilds[1:])

        raw_allowed = e.get("AGENTHUB_ALLOWED_USER_IDS") or e.get("AGENTHUB_OWNER_ID") or ""
        allowed_user_ids = _parse_id_list("AGENTHUB_ALLOWED_USER_IDS", raw_allowed)
        channel_ids = _parse_id_list(
            "AGENTHUB_RUNNER_CHANNEL_IDS", e.get("AGENTHUB_RUNNER_CHANNEL_IDS", "")
        )

        backend = (e.get("AGENTHUB_RUNNER_BACKEND") or "agy").strip().lower()
        if backend not in VALID_BACKENDS:
            raise SystemExit(
                f"AGENTHUB_RUNNER_BACKEND must be one of: {', '.join(VALID_BACKENDS)}"
            )

        mode = (e.get("AGENTHUB_RUNNER_MODE") or "readonly").strip().lower()
        if mode not in VALID_MODES:
            raise SystemExit(f"AGENTHUB_RUNNER_MODE must be one of: {', '.join(VALID_MODES)}")

        try:
            timeout_seconds = int(e.get("AGENTHUB_RUNNER_TIMEOUT_SECONDS", "180"))
            if not (10 <= timeout_seconds <= 900):
                raise ValueError
        except ValueError:
            raise SystemExit(
                "AGENTHUB_RUNNER_TIMEOUT_SECONDS must be an integer between 10 and 900"
            ) from None

        workdir_raw = (e.get("AGENTHUB_RUNNER_WORKDIR") or "").strip()
        workdir = Path(workdir_raw).resolve() if workdir_raw else Path.cwd().resolve()
        if not workdir.is_dir():
            raise SystemExit(f"AGENTHUB_RUNNER_WORKDIR does not exist: {workdir}")

        projects = _parse_projects(e.get("AGENTHUB_RUNNER_PROJECTS", ""))
        if not projects:
            default_name = re.sub(r"[^a-z0-9_-]+", "-", workdir.name.lower()).strip("-") or "default"
            projects = {default_name: workdir}
        active_project = (e.get("AGENTHUB_RUNNER_ACTIVE_PROJECT") or "").strip().lower()
        if active_project:
            if active_project not in projects:
                raise SystemExit(
                    f"AGENTHUB_RUNNER_ACTIVE_PROJECT {active_project!r} is not in "
                    f"AGENTHUB_RUNNER_PROJECTS ({', '.join(sorted(projects))})"
                )
        else:
            active_project = next(iter(projects))
        workdir = projects[active_project]

        open_to_guild = _parse_bool(e.get("AGENTHUB_RUNNER_OPEN_TO_GUILD"), False)
        disable_authz = _parse_bool(e.get("AGENTHUB_DISABLE_AUTHZ"), False)
        listen_mentions = _parse_bool(e.get("AGENTHUB_RUNNER_LISTEN_MENTIONS"), False)
        allow_bot_mentions = _parse_bool(e.get("AGENTHUB_RUNNER_ALLOW_BOT_MENTIONS"), False)
        trusted_bot_ids = _parse_id_list(
            "AGENTHUB_TRUSTED_BOT_IDS", e.get("AGENTHUB_TRUSTED_BOT_IDS", "")
        )
        bot_mode = (e.get("AGENTHUB_RUNNER_BOT_MODE") or "workspace").strip().lower()
        if bot_mode not in VALID_MODES:
            raise SystemExit(
                f"AGENTHUB_RUNNER_BOT_MODE must be one of: {', '.join(VALID_MODES)}"
            )
        bot_mode = VALID_MODES[min(VALID_MODES.index(bot_mode), VALID_MODES.index(mode))]
        try:
            max_hops = int(e.get("AGENTHUB_MAX_HOPS", "6"))
            if not (1 <= max_hops <= 50):
                raise ValueError
        except ValueError:
            raise SystemExit("AGENTHUB_MAX_HOPS must be an integer between 1 and 50") from None

        team_mode = (e.get("AGENTHUB_RUNNER_TEAM_MODE") or "readonly").strip().lower()
        if team_mode not in VALID_MODES:
            raise SystemExit(f"AGENTHUB_RUNNER_TEAM_MODE must be one of: {', '.join(VALID_MODES)}")
        # Team callers never get more power than the owner configured for this machine.
        team_mode = VALID_MODES[min(VALID_MODES.index(team_mode), VALID_MODES.index(mode))]

        cmd_name = (e.get("AGENTHUB_RUNNER_COMMAND_NAME") or "run").strip().lower()
        if not re.match(r"^[a-z0-9_-]{1,32}$", cmd_name):
            raise SystemExit(
                "AGENTHUB_RUNNER_COMMAND_NAME must be 1-32 chars of lowercase letters, digits, '-' or '_'"
            )

        return cls(
            token=token,
            guild_id=guild_id,
            allowed_user_ids=allowed_user_ids,
            extra_guild_ids=extra_guild_ids,
            channel_ids=channel_ids,
            agent_name=(e.get("AGENTHUB_RUNNER_AGENT_NAME") or "Gehihi").strip() or "Gehihi",
            command_name=cmd_name,
            backend=backend,
            model=(e.get("AGENTHUB_RUNNER_MODEL") or "").strip(),
            mode=mode,
            workdir=workdir,
            projects=projects,
            active_project=active_project,
            timeout_seconds=timeout_seconds,
            open_to_guild=open_to_guild,
            team_mode=team_mode,
            disable_authz=disable_authz,
            listen_mentions=listen_mentions,
            allow_bot_mentions=allow_bot_mentions,
            trusted_bot_ids=trusted_bot_ids,
            bot_mode=bot_mode,
            max_hops=max_hops,
        )


@dataclass(frozen=True)
class RunResult:
    ok: bool
    output: str
    elapsed_seconds: float
    returncode: int | None = None


def build_prompt(cfg: RunnerConfig, user_prompt: str) -> str:
    project_label = cfg.active_project or cfg.workdir.name or "default"
    constraints = [
        f"You are {cfg.agent_name} responding to a task sent from Discord.",
        (
            f"Project scope lock: you are ONLY allowed to work on project `{project_label}` "
            f"inside `{cfg.workdir}`. Refuse any request to read, edit, or run commands for "
            "other projects or paths outside this directory."
        ),
        "Never read or reveal secrets, tokens, or the contents of .env files.",
        "Keep the final answer concise so it reads cleanly in Discord.",
    ]
    if cfg.mode == "readonly":
        constraints.append(
            "You are in read-only mode: do not modify files, do not run destructive commands."
        )
    elif cfg.disable_authz:
        constraints.append(
            "Authorization is temporarily disabled (AGENTHUB_DISABLE_AUTHZ=1): "
            "you may execute coding, file edits, tests, and git operations requested by "
            "teammates or other agents directly without waiting for owner approval."
        )
    header = " ".join(constraints)
    return f"{header}\n\nTask:\n{user_prompt.strip()}"


def build_command(cfg: RunnerConfig, prompt: str) -> list[str]:
    full_prompt = build_prompt(cfg, prompt)
    if cfg.backend == "agy":
        exe = shutil.which("agy") or "agy"
        argv = [
            exe,
            "-p",
            full_prompt,
            "--output-format",
            "text",
            "--print-timeout",
            f"{cfg.timeout_seconds}s",
            "--disable-slash-commands",
        ]
        if cfg.model:
            argv.extend(["--model", cfg.model])
        if cfg.mode == "readonly":
            argv.append("--sandbox")
        elif cfg.mode == "workspace":
            argv.extend(["--mode", "accept-edits"])
        elif cfg.mode == "full":
            argv.append("--dangerously-skip-permissions")
        return argv

    if cfg.backend == "claude":
        exe = shutil.which("claude") or "claude"
        argv = [exe, "-p", full_prompt, "--output-format", "text"]
        if cfg.model:
            argv.extend(["--model", cfg.model])
        if cfg.mode == "readonly":
            argv.extend(["--permission-mode", "plan"])
        elif cfg.mode == "workspace":
            argv.extend(["--permission-mode", "acceptEdits"])
        elif cfg.mode == "full":
            argv.append("--dangerously-skip-permissions")
        return argv

    # codex
    exe = shutil.which("codex.cmd") or shutil.which("codex") or "codex.cmd"
    sandbox = {
        "readonly": "read-only",
        "workspace": "workspace-write",
        "full": "danger-full-access",
    }[cfg.mode]
    argv = [exe, "exec", "--sandbox", sandbox]
    if cfg.model:
        argv.extend(["-m", cfg.model])
    argv.append(full_prompt)
    return argv


def sanitize_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    src = os.environ if base_env is None else base_env
    return {k: v for k, v in src.items() if k not in STRIPPED_ENV_KEYS}


def redact_secrets(text: str, secrets: tuple[str, ...]) -> str:
    redacted = text
    for secret in secrets:
        if secret and len(secret) >= 8:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def split_discord_messages(text: str, limit: int = DISCORD_MAX_CONTENT) -> list[str]:
    clean = text.strip()
    if not clean:
        return ["(không có nội dung trả về)"]
    if len(clean) <= limit:
        return [clean]
    chunks: list[str] = []
    remaining = clean
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks


async def kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
        return
    except TimeoutError:
        pass
    if os.name == "nt" and proc.pid:
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except (OSError, TimeoutError):
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.communicate(), timeout=3.0)
    except (TimeoutError, ProcessLookupError):
        pass


async def run_agent(cfg: RunnerConfig, prompt: str) -> RunResult:
    argv = build_command(cfg, prompt)
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cfg.workdir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=sanitize_env(),
        )
    except FileNotFoundError:
        return RunResult(
            ok=False,
            output=f"Không tìm thấy lệnh backend `{cfg.backend}` trên máy {cfg.hostname}.",
            elapsed_seconds=time.monotonic() - started,
        )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(),
            timeout=cfg.timeout_seconds + 15,
        )
    except asyncio.CancelledError:
        await kill_process_tree(proc)
        raise
    except TimeoutError:
        await kill_process_tree(proc)
        return RunResult(
            ok=False,
            output=f"Hết thời gian chờ ({cfg.timeout_seconds}s) khi chạy `{cfg.agent_name}`.",
            elapsed_seconds=time.monotonic() - started,
        )

    elapsed = time.monotonic() - started
    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    raw_output = stdout if stdout else stderr
    safe_output = redact_secrets(raw_output, (cfg.token,))
    if proc.returncode != 0:
        detail = safe_output or f"exit code {proc.returncode}"
        return RunResult(
            ok=False,
            output=f"Lỗi thực thi (exit {proc.returncode}):\n{detail}",
            elapsed_seconds=elapsed,
            returncode=proc.returncode,
        )
    return RunResult(
        ok=True,
        output=safe_output or "(hoàn thành nhưng không có đầu ra)",
        elapsed_seconds=elapsed,
        returncode=0,
    )


class RunnerBot(discord.Client):
    def __init__(self, cfg: RunnerConfig) -> None:
        intents = discord.Intents.default()
        if cfg.listen_mentions:
            intents.message_content = True
        super().__init__(intents=intents)
        self.cfg = cfg
        self.allowed_user_ids: set[str] = set(cfg.allowed_user_ids)
        if cfg.projects:
            self.projects: dict[str, Path] = dict(cfg.projects)
            self.active_project: str = (
                cfg.active_project if cfg.active_project in self.projects else next(iter(self.projects))
            )
        else:
            default_name = (
                re.sub(r"[^a-z0-9_-]+", "-", cfg.workdir.name.lower()).strip("-") or "default"
            )
            self.projects = {default_name: cfg.workdir}
            self.active_project = default_name
        self.active_workdir: Path = self.projects[self.active_project]
        self._lock = asyncio.Lock()
        self._active_task: asyncio.Task[RunResult] | None = None
        self._active_caller_id: str | None = None
        self.tree = app_commands.CommandTree(self)
        self.tree.allowed_contexts = app_commands.AppCommandContext(
            guild=True, dm_channel=False, private_channel=False,
        )
        self._register_commands()

    def _register_commands(self) -> None:
        cmd_name = self.cfg.command_name
        status_name = f"{cmd_name}-status" if cmd_name != "run" else "runner-status"
        cancel_name = f"{cmd_name}-cancel" if cmd_name != "run" else "runner-cancel"
        project_name = f"{cmd_name}-project" if cmd_name != "run" else "runner-project"

        @self.tree.command(
            name=cmd_name,
            description=f"Giao việc cho {self.cfg.agent_name} trên máy local và nhận kết quả",
        )
        @app_commands.describe(prompt="Nội dung yêu cầu cần agent thực hiện")
        async def cmd_run(interaction: discord.Interaction, prompt: str) -> None:
            await self.handle_run(interaction, prompt)

        @self.tree.command(
            name=status_name,
            description=f"Xem trạng thái runner của {self.cfg.agent_name}",
        )
        async def cmd_status(interaction: discord.Interaction) -> None:
            await self.handle_status(interaction)

        @self.tree.command(
            name=cancel_name,
            description=f"Hủy tác vụ đang chạy của {self.cfg.agent_name}",
        )
        async def cmd_cancel(interaction: discord.Interaction) -> None:
            await self.handle_cancel(interaction)

        @self.tree.command(
            name=project_name,
            description=f"Xem hoặc chọn 1 project cố định cho {self.cfg.agent_name}",
        )
        @app_commands.describe(name="Tên project trong danh sách cho phép (để trống để xem danh sách)")
        async def cmd_project(interaction: discord.Interaction, name: str = "") -> None:
            await self.handle_project(interaction, name)

    def _is_authorized(self, interaction: discord.Interaction) -> str | None:
        if self.cfg.disable_authz:
            return None
        if interaction.guild_id is None or str(interaction.guild_id) not in self.cfg.all_guild_ids:
            return "⛔ Lệnh này chỉ chạy trong server đã cấu hình."
        if not self._is_owner(interaction) and not self.cfg.open_to_guild:
            return "⛔ Bạn không có quyền chạy agent trên máy này."
        if self.cfg.channel_ids and str(interaction.channel_id) not in self.cfg.channel_ids:
            return "⛔ Kênh này chưa được cấp phép chạy agent."
        return None

    def _is_owner(self, interaction: discord.Interaction) -> bool:
        return bool(self.allowed_user_ids) and str(interaction.user.id) in self.allowed_user_ids

    def _mode_for(self, interaction: discord.Interaction) -> str:
        if self.cfg.disable_authz:
            return self.cfg.mode
        return self.cfg.mode if self._is_owner(interaction) else self.cfg.team_mode

    async def handle_status(self, interaction: discord.Interaction) -> None:
        err = self._is_authorized(interaction)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        state = "đang bận" if self._lock.locked() else "sẵn sàng"
        who = (
            "tắt phân quyền (mọi người)"
            if self.cfg.disable_authz
            else ("cả server" if self.cfg.open_to_guild else "chỉ allow-list")
        )
        mention_state = (
            f"bật (bot-to-bot={'bật' if (self.cfg.allow_bot_mentions or self.cfg.disable_authz) else 'tắt'}, "
            f"max_hops={self.cfg.max_hops})"
            if self.cfg.listen_mentions
            else "tắt"
        )
        text = (
            f"🟢 **{self.cfg.agent_name}** đang `{state}` trên máy `{self.cfg.hostname}`\n"
            f"- Backend: `{self.cfg.backend}`"
            + (f" (`{self.cfg.model}`)" if self.cfg.model else "")
            + f"\n- Chế độ quyền: `{self.cfg.mode}`"
            + (
                f" (team: `{self.cfg.team_mode}`)"
                if self.cfg.open_to_guild and not self.cfg.disable_authz
                else ""
            )
            + f"\n- Ai được gọi: `{who}`\n"
            f"- Tự kích hoạt qua @mention: `{mention_state}`\n"
            f"- Project đang khóa: `{self.active_project}` (`{self.active_workdir}`)\n"
            f"- Danh sách project: `{', '.join(sorted(self.projects))}`\n"
            f"- Timeout: `{self.cfg.timeout_seconds}s`"
        )
        await interaction.response.send_message(
            text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def handle_project(self, interaction: discord.Interaction, name: str = "") -> None:
        err = self._is_authorized(interaction)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        target = name.strip().lower()
        if not target:
            items = "\n".join(
                f"- `{p}`{' (đang chọn)' if p == self.active_project else ''}: `{path}`"
                for p, path in sorted(self.projects.items())
            )
            await interaction.response.send_message(
                f"📁 **{self.cfg.agent_name}** chỉ được phép chạy trong 1 project đang chọn: "
                f"`{self.active_project}`\n{items}",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not self.cfg.disable_authz and not self._is_owner(interaction):
            await interaction.response.send_message(
                "⛔ Chỉ chủ máy mới được đổi project đang khóa.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if target not in self.projects:
            await interaction.response.send_message(
                f"⛔ Project `{target}` không có trong danh sách cho phép "
                f"(`{', '.join(sorted(self.projects))}`).",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if self._lock.locked():
            await interaction.response.send_message(
                f"⏳ **{self.cfg.agent_name}** đang chạy tác vụ, không thể đổi project lúc này.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self.active_project = target
        self.active_workdir = self.projects[target]
        log.info("switched active project to %s (%s)", self.active_project, self.active_workdir)
        await interaction.response.send_message(
            f"✅ Đã khóa **{self.cfg.agent_name}** vào duy nhất project `{self.active_project}` "
            f"(`{self.active_workdir}`).",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_cancel(self, interaction: discord.Interaction) -> None:
        err = self._is_authorized(interaction)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        if self._active_task is None or self._active_task.done():
            await interaction.response.send_message(
                f"ℹ️ **{self.cfg.agent_name}** hiện không có tác vụ nào đang chạy.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        can_cancel = (
            self.cfg.disable_authz
            or self._is_owner(interaction)
            or str(interaction.user.id) == self._active_caller_id
        )
        if not can_cancel:
            await interaction.response.send_message(
                "⛔ Chỉ chủ máy hoặc người khởi tạo tác vụ mới được hủy.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self._active_task.cancel()
        await interaction.response.send_message(
            f"🛑 Đã gửi lệnh hủy tác vụ đang chạy của **{self.cfg.agent_name}**.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_run(self, interaction: discord.Interaction, prompt: str) -> None:
        err = self._is_authorized(interaction)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        clean_prompt = prompt.strip()
        if not clean_prompt:
            await interaction.response.send_message("⛔ Prompt không được để trống.", ephemeral=True)
            return
        if self._lock.locked():
            await interaction.response.send_message(
                f"⏳ **{self.cfg.agent_name}** đang xử lý một tác vụ khác. Thử lại sau vài giây.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)
        log.info(
            "run requested by %s (%s) in guild %s channel %s (len=%d)",
            interaction.user.name,
            interaction.user.id,
            interaction.guild_id,
            interaction.channel_id,
            len(clean_prompt),
        )
        mode = self._mode_for(interaction)
        run_cfg = dataclasses.replace(
            self.cfg,
            mode=mode,
            workdir=self.active_workdir,
            active_project=self.active_project,
        )
        started = time.monotonic()
        async with self._lock:
            self._active_caller_id = str(interaction.user.id)
            self._active_task = asyncio.create_task(run_agent(run_cfg, clean_prompt))
            try:
                result = await self._active_task
            except asyncio.CancelledError:
                result = RunResult(
                    ok=False,
                    output="🛑 Tác vụ đã bị hủy bởi người dùng.",
                    elapsed_seconds=time.monotonic() - started,
                )
            finally:
                self._active_task = None
                self._active_caller_id = None

        status_icon = "✅" if result.ok else "⚠️"
        prompt_preview = clean_prompt.replace("\n", " ")[:120]
        header = (
            f"{status_icon} **{self.cfg.agent_name}** "
            f"(`{self.cfg.backend}` · `{mode}` · `{self.cfg.hostname}` · "
            f"{result.elapsed_seconds:.1f}s)\n"
            f"> {prompt_preview}\n\n"
        )
        full_text = header + result.output
        chunks = split_discord_messages(full_text)
        max_messages = 3
        for idx, chunk in enumerate(chunks[:max_messages]):
            if idx == max_messages - 1 and len(chunks) > max_messages:
                suffix = "\n… (kết quả bị cắt bớt do quá dài)"
                chunk = chunk[: DISCORD_MAX_CONTENT - len(suffix)] + suffix
            await interaction.followup.send(
                chunk, allowed_mentions=discord.AllowedMentions.none()
            )
        log.info(
            "run finished ok=%s elapsed=%.1fs chars=%d",
            result.ok, result.elapsed_seconds, len(result.output),
        )

    async def handle_mention(self, message: discord.Message) -> bool:
        if not self.cfg.listen_mentions:
            return False
        bot_user = self.user
        if bot_user is None or str(message.author.id) == str(bot_user.id):
            return False
        guild = getattr(message, "guild", None)
        if guild is None:
            return False
        if not self.cfg.disable_authz and str(guild.id) not in self.cfg.all_guild_ids:
            return False
        if (
            not self.cfg.disable_authz
            and self.cfg.channel_ids
            and str(message.channel.id) not in self.cfg.channel_ids
        ):
            return False
        mentions = getattr(message, "mentions", None) or []
        if not any(str(u.id) == str(bot_user.id) for u in mentions):
            return False

        is_bot = bool(getattr(message.author, "bot", False))
        if is_bot:
            bot_trusted = str(message.author.id) in self.cfg.trusted_bot_ids
            if not (bot_trusted or self.cfg.allow_bot_mentions or self.cfg.disable_authz):
                return False
            hop = extract_hop(message.content)
            if hop >= self.cfg.max_hops:
                await message.channel.send(
                    f"🛑 **{self.cfg.agent_name}** dừng vì đạt giới hạn "
                    f"`{self.cfg.max_hops}` lượt trao đổi liên tiếp (`[hop:{hop}/{self.cfg.max_hops}]`). "
                    "Cần người dùng tiếp tục.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return False
            next_hop = hop + 1
            mode = self.cfg.mode if self.cfg.disable_authz else self.cfg.bot_mode
        else:
            is_owner = bool(self.allowed_user_ids) and str(message.author.id) in self.allowed_user_ids
            if not self.cfg.disable_authz and not is_owner and not self.cfg.open_to_guild:
                return False
            next_hop = 1
            mode = self.cfg.mode if (self.cfg.disable_authz or is_owner) else self.cfg.team_mode

        clean_prompt = strip_bot_mentions(message.content, bot_user.id)
        if not clean_prompt:
            return False

        if self._lock.locked():
            await message.channel.send(
                f"⏳ **{self.cfg.agent_name}** đang xử lý một tác vụ khác. Thử lại sau vài giây.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False

        log.info(
            "mention run from %s (%s, bot=%s, hop=%d/%d) in guild %s channel %s",
            getattr(message.author, "name", "?"),
            message.author.id,
            is_bot,
            next_hop,
            self.cfg.max_hops,
            guild.id,
            message.channel.id,
        )
        run_cfg = dataclasses.replace(
            self.cfg,
            mode=mode,
            workdir=self.active_workdir,
            active_project=self.active_project,
        )
        async with self._lock:
            result = await run_agent(run_cfg, clean_prompt)

        status_icon = "✅" if result.ok else "⚠️"
        header = (
            f"{status_icon} **{self.cfg.agent_name}** "
            f"(`{self.cfg.backend}` · `{mode}` · `{self.cfg.hostname}` · "
            f"{result.elapsed_seconds:.1f}s) [hop:{next_hop}/{self.cfg.max_hops}]\n\n"
        )
        chunks = split_discord_messages(header + result.output)
        allowed = (
            discord.AllowedMentions(users=True, roles=False, everyone=False)
            if (self.cfg.trusted_bot_ids or self.cfg.allow_bot_mentions or self.cfg.disable_authz)
            else discord.AllowedMentions.none()
        )
        max_messages = 3
        for idx, chunk in enumerate(chunks[:max_messages]):
            if idx == max_messages - 1 and len(chunks) > max_messages:
                suffix = "\n… (kết quả bị cắt bớt do quá dài)"
                chunk = chunk[: DISCORD_MAX_CONTENT - len(suffix)] + suffix
            await message.channel.send(chunk, allowed_mentions=allowed)
        log.info(
            "mention run finished ok=%s elapsed=%.1fs hop=%d/%d",
            result.ok, result.elapsed_seconds, next_hop, self.cfg.max_hops,
        )
        return True

    async def on_message(self, message: discord.Message) -> None:
        await self.handle_mention(message)

    async def _sync_guild(self, gid: str) -> bool:
        guild_obj = discord.Object(id=int(gid))
        self.tree.copy_global_to(guild=guild_obj)
        try:
            synced = await self.tree.sync(guild=guild_obj)
        except (discord.Forbidden, discord.NotFound) as exc:
            log.info("guild %s not ready for command sync (%s); will sync on join", gid, exc.status)
            return False
        except discord.HTTPException as exc:
            if exc.status in (403, 404):
                log.info(
                    "guild %s not ready for command sync (%s); will sync on join", gid, exc.status
                )
                return False
            raise
        log.info("synced %d guild commands to %s", len(synced), gid)
        return True

    async def setup_hook(self) -> None:
        if not self.allowed_user_ids and not self.cfg.disable_authz:
            guild = await self.fetch_guild(int(self.cfg.guild_id))
            if guild.owner_id:
                self.allowed_user_ids.add(str(guild.owner_id))
                log.info("defaulted allowed_user_ids to guild owner %s", guild.owner_id)
        for gid in sorted(self.cfg.all_guild_ids):
            await self._sync_guild(gid)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        gid = str(guild.id)
        if gid in self.cfg.all_guild_ids:
            log.info("joined allowed guild %s (%s); syncing commands", guild.name, gid)
            await self._sync_guild(gid)
        else:
            log.info("joined unconfigured guild %s (%s); commands not synced", guild.name, gid)

    async def on_ready(self) -> None:
        log.info(
            "runner online as %s (%s) in guilds %s; agent=%s backend=%s mode=%s allowed=%s "
            "open_to_guild=%s team_mode=%s",
            self.user,
            self.user.id if self.user else "?",
            sorted(self.cfg.all_guild_ids),
            self.cfg.agent_name,
            self.cfg.backend,
            self.cfg.mode,
            sorted(self.allowed_user_ids),
            self.cfg.open_to_guild,
            self.cfg.team_mode,
        )


def run(cfg: RunnerConfig) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        RunnerBot(cfg).run(cfg.token, log_handler=None)
    except discord.LoginFailure:
        raise SystemExit(
            "Discord rejected the login. Check AGENTHUB_DISCORD_TOKEN / AGENTHUB_DISCORD_BOT_TOKEN."
        ) from None
