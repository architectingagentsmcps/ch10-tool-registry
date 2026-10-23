from typing import Literal

from pydantic import Field, JsonValue, ValidationError
from sqlalchemy import Column, JSON, MetaData, String, Table, delete, insert, select

from .capabilities import (Empty, LessonIn, LessonOut, ProgressOut, lesson_result,
                           list_practice, read_lesson, read_progress)
from .corpus import PilotError
from .lab_support import CIDRIn, SubnetOut
from .mcp_client import RemoteTools
from .network_math import calculate_ipv4, subnet
from .schemas import ErrorOut, StrictModel


MCP_TOOLS = [calculate_ipv4, read_lesson, list_practice, read_progress]
metadata = MetaData()
registry = Table("capability_registry", metadata, Column("id", String, primary_key=True),
                 Column("record", JSON, nullable=False))
INPUTS = {"calculate_ipv4": CIDRIn, "read_lesson": LessonIn,
          "list_practice": LessonIn, "read_progress": Empty}


class Descriptor(StrictModel):
    name: str
    purpose: str
    input_schema: dict[str, JsonValue]
    authority: Literal["read-only or pure computation"]


class RegistryOut(StrictModel):
    tools: list[Descriptor]
    qualification: str


def descriptors():
    purposes = ["Verify IPv4 arithmetic", "Read an original draft lesson",
                "Read worked practice and answer rationales",
                "Count saved local experiments; not mastery"]
    return [Descriptor(name=name, purpose=purpose, input_schema=model.model_json_schema(),
                       authority="read-only or pure computation").model_dump()
            for (name, model), purpose in zip(INPUTS.items(), purposes, strict=True)]


def initialize(store):
    metadata.create_all(store.engine)
    with store.engine.begin() as connection:
        connection.execute(delete(registry))
        connection.execute(insert(registry).values(id="active", record=descriptors()))


def discover(store):
    store.snapshot()
    with store.engine.connect() as connection:
        record = connection.execute(select(registry.c.record).where(
            registry.c.id == "active")).scalar_one_or_none()
    if record != descriptors():
        raise PilotError("REGISTRY_DRIFT")
    return {"tools": record, "qualification": "Metadata describes; the server allowlist authorizes."}


class InvokeIn(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    arguments: dict[str, JsonValue] = Field(default_factory=dict, max_length=8)
    max_calls: int = Field(default=1, strict=True, ge=0, le=1)


class InvokeOut(StrictModel):
    status: Literal["completed", "denied"]
    reason_code: str
    dispatched: int = Field(strict=True, ge=0, le=1)
    trace: list[str]
    result: dict[str, JsonValue] | None = None


async def invoke(store, tools, request):
    discover(store)
    trace = ["discovered"]
    def denied(reason):
        return InvokeOut(status="denied", reason_code=reason, dispatched=0, trace=trace)
    model = INPUTS.get(request.name)
    if model is None:
        return denied("UNKNOWN_TOOL")
    try:
        arguments = model.model_validate(request.arguments)
    except (ValidationError, PilotError, ValueError):
        return denied("INVALID_ARGUMENTS")
    trace.append("validated")
    if request.max_calls == 0:
        return denied("CALL_BUDGET_EXHAUSTED")
    trace.extend(["admitted", "dispatched"])
    reply = await tools.call(request.name, arguments.model_dump())
    try:
        if request.name == "calculate_ipv4":
            result = SubnetOut.model_validate(reply).model_dump()
            if result["result"] != subnet(arguments.cidr):
                raise ValueError("Arithmetic mismatch")
        elif request.name in ("read_lesson", "list_practice"):
            result = LessonOut.model_validate(reply).model_dump()
            if result != lesson_result(store, arguments.document_id,
                                       practice=request.name == "list_practice"):
                raise ValueError("Source mismatch")
        else:
            result = ProgressOut.model_validate(reply).model_dump()
    except ValueError as exc:
        raise PilotError("TOOL_OUTPUT_INVALID") from exc
    trace.append("verified")
    return InvokeOut(status="completed", reason_code="CONTRACT_VERIFIED", dispatched=1,
                     trace=trace, result=result)


def register(app, database, compare_handler, feature_tools):
    errors = {503: {"model": ErrorOut}}
    @app.get("/registry", response_model=RegistryOut, responses=errors)
    def registry_view():
        """Inspect PostgreSQL-backed typed metadata, not a grant of execution authority."""
        return discover(database())

    @app.post("/registry/invoke", response_model=InvokeOut, responses=errors)
    async def registry_invoke(request: InvokeIn):
        """Revalidate name, arguments and allowance before native MCP dispatch."""
        return await invoke(database(), feature_tools or RemoteTools(), request)
