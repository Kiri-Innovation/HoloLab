"""Limit concurrent preview metadata while a single-node run submits."""

from __future__ import annotations

import asyncio


class PreviewWorkBudget:
    def __init__(self, app):
        self.app = app
        self.changed = asyncio.Condition()
        self.active_submissions = 0
        self.active_previews = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        segments = scope["path"].split("/")
        method = scope["method"]
        foreground = (
            method == "POST"
            and segments[1:3] == ["api", "workflows"]
            and (
                (len(segments) == 5 and segments[4] == "prepare")
                or (len(segments) == 6 and segments[4] == "dispatch")
            )
        )
        preview = (
            method == "GET"
            and segments[1:3] == ["api", "handles"]
            and (len(segments) == 4 or (len(segments) == 5 and segments[4] == "summary"))
        )

        if not (foreground or preview):
            await self.app(scope, receive, send)
            return

        async with self.changed:
            if foreground:
                self.active_submissions += 1
            else:
                # Keep at least one preview moving even under a continuous
                # run load. In-flight preview responses finish normally.
                await self.changed.wait_for(
                    lambda: self.active_previews < (1 if self.active_submissions else 3)
                )
                self.active_previews += 1
        try:
            await self.app(scope, receive, send)
        finally:
            async with self.changed:
                if foreground:
                    self.active_submissions -= 1
                else:
                    self.active_previews -= 1
                self.changed.notify_all()
