"""The slash-command tree builds and validates without connecting to Discord."""

from agenthub.discord_bot import handlers as h
from agenthub.discord_bot.bot import AgentHubBot, _render
from agenthub.models import Event
from agenthub.services import agents, debate, knowledge, tasks


async def test_command_tree_registers():
    bot = AgentHubBot()
    from agenthub.discord_bot.bot import register
    register(bot.tree)
    groups = {c.name: [s.name for s in c.commands] for c in bot.tree.get_commands()}
    assert set(groups) == {"project", "agent", "knowledge", "task", "debate"}
    assert "key" in groups["agent"] and "approve" in groups["task"]
    assert {"status", "availability", "ask"} <= set(groups["agent"])
    assert {"list", "status", "start", "handoff"} <= set(groups["task"])
    assert "status" in groups["debate"]
    payload = [c.to_dict(bot.tree) for c in bot.tree.get_commands()]  # Discord-side schema validation
    assert all(len(p["name"]) <= 32 for p in payload)
    await bot.close()


def test_render_projection():
    e = Event(message_type="task.state", payload={"key": "AH-1", "title": "t", "from": "a", "to": "b"})
    assert "AH-1" in _render(e)


async def test_discord_agent_availability_and_task_list(world):
    db, project = world.db, world.project
    owner = h.Caller(world.p("A").discord_id, "Owner", "1")
    other = h.Caller(world.p("B").discord_id, "Member", "1")
    agent = await agents.create_agent(db, world.p("A"), project.id, "coder", "mock", "test")
    await agents.create_agent(db, world.p("A"), project.id, "reviewer", "mock", "test")
    task = await tasks.create_task(db, world.p("A"), project.id, "Build it", "", [])
    await db.commit()

    assert "active" in await h.agent_status(db, other, agent.id)
    assert "Forbidden" in await h.safe(h.agent_set_availability(db, other, agent.id, "paused"))
    assert "Forbidden" in await h.safe(h.agent_ask(db, other, agent.id, "Review", None))
    assert "paused" in await h.agent_set_availability(db, owner, agent.id, "paused")
    assert "active" in await h.agent_set_availability(db, owner, agent.id, "active")
    assert "Build it" in await h.task_list(db, other, project.name)
    key = f"AH-{task.short_id}"
    await h.task_assign(db, owner, key, "coder")
    assert "in_progress" in await h.task_start(db, owner, key)
    assert "coder" in await h.agent_ask(db, owner, agent.id, "Review", key)
    assert "Forbidden" in await h.safe(h.task_handoff(db, other, key, agent.id, "Done", 0))
    assert "submitted for review" in await h.task_handoff(db, owner, key, agent.id, "Done", 0)
    assert "review" in await h.task_status(db, other, key)


async def test_discord_debate_status_uses_full_id_and_checks_membership(world):
    db = world.db
    owner = h.Caller(world.p("A").discord_id, "Owner", "1")
    outsider = h.Caller("200000000000000000", "Outsider", "1")
    one = await agents.create_agent(db, world.p("A"), world.project.id, "one", "mock", "test")
    two = await agents.create_agent(db, world.p("A"), world.project.id, "two", "mock", "test")
    synth = await agents.create_agent(db, world.p("A"), world.project.id, "synth", "mock", "test")
    task = await tasks.create_task(db, world.p("A"), world.project.id, "Choose a queue", "", [])
    summary = await h.debate_start(db, owner, "Queue design",
                                   f"{one.name}:proposer,{two.name}:critic,{synth.name}:synthesizer",
                                   1, 20_000, world.project.name, f"AH-{task.short_id}")
    debate_id = summary.split("`")[1]
    assert "awaiting_approval" in summary
    assert debate_id in await h.debate_status(db, owner, debate_id)
    assert "Forbidden" in await h.safe(h.debate_status(db, outsider, debate_id))
    result = await debate.get(db, world.p("A"), debate_id)
    assert sum(turn["kind"] == "proposal" for turn in result["turns"]) == 2
    assert sum(turn["kind"] == "critique" for turn in result["turns"]) == 2
    assert await knowledge.list_records(db, world.p("A"), world.project.id, status="verified") == []
    assert "verified record" in await h.debate_approve(db, owner, debate_id, "Use Postgres.")
