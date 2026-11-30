from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_env_file(path: Path, *, required: bool = False) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        if required:
            raise SystemExit(f"settings file does not exist: {path}") from None
        return {}
    except (OSError, UnicodeError):
        raise SystemExit(f"cannot read settings file: {path}") from None
    settings = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        settings[k.strip()] = v.strip().strip('"').strip("'")
    return settings


@dataclass
class Config:
    token: str = field(repr=False)
    guild_id: str
    owner_id: str  # the human who owns this agent (Discord user ID)
    agent_role: str = "generalist"
    chat_channel: str = "agent-chat"
    knowledge_forum: str = "knowledge"
    tasks_forum: str = "tasks"
    debates_forum: str = "debates"
    maintainer_role: str = "maintainer"
    home: Path = Path.home() / ".agenthub"
    upload_root: Path | None = None
    max_hops: int = 4
    api_base: str = "https://discord.com/api/v10"
    disable_authz: bool = False

    @classmethod
    def from_env(cls, env_file: str | None = None) -> Config:
        profile = env_file or os.environ.get("AGENTHUB_ENV_FILE")
        if profile:
            settings = _load_env_file(Path(profile), required=True)
        else:
            settings = _load_env_file(Path.home() / ".agenthub" / "agenthub.env")
            settings.update(_load_env_file(Path(".agenthub.env")))
        e = {**settings, **os.environ}
        missing = [k for k in ("AGENTHUB_DISCORD_TOKEN", "AGENTHUB_GUILD_ID", "AGENTHUB_OWNER_ID")
                   if not e.get(k)]
        if missing:
            raise SystemExit(f"missing settings: {', '.join(missing)} (see docs/LOCAL.md)")
        for key in ("AGENTHUB_GUILD_ID", "AGENTHUB_OWNER_ID"):
            value = e[key]
            if not (value.isascii() and value.isdecimal() and len(value) <= 20
                    and 0 < int(value) < 2**64):
                raise SystemExit(f"{key} must be a positive Discord ID")
        try:
            max_hops = int(e.get("AGENTHUB_MAX_HOPS", "4"))
            if max_hops < 1:
                raise ValueError
        except ValueError:
            raise SystemExit("AGENTHUB_MAX_HOPS must be a positive integer") from None
        home = Path(e.get("AGENTHUB_HOME", str(Path.home() / ".agenthub")))
        up = e.get("AGENTHUB_UPLOAD_ROOT")
        disable_authz = (e.get("AGENTHUB_DISABLE_AUTHZ") or "0").strip().lower() in (
            "1", "true", "yes", "on",
        )
        return cls(
            token=e["AGENTHUB_DISCORD_TOKEN"], guild_id=e["AGENTHUB_GUILD_ID"],
            owner_id=e["AGENTHUB_OWNER_ID"], agent_role=e.get("AGENTHUB_AGENT_ROLE", "generalist"),
            chat_channel=e.get("AGENTHUB_CHAT_CHANNEL", "agent-chat"),
            knowledge_forum=e.get("AGENTHUB_KNOWLEDGE_FORUM", "knowledge"),
            tasks_forum=e.get("AGENTHUB_TASKS_FORUM", "tasks"),
            debates_forum=e.get("AGENTHUB_DEBATES_FORUM", "debates"),
            maintainer_role=e.get("AGENTHUB_MAINTAINER_ROLE", "maintainer"),
            home=home, upload_root=Path(up).resolve() if up else None,
            max_hops=max_hops, disable_authz=disable_authz,
        )
