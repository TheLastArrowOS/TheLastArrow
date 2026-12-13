"""Optional Langfuse-compatible tracing facade.

When Langfuse credentials are absent, tracing is a no-op. No telemetry
payload is sent outside the configured environment.
"""

import os
from typing import Any


class TraceSession:
    def __init__(self, name: str, metadata: dict[str, Any] | None = None):
        self.name = name
        self.metadata = metadata or {}
        self.enabled = bool(
            os.getenv("LANGFUSE_PUBLIC_KEY")
            and os.getenv("LANGFUSE_SECRET_KEY")
        )

    def start_span(self, name: str, metadata: dict[str, Any] | None = None):
        return TraceSpan(name, metadata, enabled=self.enabled)


class TraceSpan:
    def __init__(self, name: str, metadata: dict[str, Any] | None = None, *, enabled: bool):
        self.name = name
        self.metadata = metadata or {}
        self.enabled = enabled

    def end(self, output: dict[str, Any] | None = None):
        if not self.enabled:
            return
        # Provider SDK integration belongs here. No external call is made by default
        # until Langfuse is explicitly configured.
