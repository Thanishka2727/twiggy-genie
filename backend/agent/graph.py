from collections.abc import AsyncIterator
import json
import os
from pathlib import Path
import re
from typing import Annotated, Any, TypedDict
import uuid

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt

from agent.prompts import SYSTEM_PROMPT

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(ROOT_DIR / ".env")

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
HIGH_VALUE_THRESHOLD = 2000

_checkpointer = MemorySaver()

# Affirmative/negative matching supports both English and Hinglish replies.
_NEGATIVE_WORDS = {
    "no",
    "nope",
    "nah",
    "nahi",
    "nahin",
    "mat",
    "cancel",
    "stop",
    "wait",
    "ruko",
    "dont",
    "don't",
    "not",
    "never",
}
_AFFIRMATIVE_PHRASES = (
    "theek hai",
    "thik hai",
    "kar do",
    "kardo",
    "order kar do",
    "bhej do",
    "go ahead",
    "place it",
    "place order",
    "yes please",
)
_AFFIRMATIVE_WORDS = {
    "yes",
    "y",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "confirm",
    "confirmed",
    "proceed",
    "haan",
    "han",
    "ha",
    "bilkul",
    "pakka",
    "done",
}


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    pending_confirmation: dict[str, Any] | None


def is_affirmative_reply(text: str | None) -> bool:
    """Return True only for clear English/Hinglish confirmations without negation."""
    if not text:
        return False
    cleaned = re.sub(r"[^\w\s']", " ", text.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return False
    tokens = set(cleaned.split())
    if tokens & _NEGATIVE_WORDS:
        return False
    if any(phrase in cleaned for phrase in _AFFIRMATIVE_PHRASES):
        return True
    return bool(tokens & _AFFIRMATIVE_WORDS)


def get_gemini_config() -> tuple[str, str]:
    """Read GOOGLE_API_KEY and GEMINI_MODEL from environment (.env)."""
    api_key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY is not configured in .env")
    model_name = os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    return api_key, model_name


def get_mcp_url() -> str:
    """Return the URL our agent uses to connect to this server's /mcp endpoint."""
    explicit = os.getenv("MCP_CLIENT_URL", "").strip()
    if explicit:
        return explicit
    port = os.getenv("PORT", "").strip()
    if port:
        return f"http://127.0.0.1:{port}/mcp"
    configured = os.getenv("MCP_RESOURCE_SERVER_URL", "").strip()
    if configured:
        return configured
    return "http://127.0.0.1:8000/mcp"


async def load_mcp_tools(user_token: str) -> list[BaseTool]:
    """Load our MCP tools through langchain-mcp-adapters using the user's Bearer token."""
    client = MultiServerMCPClient(
        {
            "twiggy": {
                "transport": "streamable_http",
                "url": get_mcp_url(),
                "headers": {"Authorization": f"Bearer {user_token}"},
            }
        }
    )
    return await client.get_tools()


def create_gemini_llm() -> ChatGoogleGenerativeAI:
    api_key, model_name = get_gemini_config()
    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=api_key,
        temperature=0.2,
    )


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content) if content is not None else ""


def _parse_tool_output(raw: Any) -> Any:
    """Normalize MCP tool outputs (dict, JSON string, or content-block list) to Python data."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        if len(raw) == 1 and isinstance(raw[0], dict) and raw[0].get("type") == "text":
            return _parse_tool_output(raw[0].get("text", ""))
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


def _serialize_tool_output(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    return json.dumps(raw, ensure_ascii=False, default=str)


def _format_preview_message(preview: dict[str, Any]) -> str:
    restaurant = preview.get("restaurant") or {}
    rest_name = restaurant.get("name") or restaurant.get("id") or "Restaurant"
    items = preview.get("items") or []
    lines = [f"Order preview from {rest_name}:"]
    for item in items:
        qty = item.get("quantity", 1)
        name = item.get("name", item.get("dish_id", "Dish"))
        line_total = item.get("line_total", 0)
        lines.append(f"- {qty} x {name} — Rs {line_total}")
    total = preview.get("total", 0)
    lines.append(f"Total: Rs {total} (Cash on Delivery)")
    if total > HIGH_VALUE_THRESHOLD:
        lines.append(f"Note: This order is above Rs {HIGH_VALUE_THRESHOLD}.")
    lines.append('Reply "yes" to confirm and place this order, or "no" to cancel.')
    return "\n".join(lines)


def _format_high_value_message(preview: dict[str, Any]) -> str:
    total = preview.get("total", 0)
    return (
        f"High-value order check: Your total is Rs {total} (above Rs {HIGH_VALUE_THRESHOLD}). "
        'Please reply "yes" again to confirm placing this COD order, or "no" to cancel.'
    )


def _get_unresolved_tool_calls(state: AgentState) -> list[dict[str, Any]]:
    """Return tool calls from the latest AIMessage that do not yet have a ToolMessage."""
    messages = state.get("messages") or []
    last_ai_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if isinstance(messages[idx], AIMessage):
            last_ai_idx = idx
            break
    if last_ai_idx == -1:
        return []
    ai_msg: AIMessage = messages[last_ai_idx]
    answered_ids = {
        m.tool_call_id
        for m in messages[last_ai_idx + 1 :]
        if isinstance(m, ToolMessage)
    }
    return [tc for tc in (ai_msg.tool_calls or []) if tc["id"] not in answered_ids]


def build_agent_graph(
    llm: Any,
    tools: list[BaseTool],
    checkpointer: MemorySaver | None = None,
):
    """Build the LangGraph ordering agent with code-enforced confirmation interrupts.

    `place_order` is NEVER executed in the generic `tools` node. Every attempt to
    call `place_order` is routed through `prepare_confirmation` -> `confirm_order`,
    which uses LangGraph `interrupt(...)` to pause for explicit user confirmation
    (and pauses a SECOND time when total > Rs 2000).
    """
    tools_by_name = {tool.name: tool for tool in tools}
    llm_with_tools = llm.bind_tools(tools)

    async def agent_node(state: AgentState) -> dict[str, Any]:
        convo = [SystemMessage(content=SYSTEM_PROMPT), *state["messages"]]
        response = await llm_with_tools.ainvoke(convo)
        return {"messages": [response]}

    async def tools_node(state: AgentState) -> dict[str, Any]:
        unresolved = _get_unresolved_tool_calls(state)
        outputs: list[ToolMessage] = []
        for tc in unresolved:
            # Hard safety boundary: never execute place_order here.
            if tc["name"] == "place_order":
                continue
            tool = tools_by_name.get(tc["name"])
            if tool is None:
                outputs.append(
                    ToolMessage(
                        content=json.dumps({"error": f"Unknown tool: {tc['name']}"}),
                        name=tc["name"],
                        tool_call_id=tc["id"],
                    )
                )
                continue
            try:
                result = await tool.ainvoke(tc.get("args") or {})
                outputs.append(
                    ToolMessage(
                        content=_serialize_tool_output(result),
                        name=tc["name"],
                        tool_call_id=tc["id"],
                    )
                )
            except Exception as exc:
                outputs.append(
                    ToolMessage(
                        content=json.dumps({"error": str(exc)}),
                        name=tc["name"],
                        tool_call_id=tc["id"],
                    )
                )
        return {"messages": outputs}

    async def prepare_confirmation_node(state: AgentState) -> dict[str, Any]:
        unresolved_place = [
            tc for tc in _get_unresolved_tool_calls(state) if tc["name"] == "place_order"
        ]
        if not unresolved_place:
            return {"pending_confirmation": None}

        tool_call_ids = [tc["id"] for tc in unresolved_place]
        preview_tool = tools_by_name.get("preview_order")
        if preview_tool is None:
            return {
                "pending_confirmation": None,
                "messages": [
                    ToolMessage(
                        content=json.dumps({"error": "preview_order tool is unavailable"}),
                        name="place_order",
                        tool_call_id=tc_id,
                    )
                    for tc_id in tool_call_ids
                ],
            }

        try:
            raw_preview = await preview_tool.ainvoke({})
            preview_data = _parse_tool_output(raw_preview)
        except Exception as exc:
            return {
                "pending_confirmation": None,
                "messages": [
                    ToolMessage(
                        content=json.dumps({"error": f"Could not preview order: {exc}"}),
                        name="place_order",
                        tool_call_id=tc_id,
                    )
                    for tc_id in tool_call_ids
                ],
            }

        if not isinstance(preview_data, dict) or "confirmation_id" not in preview_data:
            return {
                "pending_confirmation": None,
                "messages": [
                    ToolMessage(
                        content=json.dumps(
                            {"error": "Preview did not return a confirmation_id", "preview": preview_data}
                        ),
                        name="place_order",
                        tool_call_id=tc_id,
                    )
                    for tc_id in tool_call_ids
                ],
            }

        return {
            "pending_confirmation": {
                "tool_call_ids": tool_call_ids,
                "preview": preview_data,
                "confirmation_id": preview_data["confirmation_id"],
                "total": int(preview_data.get("total", 0)),
                "high_value": int(preview_data.get("total", 0)) > HIGH_VALUE_THRESHOLD,
            }
        }

    async def confirm_order_node(state: AgentState) -> dict[str, Any]:
        pending = state.get("pending_confirmation")
        if not pending:
            return {"pending_confirmation": None}

        tool_call_ids: list[str] = pending["tool_call_ids"]
        preview: dict[str, Any] = pending["preview"]
        confirmation_id: str = pending["confirmation_id"]
        total: int = int(pending["total"])
        is_high_value = total > HIGH_VALUE_THRESHOLD

        # First hard interrupt: show cart preview and wait for explicit "yes".
        first_reply = interrupt(
            {
                "type": "confirm_order",
                "message": _format_preview_message(preview),
                "preview": preview,
            }
        )
        if not is_affirmative_reply(str(first_reply)):
            cancel_payload = json.dumps(
                {
                    "cancelled": True,
                    "reason": "Order was not placed because the user did not confirm.",
                }
            )
            return {
                "pending_confirmation": None,
                "messages": [
                    ToolMessage(content=cancel_payload, name="place_order", tool_call_id=tc_id)
                    for tc_id in tool_call_ids
                ],
            }

        # Second hard interrupt for orders strictly above Rs 2000.
        if is_high_value:
            second_reply = interrupt(
                {
                    "type": "confirm_high_value",
                    "message": _format_high_value_message(preview),
                    "preview": preview,
                }
            )
            if not is_affirmative_reply(str(second_reply)):
                cancel_payload = json.dumps(
                    {
                        "cancelled": True,
                        "reason": (
                            f"High-value order above Rs {HIGH_VALUE_THRESHOLD} was not placed "
                            "because the user did not confirm a second time."
                        ),
                    }
                )
                return {
                    "pending_confirmation": None,
                    "messages": [
                        ToolMessage(
                            content=cancel_payload, name="place_order", tool_call_id=tc_id
                        )
                        for tc_id in tool_call_ids
                    ],
                }

        place_tool = tools_by_name.get("place_order")
        if place_tool is None:
            return {
                "pending_confirmation": None,
                "messages": [
                    ToolMessage(
                        content=json.dumps({"error": "place_order tool is unavailable"}),
                        name="place_order",
                        tool_call_id=tc_id,
                    )
                    for tc_id in tool_call_ids
                ],
            }

        try:
            result = await place_tool.ainvoke(
                {
                    "confirmation_id": confirmation_id,
                    "confirm_high_value": is_high_value,
                }
            )
            result_text = _serialize_tool_output(result)
        except Exception as exc:
            result_text = json.dumps({"error": str(exc)})

        messages = [
            ToolMessage(content=result_text, name="place_order", tool_call_id=tool_call_ids[0])
        ]
        # If the model emitted duplicate place_order calls in one turn, answer extras safely.
        for extra_id in tool_call_ids[1:]:
            messages.append(
                ToolMessage(
                    content=json.dumps(
                        {"skipped": True, "reason": "Duplicate place_order call ignored"}
                    ),
                    name="place_order",
                    tool_call_id=extra_id,
                )
            )

        return {"pending_confirmation": None, "messages": messages}

    def route_after_agent(state: AgentState) -> str:
        unresolved = _get_unresolved_tool_calls(state)
        if not unresolved:
            return END
        if any(tc["name"] != "place_order" for tc in unresolved):
            return "tools"
        return "prepare_confirmation"

    def route_after_tools(state: AgentState) -> str:
        unresolved = _get_unresolved_tool_calls(state)
        if any(tc["name"] == "place_order" for tc in unresolved):
            return "prepare_confirmation"
        return "agent"

    def route_after_prepare(state: AgentState) -> str:
        if state.get("pending_confirmation"):
            return "confirm_order"
        return "agent"

    graph = StateGraph(AgentState)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_node("prepare_confirmation", prepare_confirmation_node)
    graph.add_node("confirm_order", confirm_order_node)

    graph.set_entry_point("agent")
    graph.add_conditional_edges(
        "agent",
        route_after_agent,
        {"tools": "tools", "prepare_confirmation": "prepare_confirmation", END: END},
    )
    graph.add_conditional_edges(
        "tools",
        route_after_tools,
        {"prepare_confirmation": "prepare_confirmation", "agent": "agent"},
    )
    graph.add_conditional_edges(
        "prepare_confirmation",
        route_after_prepare,
        {"confirm_order": "confirm_order", "agent": "agent"},
    )
    graph.add_edge("confirm_order", "agent")

    return graph.compile(checkpointer=checkpointer or _checkpointer)


def _format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


async def run_chat_stream(
    *,
    user_id: int,
    user_token: str,
    message: str,
    thread_id: str | None = None,
    llm: Any | None = None,
    tools: list[BaseTool] | None = None,
    checkpointer: MemorySaver | None = None,
) -> AsyncIterator[str]:
    """Run one chat turn (or resume a paused confirmation interrupt) and yield SSE events."""
    active_thread_id = (thread_id or "").strip() or uuid.uuid4().hex
    scoped_thread_id = f"user:{user_id}:thread:{active_thread_id}"
    config = {"configurable": {"thread_id": scoped_thread_id}}

    yield _format_sse("thread", {"thread_id": active_thread_id})

    try:
        active_tools = tools if tools is not None else await load_mcp_tools(user_token)
        active_llm = llm if llm is not None else create_gemini_llm()
        graph = build_agent_graph(active_llm, active_tools, checkpointer=checkpointer)

        snapshot = await graph.aget_state(config)
        is_resuming = bool(snapshot and snapshot.next)

        graph_input: Any = (
            Command(resume=message)
            if is_resuming
            else {"messages": [HumanMessage(content=message)]}
        )

        interrupted = False
        async for chunk in graph.astream(graph_input, config=config, stream_mode="updates"):
            if "__interrupt__" in chunk:
                for intr in chunk["__interrupt__"]:
                    interrupted = True
                    payload = intr.value if hasattr(intr, "value") else intr
                    if not isinstance(payload, dict):
                        payload = {"type": "confirm_order", "message": str(payload)}
                    yield _format_sse("interrupt", payload)
                    if payload.get("message"):
                        yield _format_sse("message", {"content": str(payload["message"])})
                continue

            for node_output in chunk.values():
                if not isinstance(node_output, dict):
                    continue
                for msg in node_output.get("messages") or []:
                    if isinstance(msg, AIMessage):
                        usage = getattr(msg, "usage_metadata", None)
                        if isinstance(usage, dict) and usage:
                            yield _format_sse(
                                "usage",
                                {
                                    "input_tokens": int(usage.get("input_tokens") or 0),
                                    "output_tokens": int(usage.get("output_tokens") or 0),
                                    "total_tokens": int(usage.get("total_tokens") or 0),
                                },
                            )
                        for tc in msg.tool_calls or []:
                            yield _format_sse(
                                "tool_call",
                                {"name": tc["name"], "args": tc.get("args") or {}},
                            )
                        text = _extract_text(msg.content).strip()
                        if text:
                            yield _format_sse("message", {"content": text})
                    elif isinstance(msg, ToolMessage):
                        yield _format_sse(
                            "tool_result",
                            {"name": msg.name or "", "content": _extract_text(msg.content)},
                        )

        yield _format_sse(
            "done",
            {"thread_id": active_thread_id, "interrupted": interrupted},
        )
    except Exception as exc:
        yield _format_sse("error", {"message": str(exc)})
