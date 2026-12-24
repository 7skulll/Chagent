"""Select whole turns from validated history, independently of prompt rendering."""

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from chagent.context.projection import Projection
from chagent.domain.messages import SystemMessage, UserMessage
from chagent.domain.runs import StoredMessage


class ContextBudgetError(ValueError):
    def __init__(self, message: str, *, required_tokens: int | None = None, input_budget: int | None = None):
        self.required_tokens = required_tokens
        self.input_budget = input_budget
        super().__init__(message)


class ContextIntegrityError(ValueError):
    pass


@dataclass(slots=True)
class Selection:
    selected: set[UUID]
    reasons: dict[UUID, str]
    exclusion: str
    required_cost: int
    projected_cost: int
    # Only additive counters can reuse the unscaled total for the final request.
    coarse_cost: int | None


def _turns(history: list[StoredMessage], current_run_id: UUID | None, has_summary: bool):
    """IDs are unique after replay validation. System messages never split a turn."""
    groups: list[list[UUID]] = []
    pinned: set[UUID] = set()
    required: set[UUID] = set()
    current = False
    for item in history:
        if isinstance(item.message, SystemMessage):
            pinned.add(item.id)
            continue
        if isinstance(item.message, UserMessage) or not groups:
            if groups and current:
                required.update(groups[-1])
            if not groups and not has_summary and not isinstance(item.message, UserMessage):
                raise ContextIntegrityError("History must begin with user input or system instructions")
            groups.append([])
            current = False
        groups[-1].append(item.id)
        if current_run_id is not None and item.run_id == current_run_id:
            current = True
    if not groups:
        raise ContextIntegrityError("Context requires user input")
    # Regeneration can have no messages of its own. Always keep the latest turn.
    required.update(groups[-1])
    return groups, pinned, required


def select_turns(
    history: list[StoredMessage], visible: dict[UUID, Projection], *,
    current_run_id: UUID | None, has_summary: bool, limit: int, budget: int,
    allow_over_budget: bool, scale: float, prefix_cost: int | None,
    count_exact: Callable[[set[UUID]], int],
) -> Selection:
    """Price only new turns when additive. Round the total once per decision."""
    groups, pinned, required = _turns(history, current_run_id, has_summary)
    selected = pinned | required
    reasons = dict.fromkeys(pinned, "system_instruction")
    reasons.update(dict.fromkeys(required, "current_turn"))

    def scaled(raw: int) -> int:
        return raw if scale == 1.0 else round(raw * scale)

    raw = (count_exact(selected) if prefix_cost is None else
           prefix_cost + sum(visible[key].cost for key in selected))
    required_cost = scaled(raw)
    if required_cost > budget and not allow_over_budget:
        raise ContextBudgetError(
            f"Required context estimate {required_cost} exceeds input budget {budget}; "
            "current input, task constraints and tool results were not truncated",
            required_tokens=required_cost, input_budget=budget,
        )
    exclusion = "history_limit"
    for group in reversed(groups):
        # Groups are disjoint and required turns are always included in full.
        if group[0] in required:
            continue
        if len(selected) + len(group) > limit:
            break
        trial = (count_exact(selected.union(group)) if prefix_cost is None else
                 raw + sum(visible[key].cost for key in group))
        if scaled(trial) > budget:
            exclusion = "token_budget"
            break
        raw = trial
        selected.update(group)
        reasons.update(dict.fromkeys(group, "recent_complete_turn"))

    projected = (count_exact(set(visible)) if prefix_cost is None else
                 prefix_cost + sum(item.cost for item in visible.values()))
    return Selection(selected, reasons, exclusion, required_cost, scaled(projected),
                     raw if prefix_cost is not None else None)
