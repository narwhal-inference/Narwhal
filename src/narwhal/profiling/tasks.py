"""Helper for cancelling and awaiting background asyncio tasks."""

from __future__ import annotations

import asyncio
from typing import Any


async def cancel_tasks(tasks: list[asyncio.Task[Any]]) -> None:
    """Cancel every task in `tasks` and wait for them to finish."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
