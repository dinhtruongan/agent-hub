"""Agent-scoped task access for MCP clients."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agenthub import authz
from agenthub.api.deps import get_db, get_principal
from agenthub.authz import Principal
from agenthub.errors import NotFound
from agenthub.models import AgentDefinition, AgentStatus, Task
from agenthub.security import hash_api_key
from agenthub.services import agents, audit, context, identity, tasks

router = APIRouter()
Db = Annotated[AsyncSession, Depends(get_db)]
Human = Annotated[Principal, Depends(get_principal)]


@router.post("/agents/{agent_id}/worker-key")
async def issue_key(agent_id: str, db: Db, principal: Human, response: Response):
    agent = await agents.get_agent(db, agent_id)
    key = await agents.issue_worker_key(db, principal, agent)
    response.headers["Cache-Control"] = "no-store"
    return {"worker_key": key}


@router.delete("/agents/{agent_id}/worker-key", status_code=204)
async def revoke_key(agent_id: str, db: Db, principal: Human):
    agent = await agents.get_agent(db, agent_id)
    await authz.require_owner(db, principal, agent, "worker.key.revoke")
    agent.worker_key_hash = None
    await audit.record(db, principal.user_id, "worker.key.revoke", "agent", agent.id, allowed=True)


async def worker(db: Db, authorization: str = Header(default="")) -> AgentDefinition:
    scheme, _, key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not key:
        raise HTTPException(401, "missing worker key")
    agent = await db.scalar(select(AgentDefinition).where(
        AgentDefinition.worker_key_hash == hash_api_key(key),
    ))
    if agent is None:
        raise HTTPException(401, "invalid worker key")
    if agent.status != AgentStatus.active:
        raise HTTPException(403, "agent is not active")
    owner = Principal.of(await identity.get_user(db, agent.owner_id))
    await authz.require_member(db, owner, agent.project_id)
    return agent


Worker = Annotated[AgentDefinition, Depends(worker)]


async def assigned_task(db: AsyncSession, agent: AgentDefinition, ref: str, *, lock: bool = False) -> Task:
    task = await tasks.get_task(db, ref, lock=lock)
    if task.project_id != agent.project_id or task.assigned_agent_ids != [agent.id]:
        raise NotFound("task not assigned to this worker")
    return task


@router.get("/worker/tasks")
async def list_tasks(db: Db, agent: Worker, state: str | None = None):
    owner = Principal.of(await identity.get_user(db, agent.owner_id))
    items = await tasks.list_tasks(db, owner, agent.project_id, state)
    return [tasks.view(task) for task in items if task.assigned_agent_ids == [agent.id]]


@router.get("/worker/context")
async def get_context(db: Db, agent: Worker, task_id: str | None = None):
    task = await assigned_task(db, agent, task_id) if task_id else None
    return (await context.build_package(db, agent.project_id, task.id if task else None)).to_dict()


@router.post("/worker/tasks/{ref}/claim")
async def claim(ref: str, db: Db, agent: Worker):
    task = await assigned_task(db, agent, ref, lock=True)
    return tasks.view(await tasks.claim_worker_task(db, task, agent.id))


class Handoff(BaseModel):
    summary: str = Field(min_length=1, max_length=16000)
    context_version: int = Field(ge=0)
    evidence: list[str] = Field(default_factory=list, max_length=30)
    referenced_record_ids: list[str] = Field(default_factory=list, max_length=100)
    changes: list[str] = Field(default_factory=list, max_length=30)
    open_questions: list[str] = Field(default_factory=list, max_length=30)


@router.post("/worker/tasks/{ref}/handoff")
async def handoff(ref: str, body: Handoff, db: Db, agent: Worker):
    task = await assigned_task(db, agent, ref, lock=True)
    owner = Principal.of(await identity.get_user(db, agent.owner_id))
    report = body.model_dump()
    report["evidence"] = [{"kind": "document", "reference": item} for item in body.evidence]
    return await tasks.submit_handoff(db, owner, task.id, agent.id, report)
