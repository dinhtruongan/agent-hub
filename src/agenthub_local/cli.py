from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Coroutine
from typing import Any

import httpx

from agenthub_local.config import Config
from agenthub_local.discord_rest import DiscordError


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="agenthub-local")
    ap.add_argument("--env", help="settings file (default .agenthub.env, then ~/.agenthub/agenthub.env)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("mcp", help="run the MCP server on stdio (for Claude Code / Cursor / Antigravity)")
    sub.add_parser("worker-mcp", help="run MCP against the centralized AgentHub API")
    sub.add_parser("runner", help="run Discord /run bot backed by a local CLI agent (no Docker)")
    d = sub.add_parser("daemon", help="wait for @mentions and notify (no tokens used)")
    d.add_argument("--wake-cmd", help="optional fixed command to start when mentioned (no shell)")
    sub.add_parser("setup", help="maintainer: create channels, forums, tags and the maintainer role")
    sub.add_parser("doctor", help="check token, server and channels")
    args = ap.parse_args(argv)
    if args.cmd == "worker-mcp":
        from agenthub_local.worker_mcp import run
        run(args.env)
        return
    if args.cmd == "runner":
        from agenthub_local.runner import RunnerConfig, run
        run(RunnerConfig.from_env(args.env))
        return
    cfg = Config.from_env(args.env)

    if args.cmd == "mcp":
        from agenthub_local.mcp_server import run
        run(cfg)
    elif args.cmd == "daemon":
        from agenthub_local.daemon import run
        run(cfg, args.wake_cmd)
    elif args.cmd == "setup":
        from agenthub_local.discord_rest import DiscordREST
        from agenthub_local.setup import setup_server

        async def go() -> None:
            rest = DiscordREST(cfg.token, cfg.api_base)
            try:
                made = await setup_server(
                    rest, cfg.guild_id, cfg.maintainer_role, chat_channel=cfg.chat_channel,
                    knowledge_forum=cfg.knowledge_forum, tasks_forum=cfg.tasks_forum,
                    debates_forum=cfg.debates_forum,
                )
            finally:
                await rest.close()
            print("created: " + (", ".join(made) or "nothing (already set up)"))
        _discord_command(go())
    elif args.cmd == "doctor":
        from agenthub_local.discord_rest import DiscordREST
        from agenthub_local.setup import FORUM, TEXT

        async def check() -> None:
            rest = DiscordREST(cfg.token, cfg.api_base)
            try:
                me = await rest.me()
                channels = {(channel["name"], channel["type"])
                            for channel in await rest.guild_channels(cfg.guild_id)}
                expected = [(cfg.chat_channel, TEXT), ("agent-roster", TEXT),
                            (cfg.knowledge_forum, FORUM), (cfg.tasks_forum, FORUM),
                            (cfg.debates_forum, FORUM)]
                missing = [name for name, kind in expected if (name, kind) not in channels]
                print(json.dumps({"bot": f"{me['username']} ({me['id']})", "guild": cfg.guild_id,
                                  "missing_channels": missing}, indent=1))
                if missing:
                    raise SystemExit("Discord setup is incomplete. Run setup and check channel names.")
            finally:
                await rest.close()
        _discord_command(check())


def _discord_command(operation: Coroutine[Any, Any, None]) -> None:
    try:
        asyncio.run(operation)
    except DiscordError as exc:
        hint = {
            401: "check AGENTHUB_DISCORD_TOKEN",
            403: "check the bot's server membership and permissions",
            404: "check AGENTHUB_GUILD_ID and whether the bot was invited",
        }.get(exc.status, "check the Discord API and bot configuration")
        raise SystemExit(f"Discord API returned {exc.status}. {hint}.") from None
    except httpx.RequestError:
        raise SystemExit("Could not reach Discord. Check DNS and network connectivity.") from None


if __name__ == "__main__":
    main(sys.argv[1:])
