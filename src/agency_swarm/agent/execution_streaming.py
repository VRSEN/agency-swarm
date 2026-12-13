import asyncio
import logging
import typing
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from agents import (
    InputGuardrailTripwireTriggered,
    OutputGuardrailTripwireTriggered,
    RunConfig,
    RunHooks,
    RunResultStreaming,
    TResponseInputItem,
)
from agents.items import MessageOutputItem, RunItem
from agents.stream_events import RunItemStreamEvent, StreamEvent
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from agency_swarm.agent.agency_session import AgencySession
from agency_swarm.agent.codex_model_input import with_codex_model_input_role_rewrite
from agency_swarm.agent.runner import Runner
from agency_swarm.agent.system_reminder_state import agency_system_reminder_run
from agency_swarm.context import MasterContext
from agency_swarm.messages import MessageFilter, MessageFormatter
from agency_swarm.streaming.id_normalizer import StreamIdNormalizer
from agency_swarm.streaming.utils import add_agent_name_to_event
from agency_swarm.tools.mcp_manager import default_mcp_manager
from agency_swarm.utils.model_utils import get_usage_tracking_model_name

from .execution_guardrails import append_guardrail_feedback, extract_guardrail_texts, prune_guardrail_messages
from .execution_helpers import extract_hosted_tool_results_if_needed
from .execution_stream_response import StreamingRunResponse

__all__ = [
    "StreamingRunResponse",
    "perform_streamed_run",
    "run_stream_with_guardrails",
    "MessageFormatter",
    "MessageFilter",
]

if TYPE_CHECKING:
    from agents.items import ModelResponse

    from agency_swarm.agent.core import AgencyContext, Agent

logger = logging.getLogger(__name__)


class _UsageTrackingRunResult(typing.Protocol):
    _sub_agent_responses_with_model: list[tuple[str | None, "ModelResponse"]]
    _main_agent_model: str


def _update_names_from_event(
    event: Any,
    current_stream_agent_name: str,
    current_agent_run_id: str,
    master_context_for_run: MasterContext,
) -> tuple[str, str]:
    """Derive agent name and run id updates from a streaming event."""
    if getattr(event, "_forwarded", False):
        return current_stream_agent_name, current_agent_run_id

    try:
        if getattr(event, "type", None) == "run_item_stream_event":
            if getattr(event, "name", None) == "handoff_occured":
                item = getattr(event, "item", None)
                target = MessageFormatter.extract_handoff_target_name(item) if item is not None else None
                if target:
                    current_stream_agent_name = target
                    current_agent_run_id = f"agent_run_{uuid.uuid4().hex}"
                    master_context_for_run._current_agent_run_id = current_agent_run_id
        elif getattr(event, "type", None) == "agent_updated_stream_event":
            new_agent = getattr(event, "new_agent", None)
            if new_agent is not None and hasattr(new_agent, "name") and new_agent.name:
                event_id = getattr(event, "id", None)
                if isinstance(event_id, str) and event_id:
                    current_agent_run_id = event_id
                elif new_agent.name != current_stream_agent_name:
                    current_agent_run_id = f"agent_run_{uuid.uuid4().hex}"
                current_stream_agent_name = new_agent.name
                master_context_for_run._current_agent_run_id = current_agent_run_id
    except Exception:
        pass
    return current_stream_agent_name, current_agent_run_id


def _persist_hosted_tool_outputs(
    *,
    agent: "Agent",
    run_items: list[RunItem],
    sender_name: str | None,
    agency_context: "AgencyContext",
) -> None:
    """Append synthetic hosted-tool outputs after a streamed run, matching non-streaming."""
    if not agency_context.thread_manager or not run_items:
        return
    hosted_tool_outputs = extract_hosted_tool_results_if_needed(agent, run_items, sender_name)
    if not hosted_tool_outputs:
        return
    filtered_items = MessageFilter.filter_messages(hosted_tool_outputs)  # type: ignore[arg-type]
    normalized_items = StreamIdNormalizer().normalize_message_dicts(filtered_items)
    agency_context.thread_manager.add_messages(normalized_items)  # type: ignore[arg-type]


def perform_streamed_run(
    *,
    agent: "Agent",
    input_items: list[TResponseInputItem],
    session: AgencySession,
    master_context_for_run: MasterContext,
    hooks_override: RunHooks | None,
    run_config_override: RunConfig | None,
    kwargs: dict[str, Any],
):
    """Return the streaming run object from Runner without guardrail logic."""
    run_config = with_codex_model_input_role_rewrite(run_config_override or RunConfig())
    # Copy so retries never wrap a previous session callback and reused configs stay clean.
    merged_callback = session.session_input_callback(run_config.session_input_callback)
    run_config = replace(run_config, session_input_callback=merged_callback)
    with agency_system_reminder_run(master_context_for_run):
        return Runner.run_streamed(
            starting_agent=agent,
            input=input_items,
            context=master_context_for_run,
            hooks=hooks_override,
            run_config=run_config,
            max_turns=kwargs.get("max_turns", 1000000),
            session=session,
        )


def run_stream_with_guardrails(
    *,
    agent: "Agent",
    initial_input_items: list[TResponseInputItem],
    session: AgencySession,
    master_context_for_run: MasterContext,
    sender_name: str | None,
    agency_context: "AgencyContext | None",
    hooks_override: RunHooks | None,
    run_config_override: RunConfig | None,
    kwargs: dict[str, Any],
    current_agent_run_id: str,
    parent_run_id: str | None,
    run_trace_id: str,
    validation_attempts: int,
    raise_input_guardrail_error: bool,
    result_callback: Callable[[RunResultStreaming], None] | None = None,
) -> StreamingRunResponse:
    """Stream events with output-guardrail retries and guidance persistence."""

    wrapper: StreamingRunResponse
    # Create cancel event at function level so it can be passed to wrapper
    cancel_requested = asyncio.Event()
    cancel_state: dict[str, Any] = {"mode": "immediate"}  # Shared state for cancel mode

    async def _guarded_stream() -> AsyncGenerator[StreamEvent | dict[str, Any]]:
        nonlocal wrapper, current_agent_run_id
        attempts_remaining = int(validation_attempts or 0)
        input_items = initial_input_items

        while True:
            if cancel_state.get("user_requested"):
                logger.info("Streaming run canceled before start; exiting worker loop")
                wrapper._resolve_final_result(None)
                return
            cancel_requested.clear()
            cancel_state.pop("run_result", None)
            master_context_for_run._is_streaming = True
            try:
                master_context_for_run._current_agent_run_id = current_agent_run_id
                master_context_for_run._parent_run_id = parent_run_id
            except Exception:
                pass

            from agency_swarm.streaming import StreamingContext

            streaming_context = StreamingContext()
            master_context_for_run.streaming_context = streaming_context

            event_queue: asyncio.Queue[StreamEvent | dict[str, Any]] = asyncio.Queue(maxsize=10)
            guardrail_exception: BaseException | None = None
            input_guardrail_from_exception = False
            exception_guardrail_guidance = ""
            input_guardrail_exception: InputGuardrailTripwireTriggered | None = None
            id_normalizer = StreamIdNormalizer()
            streaming_result: RunResultStreaming | None = None

            async def _streaming_worker(
                input_items=input_items,
                master_context_for_run=master_context_for_run,
                event_queue=event_queue,
                cancel_requested=cancel_requested,
                cancel_state=cancel_state,
                current_agent_run_id=current_agent_run_id,
                parent_run_id=parent_run_id,
                agency_context=agency_context,
                sender_name=sender_name,
            ) -> None:
                nonlocal guardrail_exception, streaming_result, input_guardrail_exception
                nonlocal input_guardrail_from_exception, exception_guardrail_guidance
                local_result = None
                try:
                    async with AsyncExitStack() as mcp_stack:
                        for server in agent.mcp_servers:
                            if getattr(server, "session", None) is None:
                                await default_mcp_manager.ensure_connected(server)
                            if getattr(server, "session", None) is None:
                                logger.warning(f"Entering async context for server {server.name}")
                                await mcp_stack.enter_async_context(server)  # type: ignore[arg-type]

                        local_result = perform_streamed_run(
                            agent=agent,
                            input_items=input_items,
                            session=session,
                            master_context_for_run=master_context_for_run,
                            hooks_override=hooks_override,
                            run_config_override=run_config_override,
                            kwargs=kwargs,
                        )
                        streaming_result = cast(RunResultStreaming, local_result)
                        cancel_state["run_result"] = streaming_result

                        # OpenAI pattern: call cancel() INSIDE the loop, then continue consuming
                        # until the generator stops naturally.
                        # Use manual iteration to check cancel_requested while waiting for events.
                        cancelled = False
                        stream_gen = local_result.stream_events()

                        # Create cancel_wait once outside the loop (Fix #4: reduce task churn)
                        cancel_wait: asyncio.Task[bool] | None = asyncio.create_task(cancel_requested.wait())

                        while True:
                            # Check for cancellation while waiting for the next event
                            next_task = asyncio.create_task(stream_gen.__anext__())

                            # Build task set: always include next_task, include cancel_wait if still active
                            tasks_to_wait: list[asyncio.Task[Any]] = [next_task]
                            if cancel_wait is not None:
                                tasks_to_wait.append(cancel_wait)

                            done, pending = await asyncio.wait(
                                tasks_to_wait,
                                return_when=asyncio.FIRST_COMPLETED,
                            )

                            # Handle cancellation request
                            if cancel_wait is not None and cancel_wait in done and not cancelled:
                                mode = cancel_state["mode"]
                                local_result.cancel(mode=mode)
                                cancelled = True
                                cancel_wait = None  # Don't reuse after it fired

                                if mode == "immediate":
                                    # Immediate mode: cancel pending task and exit quickly
                                    if next_task in pending:
                                        next_task.cancel()
                                        with suppress(asyncio.CancelledError, StopAsyncIteration):
                                            await next_task
                                else:
                                    # after_turn mode: wait for pending task to complete (don't lose event)
                                    if next_task in pending:
                                        with suppress(asyncio.CancelledError, StopAsyncIteration):
                                            await next_task

                                    # Queue the event if we got one
                                    if next_task.done():
                                        with suppress(asyncio.CancelledError, StopAsyncIteration):
                                            ev = next_task.result()
                                            await event_queue.put(ev)

                                    # Drain remaining events (OpenAI: keep polling after cancel)
                                    async for ev in stream_gen:
                                        await event_queue.put(ev)
                                break

                            # Handle next event
                            if next_task in done:
                                try:
                                    ev = next_task.result()
                                except StopAsyncIteration:
                                    # Generator exhausted normally - cleanup cancel_wait
                                    if cancel_wait is not None and not cancel_wait.done():
                                        cancel_wait.cancel()
                                        with suppress(asyncio.CancelledError):
                                            await cancel_wait
                                    break

                                # Put event to queue
                                await event_queue.put(ev)

                except OutputGuardrailTripwireTriggered as e:
                    guardrail_exception = e
                except InputGuardrailTripwireTriggered as e:
                    input_guardrail_from_exception = True
                    input_guardrail_exception = e
                    try:
                        _, guidance_text = extract_guardrail_texts(e)
                        append_guardrail_feedback(
                            agent=agent,
                            agency_context=agency_context,
                            sender_name=sender_name,
                            parent_run_id=parent_run_id,
                            run_trace_id=run_trace_id,
                            current_agent_run_id=current_agent_run_id,
                            exception=e,
                            include_assistant=False,
                        )
                        exception_guardrail_guidance = guidance_text
                    except Exception:
                        guidance_text = str(e)
                        exception_guardrail_guidance = guidance_text
                    if raise_input_guardrail_error:
                        await event_queue.put({"type": "error", "content": guidance_text})
                    else:
                        await event_queue.put({"type": "input_guardrail_guidance", "content": guidance_text})
                except Exception as e:
                    await event_queue.put({"type": "error", "content": str(e)})
                finally:
                    # Try put with timeout, fall back to put_nowait if consumer stopped
                    try:
                        await asyncio.wait_for(event_queue.put(None), timeout=5.0)
                    except TimeoutError:
                        try:
                            event_queue.put_nowait(None)
                        except asyncio.QueueFull:
                            pass  # Consumer stopped, sentinel not needed
                    cancel_state.pop("run_result", None)

            worker_task = asyncio.create_task(_streaming_worker())

            async def _forward_subagent_events(
                streaming_context=streaming_context,
                event_queue=event_queue,
            ) -> None:
                while True:
                    try:
                        sub_event = await streaming_context.get_event()
                        if sub_event is None:
                            break
                        if hasattr(sub_event, "__dict__"):
                            sub_event._forwarded = True
                        await event_queue.put(sub_event)
                    except Exception:
                        break

            forward_task = asyncio.create_task(_forward_subagent_events())

            try:
                current_stream_agent_name = agent.name
                while True:
                    if worker_task.done() and event_queue.empty():
                        break
                    try:
                        event = await asyncio.wait_for(event_queue.get(), timeout=0.25)
                    except asyncio.TimeoutError:  # noqa: UP041
                        continue
                    if event is None:
                        break
                    if isinstance(event, dict) and event.get("type") == "error":
                        yield event  # type: ignore[misc]
                        continue
                    if isinstance(event, dict) and event.get("type") == "input_guardrail_guidance":
                        guardrail_message = MessageOutputItem(
                            raw_item=ResponseOutputMessage(
                                id="msg_input_guardrail_guidance",
                                content=[
                                    ResponseOutputText(
                                        annotations=[],
                                        text=event.get("content", ""),
                                        type="output_text",
                                    )
                                ],
                                role="assistant",
                                status="completed",
                                type="message",
                            ),
                            type="message_output_item",
                            agent=agent,
                        )
                        guardrail_event = RunItemStreamEvent(
                            name="message_output_created",
                            item=guardrail_message,
                            type="run_item_stream_event",
                        )
                        yield guardrail_event
                        continue

                    (
                        current_stream_agent_name,
                        current_agent_run_id,
                    ) = _update_names_from_event(
                        event,
                        current_stream_agent_name,
                        current_agent_run_id,
                        master_context_for_run,
                    )

                    if not getattr(event, "_forwarded", False):
                        event = add_agent_name_to_event(
                            event,
                            current_stream_agent_name,
                            sender_name,
                            agent_run_id=current_agent_run_id,
                            parent_run_id=parent_run_id,
                        )

                    event = id_normalizer.normalize_stream_event(event)

                    yield event

                input_guardrail_tripped = input_guardrail_from_exception
                guardrail_guidance_text = exception_guardrail_guidance
                if streaming_result is not None:
                    guardrail_results = getattr(streaming_result, "input_guardrail_results", None)
                    if guardrail_results:
                        for gr in guardrail_results:
                            if gr.output.tripwire_triggered:
                                input_guardrail_tripped = True
                                if not guardrail_guidance_text:
                                    guardrail_guidance_text = str(gr.output.output_info or "")
                                break

                if input_guardrail_tripped:
                    # Suppress persistence and update final output to match SDK session-save suppression
                    if streaming_result is not None:
                        streaming_result.final_output = guardrail_guidance_text
                        streaming_result.new_items = []
                        streaming_result.raw_responses = []

                    if agency_context and agency_context.thread_manager:
                        pruned_messages = prune_guardrail_messages(
                            agency_context.thread_manager.get_all_messages(),
                            run_trace_id=run_trace_id,
                            agent_run_id=current_agent_run_id,
                            collapse_to_root=sender_name is None,
                        )
                        agency_context.thread_manager.replace_messages(pruned_messages)
                        agency_context.thread_manager.persist()
                    input_guardrail_from_exception = False
                    exception_guardrail_guidance = ""

                if guardrail_exception is None:
                    if (
                        input_guardrail_tripped
                        and raise_input_guardrail_error
                        and input_guardrail_exception is not None
                    ):
                        wrapper._resolve_exception(input_guardrail_exception)
                        raise input_guardrail_exception
                    if (
                        agency_context
                        and agency_context.thread_manager
                        and streaming_result is not None
                        and not input_guardrail_tripped
                    ):
                        _persist_hosted_tool_outputs(
                            agent=agent,
                            run_items=list(getattr(streaming_result, "new_items", None) or []),
                            sender_name=sender_name,
                            agency_context=agency_context,
                        )
                    if streaming_result is not None:
                        if result_callback is not None:
                            try:
                                result_callback(streaming_result)
                            except Exception:
                                logger.exception("Failed to store streaming run result callback")
                        wrapper._resolve_final_result(streaming_result)
                    else:
                        wrapper._resolve_final_result(None)
                    return

                if attempts_remaining <= 0:
                    wrapper._resolve_exception(guardrail_exception)
                    raise guardrail_exception
                attempts_remaining -= 1

                append_guardrail_feedback(
                    agent=agent,
                    agency_context=agency_context,
                    sender_name=sender_name,
                    parent_run_id=parent_run_id,
                    run_trace_id=run_trace_id,
                    current_agent_run_id=current_agent_run_id,
                    exception=guardrail_exception,
                    include_assistant=True,
                )
                # Rotate run id so retry placeholder ids cannot collide with the
                # failed attempt's preserved messages during deduplication.
                current_agent_run_id = f"agent_run_{uuid.uuid4().hex}"
                session.reset_current_agent()
                input_items = []
                continue
            except asyncio.CancelledError:
                wrapper._resolve_final_result(None)
                raise
            except Exception as exc:
                wrapper._resolve_exception(exc)
                raise
            finally:
                try:
                    cancel_requested.set()
                    if not worker_task.done():
                        try:
                            await asyncio.wait_for(worker_task, timeout=5.0)
                        except TimeoutError:
                            logger.warning("Outer: Worker timeout, force cancelling")
                            worker_task.cancel()
                            with suppress(asyncio.CancelledError):
                                await worker_task
                    if not forward_task.done():
                        forward_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await forward_task

                    if streaming_result and master_context_for_run:
                        try:
                            sub_raw_responses = master_context_for_run._sub_agent_raw_responses
                            if sub_raw_responses:
                                typed_streaming_result = cast(_UsageTrackingRunResult, streaming_result)
                                typed_streaming_result._sub_agent_responses_with_model = list(sub_raw_responses)
                                master_context_for_run._sub_agent_raw_responses.clear()
                        except Exception as e:
                            logger.debug(f"Could not store sub-agent raw_responses on streaming result: {e}")

                    if streaming_result:
                        try:
                            main_model_name = get_usage_tracking_model_name(agent.model)
                            if main_model_name:
                                cast(_UsageTrackingRunResult, streaming_result)._main_agent_model = main_model_name
                        except Exception as e:
                            logger.debug(f"Could not store main agent model on streaming result: {e}")
                except Exception:
                    pass

    wrapper = StreamingRunResponse(
        _guarded_stream(),
        cancel_event=cancel_requested,
        cancel_state=cancel_state,
    )
    return wrapper
