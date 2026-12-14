# -*- coding: utf-8 -*-
"""OpenAI-client proxy used by the evaluation harness."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any


class InstrumentedClient:
    """Pin temperature and record per-call timing without changing the agent."""

    def __init__(self, inner, temperature: float | None = None, *, filter_tools=None) -> None:
        self._inner = inner
        self._temperature = temperature
        self._filter_tools = filter_tools
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    def _create(self, *args, **kwargs):
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        if self._filter_tools is not None and kwargs.get("tools"):
            tools = self._filter_tools(kwargs["tools"])
            if tools:
                kwargs["tools"] = tools
                choice = kwargs.get("tool_choice")
                if isinstance(choice, dict) and choice.get("function") not in [
                    {"name": tool["function"]["name"]} for tool in tools
                ]:
                    kwargs["tool_choice"] = "auto"
            else:
                for key in ("tools", "tool_choice", "parallel_tool_calls"):
                    kwargs.pop(key, None)
        started = time.monotonic()
        try:
            return self._inner.chat.completions.create(*args, **kwargs)
        finally:
            self.calls.append(
                {
                    "temperature": kwargs.get("temperature"),
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                }
            )

    def __getattr__(self, name):
        return getattr(self._inner, name)
