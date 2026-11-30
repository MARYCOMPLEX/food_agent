"""Live demonstration of Temporal Research Workflow against local Temporal server."""

import asyncio
import os
from temporalio.client import Client
from temporalio.worker import Worker

import sys
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from food_agent.contracts import (
    RequestIdentity,
    RequestPolicy,
    ResearchOperation,
    ResearchRequest,
    WorkflowRun,
)
from food_agent.orchestrator import (
    InMemoryReliableTaskAuthority,
    InMemoryReliableTaskEventPublisher,
    ReliableResearchActivities,
    TemporalReliableResearchPolicy,
    TemporalResearchWorkflow,
    build_workflow_start,
)
from food_agent.orchestrator.coordinator import ResearchCoordinator


class _MockLegacyPort:
    async def start_new(self, query: str):
        return {"session_id": "demo-session"}

    async def refine(self, session_id: str, query: str):
        return {"session_id": session_id}

    async def recover(self, session_id: str):
        return {"sessionId": session_id}

    async def status(self, session_id: str):
        return None

    async def results(self, session_id: str):
        return None


class _LiveTemporalWorkflowPort:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def start(self, command):
        return WorkflowRun(
            workflow_id=command.workflow_id,
            run_id="run-demo-live",
            status="running",
        )

    async def signal_cancel(self, workflow_id: str, payload):
        handle = self._client.get_workflow_handle(workflow_id)
        await handle.signal("research.cancel.requested", payload)


async def main():
    address = os.getenv("TEMPORAL_ADDRESS", "127.0.0.1:7233")
    from temporalio.contrib.pydantic import pydantic_data_converter
    print(f"[1/5] 连接本地 Temporal 服务: {address} ...")
    client = await Client.connect(address, namespace="default", data_converter=pydantic_data_converter)
    print(f"      已成功连接到 Temporal Server!")

    from uuid import uuid4
    run_suffix = uuid4().hex[:8]
    query = "连云港海鲜大排档推荐"
    request = ResearchRequest(
        request_id=f"demo-req-{run_suffix}",
        operation=ResearchOperation.QUERY,
        domain="food",
        query=query,
        public_inputs={"cuisine": "海鲜", "city": "连云港", "idempotency_key": run_suffix},
        identity=RequestIdentity(session_ref=f"demo-session-{run_suffix}"),
        policy=RequestPolicy(policy_version="research/v1", compatibility_version="http/v1"),
    )

    port = _LiveTemporalWorkflowPort(client)
    policy = TemporalReliableResearchPolicy(port)
    coordinator = ResearchCoordinator(_MockLegacyPort(), reliable_policy=policy, reliable_policy_enabled=True)
    policy.bind_owner(coordinator)

    print(f"[2/5] 提交 Research 任务: '{query}' ...")
    task = await coordinator.submit(request)
    print(f"      任务创建成功: task_id={task.task_id}, workflow_id={task.workflow_id}")

    authority = InMemoryReliableTaskAuthority()
    publisher = InMemoryReliableTaskEventPublisher()

    async def execute_research(value, idempotency_key):
        query_text = value.request.query
        print(f"      -> Activity [research.execute] 执行中: query='{query_text}'")
        await asyncio.sleep(1.0)
        return {
            "status": "completed",
            "query": query_text,
            "recommendations": [
                {"name": "海岛渔村海鲜排档", "rating": 4.8, "reason": "现捞现蒸，性价比极高，本地人常去"},
                {"name": "连云区老码头活海鲜", "rating": 4.6, "reason": "梭子蟹生蚝新鲜便宜，烟火气十足"},
            ],
        }

    activities = ReliableResearchActivities(
        owner=coordinator,
        authority=authority,
        executor=execute_research,
        publisher=publisher,
    )

    command = build_workflow_start(
        request,
        task_id=task.task_id,
        plan_id=task.plan_id or "plan-01",
        turn_id=task.turn_id or "1",
    )

    print(f"[3/5] 启动 Temporal Worker (监听 Task Queue: '{command.task_queue}') ...")
    async with Worker(
        client,
        task_queue=command.task_queue,
        workflows=[TemporalResearchWorkflow],
        activities=activities.activities(),
    ):
        print(f"[4/5] 触发工作流执行并等待结果 ...")
        handle = await client.start_workflow(
            TemporalResearchWorkflow.run,
            command.input,
            id=command.workflow_id,
            task_queue=command.task_queue,
        )
        print(f"      Workflow 正在执行中: ID={handle.id}, RunID={handle.result_run_id}")
        output = await handle.result()

    print(f"[5/5] Temporal 工作流执行完毕!")
    print(f"      输出结果: {output.result}")
    print(f"\n=======================================================")
    print(f"🎉 验证成功！你现在可以在浏览器打开 Temporal Web 控制台:")
    print(f"👉 http://localhost:8233")
    print(f"可以在 Web UI 中查看到刚才运行的 Workflow: {command.workflow_id}")
    print(f"=======================================================")


if __name__ == "__main__":
    asyncio.run(main())
