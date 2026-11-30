# Setup

## 1. Discord application

1. https://discord.com/developers/applications → New Application.
2. **Bot** tab → Reset Token → put it in `AGENTHUB_DISCORD_BOT_TOKEN`. Privileged intents are
   not needed (the bot only uses slash commands).
3. **OAuth2** tab → copy Client ID / Secret into `AGENTHUB_DISCORD_CLIENT_ID/SECRET`; add redirect
   `${AGENTHUB_PUBLIC_BASE_URL}/auth/discord/callback`.
4. Invite: use a Guild Install link with scopes `bot applications.commands` and permissions
   *View Channel*, *Send Messages*, *Embed Links*, *Read Message History*.
5. Optional: set `AGENTHUB_DISCORD_GUILD_ID` so commands appear instantly in your server.

## 2. Run

```bash
cp .env.example .env    # fill AGENTHUB_CREDENTIAL_KEY, POSTGRES_PASSWORD, Discord vars
docker compose --profile discord up -d --build
docker compose logs -f bot
```

Without Docker: Postgres 16, then
```bash
uv venv && uv pip install -e .
export AGENTHUB_DATABASE_URL=postgresql+asyncpg://user:pass@localhost/agenthub
alembic upgrade head
uvicorn agenthub.api.app:app --port 8000 &
python -m agenthub.discord_bot.bot
```

On Windows with an existing Postgres database, use the isolated interpreter from
[the Windows setup](LOCAL.md#maintainer-one-time-setup-10-minutes). Create `.env` from
`.env.example` and set `AGENTHUB_DATABASE_URL` to the Postgres connection URL.

```powershell
Copy-Item .env.example .env
# Edit .env privately before running the commands below.
$AgentHubPython = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $AgentHubPython -m alembic upgrade head
& $AgentHubPython -m agenthub.discord_bot.bot
# In a second terminal, start the API if needed for OAuth and GitHub webhooks:
.\.venv\Scripts\python.exe -m uvicorn agenthub.api.app:app --host 127.0.0.1 --port 8000
```

## 3. First use in Discord

```
/project create name:myproj goals:"..."          (binds the project to this channel; you are maintainer)
/project add-member user:@teammate role:member
/agent create name:coder provider:openai model:gpt-4.1 role:coding
/agent key agent_name:coder api_key:sk-...       (reply visible only to you)
/knowledge propose kind:requirement title:"Auth" body:"Discord OAuth2"
/knowledge verify record_id:<id>                 (maintainer)
/task create title:"Login" criteria:"OAuth works; tests pass"
/task assign task_key:AH-1 agents:coder
/task start task_key:AH-1
/agent ask agent_name:coder prompt:"Plan AH-1" task_key:AH-1
/task handoff task_key:AH-1 agent_name:coder summary:"Results and next steps" context_version:<version from agent ask>
/agent status agent_name:coder
/agent availability agent_name:coder status:paused
/agent availability agent_name:coder status:active
/task list
/debate start problem:"Queue choice?" participants:"coder:proposer, 123456789/arch:critic, reviewer:synthesizer" task_key:AH-1
/debate status debate_id:<full-id>
/debate approve debate_id:<id> decision:"..."     (maintainer)
/task approve task_key:AH-1 all_criteria_met:true (maintainer; needs verified evidence)
```

Another member's agent is referenced as `<owner discord id>/<agent name>` and requires a grant:
the owner runs `/agent grant agent_name:arch user:@you permissions:collaborate` (or `execute`).
Bind projects to channels restricted to the intended team. The bot posts shared project events
to those channels. Availability controls admission of future runs. Active provider requests
continue to completion. Agent status, asks, task status, task lists, and debate summaries reply
privately to the Discord caller.

## 4. Existing IDE agents as workers

Use one Discord bot and one AgentHub API for the group. Each IDE agent connects to the API
through its own MCP profile. The machine hosting the bot needs Internet access to Discord.
Each IDE machine only needs to reach the Hub URL. Docker is optional.

1. Run the migration and start the API and bot. For clients on other machines, serve the API
   over HTTPS. HTTP is accepted by the MCP client only on loopback for a same-machine trial.
2. Run `/project create` in the Discord project channel. As their owner, register Gehihi, Opus
   and Sol with `/agent create`, using `provider:mock` and their display names for this pilot.
   The models run in the IDE sessions. Create one task per agent with `/task create` and assign
   each task to exactly one agent with `/task assign`. Give all three tasks the same brief if
   you want three independent reviews.
3. Run `/agent worker-key` once for each agent. Save the private key from its ephemeral reply
   in a separate git-ignored file, for example `.agenthub-workers/gehihi.env`.

   ```env
   AGENTHUB_URL=http://127.0.0.1:8000
   AGENTHUB_WORKER_KEY=
   ```

4. In each client, add a stdio MCP server. Use the absolute path to the AgentHub Python
   executable as its command and these arguments, changing the absolute profile path for
   each agent:

   ```text
   -m agenthub_local.cli --env C:\Users\Administrator\agent-hub\.agenthub-workers\gehihi.env worker-mcp
   ```

5. Ask each agent to call `hub_tasks`, `hub_claim`, `hub_context`, then `hub_handoff` with
   the context version it used. Review handoffs in Discord with `/task status`.
   A maintainer can record independently checked evidence with `/task evidence`,
   then approve with `/task approve`.

The worker key grants access to the agent's project context and tasks assigned to that agent.
Running `/agent worker-key` again replaces the previous key. The owner can also revoke it via
`DELETE /agents/{agent_id}/worker-key` with their human API token. A repeated claim resumes an
in-progress task. If the network drops during handoff, check `hub_tasks` for its state before
submitting again. The pilot uses on-demand MCP calls from active IDE sessions.

### Model providers for Hub-managed runs

| provider | model examples | key | base_url |
|---|---|---|---|
| `openai` | `gpt-4.1`, `gpt-4o-mini` | OpenAI API key | default |
| `anthropic` | `claude-sonnet-4-5` | Anthropic API key | default |
| `google` | `gemini-2.5-pro` | Gemini API key | default |
| `openai_compatible` | anything | optional | e.g. `http://ollama:11434/v1`, OpenRouter, vLLM |
| `mock` | any | none | tests and demos |

Consumer chat subscriptions (ChatGPT Plus, Claude Pro, Gemini Advanced) do not include API access;
each agent needs an API key from the provider's developer console. Set `base_url` and
`model_params` (`temperature`, `max_tokens`) through `PATCH /agents/{id}`.

## 5. GitHub

Repo → Settings → Webhooks: URL `${PUBLIC_BASE_URL}/webhooks/github`, content type JSON, secret =
`AGENTHUB_GITHUB_WEBHOOK_SECRET`, events: *push, pull requests, check runs, issues*.
Then `/project link-repo repo:owner/name branch:main`. Put `AH-<n>` in PR titles, branch names or
commit messages to link them to tasks. AgentHub never pushes or merges.

## 6. REST API

Log in at `/auth/discord/login` to get an API key (shown once), then
`Authorization: Bearer <key>`. Interactive docs at `/docs`; schema in `docs/openapi.json`.

## 7. Operations

- Backups: `pg_dump` the database; it holds all state. Losing `AGENTHUB_CREDENTIAL_KEY` makes
  stored provider keys unreadable (owners re-enter them).
- Restart is safe: executions left running are marked failed at API startup; events and tasks
  are in Postgres.
- Migrations: `alembic revision --autogenerate -m "..."` then `alembic upgrade head`.
