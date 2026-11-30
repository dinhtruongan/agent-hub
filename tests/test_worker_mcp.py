import json

import httpx

from agenthub.api.app import app
from agenthub.discord_bot import handlers
from agenthub.services import agents, identity, tasks
from agenthub_local.worker_mcp import build


async def test_three_workers_use_the_same_hub(world):
    owner = world.p("A")
    registered = []
    for name in ("Gehihi", "Opus", "Sol"):
        agent = await agents.create_agent(world.db, owner, world.project.id, name, "mock", name)
        task = await tasks.create_task(world.db, owner, world.project.id, f"Review with {name}")
        await tasks.assign(world.db, owner, task.id, [agent.id])
        registered.append((agent.id, task.id))
    human_key = await identity.issue_api_key(world.db, world.users["A"])
    await world.db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://hub.test") as client:
        human = {"Authorization": f"Bearer {human_key}"}
        for index, (agent_id, task_id) in enumerate(registered):
            response = await client.post(f"/agents/{agent_id}/worker-key", headers=human)
            response.raise_for_status()
            worker = {"Authorization": f"Bearer {response.json()['worker_key']}"}
            client.headers.update(worker)
            mcp = build(client)

            async def call(tool, _mcp=mcp, **args):
                result = await _mcp.call_tool(tool, args)
                content = result[0] if isinstance(result, tuple) else result
                return json.loads(content[0].text)

            assert [t["id"] for t in await call("hub_tasks")] == [task_id]
            other_task = registered[(index + 1) % len(registered)][1]
            assert (await call("hub_claim", task_id=other_task))["status"] == 404
            assert (await call("hub_claim", task_id=task_id))["state"] == "in_progress"
            assert (await call("hub_claim", task_id=task_id))["state"] == "in_progress"
            context = await call("hub_context", task_id=task_id)
            result = await call("hub_handoff", task_id=task_id, summary="Reviewed",
                                context_version=context["context_version"], evidence=["test output"])
            assert result["task"]["state"] == "review"
            assert (await client.get(f"/tasks/{task_id}")).status_code == 401
            assert (await client.delete(f"/agents/{agent_id}/worker-key", headers=human)).status_code == 204
            assert (await client.get("/worker/tasks")).status_code == 401

    world.db.expire_all()
    reviewer = handlers.Caller(owner.discord_id, "userA", "test-channel")
    task_id = registered[0][1]
    await handlers.task_evidence(world.db, reviewer, task_id, "Independent test run", True)
    assert "approved" in await handlers.task_approve(world.db, reviewer, task_id, True, "")
