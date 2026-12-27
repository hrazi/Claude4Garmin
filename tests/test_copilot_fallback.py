import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from anthropic import APIConnectionError, APIStatusError

from coach.claude_client import ClaudeCoach
from coach.copilot_fallback import CopilotFallback, CopilotError, eligible_error


def api_error(status, message="failure"):
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.test"))
    return APIStatusError(message, response=response, body={"error": {"message": message}})


class PolicyTests(unittest.TestCase):
    def test_only_service_and_quota_errors_are_eligible(self):
        for status in (402, 429, 500, 503, 529):
            self.assertTrue(eligible_error(api_error(status)))
        self.assertTrue(eligible_error(api_error(400, "Your credit balance is too low")))
        self.assertTrue(eligible_error(APIConnectionError(request=httpx.Request("POST", "https://example.test"))))
        for error in (api_error(401), api_error(403), api_error(400, "prompt too long"), ValueError("bad")):
            self.assertFalse(eligible_error(error))

    def test_protocol_requires_successful_result_and_answer(self):
        answer = {"type": "assistant.message", "data": {"content": "Hello", "toolRequests": []}}
        result = {"type": "result", "exitCode": 0}
        encode = lambda events: "\n".join(json.dumps(e) for e in events)
        self.assertEqual(CopilotFallback.parse_output(encode([answer, result])), "Hello")
        for events in ([answer], [result], [answer, {**result, "exitCode": 1}],
                       [answer, {"type": "session.error", "data": {}}, result],
                       [{"type": "assistant.message", "data": {"toolRequests": [{}]}}, result]):
            with self.assertRaises(CopilotError):
                CopilotFallback.parse_output(encode(events))
        with self.assertRaises(CopilotError):
            CopilotFallback.parse_output("not JSON")


class CoachTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with patch("coach.claude_client.Anthropic"), patch("coach.claude_client.AsyncAnthropic"):
            self.coach = ClaudeCoach("Synthetic context", Path(self.tmp.name) / "history.json",
                                     copilot_fallback_enabled=True)
        self.fallback = MagicMock()
        self.fallback.reply.return_value = "Backup answer"
        self.fallback.reply_async = AsyncMock(return_value="Backup answer")
        self.coach._copilot = self.fallback

    async def collect(self, message="Hello", **kw):
        return "".join([s async for s in self.coach.chat_stream_async(message, **kw)])

    def test_sync_falls_back_and_saves_exactly_one_exchange(self):
        self.coach.client.messages.create.side_effect = api_error(429)
        reply = self.coach.chat("Hello")
        self.assertIn("GitHub Copilot", reply)
        self.assertIn("Backup answer", reply)
        self.assertEqual(len(self.coach.history), 2)
        self.fallback.reply.assert_called_once()

    def test_structured_digest_reply_stays_valid_json(self):
        self.coach.client.messages.create.side_effect = api_error(429)
        self.fallback.reply.return_value = '{"recommendation":"Rest"}'
        reply = self.coach.chat("Return JSON", label_fallback=False)
        self.assertEqual(json.loads(reply), {"recommendation": "Rest"})
        self.assertEqual(self.coach.last_provider, "copilot")

    def test_sync_primary_failure_without_fallback_rolls_back(self):
        self.coach._copilot = None
        self.coach.client.messages.create.side_effect = api_error(429)
        with self.assertRaises(APIStatusError):
            self.coach.chat("Hello")
        self.assertEqual(self.coach.history, [])
        self.assertFalse(self.coach._turn_lock.locked())

    def test_sync_stream_fallback_is_labelled(self):
        self.coach.client.messages.stream.side_effect = api_error(429)
        reply = "".join(self.coach.chat_stream("Hello"))
        self.assertIn("GitHub Copilot", reply)
        self.assertEqual(len(self.coach.history), 2)

    async def test_async_credit_failure_preserves_persona_and_clean_history(self):
        self.coach.set_persona("Synthetic persona")
        self.coach.async_client.messages.stream.side_effect = api_error(400, "credit balance is too low")
        reply = await self.collect("Enriched context", display_message="Hello")
        self.assertIn("GitHub Copilot", reply)
        self.assertEqual(self.coach.history[0]["content"], "Hello")
        sent_system, sent_messages = self.fallback.reply_async.call_args.args
        self.assertIn("Synthetic persona", sent_system)
        self.assertEqual(sent_messages[-1]["content"], "Enriched context")
        self.assertEqual(len(json.loads(self.coach._history_file.read_text())), 2)

    async def test_disabled_fallback_does_not_run(self):
        self.coach._copilot = None
        self.coach.async_client.messages.stream.side_effect = api_error(429)
        with self.assertRaises(APIStatusError):
            await self.collect()
        self.assertEqual(self.coach.history, [])

    async def test_auth_failure_is_not_hidden(self):
        self.coach.async_client.messages.stream.side_effect = api_error(401)
        with self.assertRaises(APIStatusError):
            await self.collect()
        self.fallback.reply_async.assert_not_called()
        self.assertEqual(self.coach.history, [])

    async def test_partial_primary_never_triggers_fallback(self):
        async def chunks():
            yield "Partial"
            raise api_error(503)
        stream = MagicMock()
        stream.text_stream = chunks()
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=stream)
        manager.__aexit__ = AsyncMock(return_value=False)
        self.coach.async_client.messages.stream.return_value = manager
        with self.assertRaises(APIStatusError):
            await self.collect()
        self.fallback.reply_async.assert_not_called()
        self.assertIn("interrupted", self.coach.history[-1]["content"])

    async def test_fallback_failure_leaves_no_dangling_user_turn(self):
        self.coach.async_client.messages.stream.side_effect = api_error(429)
        self.fallback.reply_async.side_effect = CopilotError("not logged in")
        with self.assertRaisesRegex(CopilotError, "not logged in"):
            await self.collect()
        self.assertEqual(self.coach.history, [])

    async def test_successful_primary_does_not_call_fallback(self):
        async def chunks():
            yield "Primary"
        stream = MagicMock()
        stream.text_stream = chunks()
        stream.get_final_message = AsyncMock(return_value=SimpleNamespace(usage=SimpleNamespace()))
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=stream)
        manager.__aexit__ = AsyncMock(return_value=False)
        self.coach.async_client.messages.stream.return_value = manager
        with patch.object(self.coach, "_record_usage"):
            self.assertEqual(await self.collect(), "Primary")
        self.fallback.reply_async.assert_not_called()

    async def test_cancel_during_fallback_rolls_back_and_unlocks(self):
        self.coach.async_client.messages.stream.side_effect = api_error(429)
        entered = asyncio.Event()
        async def pending(*args):
            entered.set()
            await asyncio.sleep(30)
        self.fallback.reply_async.side_effect = pending
        task = asyncio.create_task(self.collect())
        await entered.wait()
        with self.assertRaisesRegex(RuntimeError, "already in progress"):
            await self.collect("Second message")
        with self.assertRaisesRegex(RuntimeError, "Wait for"):
            self.coach.reset_history()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.coach.history, [])
        self.assertFalse(self.coach._turn_lock.locked())


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / "config.json").write_text("// CLI header\n{}")
        (self.home / "settings.json").write_text('{"disableAllHooks":true,"memory":false}')
        self.transport = CopilotFallback(home=self.home)

    def test_command_and_environment_isolation(self):
        with patch("shutil.which", return_value="/bin/copilot"):
            command = self.transport._command()
        self.assertIn("--available-tools=__garmin_no_tools__", command)
        self.assertIn("--disable-builtin-mcps", command)
        self.assertIn("--no-custom-instructions", command)
        self.assertNotIn("--no-auto-login", command)
        self.assertNotIn("--allow-all-tools", command)
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "dummy", "COPILOT_PROVIDER_BASE_URL": "dummy",
                                     "OTEL_EXPORTER_OTLP_ENDPOINT": "dummy", "GITHUB_TOKEN": "dummy"}):
            env = self.transport._environment()
        self.assertEqual(env["COPILOT_HOME"], str(self.home))
        for key in ("ANTHROPIC_API_KEY", "COPILOT_PROVIDER_BASE_URL", "GITHUB_TOKEN",
                    "OTEL_EXPORTER_OTLP_ENDPOINT"):
            self.assertNotIn(key, env)

    def test_integrations_fail_closed(self):
        self.transport._check_isolation()
        (self.home / "mcp-config.json").write_text('{"mcpServers":{"example":{}}}')
        with self.assertRaisesRegex(CopilotError, "MCP"):
            self.transport._check_isolation()
        (self.home / "mcp-config.json").unlink()
        (self.home / "settings.json").write_text('{"memory":false}')
        with self.assertRaisesRegex(CopilotError, "disable"):
            self.transport._check_isolation()

    async def test_subprocess_uses_stdin_and_accepts_only_completed_output(self):
        code = (
            "import sys,json; p=json.loads(sys.stdin.read().split('\\n',1)[1]); "
            "assert p['messages'][0]['content']=='synthetic'; "
            "print(json.dumps({'type':'assistant.message','data':{'content':'OK'}})); "
            "print(json.dumps({'type':'result','exitCode':0}))"
        )
        with patch.object(self.transport, "_command", return_value=[sys.executable, "-c", code]):
            self.assertEqual(await self.transport.reply_async("test", [{"role": "user", "content": "synthetic"}]), "OK")

    async def test_nonzero_exit_does_not_leak_stderr(self):
        code = "import sys; sys.stdin.read(); print('sensitive test marker', file=sys.stderr); sys.exit(1)"
        with patch.object(self.transport, "_command", return_value=[sys.executable, "-c", code]):
            with self.assertRaises(CopilotError) as caught:
                await self.transport.reply_async("test", [])
        self.assertNotIn("sensitive test marker", str(caught.exception))

    async def test_timeout_kills_and_reaps_subprocess(self):
        self.transport.timeout = 0.1
        real_spawn = asyncio.create_subprocess_exec
        spawned = []
        async def capture(*args, **kwargs):
            process = await real_spawn(*args, **kwargs)
            spawned.append(process)
            return process
        with patch.object(self.transport, "_command", return_value=[
            sys.executable, "-c", "import sys,time; sys.stdin.read(); time.sleep(30)",
        ]), patch("asyncio.create_subprocess_exec", side_effect=capture):
            with self.assertRaisesRegex(CopilotError, "timed out"):
                await self.transport.reply_async("test", [])
        self.assertIsNotNone(spawned[0].returncode)

    async def test_cancellation_kills_and_reaps_subprocess(self):
        real_spawn = asyncio.create_subprocess_exec
        ready = asyncio.Event()
        spawned = []
        async def capture(*args, **kwargs):
            process = await real_spawn(*args, **kwargs)
            spawned.append(process)
            ready.set()
            return process
        with patch.object(self.transport, "_command", return_value=[
            sys.executable, "-c", "import sys,time; sys.stdin.read(); time.sleep(30)",
        ]), patch("asyncio.create_subprocess_exec", side_effect=capture):
            task = asyncio.create_task(self.transport.reply_async("test", []))
            await ready.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(spawned[0].returncode)


class WiringTests(unittest.TestCase):
    def test_factory_passes_opt_in_to_claude_only(self):
        from coach import server
        with patch.object(server.sm, "load_settings", return_value={
            "ai_provider": "claude", "copilot_fallback_enabled": True,
        }), patch.object(server, "ClaudeCoach") as coach:
            server._make_coach("test", Path("synthetic.json"))
            self.assertTrue(coach.call_args.kwargs["copilot_fallback_enabled"])


if __name__ == "__main__":
    unittest.main()
