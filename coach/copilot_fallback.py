"""Opt-in text-only fallback through a separately authenticated Copilot CLI."""

import asyncio
import json
import os
import shutil
import signal
import tempfile
from pathlib import Path

from anthropic import APIConnectionError, APIStatusError


class CopilotError(RuntimeError):
    pass


def insufficient_credit(error: Exception) -> bool:
    # Anthropic reports an exhausted prepaid balance as 400, not 429.
    return (
        isinstance(error, APIStatusError)
        and error.status_code == 400
        and "credit balance" in str(error).lower()
    )


def eligible_error(error: Exception) -> bool:
    if isinstance(error, APIConnectionError):
        return True
    if not isinstance(error, APIStatusError):
        return False
    if error.status_code in (402, 429) or error.status_code >= 500:
        return True
    return insufficient_credit(error)


class CopilotFallback:
    def __init__(self, home: Path | None = None, timeout: float = 120):
        self.home = home or Path.home() / ".copilot-garmin"
        self.timeout = timeout

    def _command(self) -> list[str]:
        executable = shutil.which("copilot")
        if not executable:
            candidate = Path.home() / ".local" / "bin" / "copilot"
            if candidate.is_file():
                executable = str(candidate)
        if not executable:
            raise CopilotError("Copilot CLI is not installed or visible to the app.")
        if not (self.home / "config.json").is_file():
            raise CopilotError("Sign in first: COPILOT_HOME=\"$HOME/.copilot-garmin\" copilot login")
        self._check_isolation()
        return [
            executable, "--silent", "--output-format", "json", "--stream", "off",
            "--model", "auto",
            # An empty allowlist means DEFAULT tools in the CLI, not zero tools.
            "--available-tools=__garmin_no_tools__",
            "--disable-builtin-mcps", "--no-custom-instructions",
            "--no-auto-update", "--no-ask-user", "--no-remote", "--no-remote-export",
            "--no-bash-env", "--no-experimental",
        ]

    def _check_isolation(self) -> None:
        for name in ("extensions", "hooks", "installed-plugins", "skills"):
            path = self.home / name
            if path.exists() and (not path.is_dir() or any(path.iterdir())):
                raise CopilotError(f"Keep the coaching CLI home isolated: remove {name} integrations.")
        for name in ("config.json", "settings.json", "mcp-config.json"):
            path = self.home / name
            if not path.exists():
                continue
            try:
                text = path.read_text(encoding="utf-8-sig").lstrip()
                # The CLI writes a comment header before otherwise strict JSON.
                while text.startswith("//"):
                    text = text.partition("\n")[2].lstrip()
                config = json.loads(text)
            except (OSError, ValueError) as error:
                raise CopilotError(f"Cannot verify isolated CLI configuration: {name}") from error
            if not isinstance(config, dict):
                raise CopilotError(f"Invalid isolated CLI configuration: {name}")
            if any(config.get(key) for key in ("installedPlugins", "hooks", "mcpServers")):
                raise CopilotError("Plugins, hooks, and MCP servers must stay disabled in the coaching CLI home.")
        settings = self.home / "settings.json"
        if not settings.exists():
            raise CopilotError("Set disableAllHooks=true and memory=false in the coaching CLI settings.json.")
        # Parsed above; settings.json is required even when no hooks exist today.
        text = settings.read_text(encoding="utf-8-sig").lstrip()
        while text.startswith("//"):
            text = text.partition("\n")[2].lstrip()
        options = json.loads(text)
        if options.get("disableAllHooks") is not True or options.get("memory") is not False:
            raise CopilotError("Coaching CLI settings must disable all hooks and memory.")

    def _environment(self) -> dict[str, str]:
        # Do not inherit API keys, BYOK overrides, coding-session IDs, or OTEL
        # prompt exporters. The CLI resolves its own login from its secure store.
        allowed = {
            "HOME", "USERPROFILE", "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC",
            "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE",
            "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "HTTP_PROXY", "HTTPS_PROXY",
            "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
        }
        env = {key: value for key, value in os.environ.items() if key in allowed}
        env["COPILOT_HOME"] = str(self.home)
        return env

    @staticmethod
    def parse_output(output: str) -> str:
        answers = []
        succeeded = False
        try:
            for line in output.splitlines():
                if not line.strip():
                    continue
                event = json.loads(line)
                kind, data = event.get("type"), event.get("data") or {}
                if kind in ("session.error", "tool.execution_start"):
                    raise CopilotError("Copilot failed or attempted a tool call; no answer was accepted.")
                if kind == "assistant.message":
                    if data.get("toolRequests"):
                        raise CopilotError("Copilot attempted a tool call; no answer was accepted.")
                    if isinstance(data.get("content"), str) and data["content"].strip():
                        answers.append(data["content"])
                if kind == "result":
                    if event.get("exitCode") != 0:
                        raise CopilotError("Copilot reported an unsuccessful completion.")
                    succeeded = True
        except (ValueError, AttributeError, TypeError) as error:
            raise CopilotError("Copilot returned an invalid JSON response.") from error
        if not succeeded or not answers:
            raise CopilotError("Copilot did not return a completed text answer.")
        return "\n\n".join(answers)

    async def reply_async(self, system_prompt: str, messages: list[dict]) -> str:
        command = self._command()
        prompt = (
            "Answer the last user message as the Garmin app's health coach. "
            "Use only the supplied context and conversation. Do not use tools, "
            "read files, or perform actions. Return only the coaching answer. "
            "The following JSON contains the app instructions and conversation:\n"
            + json.dumps({"instructions": system_prompt, "messages": messages}, ensure_ascii=False)
        )
        # stdin avoids exposing the health context in the process command line.
        with tempfile.TemporaryDirectory(prefix="garmin-copilot-") as cwd:
            try:
                process = await asyncio.create_subprocess_exec(
                    *command, cwd=cwd, env=self._environment(),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, start_new_session=(os.name != "nt"),
                )
            except OSError as error:
                raise CopilotError("Could not start the Copilot CLI.") from error
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(prompt.encode("utf-8")), timeout=self.timeout,
                )
            except (TimeoutError, asyncio.CancelledError) as error:
                if process.returncode is None:
                    try:
                        if os.name == "nt":
                            process.kill()
                        else:
                            os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass  # The specific child exited between the check and kill.
                await process.communicate()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise CopilotError("Copilot fallback timed out; please retry.") from error
            if process.returncode:
                # Never echo raw CLI stderr: it can contain prompt/credential data.
                reason = "Check the dedicated CLI login and Copilot allowance."
                if b"No authentication information found" in stderr:
                    reason = "Sign in using COPILOT_HOME=\"$HOME/.copilot-garmin\" copilot login."
                raise CopilotError(f"Copilot fallback failed (exit {process.returncode}). {reason}")
            return self.parse_output(stdout.decode("utf-8"))

    def reply(self, system_prompt: str, messages: list[dict]) -> str:
        """Blocking entry point for CLI, digest, and thread-pool review calls."""
        return asyncio.run(self.reply_async(system_prompt, messages))
