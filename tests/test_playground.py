import json
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from aurinara_platform.core.auth import Principal
from aurinara_platform.core.config import Settings
from aurinara_platform.core.default_access import (
    SYSTEM_ADMINISTRATOR_ROLE_ID,
    ensure_platform_access_defaults,
)
from aurinara_platform.core.models import (
    PlaygroundAgent,
    PlaygroundApprovalEvent,
    PlaygroundConversation,
    RoleAssignment,
    User,
)
from aurinara_platform.core.problems import Problem
from aurinara_platform.core.services import AuthorizationService
from aurinara_platform.main import create_app
from aurinara_platform.playground.schemas import (
    AgentCreate,
    AgentGenerationParameters,
    AgentPatch,
    AgentProposalRequest,
    AgentServiceInvocation,
)
from aurinara_platform.playground.service import (
    AgentCoreMemoryClient,
    AgentCoreRuntimeClient,
    PlaygroundService,
    encode_sse,
    normalize_runtime_event,
    product_for_principal,
    product_for_service_principal,
)


class PlaygroundVerifier:
    def verify(self, token: str) -> Principal:
        if token == "user-token":
            return Principal("issuer", "person", audience="artifact-client")
        if token == "service-token":
            return Principal("issuer", "aurinara-api", audience=None)
        raise AssertionError("unexpected token")

    def verify_user_access_token(self, token: str, principal: Principal) -> None:
        assert token == "agent-access-token"
        assert principal == Principal("issuer", "person", audience="artifact-client")


class FakeRuntime:
    async def stream(self, agent, runtime_session_id, payload, bearer_token, correlation_id):
        del agent, runtime_session_id, correlation_id
        assert bearer_token == "agent-access-token"
        assert payload["prompt"] == "hello"
        yield {"event": {"contentBlockDelta": {"delta": {"text": "Hello"}}}}
        yield {"event": {"messageStop": {"stopReason": "end_turn"}}}

    async def invoke_proposal(
        self, agent, command, bearer_token, correlation_id, response_max_bytes
    ):
        del correlation_id, response_max_bytes
        from aurinara_platform.playground.schemas import (
            AgentServiceInvocationResponse,
            AgentServiceSummary,
        )

        assert bearer_token == "service-token"
        assert command.agent_revision == agent.revision
        return AgentServiceInvocationResponse(
            agent=AgentServiceSummary.model_validate(agent),
            output={"proposal": "generated"},
            response_checksum="a" * 64,
            usage={"input_tokens": 12},
            runtime_session_id=f"aurinara-{command.operation_id}",
        )


class FakeMemory:
    def list_messages(self, agent, conversation):
        del agent
        from aurinara_platform.playground.schemas import MessageResponse

        return [
            MessageResponse(
                id="memory-event-1",
                conversation_id=conversation.id,
                role="user",
                content="hello",
                created_at=conversation.created_at,
            )
        ]


def _settings() -> Settings:
    return Settings(
        environment="test",
        playground_product_audiences="platform=platform-client;aurinara=artifact-client;aurinara-edc=edc-client",
        playground_service_client_products="aurinara-api=aurinara",
    )


def _agent(name: str, products: list[str], *, enabled: bool = True) -> PlaygroundAgent:
    return PlaygroundAgent(
        name=name.replace("-", " ").title(),
        product_codes=products,
        capabilities=["playground", "clinical_proposal_v1"],
        runtime_arn=f"arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/{name}",
        memory_id="memory-1",
        runtime_qualifier="DEFAULT",
        enabled=enabled,
    )


def test_catalog_and_conversation_are_product_and_owner_scoped(session) -> None:
    settings = _settings()
    service = PlaygroundService(settings, AuthorizationService(settings))
    artifact_agent = _agent("artifact-agent", ["aurinara"])
    shared_agent = _agent("shared-agent", ["aurinara", "aurinara-edc"])
    edc_agent = _agent("edc-agent", ["aurinara-edc"])
    disabled = _agent("disabled-agent", ["aurinara"], enabled=False)
    session.add_all([artifact_agent, shared_agent, edc_agent, disabled])
    session.flush()

    principal = Principal("issuer", "person-1", audience="artifact-client")
    assert product_for_principal(settings, principal) == "aurinara"
    assert (
        product_for_service_principal(settings, Principal("issuer", "aurinara-api", audience=None))
        == "aurinara"
    )
    with pytest.raises(Problem) as user_denied:
        product_for_service_principal(settings, principal)
    assert user_denied.value.code == "playground_service_token_required"
    assert [agent.name for agent in service.list_agents(session, principal)] == [
        "Artifact Agent",
        "Shared Agent",
    ]

    conversation = service.create_conversation(
        session, artifact_agent.id, principal, "correlation-1"
    )
    assert conversation.product == "aurinara"
    with pytest.raises(Problem) as hidden:
        service.owned_conversation(
            session,
            conversation.id,
            Principal("issuer", "person-2", audience="artifact-client"),
        )
    assert hidden.value.status_code == 404

    with pytest.raises(Problem) as cross_product:
        service.owned_conversation(
            session,
            conversation.id,
            Principal("issuer", "person-1", audience="edc-client"),
        )
    assert cross_product.value.status_code == 404

    with pytest.raises(Problem) as unavailable:
        service.create_conversation(session, edc_agent.id, principal, "correlation-2")
    assert unavailable.value.status_code == 404


def test_each_mutation_approval_is_single_use_and_audited(session) -> None:
    settings = _settings()
    service = PlaygroundService(settings, AuthorizationService(settings))
    agent = _agent("edc-agent", ["aurinara-edc"])
    session.add(agent)
    session.flush()
    principal = Principal("issuer", "person", audience="edc-client")
    conversation = service.create_conversation(session, agent.id, principal, "correlation")

    service.record_interrupt(
        session,
        conversation,
        "interrupt-1",
        "update_subject",
        {"subject_id": "S-001", "authorization": "must-not-be-stored"},
    )
    expected_hash = conversation.pending_arguments_sha256
    service.approve(session, conversation.id, "interrupt-1", "approve", principal)

    event = session.scalar(select(PlaygroundApprovalEvent))
    assert event is not None
    assert event.arguments_sha256 == expected_hash
    assert event.decision == "approve"
    assert event.tool_name == "update_subject"
    assert conversation.pending_interrupt_id is None
    with pytest.raises(Problem) as replay:
        service.approve(session, conversation.id, "interrupt-1", "approve", principal)
    assert replay.value.code == "approval_not_pending"

    conversation_id = conversation.id
    event_id = event.id
    service.delete_conversation(session, conversation_id, principal)
    assert session.get(PlaygroundConversation, conversation_id) is None
    assert session.get(PlaygroundApprovalEvent, event_id) is None


def test_only_platform_admin_can_manage_catalog(session) -> None:
    settings = _settings()
    service = PlaygroundService(settings, AuthorizationService(settings))
    ensure_platform_access_defaults(session)
    admin = User(issuer="issuer", subject="admin", email="admin@example.test")
    regular = User(issuer="issuer", subject="regular", email="regular@example.test")
    session.add_all([admin, regular])
    session.flush()
    session.add(
        RoleAssignment(
            user_id=admin.id,
            role_id=SYSTEM_ADMINISTRATOR_ROLE_ID,
            assigned_by=admin.id,
        )
    )
    session.flush()
    command = AgentCreate(
        name="Protocol Agent",
        product_codes=["aurinara"],
        capabilities=["playground", "clinical_proposal_v1"],
        runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/protocol-agent",
        enabled=True,
    )

    created = service.create_agent(
        session, command, Principal("issuer", "admin", audience="platform-client")
    )
    assert created.revision == 1
    with pytest.raises(Problem) as denied:
        service.create_agent(
            session,
            command.model_copy(
                update={
                    "name": "Second Agent",
                    "runtime_arn": (
                        "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/second-agent"
                    ),
                }
            ),
            Principal("issuer", "regular", audience="platform-client"),
        )
    assert denied.value.status_code == 403

    conversation = service.create_conversation(
        session,
        created.id,
        Principal("issuer", "person", audience="artifact-client"),
        "correlation",
    )
    replacement_arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/protocol-agent-v2"
    updated = service.patch_agent(
        session,
        created.id,
        AgentPatch(runtime_arn=replacement_arn),
        Principal("issuer", "admin", audience="platform-client"),
        expected_revision=1,
    )
    assert updated.id == created.id
    assert conversation.agent_id == updated.id

    with pytest.raises(Problem) as duplicate:
        service.create_agent(
            session,
            command.model_copy(
                update={"name": "Duplicate Runtime", "runtime_arn": replacement_arn}
            ),
            Principal("issuer", "admin", audience="platform-client"),
        )
    assert duplicate.value.code == "agent_runtime_conflict"


def test_platform_admin_can_delete_agent_and_its_conversations(session) -> None:
    settings = _settings()
    service = PlaygroundService(settings, AuthorizationService(settings))
    ensure_platform_access_defaults(session)
    admin = User(issuer="issuer", subject="admin", email="admin@example.test")
    agent = _agent("protocol-agent", ["aurinara"])
    session.add_all([admin, agent])
    session.flush()
    session.add(
        RoleAssignment(
            user_id=admin.id,
            role_id=SYSTEM_ADMINISTRATOR_ROLE_ID,
            assigned_by=admin.id,
        )
    )
    session.flush()
    conversation = service.create_conversation(
        session,
        agent.id,
        Principal("issuer", "person", audience="artifact-client"),
        "correlation",
    )
    agent_id = agent.id
    conversation_id = conversation.id

    service.delete_agent(
        session,
        agent_id,
        Principal("issuer", "admin", audience="platform-client"),
        expected_revision=1,
    )

    assert session.get(PlaygroundAgent, agent_id) is None
    assert session.get(PlaygroundConversation, conversation_id) is None


def test_runtime_events_are_normalized_to_the_small_public_contract() -> None:
    assert normalize_runtime_event(
        {"event": {"contentBlockDelta": {"delta": {"text": "hello"}}}}
    ) == [("text_delta", {"text": "hello"})]
    assert normalize_runtime_event(
        {
            "playground": {
                "type": "approval_required",
                "interrupt_id": "i-1",
                "tool_name": "save_plan",
                "arguments": {"id": 1},
            }
        }
    ) == [
        (
            "approval_required",
            {"interrupt_id": "i-1", "tool_name": "save_plan", "arguments": {"id": 1}},
        )
    ]
    assert encode_sse("completed", {"status": "completed"}).startswith(b"event: completed\n")


@pytest.mark.anyio
async def test_service_invocation_forwards_service_token() -> None:
    agent = _agent("clinical-agent", ["aurinara"])
    agent.id = UUID("00000000-0000-0000-0000-000000000122")
    agent.revision = 1
    operation_id = UUID("00000000-0000-0000-0000-000000000123")

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer service-token"
        assert request.headers["X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"] == (
            f"aurinara-{operation_id}"
        )
        payload = json.loads(request.content)
        assert "model" not in payload
        assert payload["operation_id"] == str(operation_id)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "X-Amzn-Trace-Id": "trace-1"},
            json={
                "schema_version": "1.0.0",
                "output": {"proposal": {}},
                "usage": {"input_tokens": 5},
            },
        )

    runtime = AgentCoreRuntimeClient(
        5,
        client_factory=lambda **_kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    result = await runtime.invoke_proposal(
        agent,
        AgentServiceInvocation(
            agent_id=agent.id,
            agent_revision=agent.revision,
            operation_id=operation_id,
            request=AgentProposalRequest(
                system_instruction="Return JSON.",
                user_instruction="Draft a proposal.",
                output_schema={"type": "object"},
            ),
            generation_parameters=AgentGenerationParameters(
                temperature=0.1, max_output_tokens=1024
            ),
        ),
        "service-token",
        "correlation-1",
        4096,
    )
    assert result.output == {"proposal": {}}
    assert result.agent.revision == agent.revision
    assert result.trace_id == "trace-1"


def test_agentcore_memory_events_are_exposed_as_conversation_messages(session) -> None:
    class FakeClient:
        def list_events(self, **request):
            assert request == {
                "memoryId": "memory-1",
                "actorId": "person",
                "sessionId": "00000000-0000-0000-0000-000000000001",
                "includePayloads": True,
            }
            return {
                "events": [
                    {
                        "eventId": "event-1",
                        "eventTimestamp": "2026-10-21T12:00:00Z",
                        "payload": [
                            {
                                "conversational": {
                                    "role": "USER",
                                    "content": {
                                        "text": '{"message":{"content":[{"text":"Remember this"}]}}'
                                    },
                                }
                            }
                        ],
                    }
                ]
            }

    class FakeControlClient:
        def list_memories(self, **request):
            assert request == {}
            return {"memories": [{"id": "memory-1", "status": "ACTIVE"}]}

    agent = _agent("memory-agent", ["aurinara"])
    agent.memory_id = None
    session.add(agent)
    session.flush()
    service = PlaygroundService(_settings(), AuthorizationService(_settings()))
    conversation = service.create_conversation(
        session, agent.id, Principal("issuer", "person", audience="artifact-client"), "correlation"
    )
    conversation.runtime_session_id = "00000000-0000-0000-0000-000000000001"
    messages = AgentCoreMemoryClient(
        client_factory=lambda region: FakeClient(),
        control_client_factory=lambda region: FakeControlClient(),
    ).list_messages(agent, conversation)
    assert [(item.role, item.content) for item in messages] == [("user", "Remember this")]


def test_http_boundary_streams_with_the_callers_bearer_token(session_factory) -> None:
    settings = _settings()
    with session_factory.begin() as session:
        agent = _agent("artifact-agent", ["aurinara"])
        session.add(agent)
        session.flush()
        agent_id = agent.id
    app = create_app(
        settings,
        session_factory=session_factory,
        token_verifier=PlaygroundVerifier(),
        object_storage=object(),  # Repository storage is unused by this focused boundary test.
    )
    app.state.playground_runtime = FakeRuntime()
    app.state.playground_memory = FakeMemory()
    client = TestClient(app)
    platform_headers = {"Authorization": "Bearer user-token"}
    headers = {**platform_headers, "X-AgentCore-Access-Token": "agent-access-token"}

    listed = client.get("/v1/playground/agents", headers=platform_headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [str(agent_id)]
    created = client.post(
        "/v1/playground/conversations",
        headers=platform_headers,
        json={"agent_id": str(agent_id)},
    )
    assert created.status_code == 201
    missing_access_token = client.post(
        f"/v1/playground/conversations/{created.json()['id']}/messages",
        headers=platform_headers,
        json={"message": "hello"},
    )
    assert missing_access_token.status_code == 401
    assert missing_access_token.json()["error"]["code"] == "agent_access_token_required"
    streamed = client.post(
        f"/v1/playground/conversations/{created.json()['id']}/messages",
        headers=headers,
        json={"message": "hello"},
    )
    assert streamed.status_code == 200
    assert "event: text_delta" in streamed.text
    assert 'data: {"text":"Hello"}' in streamed.text
    assert "event: completed" in streamed.text
    conversations = client.get(
        f"/v1/playground/conversations?agent_id={agent_id}", headers=platform_headers
    )
    assert conversations.status_code == 200
    assert conversations.json()[0]["title"] == "hello"
    messages = client.get(
        f"/v1/playground/conversations/{created.json()['id']}/messages",
        headers=platform_headers,
    )
    assert messages.status_code == 200
    assert messages.json()[0]["content"] == "hello"
    deleted = client.delete(
        f"/v1/playground/conversations/{created.json()['id']}", headers=platform_headers
    )
    assert deleted.status_code == 204
    missing = client.get(
        f"/v1/playground/conversations/{created.json()['id']}", headers=platform_headers
    )
    assert missing.status_code == 404


def test_service_catalog_and_invocation_use_service_identity(session_factory) -> None:
    settings = _settings()
    with session_factory.begin() as session:
        agent = _agent("clinical-agent", ["aurinara"])
        session.add(agent)
        session.flush()
        agent_id = agent.id
        revision = agent.revision
    app = create_app(
        settings,
        session_factory=session_factory,
        token_verifier=PlaygroundVerifier(),
        object_storage=object(),
    )
    app.state.playground_runtime = FakeRuntime()
    client = TestClient(app)
    headers = {"Authorization": "Bearer service-token"}

    listed = client.get("/v1/playground/service/agents", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == str(agent_id)
    invoked = client.post(
        "/v1/playground/service/invocations",
        headers=headers,
        json={
            "agent_id": str(agent_id),
            "agent_revision": revision,
            "operation_id": "00000000-0000-0000-0000-000000000123",
            "request": {
                "system_instruction": "Return JSON.",
                "user_instruction": "Propose a specification.",
                "output_schema": {"type": "object"},
            },
            "generation_parameters": {"temperature": 0.1, "max_output_tokens": 1024},
        },
    )
    assert invoked.status_code == 200
    assert invoked.json()["output"] == {"proposal": "generated"}

    stale = client.post(
        "/v1/playground/service/invocations",
        headers=headers,
        json={
            "agent_id": str(agent_id),
            "agent_revision": revision + 1,
            "operation_id": "00000000-0000-0000-0000-000000000124",
            "request": {
                "system_instruction": "Return JSON.",
                "user_instruction": "Propose a specification.",
                "output_schema": {"type": "object"},
            },
            "generation_parameters": {"temperature": 0.1, "max_output_tokens": 1024},
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "agent_revision_stale"
