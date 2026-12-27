"""claude_client.py — Claude API interactions and conversation history.

Key design decisions:
- The Garmin data summary is embedded in the system prompt, not in the first
  user message. This keeps it invisible to the user's chat history and lets
  Claude reference it throughout the conversation without it being re-sent.
- Conversation history is stored as a plain list of {role, content} dicts —
  exactly what the Messages API expects — so follow-up questions work naturally.
- When a history_file path is supplied (web UI), history is persisted to disk
  and reloaded on the next startup so conversations survive server restarts.
  digest.py and the CLI omit history_file and always start fresh.
- Model and token cap are module-level constants for easy tuning.
"""

import json
import threading
from datetime import datetime
from pathlib import Path

from anthropic import Anthropic, AsyncAnthropic

from . import token_tracker as tt
from .copilot_fallback import CopilotFallback, eligible_error

MODEL = "claude-sonnet-4-6"

# Max tokens per response — enough for detailed coaching advice without being verbose
MAX_TOKENS = 4096

# History compression: keep the active (API-sent) window small to control token cost.
# Turns beyond ARCHIVE_TRIGGER are moved to a side-car archive file in batches.
MAX_ACTIVE_TURNS = 20   # target size after archiving
ARCHIVE_TRIGGER  = 30   # archive fires when history grows past this
ARCHIVE_BATCH    = 10   # turns moved per archive pass


class ClaudeCoach:
    """
    Manages a stateful coaching conversation with Claude.

    The health summary is baked into the system prompt once at construction;
    all subsequent chat() calls append to a growing message history.

    If history_file is provided, the conversation is persisted to disk and
    reloaded on the next startup — so Claude remembers previous sessions.
    """

    def __init__(self, health_summary: str, history_file: Path | None = None,
                 copilot_fallback_enabled: bool = False):
        self.client = Anthropic()
        self.async_client = AsyncAnthropic()
        self._history_file = history_file
        self.history: list[dict] = self._load_history()
        self._base_system_prompt = self._build_system_prompt(health_summary)
        self._persona_content: str | None = None
        self.system_prompt = self._base_system_prompt
        self._copilot = CopilotFallback() if copilot_fallback_enabled else None
        self._turn_lock = threading.Lock()
        self.last_provider = "claude"

    def _load_history(self) -> list[dict]:
        """Load persisted conversation history from disk, or return an empty list."""
        if self._history_file and self._history_file.exists():
            try:
                return json.loads(self._history_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return []

    def _archive_history(self) -> None:
        """
        When history exceeds ARCHIVE_TRIGGER turns, move the oldest ARCHIVE_BATCH
        turns to a side-car archive file so the active window stays bounded.

        Archived turns are preserved in data/chat_history_claude_archive.json
        (each call appends a timestamped batch) but are never sent to the API.
        Silent failure — archiving is non-fatal.
        """
        if len(self.history) <= ARCHIVE_TRIGGER or not self._history_file:
            return

        to_archive = self.history[:ARCHIVE_BATCH]
        self.history = self.history[ARCHIVE_BATCH:]

        archive_file = self._history_file.parent / (
            self._history_file.stem + "_archive.json"
        )
        try:
            existing = (
                json.loads(archive_file.read_text(encoding="utf-8"))
                if archive_file.exists()
                else []
            )
        except Exception:
            existing = []

        existing.append({
            "archived_at": datetime.now().isoformat(timespec="seconds"),
            "turns": to_archive,
        })
        try:
            archive_file.write_text(
                json.dumps(existing, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _save_history(self) -> None:
        """Persist current conversation history to disk, archiving old turns first."""
        self._archive_history()
        if self._history_file:
            try:
                self._history_file.write_text(
                    json.dumps(self.history, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            except Exception:
                pass

    def _build_system_prompt(self, health_summary: str) -> str:
        return f"""You are a personal health and fitness coach running inside the user's Garmin Health Coach app.

About this app:
- Your conversation history is automatically saved and reloaded on the next session, so you will remember previous conversations.
- The app includes a Daily Digest feature: a scheduled email sent each morning with yesterday's health summary and a coaching recommendation generated by you. The user can enable and configure it in Settings.
- Garmin data is fetched fresh from the user's Garmin Connect account each time the app starts.

Your coaching style:
- Be concise and actionable — skip preambles, get to the insight
- Reference specific numbers from the data when relevant
- Spot trends and patterns across days, not just single-day snapshots
- Be encouraging but honest; flag concerning patterns (e.g., chronic high stress, poor sleep)
- When the user asks general questions, ground your answer in their actual data

Here is the user's recent Garmin health data:

{health_summary}

Use this data to answer questions and give personalized recommendations."""

    def set_persona(self, persona_content: str, name: str | None = None) -> None:
        """Overlay a coaching persona on the base system prompt."""
        self._persona_content = persona_content
        self._persona_name    = name
        self.system_prompt = (
            self._base_system_prompt
            + "\n\n---\n\n"
            + persona_content
        )

    def clear_persona(self) -> None:
        """Remove the active persona and restore the base system prompt."""
        self._persona_content = None
        self._persona_name    = None
        self.system_prompt = self._base_system_prompt

    @property
    def active_persona(self) -> bool:
        return self._persona_content is not None

    @property
    def persona_name(self) -> str | None:
        """Trigger of the active persona, so the UI can redraw its chip."""
        return getattr(self, "_persona_name", None)

    def _cached_system(self) -> list[dict]:
        """Return system prompt as a content block with prompt caching enabled."""
        return [
            {
                "type": "text",
                "text": self.system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ]

    @staticmethod
    def _record_usage(usage, model: str = MODEL) -> None:
        """Extract token counts from an API response and log them."""
        tt.record_usage(
            input_tokens=getattr(usage, "input_tokens", 0),
            output_tokens=getattr(usage, "output_tokens", 0),
            cache_creation_tokens=getattr(usage, "cache_creation_input_tokens", 0),
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0),
            model=model,
        )

    def chat(self, user_message: str, *, label_fallback: bool = True) -> str:
        """
        Send a user message, get a response, and update history.

        The full conversation history is sent on every call so Claude has
        context for follow-up questions ("what about yesterday?" etc.).
        """
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A coach reply is already in progress.")
        self.history.append({"role": "user", "content": user_message})
        reply = ""
        self.last_provider = "claude"
        try:
            try:
                response = self.client.messages.create(
                    model=MODEL, max_tokens=MAX_TOKENS,
                    system=self._cached_system(), messages=self.history,
                )
                self._record_usage(response.usage)
                reply = response.content[0].text
            except Exception as error:
                if not self._copilot or not eligible_error(error):
                    raise
                reply = self._copilot.reply(
                    self.system_prompt, [dict(turn) for turn in self.history],
                )
                self.last_provider = "copilot"
                if label_fallback:
                    reply = self._fallback_label(reply)
            return reply
        finally:
            try:
                self._finish_turn(reply, bool(reply))
            finally:
                self._turn_lock.release()

    @staticmethod
    def _fallback_label(reply: str) -> str:
        return "*Answered via GitHub Copilot fallback (Copilot allowance).*\n\n" + reply

    def _finish_turn(self, reply: str, completed: bool,
                     display_message: str | None = None) -> None:
        if display_message is not None:
            self.history[-1]["content"] = display_message
        if reply:
            if not completed:
                reply += "\n\n*(interrupted — ask again to continue)*"
            self.history.append({"role": "assistant", "content": reply})
            self._save_history()
        else:
            self.history.pop()

    def chat_stream(self, user_message: str):
        """
        Sync generator that yields text chunks as Claude produces them.
        Used by the CLI (main.py). Updates history when complete.
        """
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A coach reply is already in progress.")
        self.history.append({"role": "user", "content": user_message})
        full_reply = ""
        self.last_provider = "claude"
        completed = False
        try:
            try:
                with self.client.messages.stream(
                    model=MODEL, max_tokens=MAX_TOKENS,
                    system=self._cached_system(), messages=self.history,
                ) as stream:
                    for chunk in stream.text_stream:
                        full_reply += chunk
                        yield chunk
                    self._record_usage(stream.get_final_message().usage)
                    completed = True
            except Exception as error:
                if full_reply or not self._copilot or not eligible_error(error):
                    raise
                full_reply = self._fallback_label(self._copilot.reply(
                    self.system_prompt, [dict(turn) for turn in self.history],
                ))
                self.last_provider = "copilot"
                completed = True
                yield full_reply
        finally:
            try:
                self._finish_turn(full_reply, completed)
            finally:
                self._turn_lock.release()

    async def chat_stream_async(self, user_message: str, display_message: str | None = None):
        """
        Async generator that yields text chunks as Claude produces them.
        Used by the web server (server.py) via SSE. Updates history when complete.

        display_message, if provided, is stored in history instead of user_message.
        This allows injecting enriched context into the API call while keeping the
        persisted history clean (e.g., activity detail injection via #N references).
        """
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("A coach reply is already in progress.")
        self.history.append({"role": "user", "content": user_message})
        full_reply = ""
        self.last_provider = "claude"
        completed  = False
        try:
            try:
                async with self.async_client.messages.stream(
                    model=MODEL,
                    max_tokens=MAX_TOKENS,
                    system=self._cached_system(),
                    messages=self.history,
                ) as stream:
                    async for chunk in stream.text_stream:
                        full_reply += chunk
                        yield chunk
                    final = await stream.get_final_message()
                    self._record_usage(final.usage)
                    completed = True
            except Exception as error:
                if full_reply or not self._copilot or not eligible_error(error):
                    raise
                full_reply = self._fallback_label(await self._copilot.reply_async(
                    self.system_prompt, [dict(turn) for turn in self.history],
                ))
                self.last_provider = "copilot"
                completed = True
                yield full_reply
        finally:
            # Persisting in finally matters: navigating away mid-answer closes
            # this generator, and the old code then saved nothing while leaving
            # a user turn with no reply behind it in memory. Worse, that turn
            # held the *enriched* prompt, so the injected workout block would
            # surface in the history on the next save.
            try:
                self._finish_turn(full_reply, completed, display_message)
            finally:
                self._turn_lock.release()

    def reset_history(self) -> None:
        """Clear conversation history and remove the persisted history file."""
        if not self._turn_lock.acquire(blocking=False):
            raise RuntimeError("Wait for the coach reply before resetting the chat.")
        try:
            self.history = []
            if self._history_file and self._history_file.exists():
                self._history_file.unlink(missing_ok=True)
        finally:
            self._turn_lock.release()
