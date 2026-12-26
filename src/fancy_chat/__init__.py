"""An agent chat server: durable threads, streamed turns, and people who approve.

The wire is chat-v1, shared with the PHP package `particle-academy/fancy-chat-php` and the
React chat interface. Standard library only.
"""

from __future__ import annotations

from .asgi import ChatApp, Request
from .backend import AgentBackend, CancelOutcome, SuggestionRequest, SuggestsReplies, TurnInput
from .chat import Chat, StagedWrite, Undoable
from .config import DEFAULT_CONFIG, resolve_config
from .contract import (
    CORE_EVENT_TYPES,
    ENGLISH_TYPED_APPROVAL_PHRASES,
    MACHINES,
    TurnMove,
    can_decide,
    can_submit_answer,
    check_plan_update,
    is_event_type,
    is_reserved_tool_name,
    is_settling_turn_action,
    match_typed_approval,
    normalize_phrase,
    option_tone,
    pick_actionable,
    transition_approval,
    transition_delivery,
    transition_turn,
    undo_window,
    validate_event,
)
from .errors import ChatError, DuplicateRecordError, SeqConflictError
from .parts import CORE_PART_KINDS, PartLimits, part_to_text, validate_part, validate_parts
from .projection import Projection, apply_event, empty_state, project_thread, rows_of, turns_to_cancel_for_branch
from .sqlite import SqliteStore
from .status import DEFAULT_RECOVERY, Ingested, SeqLog, derive_agent_status, ingest_events, new_seq_log
from .store import MemoryStore, OpenThread, Page, Store, UndoAction
from .suggestions import check_suggestion_items, is_suggestion_text, sanitize_suggestions
from .wire import is_timestamp, parse_ms

__version__ = "0.1.0"

__all__ = [
    "CORE_EVENT_TYPES",
    "CORE_PART_KINDS",
    "DEFAULT_CONFIG",
    "DEFAULT_RECOVERY",
    "ENGLISH_TYPED_APPROVAL_PHRASES",
    "MACHINES",
    "AgentBackend",
    "CancelOutcome",
    "Chat",
    "ChatApp",
    "ChatError",
    "DuplicateRecordError",
    "Ingested",
    "MemoryStore",
    "OpenThread",
    "Page",
    "PartLimits",
    "Projection",
    "Request",
    "SeqConflictError",
    "SeqLog",
    "SqliteStore",
    "StagedWrite",
    "Store",
    "SuggestionRequest",
    "SuggestsReplies",
    "TurnInput",
    "TurnMove",
    "UndoAction",
    "Undoable",
    "apply_event",
    "can_decide",
    "can_submit_answer",
    "check_plan_update",
    "check_suggestion_items",
    "derive_agent_status",
    "empty_state",
    "ingest_events",
    "is_event_type",
    "is_reserved_tool_name",
    "is_settling_turn_action",
    "is_suggestion_text",
    "is_timestamp",
    "match_typed_approval",
    "new_seq_log",
    "normalize_phrase",
    "option_tone",
    "parse_ms",
    "part_to_text",
    "pick_actionable",
    "project_thread",
    "resolve_config",
    "rows_of",
    "sanitize_suggestions",
    "transition_approval",
    "transition_delivery",
    "transition_turn",
    "turns_to_cancel_for_branch",
    "undo_window",
    "validate_event",
    "validate_part",
    "validate_parts",
]
