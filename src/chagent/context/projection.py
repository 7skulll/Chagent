"""Run-scoped projection of persisted messages into their model-visible form.

A projection is computed once per message instead of once per build: stripping
host metadata, substituting artifact text, capping an oversized tool result and
estimating cost are all pure functions of the stored message. The cache is keyed
by the persisted message identity, which never changes for a given row.
"""

from copy import deepcopy
from dataclasses import dataclass, replace
from uuid import UUID

from chagent.context.tokens import TokenCounter
from chagent.context.truncate import truncate_middle
from chagent.domain.artifacts import artifact_text
from chagent.domain.context import DEFAULT_MAX_TOOL_RESULT_TOKENS
from chagent.domain.messages import AssistantMessage, ImageContent, Message, TextContent, ToolCall, ToolResultMessage, UserMessage
from chagent.domain.runs import StoredMessage


def _copy_block(block):
    # Strings and signatures are immutable. Arguments can contain arbitrary
    # nested JSON, and must never alias the transcript or a previous request.
    if type(block) is ToolCall:
        return replace(block, arguments=deepcopy(block.arguments))
    if type(block) in (TextContent, ImageContent):
        return replace(block)
    return deepcopy(block)


def copy_projected(message: Message) -> Message:
    """Copy a model-visible message after removing host-only fields."""
    if type(message) is UserMessage and isinstance(message.content, str):
        return UserMessage(message.content, message.timestamp)
    if type(message) in (AssistantMessage, ToolResultMessage):
        return replace(message, content=[_copy_block(block) for block in message.content])
    return deepcopy(message)


PROJECTION_VERSION = 2


@dataclass(frozen=True, slots=True)
class Projection:
    """A message's model-visible form plus its share of the input budget.

    ``cost`` is only meaningful for counters that promise additivity; for any
    other counter it is 0 and the builder re-renders to count exactly.
    ``omitted_chars`` records how much of a tool result the cap removed, so the
    snapshot can say that the model saw an excerpt rather than the whole result.
    """

    message: Message
    cost: int
    counter: str
    omitted_chars: int = 0
    version: int = PROJECTION_VERSION
    additive: bool = True


class ProjectionCache:
    """Bounded store of projected messages for one run.

    Every entry is a private copy, so a caller that mutates a request cannot
    corrupt later builds.
    """

    def __init__(self, limit: int = 4096, *,
                 max_tool_result_tokens: int = DEFAULT_MAX_TOOL_RESULT_TOKENS):
        if limit < 1:
            raise ValueError("Projection cache limit must be positive")
        if max_tool_result_tokens < 1:
            raise ValueError("Tool result token limit must be positive")
        self.limit = limit
        self.max_tool_result_tokens = max_tool_result_tokens
        self._items: dict[UUID, Projection] = {}

    def __len__(self) -> int:
        return len(self._items)

    def project(self, item: StoredMessage, counter: TokenCounter) -> Projection:
        cached = self._items.get(item.id)
        additive = getattr(counter, "additive", False)
        if (cached is not None and cached.counter == counter.name
                and cached.additive == additive and cached.version == PROJECTION_VERSION):
            return cached
        message, omitted = self._visible(item.message)
        # Only additive counters consume a per-message cost; counting for the
        # others would serialize every message for a number nobody reads.
        cost = counter.count([message]) if additive else 0
        projection = Projection(message, cost, counter.name, omitted, additive=additive)
        if len(self._items) >= self.limit:
            self._items.clear()
        self._items[item.id] = projection
        return projection

    def _visible(self, message: Message) -> tuple[Message, int]:
        """Copy with host-only fields removed; large text stays artifact-backed."""
        if isinstance(message, ToolResultMessage):
            # Discard UI metadata before copying. Only model-visible blocks
            # survive, even for a result with a large private output payload.
            if message.artifact is not None:
                content = [TextContent(artifact_text(message.artifact)),
                           *(block for block in message.content if isinstance(block, ImageContent))]
                omitted = 0
            else:
                content, omitted = self._capped(message.content)
            return replace(message, content=[_copy_block(block) for block in content],
                           details=None, usage=None, duration_ms=None, artifact=None), omitted
        if isinstance(message, AssistantMessage):
            return replace(message, content=[_copy_block(block) for block in message.content],
                           usage=None, duration_ms=None), 0
        return copy_projected(message), 0

    def _capped(self, content) -> tuple[list, int]:
        """Cap the whole result's text, keeping image blocks as they are."""
        text = "\n".join(block.text for block in content if isinstance(block, TextContent))
        kept, omitted = truncate_middle(text, self.max_tool_result_tokens)
        if not omitted:
            return content, 0
        return [TextContent(kept), *(block for block in content if isinstance(block, ImageContent))], omitted
