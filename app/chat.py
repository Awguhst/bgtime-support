"""The chat: one request in, one reply out. Claude with the system prompt, the tool loop, the language guard
and the link guard."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import anthropic
from fastapi import HTTPException

from .config import Settings
from .context import ContextFiles
from .language import rewrite_in_bulgarian, stray_latin_words
from .prompt import build_system_prompt
from .schemas import ChatRequest, ChatResponse, ScreenshotReport, Usage
from .screenshots import ScreenshotAnalyst, quoted_text
from .tools import ToolContext, ToolRunner
from .tools.account import account_from_request
from .tools.shows import SiteClient

log = logging.getLogger(__name__)

SUPPORT_EMAIL = "support@bgtime.tv"
ESCALATE_MARKER = "[ESCALATE]"
FALLBACK_REPLY = (
    "Съжаляваме, в момента има технически проблем и не можем да отговорим. "
    f"Моля, опитайте отново след малко или ни пишете на {SUPPORT_EMAIL}."
)


class UpstreamError(Exception):
    """Claude could not be reached or refused the request; the caller gets a 503 with a fallback reply."""

    def __init__(self, message: str, screenshots: list[ScreenshotReport]):
        super().__init__(message)
        self.screenshots = screenshots


OnEvent = Callable[[dict], Awaitable[None]]
"""Progress callback for the streamed endpoint: {"type": "round"} before each model call, {"type": "delta",
"text"} for each piece of the reply as it is written, {"type": "tool", "name"} before a tool runs."""


class ChatService:
    def __init__(self, settings: Settings, claude: anthropic.AsyncAnthropic, context: ContextFiles,
                 site: SiteClient, tools: ToolRunner, analyst: ScreenshotAnalyst):
        self.settings = settings
        self.claude = claude
        self.context = context
        self.site = site
        self.tools = tools
        self.analyst = analyst
        self._slots = asyncio.Semaphore(settings.max_concurrent_chats)

    async def _create(self, system: list, tools: list, messages: list, max_tokens: int, usage: Usage,
                      on_event: OnEvent | None = None):
        s = self.settings
        kwargs = dict(model=s.anthropic_model, max_tokens=max_tokens, system=system, tools=tools,
                      output_config={"effort": s.claude_effort}, messages=messages)
        if on_event is None:
            response = await self.claude.messages.create(**kwargs)
        else:
            # Streamed: the text reaches the caller as it is written; the final message is the same as above.
            await on_event({"type": "round"})
            async with self.claude.messages.stream(**kwargs) as stream:
                async for event in stream:
                    if event.type == "text":
                        await on_event({"type": "delta", "text": event.text})
                response = await stream.get_final_message()
        usage.input_tokens += response.usage.input_tokens
        usage.output_tokens += response.usage.output_tokens
        usage.cache_read_tokens += response.usage.cache_read_input_tokens or 0
        return response

    async def chat(self, req: ChatRequest, request_id: str, on_event: OnEvent | None = None) -> ChatResponse:
        """With `on_event` the reply is also streamed to it as it is written (see `OnEvent`)."""
        s = self.settings
        started = time.perf_counter()

        # Only the last N messages go to Claude; the conversation must end with the customer.
        history = req.messages[-s.max_history:]
        if history[-1].role != "user":
            raise HTTPException(status_code=422, detail="The last message must be from the user")
        for i, m in enumerate(history, 1):
            if len(m.content) > s.max_message_chars:
                raise HTTPException(status_code=422, detail=f"Message {i} is longer than {s.max_message_chars} characters")

        ctx = ToolContext(customer_id=req.customer_id, customer_ip=req.customer_ip,
                          account=account_from_request(req.customer.model_dump(exclude_none=True) if req.customer else None),
                          links=self.tools.customer_links(m.content for m in history if m.role == "user"))
        usage = Usage()
        messages: list[dict] = []
        screenshots: list[ScreenshotReport] = []
        shot_texts: list[str] = []
        for i, m in enumerate(history):
            content = m.content
            if m.role == "user" and m.images:
                previous = history[i - 1].content if i and history[i - 1].role == "assistant" else ""
                content, reports, tokens = await self.analyst.render(m, previous, req.customer_id)
                usage.screenshot_tokens += tokens
                shot_texts += [r.findings for r in reports]
                if i == len(history) - 1:
                    screenshots = reports  # the reports for the message just sent go back to the caller
            messages.append({"role": m.role, "content": content})
        while messages and messages[0]["role"] != "user":  # the first message Claude sees must be the user's
            messages.pop(0)
        if not messages[-1]["content"].strip():
            raise HTTPException(status_code=422, detail="The message is empty")
        # A link in the new message that is dangerous on the face of it: the bot is told (a <link_check> block
        # in front of the customer's text), and the customer gets the warning whatever the bot then writes.
        messages[-1]["content"] = self.tools.screen_links(history[-1].content, ctx) + messages[-1]["content"]

        channels = await self.site.channel_names()
        # cache_control on the system prompt: the large, stable context is cached between requests
        system = [{"type": "text", "text": build_system_prompt(self.context, channels),
                   "cache_control": {"type": "ephemeral"}}]
        tools = self.tools.tools_for(ctx)
        tool_texts: list[str] = []
        page_texts: list[str] = []  # of tool_texts, those that came from a web page (read_link)
        events = on_event

        async def without_text(event: dict) -> None:
            if event["type"] != "delta":
                await on_event(event)

        async with self._slots:
            try:
                budget = s.max_tokens
                for round_no in range(s.max_tool_rounds + 1):
                    response = await self._create(system, tools, messages, budget, usage, events)
                    if response.stop_reason == "max_tokens" and budget == s.max_tokens:
                        # The model's thinking plus the reply did not fit (high effort): once more with twice the room
                        budget *= 2
                        log.warning("customer=%s reply truncated at %d tokens; retrying with %d", req.customer_id,
                                    s.max_tokens, budget)
                        response = await self._create(system, tools, messages, budget, usage, events)

                    tool_uses = [b for b in response.content if b.type == "tool_use"]
                    if response.stop_reason != "tool_use" or not tool_uses or round_no == s.max_tool_rounds:
                        break
                    # Run the tools and send the results back. The whole response.content is appended
                    # (thinking blocks must be passed back unchanged).
                    messages.append({"role": "assistant", "content": response.content})
                    if on_event:
                        for tu in tool_uses:
                            await on_event({"type": "tool", "name": tu.name})
                    results = await asyncio.gather(*(self.tools.run(tu.name, tu.input, ctx) for tu in tool_uses))
                    blocks = []
                    for tu, (text, is_error) in zip(tool_uses, results):
                        log.info("customer=%s tool=%s result=%s", req.customer_id, tu.name,
                                 "error" if is_error else f"{len(text)} chars")
                        usage.tool_calls.append(tu.name)
                        tool_texts.append(text)
                        if tu.name == "read_link":
                            page_texts.append(text)
                            if on_event and not is_error:
                                # What is written after reading a web page goes through the link guard before
                                # the customer sees any of it: it arrives whole, in the final event.
                                events = without_text
                        blocks.append({"type": "tool_result", "tool_use_id": tu.id, "content": text, "is_error": is_error})
                    messages.append({"role": "user", "content": blocks})

                reply = "".join(b.text for b in response.content if b.type == "text").strip()
                if response.stop_reason in ("tool_use", "refusal", "max_tokens") or not reply:
                    # tool limit hit, safety refusal, still truncated, or empty answer: hand off to a human
                    reply = FALLBACK_REPLY + ESCALATE_MARKER
            except anthropic.APIError as e:
                log.error("customer=%s claude_error=%s: %s", req.customer_id, type(e).__name__, e)
                raise UpstreamError(f"{type(e).__name__}: {e}", screenshots) from e

        escalate = ESCALATE_MARKER in reply
        reply = reply.replace(ESCALATE_MARKER, "").strip()

        customer_text = " ".join(m.content for m in history if m.role == "user")
        customer_text += " " + " ".join(q for t in shot_texts for q in quoted_text(t))

        # Link guard: after a web page was read, the reply keeps only the addresses that the prompt, the
        # customer or the other tools account for.
        trusted = [system[0]["text"], customer_text, *(t for t in tool_texts if t not in page_texts)]
        reply = self.tools.guard_reply(reply, ctx, " ".join(trusted))

        # Language guard: the model sometimes drops an English word into a Bulgarian reply. Fix it once.
        # Words the customer wrote and text seen on their screenshots may be quoted back, so they are allowed.
        stray = stray_latin_words(reply, customer_text, " ".join(tool_texts), self.context.read(ContextFiles.BOT))
        if stray:
            try:
                reply = await rewrite_in_bulgarian(self.claude, s.anthropic_model, reply, stray, s.max_tokens)
                log.info("customer=%s language_fix=%s", req.customer_id, stray)
            except anthropic.APIError as e:
                log.warning("customer=%s language_fix_failed=%s stray=%s", req.customer_id, type(e).__name__, stray)

        # A link that was not opened is always explained to the customer, whatever the model wrote.
        reply = self.tools.add_link_notices(reply, ctx)

        usage.duration_ms = int((time.perf_counter() - started) * 1000)
        log.info("chat customer=%s conversation=%s input_tokens=%d cached_tokens=%d output_tokens=%d "
                 "screenshots=%d tools=%s links=%s escalate=%s duration_ms=%d",
                 req.customer_id, req.conversation_id or "-", usage.input_tokens, usage.cache_read_tokens,
                 usage.output_tokens, len(screenshots), ",".join(usage.tool_calls) or "-",
                 ",".join(r.status for r in ctx.link_reports) or "-", escalate, usage.duration_ms)
        return ChatResponse(reply=reply, escalate=escalate, screenshots=screenshots, links=ctx.link_reports,
                            request_id=request_id, conversation_id=req.conversation_id, usage=usage)
