"""Share the unified conversation store with local agent apps, and process it.

* :mod:`.store`    -- the read interface (Protocol), output redaction, path guards
* :mod:`.adapter`  -- the one file that knows the store's schema and ingest
* :mod:`.policy`   -- per-app visibility and opt-out
* :mod:`.share`    -- read-only search / get / list / handoff
* :mod:`.worker`   -- the asynchronous, idempotent job runner
* :mod:`.backends` -- injectable model backends (local by default)
* :mod:`.schedule` -- the launchd template (printed, never installed)
"""

from __future__ import annotations

from memfw.history.simple_fts import (
    SIMPLE_VERSION,
    ConversationQueryPlan,
    SimpleUnavailable,
    conversation_query_terms,
    load_simple,
    plan_conversation_query,
    prepare_query,
    segment_with_library,
)

from .policy import OPERATOR, SharePolicy
from .service import open_share, open_worker
from .share import ConversationShare, render_markdown
from .store import ConversationError, ConversationSource, SessionInfo, Turn

__all__ = [
    "OPERATOR",
    "SIMPLE_VERSION",
    "ConversationError",
    "ConversationQueryPlan",
    "ConversationShare",
    "ConversationSource",
    "SessionInfo",
    "SharePolicy",
    "SimpleUnavailable",
    "Turn",
    "conversation_query_terms",
    "load_simple",
    "open_share",
    "open_worker",
    "plan_conversation_query",
    "prepare_query",
    "render_markdown",
    "segment_with_library",
]
