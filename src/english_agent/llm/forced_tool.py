"""One forced tool call that returns a validated pydantic model, with a single retry on failure.

Several stages of the pipeline do the same thing: force the model to call one submit tool whose
parameters are a pydantic schema (minus the fields code owns), validate the arguments, run an
optional semantic check, and feed any problem back once before giving up. `tool_schema` builds
the tool, `submit_model` runs the graph:

    ask (the forced call) -> check (validate, then the stage's own rule) -> END, or ask again
"""

from __future__ import annotations

import json
import operator
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ValidationError

from english_agent.llm.base import ChatLLM, ToolCall
from english_agent.tracing import get_tracer


class LLMWriteError(Exception):
    """A stage could not get a valid structured output after its retries."""


def tool_schema(
    model: type[BaseModel],
    *,
    name: str,
    description: str,
    owned: tuple[str, ...] = (),
    required_sizes: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """A forced-tool definition from `model`'s JSON schema, without the `owned` (code-filled) fields.

    `required_sizes` pins a list field to an exact length and makes it required (used for fields that
    are optional on the stored model but mandatory from the writer).
    """
    schema = model.model_json_schema()
    for field in owned:
        schema["properties"].pop(field, None)
    schema["required"] = [item for item in schema.get("required", []) if item not in owned]
    for field, size in (required_sizes or {}).items():
        schema["properties"][field].pop("default", None)
        schema["properties"][field].update(minItems=size, maxItems=size)
        if field not in schema["required"]:
            schema["required"].append(field)
    return {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}


@dataclass(frozen=True)
class _Request:
    """One stage's forced call: the graph's context, never part of its state."""

    llm: ChatLLM
    model: type[BaseModel]
    tool: dict[str, Any]
    build: Callable[[dict[str, Any]], dict[str, Any]]
    problem: Callable[[Any], str]
    attempts: int

    @property
    def name(self) -> str:
        return str(self.tool["function"]["name"])


class _CallState(TypedDict):
    messages: Annotated[list[dict[str, Any]], operator.add]
    attempt: int
    call: ToolCall | None  # the latest turn's call of the tool, if it made one
    result: Any  # the accepted model
    error: str  # why there is no result yet


async def _ask(state: _CallState, runtime: Runtime[_Request]) -> dict[str, Any]:
    request = runtime.context
    choice = {"type": "function", "function": {"name": request.name}}
    turn = await request.llm.chat(state["messages"], [request.tool], tool_choice=choice)
    call = next((candidate for candidate in turn.tool_calls if candidate.name == request.name), None)
    return {"messages": [turn.to_message()], "attempt": state["attempt"] + 1, "call": call}


async def _check(state: _CallState, runtime: Runtime[_Request]) -> dict[str, Any]:
    request, call = runtime.context, state["call"]
    if call is None:
        return {"messages": [{"role": "user", "content": f"Call {request.name} with the result."}]}
    try:
        result = request.model.model_validate(request.build(call.arguments))
        error = request.problem(result)
        if not error:
            return {"result": result}
    except ValidationError as invalid:
        error = json.dumps(invalid.errors(include_url=False)[:5], ensure_ascii=False, default=str)
    rejected = {
        "role": "tool",
        "tool_call_id": call.id,
        "content": f"Rejected, fix these problems and call {request.name} again: {error}",
    }
    return {"messages": [rejected], "error": error}


def _after_check(state: _CallState, runtime: Runtime[_Request]) -> str:
    return END if state["result"] is not None or state["attempt"] >= runtime.context.attempts else "ask"


def _forced_call() -> CompiledStateGraph[_CallState, _Request, _CallState, _CallState]:
    graph = StateGraph(_CallState, context_schema=_Request)
    graph.add_node("ask", _ask)
    graph.add_node("check", _check)
    graph.add_edge(START, "ask")
    graph.add_edge("ask", "check")
    graph.add_conditional_edges("check", _after_check, ["ask", END])
    # checkpointer=False: inside a graph that has one, the call would inherit it and store its transcript.
    return graph.compile(checkpointer=False, name="forced_call")


_FORCED_CALL = _forced_call()


async def submit_model[T: BaseModel](
    llm: ChatLLM,
    model: type[T],
    *,
    tool: dict[str, Any],
    messages: list[dict[str, Any]],
    build: Callable[[dict[str, Any]], dict[str, Any]],
    problem: Callable[[T], str] = lambda _: "",
    span_name: str,
    span_attrs: Mapping[str, Any] | None = None,
    attempts: int = 2,
) -> T:
    """Force `tool`, validate its arguments into `model`, retry once with the error fed back.

    `build` turns the model's tool arguments into the full payload (adding the code-owned fields);
    `problem` returns "" for an acceptable result or a message to send back. `messages` is extended
    in place. Raises `LLMWriteError` when no attempt yields a valid, acceptable model.
    """
    request = _Request(llm, model, tool, build, problem, attempts)
    with get_tracer().start_as_current_span(span_name) as span:
        for key, value in (span_attrs or {}).items():
            span.set_attribute(key, value)
        final = await _FORCED_CALL.ainvoke(
            {
                "messages": messages,
                "attempt": 0,
                "call": None,
                "result": None,
                "error": f"model did not call {request.name}",
            },
            context=request,
        )
        messages[:] = final["messages"]
        span.set_attribute("llm.attempts", final["attempt"])
        result: T | None = final["result"]
        if result is None:
            span.set_status(Status(StatusCode.ERROR, final["error"]))
            raise LLMWriteError(f"{request.name}: no valid result after {attempts} attempts: {final['error']}")
        return result
