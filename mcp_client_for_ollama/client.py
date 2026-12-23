"""MCP Client for Ollama - A TUI client for interacting with Ollama models and MCP servers"""
import asyncio
import json
import os
import sys
import select
# Only import Unix-specific modules on non-Windows systems
if os.name != 'nt':
    import tty # pylint: disable=E0401
    import termios # pylint: disable=E0401
else:
    import msvcrt # pylint: disable=E0401

from contextlib import AsyncExitStack, contextmanager
from typing import List, Optional

import typer
from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.text import Text
import httpx
from any_llm import AnyLLM
from any_llm.exceptions import MissingApiKeyError

from . import __version__
from .config.manager import ConfigManager
from .config.defaults import default_config, default_provider_profile
from .utils.version import check_for_updates
from .utils.constants import DEFAULT_CLAUDE_CONFIG, DEFAULT_MODEL, DEFAULT_OLLAMA_HOST, DEFAULT_PROVIDER, SUPPORTED_PROVIDERS, DEFAULT_COMPLETION_STYLE, DEFAULT_HISTORY_DISPLAY_LIMIT, MAX_COMPLETION_MENU_ROWS, OLLMCP_ASCII_ART, REASONING_EFFORT_LEVELS, DEFAULT_REASONING_EFFORT, SERVER_LOG_DIR, MCP_LOG_LEVELS
from .utils.client_logs import start_client_log
from .utils.connection import preflight_ollama, validate_provider
from .utils.images import apply_images
from .server.connector import ServerConnector
from .server import registry
from .server.cli_commands import mcp_app
from .models.manager import ModelManager
from .models.config_manager import ModelConfigManager
from .tools.manager import ToolManager, build_tool_payload
from .prompts.manager import PromptManager
from .prompts.handler import PromptHandler
from .prompts.commands import run_slash_command
from .prompts.routing import parse_user_input
from .resources.manager import ResourceManager
from .resources.handler import ResourceHandler
from .resources.parser import extract_resource_refs
from .utils.streaming import StreamingManager
from .utils.tool_display import ToolDisplayManager
from .utils.hil_manager import HumanInTheLoopManager, AbortQueryException
from .utils.fzf_style_completion import FZFStyleCompleter
from .utils.input import get_input_no_autocomplete


class MCPClient:
    """Main client class for interacting with Ollama and MCP servers"""

    ANSWER_RENDER_MODE_LABELS = {
        "plain": "Plain only",
        "markdown": "Markdown only",
        "both": "Both",
        "blocks": "Markdown (blocks)",
    }

    INPUT_MODE_LABELS = {
        "single": "Single-line",
        "multiline": "Multiline",
    }

    def __init__(self, model: str = DEFAULT_MODEL, host: str = DEFAULT_OLLAMA_HOST, provider: str = DEFAULT_PROVIDER, api_key: str = None, persist_api_key: bool = True, debug: bool = False, log_level: str = None):
        # Initialize session and client objects
        self.exit_stack = AsyncExitStack()
        self.host = host
        self.provider = provider
        self.api_key = api_key or ""
        # Whether this key may be written to the config file. Keys coming from the
        # OLLMCP_API_KEY env var (or a provider's native env var) are never persisted.
        self.persist_api_key = persist_api_key
        self.llm = AnyLLM.create(provider, api_key=api_key, api_base=host)
        self.console = Console()
        self.config_manager = ConfigManager(self.console)
        # Initialize the server connector
        self.server_connector = ServerConnector(self.exit_stack, self.console, debug=debug, log_level=log_level)
        # Initialize the model manager
        self.model_manager = ModelManager(console=self.console, default_model=model, llm=self.llm, provider=provider, api_base=host, api_key=api_key or "")
        # Initialize the model config manager
        self.model_config_manager = ModelConfigManager(console=self.console)
        # Initialize the tool manager with server connector reference
        self.tool_manager = ToolManager(console=self.console, server_connector=self.server_connector)
        # Initialize the prompt manager
        self.prompt_manager = PromptManager(console=self.console)
        # Initialize the prompt handler
        self.prompt_handler = PromptHandler(console=self.console, prompt_manager=self.prompt_manager)
        # Initialize the resource manager
        self.resource_manager = ResourceManager(console=self.console)
        # Initialize the resource handler
        self.resource_handler = ResourceHandler(console=self.console, resource_manager=self.resource_manager, server_connector=self.server_connector)
        # Initialize the streaming manager
        self.streaming_manager = StreamingManager(console=self.console)
        # Initialize the tool display manager
        self.tool_display_manager = ToolDisplayManager(console=self.console)
        # Initialize the HIL manager
        self.hil_manager = HumanInTheLoopManager(console=self.console)
        # Store server and tool data
        self.sessions = {}  # Dict to store multiple sessions
        # UI components
        self.chat_history = []  # Add chat history list to store interactions
        self.chat_input_history = InMemoryHistory()  # Preserve prompt recall across mode switches
        # Command completer for interactive prompts
        self.prompt_session = self._create_chat_prompt_session()
        # Context retention settings
        self.retain_context = True  # By default, retain conversation context
        self.actual_token_count = 0  # Actual token count from Ollama metrics
        # Thinking mode settings
        self.thinking_mode = True  # By default, thinking mode is enabled for models that support it
        self.show_thinking = True   # By default, thinking text is visible after completion
        self.reasoning_effort = DEFAULT_REASONING_EFFORT  # Effort level sent when thinking mode is on
        # Tool display settings
        self.show_tool_execution = True  # By default, show tool execution displays
        # Metrics display settings
        self.show_metrics = False  # By default, don't show metrics after each query
        self.answer_render_mode = "markdown"  # Defaults the new markdown mode (options: plain, markdown, both, blocks)
        self.input_mode = "single"  # Keep chat input single-line by default
        self.multiline_key_bindings = self._build_multiline_key_bindings()
        # Agent mode settings
        self.loop_limit = 7  # Maximum follow-up tool loops per query
        self.default_configuration_status = False  # Track if default configuration was loaded successfully
        self.model_resolution_status = None  # "no-models" | "auto-selected" | None, set during startup
        self.abort_current_query = False  # Flag to abort the current query execution
        self.monitor_paused = False  # Flag to pause cancellation monitoring
        self.monitor_paused_ack = asyncio.Event()  # Event to acknowledge pause
        # Buffer of resources loaded via @uri, injected as context before the next query
        self.pending_resources: List[dict] = []

        # Store server connection parameters for reloading
        self.server_connection_params = {
            'server_paths': None,
            'config_path': None,
            'claude_desktop': False
        }

    @contextmanager
    def _temporary_history_extension(self, entries: List[dict]):
        """Context manager for temporarily extending chat history with automatic rollback

        Args:
            entries: List of history entries to append temporarily
        """
        backup = self.chat_history.copy()
        try:
            self.chat_history.extend(entries)
            yield
        except Exception:
            self.chat_history = backup
            raise

    def _warn_vision_not_supported(self, image_count: int, source: str):
        """Display a warning panel when images cannot be processed by the current model.

        Args:
            image_count: Number of images that were skipped.
            source: Description of where the images came from (e.g. tool name, 'resource').
        """
        current_model = self.model_manager.get_current_model()
        image_label = "image" if image_count == 1 else "images"
        self.console.print(Panel(
            f"[yellow]{source} returned {image_count} {image_label}, "
            f"but the current model [cyan]{current_model}[/cyan] does not support vision.[/yellow]\n\n"
            "The images have been skipped. To process images, switch to a vision-capable model.",
            border_style="yellow",
            title="[bold yellow]Vision Not Supported[/bold yellow]",
            expand=False,
            padding=(1, 2)
        ))

    def _build_multiline_key_bindings(self):
        """Build key bindings for multiline chat input."""
        key_bindings = KeyBindings()

        @key_bindings.add("enter")
        def _insert_newline(event):
            event.current_buffer.insert_text("\n")

        @key_bindings.add("c-j")
        def _insert_newline_ctrl_j(event):
            event.current_buffer.insert_text("\n")

        @key_bindings.add("escape", "enter")
        def _submit_message(event):
            event.current_buffer.validate_and_handle()

        return key_bindings

    def _get_multiline_key_bindings(self):
        """Get or lazily initialize multiline key bindings."""
        key_bindings = getattr(self, "multiline_key_bindings", None)
        if key_bindings is None:
            key_bindings = self._build_multiline_key_bindings()
            self.multiline_key_bindings = key_bindings
        return key_bindings

    def _get_multiline_toolbar_text(self):
        """Return help text shown while multiline chat input is active."""
        return [
            (
                "fg:#000000 bg:#ffff00 noreverse",
                " Multiline mode: Enter/Ctrl+J = newline | Esc then Enter = send | /input-mode to switch ",
            )
        ]

    def _get_multiline_prompt_continuation(self, width: int, line_number: int, wrap_count: int):
        """Return continuation text for wrapped multiline input lines."""
        _ = (width, line_number, wrap_count)
        return ""

    def _create_chat_prompt_session(self, completer=None):
        """Create a configured PromptSession for chat input."""
        if completer is None:
            completer = FZFStyleCompleter()
            if getattr(self, "prompt_manager", None):
                completer.set_prompts(self.prompt_manager.list_all())

        history = getattr(self, "chat_input_history", None)
        if history is None:
            history = InMemoryHistory()
            self.chat_input_history = history

        return PromptSession(
            completer=completer,
            history=history,
            style=Style.from_dict(DEFAULT_COMPLETION_STYLE),
            complete_style='multi-column',
            reserve_space_for_menu=MAX_COMPLETION_MENU_ROWS,
        )

    def _reset_chat_prompt_session(self):
        """Recreate PromptSession while preserving the current completer state."""
        completer = None
        if getattr(self, "prompt_session", None) is not None:
            completer = getattr(self.prompt_session, "completer", None)

        self.prompt_session = self._create_chat_prompt_session(completer=completer)

    @staticmethod
    def _make_resource_context_entry(r: dict) -> dict:
        """Build a chat-history entry that injects a resource as a user/assistant turn."""
        return {
            'query': f"I'm providing the content of resource '{r['uri']}':\n\n{r['text']}",
            'response': f"I've received the content of '{r['uri']}'. I'll use it to answer your next message."
        }

    async def _process_query_with_monitoring(self, query: str, images=None):
        """Process a query with cancellation monitoring

        Args:
            query: The query to process
            images: Optional list of base64 image strings for vision models
        """
        # Reset HIL session state for new query
        self.hil_manager.reset_session()

        # Reset abort flag and monitor state
        self.abort_current_query = False
        self.monitor_paused = False
        self.monitor_paused_ack.clear()

        # Create tasks for query processing and cancellation monitoring
        query_task = asyncio.create_task(self.process_query(query, images=images))
        monitor_task = asyncio.create_task(self.monitor_cancellation())

        try:
            done, pending = await asyncio.wait(
                [query_task, monitor_task],
                return_when=asyncio.FIRST_COMPLETED
            )

            if monitor_task in done:
                query_task.cancel()
                try:
                    await query_task
                except (asyncio.CancelledError, AbortQueryException):
                    pass
                raise AbortQueryException("User aborted query")
            else:
                try:
                    await query_task
                except AbortQueryException:
                    raise

        except KeyboardInterrupt:
            self.abort_current_query = True
            query_task.cancel()
            try:
                await query_task
            except (asyncio.CancelledError, AbortQueryException):
                pass
            raise
        finally:
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass

    def display_current_model(self):
        """Display the currently selected model"""
        self.model_manager.display_current_model(
            thinking_mode=self.thinking_mode,
            reasoning_effort=self.reasoning_effort,
        )

    async def supports_thinking_mode(self) -> bool:
        """Check if the current model supports thinking mode by checking its capabilities

        Returns:
            bool: True if the current model supports thinking mode, False otherwise
        """
        try:
            current_model = self.model_manager.get_current_model()
            # Query the model's capabilities using ollama.show()
            caps = await self.model_manager.fetch_capabilities(current_model)
            return 'thinking' in caps
        except Exception:
            return False

    async def supports_vision(self) -> bool:
        """Check if the current model supports vision (image) input

        Returns:
            bool: True if the current model supports vision, False otherwise
        """
        try:
            current_model = self.model_manager.get_current_model()
            caps = await self.model_manager.fetch_capabilities(current_model)
            return 'vision' in caps
        except Exception:
            return False

    def _reasoning_effort_kwargs(self, supports_thinking: bool) -> dict:
        """Return the reasoning_effort kwarg for acompletion, or {} when thinking is off/unsupported.

        For Ollama, any-llm maps concrete levels to think="low"/"medium"/"high" and treats
        "auto" as no explicit think override (model default). Since thinking_mode=True means
        the user wants thinking, we substitute "high" for Ollama+auto to guarantee think is set.
        Cloud providers receive the level as-is including "auto" (provider's own default effort).
        """
        if not (supports_thinking and self.thinking_mode):
            return {}
        effort = self.reasoning_effort
        if self.provider == "ollama" and effort == "auto":
            effort = "high"
        return {"reasoning_effort": effort}

    async def select_model(self):
        """Let the user select an Ollama model from the available ones"""
        await self.model_manager.select_model_interactive(clear_console_func=self.clear_console)

        # After model selection, redisplay context
        self.display_available_tools()
        await self.model_manager.fetch_capabilities(self.model_manager.get_current_model())
        self.display_current_model()
        self._display_chat_history()

    def clear_console(self):
        """Clears the terminal view with OS-specific behavior:
        - Windows: Uses 'cls' (wipes history).
        - Unix (Mac/Linux): Uses 'Scroll-Push' strategy (preserves history),
        with a fallback to 'clear -x' if terminal size is undetectable.
        """
        # Check for Windows
        if os.name == 'nt':
            os.system('cls')
            return
        # For Unix-like systems
        try:
            # get the real window height
            rows = os.get_terminal_size().lines

            # Scroll-Push Strategy, print n-1 newlines to push content up without overflowing
            padding = '\n' * (rows - 1)
            move_home = '\033[H'

            # Write instantly to stdout
            sys.stdout.write(padding + move_home)
            sys.stdout.flush()

        except OSError:
            # Fallback, use ANSI clear + cursor home
            sys.stdout.write('\033[2J\033[H')
            sys.stdout.flush()

    def display_available_tools(self):
        """Display available tools with their enabled/disabled status"""
        self.tool_manager.display_available_tools()

    async def connect_to_servers(self, server_paths=None, server_urls=None, config_path=None, claude_desktop=False, server_configs=None):
        """Connect to one or more MCP servers using the ServerConnector

        Args:
            server_paths: List of paths to server scripts (.py or .js)
            server_urls: List of URLs for SSE or Streamable HTTP servers
            config_path: Path to JSON config file with server configurations
            claude_desktop: Whether to load servers from Claude Desktop's config
            server_configs: Pre-built ``mcpServers`` mapping ({name: entry})
        """
        # Store connection parameters for potential reload
        self.server_connection_params = {
            'server_paths': server_paths,
            'server_urls': server_urls,
            'config_path': config_path,
            'claude_desktop': claude_desktop,
            'server_configs': server_configs
        }

        # Connect to servers using the server connector
        sessions, available_tools, enabled_tools, prompts_by_server, resources_by_server, templates_by_server = await self.server_connector.connect_to_servers(
            server_paths=server_paths,
            server_urls=server_urls,
            config_path=config_path,
            claude_desktop=claude_desktop,
            server_configs=server_configs
        )

        # Store the results
        self.sessions = sessions

        # Set up the tool manager with the available tools and their enabled status
        self.tool_manager.set_available_tools(available_tools)
        self.tool_manager.set_enabled_tools(enabled_tools)

        # Set up the prompt manager with available prompts
        self.prompt_manager.set_prompts(prompts_by_server)

        # Set up the resource manager with available resources and templates
        self.resource_manager.set_resources(resources_by_server)
        self.resource_manager.set_templates(templates_by_server)

        # Update the FZF completer with available prompts, resources, and templates
        if self.prompt_session and self.prompt_session.completer:
            prompt_list = self.prompt_manager.list_all()
            self.prompt_session.completer.set_prompts(prompt_list)
            self.prompt_session.completer.set_resources(self.resource_manager.list_all())
            self.prompt_session.completer.set_resource_templates(self.resource_manager.list_all_templates())

    def select_tools(self):
        """Let the user select which tools to enable using interactive prompts with server-based grouping"""
        # Call the tool manager's select_tools method
        self.tool_manager.select_tools(clear_console_func=self.clear_console)

        # Display the chat history and current state after selection
        self.display_available_tools()
        self.display_current_model()
        self._display_chat_history()

    def configure_model_options(self):
        """Let the user configure model parameters like system prompt, temperature, etc."""
        self.model_config_manager.configure_model_interactive(clear_console_func=self.clear_console)

        # Display the chat history and current state after selection
        self.display_available_tools()
        self.display_current_model()
        self._display_chat_history()

    def _display_chat_history(self):
        """Display chat history when returning to the main chat interface"""
        if self.chat_history:
            self.console.print(Panel("[bold]Chat History[/bold]", border_style="blue", expand=False))

            # Display the last few conversations (limit to keep the interface clean)
            max_history = DEFAULT_HISTORY_DISPLAY_LIMIT
            history_to_show = self.chat_history[-max_history:]

            for i, entry in enumerate(history_to_show):
                # Skip resource context entries (not real conversation turns)
                if entry["query"].startswith("I'm providing the content of resource '"):
                    continue
                # Calculate query number starting from 1 for the first query
                query_number = len(self.chat_history) - len(history_to_show) + i + 1
                self.console.print(f"[bold green]Query {query_number}:[/bold green]")
                self.console.print(Text(entry["query"].strip(), style="green"))
                self.console.print("[bold blue]Answer:[/bold blue]")
                self.console.print(Markdown(entry["response"].strip()))
                self.console.print()

            if len(self.chat_history) > max_history:
                self.console.print(f"[dim](Showing last {max_history} of {len(self.chat_history)} conversations)[/dim]")

    def _extract_tool_response(self, result, has_vision: bool = False):
        """Build the text forwarded to the LLM from a tool CallToolResult.

        Returns (tool_response, tool_images).
        """
        text_parts = []
        tool_images = []  # List of base64 strings
        # Whether the server sent any text block of its own. The placeholders we
        # write for images, audio and resources are ours, not the server's.
        has_server_text = False

        for content_item in result.content:
            if hasattr(content_item, 'type') and content_item.type == "image":
                base64_data = getattr(content_item, 'data', '')
                mime_type = getattr(content_item, 'mime_type', 'unknown')
                tool_images.append(base64_data)
                if has_vision:
                    text_parts.append(f"[Image: {mime_type}, {len(base64_data)} bytes]")
                else:
                    text_parts.append(f"[Image returned but not processed: {mime_type} - current model does not support vision]")
            elif hasattr(content_item, 'type') and content_item.type == "audio":
                mime_type = getattr(content_item, 'mime_type', 'unknown')
                data = getattr(content_item, 'data', '')
                text_parts.append(f"[Audio returned but not processed: {mime_type}, {len(data)} bytes - Ollama does not support audio input]")
            elif hasattr(content_item, 'type') and content_item.type == "resource" and hasattr(content_item, 'resource'):
                # TODO: Handle MCP resource content (type="resource") — extract text/blob from
                #       content_item.resource and forward to LLM once resource support is implemented.
                resource = content_item.resource
                uri = getattr(resource, 'uri', 'unknown')
                mime_type = getattr(resource, 'mime_type', 'unknown')
                text_parts.append(f"[Resource returned but not processed: {uri} ({mime_type}) - resource support not yet implemented]")
            elif hasattr(content_item, 'type') and content_item.type == "resource_link":
                # TODO: Handle MCP resource links (type="resource_link") — fetch content via
                #       resources/read using the URI once resource support is implemented.
                uri = getattr(content_item, 'uri', 'unknown')
                name = getattr(content_item, 'name', '')
                mime_type = getattr(content_item, 'mime_type', 'unknown')
                label = f" ({name})" if name else ""
                text_parts.append(f"[Resource link returned but not fetched: {uri}{label} ({mime_type}) - resource support not yet implemented]")
            elif hasattr(content_item, 'text'):
                has_server_text = True
                text_parts.append(str(content_item.text))
            else:
                has_server_text = True
                text_parts.append(str(content_item))

        # A tool that returns structured content SHOULD also serialize it into a
        # text block, but the spec asks for that only "for backwards
        # compatibility" -- a SHOULD, so a conforming server may answer with
        # structuredContent and no text at all, and the whole result would then
        # reach the model as "no text content returned" (issue #303). So the
        # payload is forwarded exactly when the server sent no text of its own.
        # When it did, that text is what the model gets: both fields carry the
        # same information by construction -- each SDK builds them from one
        # return value -- and SEP-1624 is explicit that a client SHOULD NOT
        # forward both:
        # https://github.com/modelcontextprotocol/modelcontextprotocol/issues/1624
        # Serialized compactly (this copy is ours, and indentation buys the
        # model nothing) and with ensure_ascii=False, since escaping non-ASCII
        # to \uXXXX inflates the payload and small local models echo the escapes
        # back verbatim.
        if not has_server_text and result.structured_content is not None:
            text_parts.append(json.dumps(result.structured_content, separators=(",", ":"), ensure_ascii=False, default=str))

        tool_response = "\n\n".join(text_parts) if text_parts else "Tool executed successfully (no text content returned)"
        return tool_response, tool_images

    async def process_query(self, query: str, images=None) -> str:
        """Process a query using Ollama and available tools"""
        if not self.model_manager.get_current_model():
            self.console.print(Panel(
                "[bold yellow]No model selected.[/bold yellow]\n\n"
                "Pull one in another terminal with [bold cyan]ollama pull <model>[/bold cyan], then choose it with "
                "[bold cyan]/model[/bold cyan] or [bold cyan]/m[/bold cyan].",
                title="No Model Available", border_style="yellow", expand=False
            ))
            return ""

        # Create base message with current query
        current_message = {
            "role": "user",
            "content": query
        }
        if images:
            current_message["images"] = images

        # Build messages array based on context retention setting
        if self.retain_context and self.chat_history:
            # Include previous messages for context
            messages = []
            for entry in self.chat_history:
                # Add user message
                messages.append({
                    "role": "user",
                    "content": entry["query"]
                })
                # Add assistant response only if it's not empty
                if entry["response"]:
                    messages.append({
                        "role": "assistant",
                        "content": entry["response"]
                    })
            # Add the current query
            messages.append(current_message)
        else:
            # No context retention - just use current query
            messages = [current_message]

        # Add system prompt if one is configured
        system_prompt = self.model_config_manager.get_system_prompt()
        if system_prompt:
            messages.insert(0, {
                "role": "system",
                "content": system_prompt
            })

        # Get enabled tools from the tool manager
        enabled_tool_objects = self.tool_manager.get_enabled_tool_objects()

        if not enabled_tool_objects:
            self.console.print("[yellow]Warning: No tools are enabled. Model will respond without tool access.[/yellow]")

        # Providers reject the dot in a qualified "<server>.<tool>" name, so the
        # payload carries a sanitized one and we map it back before dispatching.
        available_tools, wire_to_qualified = build_tool_payload(enabled_tool_objects)

        # Get current model from the model manager
        model = self.model_manager.get_current_model()

        # Add thinking parameter if thinking mode is enabled and model supports it
        supports_thinking = await self.supports_thinking_mode()

        # Check vision capability once for the entire query
        has_vision = await self.supports_vision()

        # Initial LLM API call with the query and available tools.
        # The spinner in the streaming manager only starts once the response
        # headers are in, so without one here the terminal sits blank for the
        # whole request. Locally that is imperceptible; against a cloud provider
        # it is seconds, and a request that never comes back looks like a freeze.
        with self.console.status(f"[cyan]waiting for {self.provider}..."):
            stream = await self.llm.acompletion(
                model=model,
                messages=apply_images(messages),
                stream=True,
                stream_options={"include_usage": True},
                tools=available_tools or None,
                **self._reasoning_effort_kwargs(supports_thinking),
                **self.model_config_manager.get_completion_kwargs(self.provider),
            )

        # Process the streaming response with thinking mode support
        response_text = ""
        tool_calls = []
        response_text, tool_calls, metrics = await self.streaming_manager.process_streaming_response(
            stream,
            thinking_mode=self.thinking_mode,
            show_thinking=self.show_thinking,
            show_metrics=self.show_metrics,
            answer_render_mode=self.answer_render_mode,
            cancellation_check=lambda: self.abort_current_query
        )

        if self.abort_current_query:
            return ""

        # response_text will be either empty or contain a response
        # Append the assistant's response to messages helps maintain context and fix ollama cloud tool call issues
        messages.append({
            "role": "assistant",
            "content": response_text,
            "tool_calls": tool_calls
        })

        # Update actual token count from metrics if available
        if metrics and metrics.get('completion_tokens'):
            self.actual_token_count += metrics['completion_tokens']

        enabled_tools = self.tool_manager.get_enabled_tool_objects()

        loop_count = 0
        iteration_budget = self.loop_limit
        loop_unlimited = False
        pending_tool_calls = tool_calls

        # Keep looping while the model requests tools and we have capacity
        while pending_tool_calls and enabled_tools:
            if self.abort_current_query:
                break

            if not loop_unlimited and loop_count >= iteration_budget:
                action, amount = await self._prompt_loop_limit_action(iteration_budget)
                if action == "continue":
                    iteration_budget += amount
                elif action == "unlimited":
                    loop_unlimited = True
                elif action == "wrap":
                    wrap_text = await self._wrap_up_final_answer(
                        messages, model, pending_tool_calls, supports_thinking
                    )
                    if wrap_text:
                        response_text = wrap_text
                    break
                elif action == "abort":
                    self.abort_current_query = True
                    raise AbortQueryException("Query aborted at loop limit")

            loop_count += 1

            for tool in pending_tool_calls:
                # Back to the qualified name everything below (and the user) knows.
                # A model that echoes the qualified name anyway still resolves.
                tool_name = wire_to_qualified.get(tool["function"]["name"], tool["function"]["name"])
                tool_call_id = tool["id"]
                tool_args = json.loads(tool["function"]["arguments"]) if tool["function"]["arguments"] else {}

                # Parse server name and actual tool name from the qualified name
                server_name, actual_tool_name = tool_name.split('.', 1) if '.' in tool_name else (None, tool_name)

                if not server_name or server_name not in self.sessions:
                    self.console.print(f"[red]Error: Unknown server for tool {tool_name}[/red]")
                    # Every tool call needs an answer: providers reject the next
                    # request without one, and the model can correct itself.
                    messages.append({
                        "role": "tool",
                        "content": f"Error: Unknown tool {tool_name}. Only call the tools you were given.",
                        "tool_call_id": tool_call_id
                    })
                    continue

                # Execute tool call
                self.tool_display_manager.display_tool_execution(tool_name, tool_args, show=self.show_tool_execution)

                # Request HIL confirmation if enabled
                self.monitor_paused = True
                # Wait for monitor to acknowledge pause if we are on a system that uses it
                if os.name != 'nt':
                    try:
                        # Wait up to 1 second for the monitor to pause
                        await asyncio.wait_for(self.monitor_paused_ack.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass

                try:
                    should_execute = await self.hil_manager.request_tool_confirmation(
                        tool_name, tool_args
                    )
                except AbortQueryException:
                    # User aborted - set abort flag so monitor exits cleanly
                    self.abort_current_query = True
                    raise
                finally:
                    self.monitor_paused = False

                if not should_execute:
                    tool_response = "Tool call was skipped by user"
                    self.tool_display_manager.display_tool_response(tool_name, tool_args, tool_response, show=self.show_tool_execution)
                    messages.append({
                        "role": "tool",
                        "content": tool_response,
                        "tool_call_id": tool_call_id
                    })
                    continue

                # Call the tool on the specified server
                result = None
                with self.console.status(f"[cyan]⏳ Running {tool_name}...[/cyan]"):
                    try:
                        result = await self.sessions[server_name]["session"].call_tool(actual_tool_name, tool_args)
                    except Exception as e:
                        error_msg = f"Error calling tool {tool_name}: {str(e)}"
                        self.console.print(f"[red]{error_msg}[/red]")
                        # Send error message to LLM
                        messages.append({
                            "role": "tool",
                            "content": error_msg,
                            "tool_call_id": tool_call_id
                        })
                        # Continue with next tool call if any
                        continue

                # Extract content from tool response - decoupled from display
                # MCP responses can contain multiple content items (text, images, etc.)
                tool_response, tool_images = self._extract_tool_response(result, has_vision=has_vision)


                # Display tool response (independent of content extraction)
                self.tool_display_manager.display_tool_response(
                    tool_name, tool_args, tool_response,
                    show=self.show_tool_execution, image_count=len(tool_images),
                    vision_supported=has_vision
                )

                # Build tool message for LLM
                tool_message = {
                    "role": "tool",
                    "content": tool_response,
                    "tool_call_id": tool_call_id
                }

                messages.append(tool_message)

                # Ollama only processes images on user-role messages, so we
                # must use role:"user" even though the images came from a tool.
                # The content makes this clear to the model.
                if tool_images and has_vision:
                    messages.append({
                        "role": "user",
                        "content": f"Here are the images returned by the tool {tool_name}. Describe or use them based on the original query.",
                        "images": tool_images
                    })
                elif tool_images and not has_vision:
                    self._warn_vision_not_supported(len(tool_images), f"The tool '{tool_name}'")


            # Get stream response from LLM with the tool results
            with self.console.status(f"[cyan]waiting for {self.provider}..."):
                stream = await self.llm.acompletion(
                    model=model,
                    messages=apply_images(messages),
                    stream=True,
                    stream_options={"include_usage": True},
                    tools=available_tools or None,
                    **self._reasoning_effort_kwargs(supports_thinking),
                    **self.model_config_manager.get_completion_kwargs(self.provider),
                )

            # Process the streaming response with thinking mode support
            followup_response, pending_tool_calls, followup_metrics = await self.streaming_manager.process_streaming_response(
                stream,
                thinking_mode=self.thinking_mode,
                show_thinking=self.show_thinking,
                show_metrics=self.show_metrics,
                answer_render_mode=self.answer_render_mode,
                cancellation_check=lambda: self.abort_current_query
            )

            if self.abort_current_query:
                break

            messages.append({
                "role": "assistant",
                "content": followup_response,
                "tool_calls": pending_tool_calls
            })

            # Update actual token count from followup metrics if available
            if followup_metrics and followup_metrics.get('completion_tokens'):
                self.actual_token_count += followup_metrics['completion_tokens']

            if followup_response:
                response_text = followup_response

            enabled_tools = self.tool_manager.get_enabled_tool_objects()

        if not response_text and not self.abort_current_query:
            current_model = self.model_manager.get_current_model()
            tool_count = len(self.tool_manager.get_enabled_tool_objects())
            history_count = len(self.chat_history)
            self.console.print()  # Add spacing before the panel
            self.console.print(Panel(
                f"[yellow]The model produced no response or tool calls.[/yellow]\n\n"
                f"Current model: [cyan]{current_model}[/cyan] · "
                f"Enabled tools: [cyan]{tool_count}[/cyan] · "
                f"Conversation history: [cyan]{history_count}[/cyan] entries\n\n"
                "[bold]Possible causes:[/bold]\n"
                "• The model is too small for tool use (models <7B often fail to produce tool calls)\n"
                "• Too many tools enabled — the tool descriptions may overwhelm the model's context\n"
                "• Conversation history is too long — try [bold cyan]clear[/bold cyan] or [bold cyan]cc[/bold cyan] to reset context\n"
                "• Tool descriptions are unclear — the model couldn't determine which tool to use\n\n"
                "[bold]Things to try:[/bold]\n"
                "• Switch to a larger model with [bold cyan]/model[/bold cyan] or [bold cyan]/m[/bold cyan] (7B+ recommended)\n"
                "• Disable unneeded tools with [bold cyan]/tools[/bold cyan] or [bold cyan]/t[/bold cyan] to reduce context size\n"
                "• Clear conversation history with [bold cyan]/clear[/bold cyan] or [bold cyan]/cc[/bold cyan]\n"
                "• Use a model with thinking capability and enable it with [bold cyan]/thinking-mode[/bold cyan] or [bold cyan]/tm[/bold cyan]\n"
                "• Rephrase your query to be more specific",
                title="[yellow]No Response from Model[/yellow]", border_style="yellow", expand=False
            ))
            response_text = ""

        # Append query and response to chat history
        if not self.abort_current_query:
            self.chat_history.append({"query": query, "response": response_text})

        return response_text

    async def get_user_input(self, prompt_text: str = None) -> str:
        """Get user input with full keyboard navigation support"""
        try:
            if prompt_text is None:
                model_name = self.model_manager.get_current_model().split(':')[0]
                tool_count = len(self.tool_manager.get_enabled_tool_objects())

                # Simple and readable
                prompt_text = f"{model_name}"

                # Add thinking indicator
                if self.thinking_mode and await self.supports_thinking_mode():
                    prompt_text += "/show-thinking" if self.show_thinking else "/thinking"

                # Add tool count
                if tool_count > 0:
                    prompt_text += f"/{tool_count}-tool" if tool_count == 1 else f"/{tool_count}-tools"

            input_mode = getattr(self, "input_mode", "single")
            is_multiline = input_mode == "multiline"
            prompt_kwargs = {"multiline": is_multiline}

            if is_multiline:
                prompt_kwargs["key_bindings"] = self._get_multiline_key_bindings()
                prompt_kwargs["bottom_toolbar"] = self._get_multiline_toolbar_text
                prompt_kwargs["prompt_continuation"] = self._get_multiline_prompt_continuation
            else:
                # PromptSession persists these values between prompt() calls.
                # Explicitly clear them when returning to single-line mode.
                self.prompt_session.key_bindings = None
                self.prompt_session.bottom_toolbar = None
                self.prompt_session.prompt_continuation = None

            user_input = await self.prompt_session.prompt_async(
                f"{prompt_text}❯ ",
                **prompt_kwargs,
            )
            return user_input
        except KeyboardInterrupt:
            return "/quit"
        except EOFError:
            return "/quit"

    async def monitor_cancellation(self):
        """Monitor for 'a' key press to cancel execution"""
        if os.name == 'nt':
            # Windows implementation
            while not self.abort_current_query:
                # Check if monitoring should be suspended (e.g. during HIL prompts)
                if self.monitor_paused:
                    await asyncio.sleep(0.1)
                    continue

                if msvcrt.kbhit(): # pylint: disable=E0606
                    ch = msvcrt.getch()
                    # msvcrt.getch() returns bytes, decode to string
                    try:
                        char = ch.decode('utf-8').lower()
                    except UnicodeDecodeError:
                        char = ''

                    if char == 'a':
                        self.console.print("[bold red]🛑 Aborting query...[/bold red]")
                        self.abort_current_query = True
                        break
                # Yield control to allow other tasks to run
                await asyncio.sleep(0.1)
        else:
            # Unix (macOS/Linux) implementation
            fd = sys.stdin.fileno()
            old_settings = None
            try:
                old_settings = termios.tcgetattr(fd) # pylint: disable=E0606
                # Use cbreak mode to read characters without waiting for newline
                # but keep signals like Ctrl+C working
                tty.setcbreak(fd)  # pylint: disable=E0606

                while not self.abort_current_query:
                    # Check if monitoring should be suspended (e.g. during HIL prompts)
                    if self.monitor_paused:
                        # Restore terminal settings to allow other input methods to work
                        if old_settings:
                            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

                        # Signal that we have paused
                        self.monitor_paused_ack.set()

                        # Wait until suspension is lifted
                        while self.monitor_paused and not self.abort_current_query:
                            await asyncio.sleep(0.1)

                        # Reset ack
                        self.monitor_paused_ack.clear()

                        # Re-enable cbreak mode if we're still running
                        if not self.abort_current_query:
                            tty.setcbreak(fd)
                        else:
                            # If aborting, just exit the loop
                            break

                    # Check if there is input ready with a short timeout
                    # We check monitor_paused again to be safe
                    if not self.monitor_paused and not self.abort_current_query:
                        if select.select([sys.stdin], [], [], 0.1)[0]:
                            ch = sys.stdin.read(1)
                            if ch.lower() == 'a':
                                self.console.print("[bold red]🛑 Aborting query...[/bold red]")
                                self.abort_current_query = True
                                break
                    # Yield control to allow other tasks to run
                    await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                # Task was cancelled, just restore terminal settings and exit
                pass
            except Exception:
                # Silently ignore other exceptions in monitoring
                pass
            finally:
                # Always restore terminal settings on exit, if old settings exist
                if old_settings:
                    try:
                        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)  # type: ignore
                    except Exception:
                        pass

    async def display_check_for_updates(self):
        # Check for updates
        try:
            update_available, current_version, latest_version = check_for_updates()
            if update_available:
                self.console.print(Panel(
                    f"[bold yellow]New version available![/bold yellow]\n\n"
                    f"Current version: [cyan]{current_version}[/cyan]\n"
                    f"Latest version: [green]{latest_version}[/green]\n\n"
                    f"Upgrade with: [bold white]uv tool install --upgrade ollmcp[/bold white]\n"
                    f"Or if you prefer: [bold white]pip install --upgrade ollmcp[/bold white]",
                    title="Update Available", border_style="yellow", expand=False
                ))
        except Exception:
            # Silently fail - version check should not block program usage
            pass

    async def chat_loop(self):
        """Run an interactive chat loop"""
        self.clear_console()
        self.console.print(Panel(Text.from_markup("[bold green]Welcome to the MCP Client for Ollama 🦙[/bold green]", justify="center"), expand=True, border_style="green"))
        self.display_available_tools()
        if self.model_resolution_status != "no-models":
            await self.model_manager.fetch_capabilities(self.model_manager.get_current_model())
            self.display_current_model()
        self.print_startup_help()
        self.print_auto_load_default_config_status()
        self.model_manager.print_resolution_status(self.model_resolution_status)
        await self.display_check_for_updates()

        while True:
            try:
                self.console.print()  # Add spacing before the prompt
                # Use await to call the async method
                query = await self.get_user_input()

                intent, value = parse_user_input(query)

                if intent == "empty":
                    continue

                if intent == "slash-empty":
                    self.console.print("[yellow]Use /help for commands or /server:prompt_name for prompt invocation.[/yellow]")
                    continue

                if intent == "slash-command" and value:
                    # parse_user_input() resolves aliases to canonical command names.
                    should_continue = await run_slash_command(self, value)
                    if not should_continue:
                        break
                    continue

                if intent == "slash-prompt" and value:
                    await self.handle_prompt_invocation(value)
                    continue

                if intent == "resource" and value:
                    known_uris = self.resource_manager.get_known_uris()
                    clean_query, refs = extract_resource_refs(value, known_uris)
                    if refs:
                        await self._handle_inline_resources(clean_query, refs)
                    continue

                query_to_process = value

                # Check for inline @resource refs in plain queries (e.g.
                # "summarize @server://info").  The "resource" intent only
                # fires when the input *starts* with '@'.
                if '@' in query_to_process:
                    known_uris = self.resource_manager.get_known_uris()
                    clean_query, refs = extract_resource_refs(query_to_process, known_uris)
                    if refs:
                        await self._handle_inline_resources(clean_query, refs)
                        continue

                try:
                    # If resources were buffered (standalone @uri lines), inject as context
                    if self.pending_resources:
                        context_entries = [
                            self._make_resource_context_entry(r)
                            for r in self.pending_resources
                        ]
                        pending_images = [img for r in self.pending_resources for img in r.get('images', [])]
                        self.pending_resources = []
                        if pending_images and not await self.supports_vision():
                            self._warn_vision_not_supported(len(pending_images), "The buffered resource(s)")
                            pending_images = []
                        with self._temporary_history_extension(context_entries):
                            await self._process_query_with_monitoring(
                                query, images=pending_images or None
                            )
                    else:
                        # Process query with monitoring
                        await self._process_query_with_monitoring(query_to_process)

                except AbortQueryException:
                    # User aborted the query - don't save to history
                    self.console.print("[yellow]Query aborted. Nothing saved to history.[/yellow]")

                except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError):
                    # Connection errors when Ollama server is not available
                    self.console.print(Panel(
                        f"[bold red]Connection Error:[/bold red] Unable to connect to Ollama server.\n\n"
                        f"Configured host: [yellow]{self.host}[/yellow]\n\n"
                        "Possible causes:\n"
                        "• Ollama server is not running\n"
                        "• Incorrect host/port configuration\n"
                        "• Network connectivity issues\n\n"
                        "Solutions:\n"
                        "• Start Ollama with: [bold cyan]ollama serve[/bold cyan]\n"
                        "• Check if Ollama is running on the correct port\n"
                        "• Use [bold cyan]--host[/bold cyan] flag to specify a different host\n"
                        "• Verify your network connection",
                        title="Ollama Server Unavailable",
                        border_style="red", expand=False
                    ))

                except Exception as e:
                    # Extract error message without the traceback
                    error_msg = str(e)
                    if "does not support tools" in error_msg.lower():
                        model_name = self.model_manager.get_current_model()
                        self.console.print(Panel(
                            f"[bold red]Model Error:[/bold red] The model [bold blue]{model_name}[/bold blue] does not support tools.\n\n"
                            "To use tools, switch to a model that supports them by typing [bold cyan]/model[/bold cyan] or [bold cyan]/m[/bold cyan]\n\n"
                            "You can still use this model without tools by [bold]disabling all tools[/bold] with [bold cyan]/tools[/bold cyan] or [bold cyan]/t[/bold cyan]",
                            title="Tools Not Supported",
                            border_style="red", expand=False
                        ))
                    elif "401" in error_msg or "403" in error_msg or "unauthorized" in error_msg.lower():
                        self.console.print(Panel(
                            f"[bold red]Authentication Error:[/bold red] The [bold blue]{self.provider}[/bold blue] provider rejected the request.\n\n"
                            + ("No API key is set. " if not self.api_key else "The API key may be invalid or lack access to this model. ")
                            + "Set a valid key with [bold cyan]--api-key[/bold cyan] or [bold cyan]$OLLMCP_API_KEY[/bold cyan].\n\n"
                            f"[dim]Provider response: {error_msg}[/dim]",
                            title="Authentication Failed", border_style="red", expand=False
                        ))
                    else:
                        self.console.print() # Add spacing before the panel
                        self.console.print(Panel(f"[bold red]LLM Error:[/bold red] {error_msg}",
                                                 border_style="red", expand=False))

                    # If it's a "model not found" error, suggest how to fix it
                    if "not found" in error_msg.lower() and "try pulling it first" in error_msg.lower():
                        model_name = self.model_manager.get_current_model()
                        self.console.print(Panel(
                            "[bold yellow]Model Not Found[/bold yellow]\n\n"
                            "To download this model, run the following command in a new terminal window:\n"
                            f"[bold cyan]ollama pull {model_name}[/bold cyan]\n\n"
                            "Or, you can use a different model by typing [bold cyan]/model[/bold cyan] or [bold cyan]/m[/bold cyan] to select from available models",
                            title="Model Not Available",
                            border_style="yellow", expand=False
                        ))

            except Exception as e:
                self.console.print(Panel(f"[bold red]Error:[/bold red] {str(e)}", title="Exception", border_style="red", expand=False))
                self.console.print_exception()

    def print_help(self):
        """Print available commands"""
        self.console.print(Panel(
            "\n"

            "[bold cyan]Model:[/bold cyan]\n"
            "• Type [bold]/model[/bold] or [bold]/m[/bold] to select a model\n"
            "• Type [bold]/model-config[/bold] or [bold]/mc[/bold] to configure system prompt and model parameters\n"
            "• Type [bold]/thinking-mode[/bold] or [bold]/tm[/bold] to toggle thinking mode\n"
            "• Type [bold]/show-thinking[/bold] or [bold]/st[/bold] to toggle thinking text visibility\n"
            "• Type [bold]/reasoning-effort[/bold] or [bold]/re[/bold] to set reasoning effort level (auto/minimal/low/medium/high/xhigh)\n"
            "• Type [bold]/show-metrics[/bold] or [bold]/sm[/bold] to toggle performance metrics display\n\n"

            "[bold cyan]Agent Mode:[/bold cyan] \n"
            "• Type [bold]/loop-limit[/bold] or [bold]/ll[/bold] to set the maximum tool loop iterations\n\n"

            "[bold cyan]MCP Servers and Tools:[/bold cyan]\n"
            "• Type [bold]/tools[/bold] or [bold]/t[/bold] to configure tools\n"
            "• Type [bold]/show-tool-execution[/bold] or [bold]/ste[/bold] to toggle tool execution display\n"
            "• Type [bold]/human-in-the-loop[/bold] or [bold]/hil[/bold] to toggle Human-in-the-Loop confirmations\n"
            "• Type [bold]/reload-servers[/bold] or [bold]/rs[/bold] to reload MCP servers\n\n"

            "[bold cyan]MCP Prompts:[/bold cyan] \n"
            "• Type [bold]/prompts[/bold] or [bold]/pr[/bold] to browse available prompts\n"
            "• Type [bold]/server:prompt_name[/bold] to invoke an MCP server prompt\n"
            "• Type [bold]/prompt_name[/bold] when the prompt name is unique\n"
            "• Type [bold]/[/bold] to see prompt autocomplete suggestions\n\n"

            "[bold bright_magenta](New!)[/bold bright_magenta] [bold cyan]MCP Resources:[/bold cyan]\n"
            "• Type [bold]/resources[/bold] or [bold]/res[/bold] to browse available resources\n"
            "• Type [bold]@resource_uri[/bold] to read a resource\n"
            "• Type [bold]@[/bold] to see resource autocomplete suggestions\n\n"

            "[bold cyan]Context:[/bold cyan]\n"
            "• Type [bold]/context[/bold] or [bold]/c[/bold] to toggle context retention\n"
            "• Type [bold]/clear[/bold], [bold]/new[/bold] or [bold]/cc[/bold] to clear conversation context\n"
            "• Type [bold]/context-info[/bold] or [bold]/ci[/bold] to display context info\n\n"

            "[bold cyan]History:[/bold cyan] \n"
            "• Type [bold]/full-history[/bold] or [bold]/fh[/bold] to view full conversation history\n"
            "• Type [bold]/export-history[/bold] or [bold]/eh[/bold] to export history to JSON\n"
            "• Type [bold]/import-history[/bold] or [bold]/ih[/bold] to import history from JSON\n\n"

            "[bold cyan]Configuration:[/bold cyan]\n"
            "• Type [bold]/save-config[/bold] or [bold]/sc[/bold] to save the current configuration\n"
            "• Type [bold]/load-config[/bold] or [bold]/lc[/bold] to load a configuration\n"
            "• Type [bold]/reset-config[/bold] or [bold]/rc[/bold] to reset configuration to defaults\n\n"

            "[bold cyan]Interface:[/bold cyan]\n"
            "• Type [bold]/display-mode[/bold] or [bold]/dm[/bold] to choose plain, markdown, both, or blocks display modes\n"
            "• Type [bold]/input-mode[/bold] or [bold]/im[/bold] to switch single-line or multiline chat input\n\n"

            "[bold cyan]Basic Commands:[/bold cyan]\n"
            "• Press [bold]a[/bold] during model generation to abort \n"
            "• In multiline mode: [bold]Enter[/bold] and [bold]Ctrl+J[/bold] add new lines, [bold]Esc[/bold] then [bold]Enter[/bold] sends\n"
            "• [dim]Shift+Enter and Meta+Enter may work in some terminals, but are not portable[/dim]\n"
            "• Type [bold]/help[/bold] or [bold]/h[/bold] to show this help message\n"
            "• Type [bold]/clear-screen[/bold] or [bold]/cls[/bold] to clear the terminal screen\n"
            "• Type [bold]/quit[/bold], [bold]/q[/bold], [bold]/exit[/bold], [bold]/bye[/bold], [bold]Ctrl+C[/bold] or [bold]Ctrl+D[/bold] to exit the client\n",
            title="[bold]Help - Available Commands[/bold]", border_style="yellow", expand=False))

    def print_startup_help(self):
        """Print a reduced startup command panel with core actions only"""
        self.console.print(Panel(
            "\n"
            "[bold cyan]Getting Started:[/bold cyan]\n"
            "• Type [bold]/model[/bold] or [bold]/m[/bold] to select a model\n"
            "• Type [bold]/tools[/bold] or [bold]/t[/bold] to configure tools\n"
            "• Type [bold]/server:prompt_name[/bold] to invoke an MCP server prompt\n"
            "• [bold bright_magenta](New!)[/bold bright_magenta] Type [bold]@resource_uri[/bold] to read a resource or [bold]@[/bold] for autocomplete suggestions\n"
            "• Type [bold]/input-mode[/bold] or [bold]/im[/bold] to switch single-line or multiline chat input\n"
            "• Type [bold]/clear[/bold], [bold]/new[/bold] or [bold]/cc[/bold] to clear conversation context\n"
            "• Type [bold]/help[/bold] or [bold]/h[/bold] to see the [underline]full command list[/underline]\n"
            "• Type [bold]/quit[/bold] or [bold]/q[/bold] to exit the client\n",
            title="[bold]Startup Help[/bold]", border_style="yellow", expand=False))

    def print_welcome_ascii(self):
        """Print startup ASCII logo after the tools list."""
        self.console.print(Text(OLLMCP_ASCII_ART, style="bold bright_yellow"))
        self.console.print()

    def toggle_context_retention(self):
        """Toggle whether to retain previous conversation context when sending queries"""
        self.retain_context = not self.retain_context
        status = "enabled" if self.retain_context else "disabled"
        self.console.print(f"[green]Context retention {status}![/green]")
        # Display current context stats
        self.display_context_stats()

    async def toggle_thinking_mode(self):
        """Toggle thinking mode on/off (only for supported models)"""
        if not await self.supports_thinking_mode():
            current_model = self.model_manager.get_current_model()
            model_base_name = current_model.split(":")[0]
            self.console.print(Panel(
                f"[bold red]Thinking mode is not supported for model '{model_base_name}'[/bold red]\n\n"
                f"Thinking mode is only available for models that have the 'thinking' capability.\n"
                f"\nCurrent model: [yellow]{current_model}[/yellow]\n"
                f"Use [bold cyan]/model[/bold cyan] or [bold cyan]/m[/bold cyan] to switch to a supported model.",
                title="Thinking Mode Not Available", border_style="red", expand=False
            ))
            return

        self.thinking_mode = not self.thinking_mode
        status = "enabled" if self.thinking_mode else "disabled"
        self.console.print(f"[green]Thinking mode {status}![/green]")

        if self.thinking_mode:
            self.console.print("[cyan]🤔 The model will now show its reasoning process.[/cyan]")
        else:
            self.console.print("[cyan]The model will now provide direct responses.[/cyan]")

    async def toggle_show_thinking(self):
        """Toggle whether thinking text remains visible after completion"""
        if not self.thinking_mode:
            self.console.print(Panel(
                f"[bold yellow]Thinking mode is currently disabled[/bold yellow]\n\n"
                f"Enable thinking mode first using [bold cyan]/thinking-mode[/bold cyan] or [bold cyan]/tm[/bold cyan] command.\n"
                f"This setting only applies when thinking mode is active.",
                title="Show Thinking Setting", border_style="yellow", expand=False
            ))
            return

        if not await self.supports_thinking_mode():
            current_model = self.model_manager.get_current_model()
            model_base_name = current_model.split(":")[0]
            self.console.print(Panel(
                f"[bold red]Thinking mode is not supported for model '{model_base_name}'[/bold red]\n\n"
                f"This setting only applies to models that have the 'thinking' capability.",
                title="Show Thinking Not Available", border_style="red", expand=False
            ))
            return

        self.show_thinking = not self.show_thinking
        status = "visible" if self.show_thinking else "hidden"
        self.console.print(f"[green]Thinking text will be {status} after completion![/green]")

        if self.show_thinking:
            self.console.print("[cyan]💭 The reasoning process will remain visible in the final response.[/cyan]")
        else:
            self.console.print("[cyan]🧹 The reasoning process will be hidden, showing only the final answer.[/cyan]")

    async def select_reasoning_effort(self):
        """Select reasoning effort level used when thinking mode is active."""
        level_labels = {
            "auto": "Auto (provider default)",
            "minimal": "Minimal",
            "low": "Low",
            "medium": "Medium",
            "high": "High",
            "xhigh": "Extreme (xhigh)",
        }
        numbered = list(REASONING_EFFORT_LEVELS)  # auto, minimal, low, medium, high, xhigh
        options_map = {str(i + 1): lvl for i, lvl in enumerate(numbered)}
        for lvl in numbered:
            options_map[lvl] = lvl

        while True:
            menu_lines = "\n".join(
                f"{i + 1}. [bold]{level_labels[lvl]}[/bold] [dim]({lvl})[/dim]"
                for i, lvl in enumerate(numbered)
            )
            self.console.print(Panel(
                f"\n{menu_lines}\n\n"
                "[dim]Applies when thinking mode is on and the model supports thinking\n"
                "Level support depends on the provider and model.\n"
                "Type a number, a level name, or q to cancel.[/dim]",
                title="[bold]🤔 Reasoning Effort[/bold]",
                border_style="magenta",
                expand=False,
            ))
            self.console.print(f"Current level: [bold magenta]{level_labels.get(self.reasoning_effort, self.reasoning_effort)}[/bold magenta]")
            if not self.thinking_mode:
                self.console.print("[yellow]Note: thinking mode is currently off — this preference will apply once enabled.[/yellow]")

            selection = await get_input_no_autocomplete("Select reasoning effort")
            normalized = selection.strip().lower()

            if normalized in {"q", "quit"}:
                self.console.print("[yellow]Reasoning effort unchanged.[/yellow]")
                return

            if normalized in options_map:
                self.reasoning_effort = options_map[normalized]
                label = level_labels.get(self.reasoning_effort, self.reasoning_effort)
                self.console.print(f"[green]Reasoning effort set to {label}![/green]")
                return

            self.console.print(f"[red]Invalid selection. Choose 1–{len(numbered)}, a level name, or q.[/red]")

    def toggle_show_tool_execution(self):
        """Toggle whether tool execution displays are shown"""
        self.show_tool_execution = not self.show_tool_execution
        status = "visible" if self.show_tool_execution else "hidden"
        self.console.print(f"[green]Tool execution displays will be {status}![/green]")

        if self.show_tool_execution:
            self.console.print("[cyan]🔧 Tool execution details will be displayed when tools are called.[/cyan]")
        else:
            self.console.print("[cyan]🔇 Tool execution details will be hidden for a cleaner output.[/cyan]")

    def toggle_show_metrics(self):
        """Toggle whether performance metrics are shown after each query"""
        self.show_metrics = not self.show_metrics
        status = "enabled" if self.show_metrics else "disabled"
        self.console.print(f"[green]Performance metrics display {status}![/green]")

        if self.show_metrics:
            self.console.print("[cyan]📊 Performance metrics will be displayed after each query.[/cyan]")
        else:
            self.console.print("[cyan]🔇 Performance metrics will be hidden for a cleaner output.[/cyan]")

    def get_answer_render_mode_label(self):
        """Return a user-friendly label for the current answer render mode."""
        return self.ANSWER_RENDER_MODE_LABELS.get(self.answer_render_mode, self.ANSWER_RENDER_MODE_LABELS["markdown"])

    def get_input_mode_label(self):
        """Return a user-friendly label for the current chat input mode."""
        return self.INPUT_MODE_LABELS.get(self.input_mode, self.INPUT_MODE_LABELS["single"])

    async def select_answer_render_mode(self):
        """Select how model answers should be shown while streaming."""
        mode_options = {
            "1": ("plain", "Plain only"),
            "2": ("markdown", "Markdown only"),
            "3": ("both", "Both"),
            "4": ("blocks", "Markdown (blocks)"),
            "plain": ("plain", "Plain only"),
            "markdown": ("markdown", "Markdown only"),
            "both": ("both", "Both"),
            "blocks": ("blocks", "Markdown (blocks)"),
        }

        while True:
            self.console.print(Panel(
                "\n"
                "1. [bold]Plain only[/bold] [green](most stable)[/green]\n"
                "2. [bold]Markdown only[/bold] [green](streams formatted markdown line by line; resilient to emojis and resizes)[/green]\n"
                "3. [bold]Both[/bold] plain streaming and final markdown [green](more stable)[/green]\n"
                "4. [bold]Markdown (blocks)[/bold] [cyan](stable; renders each block once it completes)[/cyan]\n\n"
                "[dim]Type 1, 2, 3, 4, plain, markdown, both, blocks, or q to cancel.[/dim]",
                title="[bold]📝 Answer Display Mode[/bold]",
                border_style="cyan",
                expand=False,
            ))
            self.console.print(f"Current mode: [bold green]{self.get_answer_render_mode_label()}[/bold green]")

            selection = await get_input_no_autocomplete("Select display mode")
            normalized = selection.strip().lower()

            if normalized in {"q", "quit"}:
                self.console.print("[yellow]Answer display mode unchanged.[/yellow]")
                return

            if normalized in mode_options:
                self.answer_render_mode = mode_options[normalized][0]
                self.console.print(
                    f"[green]Answer display mode set to {mode_options[normalized][1]}![/green]"
                )

                if self.answer_render_mode == "plain":
                    self.console.print("[cyan]Responses will stream once without the final markdown re-render.[/cyan]")
                elif self.answer_render_mode == "markdown":
                    self.console.print("[cyan]Responses will render as markdown line by line; only a small tail is ever redrawn.[/cyan]")
                elif self.answer_render_mode == "blocks":
                    self.console.print("[cyan]Responses will render as markdown one block at a time, append-only (no redraws).[/cyan]")
                else:
                    self.console.print("[cyan]Responses will stream as plain text first, then re-render as markdown.[/cyan]")
                return

            self.console.print("[red]Invalid selection. Choose 1, 2, 3, 4, plain, markdown, both, blocks, or q.[/red]")

    async def select_input_mode(self):
        """Select how chat input should be entered."""
        mode_options = {
            "1": ("single", "Single-line"),
            "2": ("multiline", "Multiline"),
            "single": ("single", "Single-line"),
            "multiline": ("multiline", "Multiline"),
        }

        while True:
            self.console.print(Panel(
                "\n"
                "1. [bold]Single-line[/bold] (default): Enter sends message\n"
                "2. [bold]Multiline[/bold]: Enter or Ctrl+J inserts newline, Esc then Enter sends message\n\n"
                "[dim]Shift+Enter and Meta+Enter may work in some terminals, but are not guaranteed.[/dim]\n"
                "[dim]Type 1, 2, single, multiline, or q to cancel.[/dim]",
                title="[bold]Chat Input Mode[/bold]",
                border_style="cyan",
                expand=False,
            ))
            self.console.print(f"Current mode: [bold green]{self.get_input_mode_label()}[/bold green]")

            selection = await get_input_no_autocomplete("Select input mode")
            normalized = selection.strip().lower()

            if normalized in {"q", "quit"}:
                self.console.print("[yellow]Chat input mode unchanged.[/yellow]")
                return

            if normalized in mode_options:
                new_mode = mode_options[normalized][0]
                mode_changed = new_mode != self.input_mode
                self.input_mode = new_mode

                if mode_changed:
                    self._reset_chat_prompt_session()

                self.console.print(
                    f"[green]Chat input mode set to {mode_options[normalized][1]}![/green]"
                )

                if self.input_mode == "multiline":
                    self.console.print("[cyan]Use Esc then Enter to send. Enter and Ctrl+J insert new lines.[/cyan]")
                else:
                    self.console.print("[cyan]Enter now sends your message on a single line.[/cyan]")
                return

            self.console.print("[red]Invalid selection. Choose 1, 2, single, multiline, or q.[/red]")

    async def _prompt_loop_limit_action(self, iteration_budget):
        """Ask the user what to do when the agent loop limit is reached.

        Returns (action, amount) where action is one of:
          "continue"  — resume with iteration_budget increased by amount
          "unlimited" — remove the cap for this query
          "wrap"      — force a final tool-free answer
          "abort"     — discard the turn
        """
        self.console.print()
        self.console.print()
        self.console.print(Panel(
            f"[yellow]Loop limit of [bold]{iteration_budget}[/bold] reached after this batch.[/yellow]\n\n"
            "[bold cyan]What would you like to do?[/bold cyan]\n"
            f"  [green]c/continue[/green]  - Run another [bold]{self.loop_limit}[/bold] iterations (default)\n"
            "  [cyan]n/number[/cyan]    - Choose how many more iterations to allow\n"
            "  [magenta]u/unlimited[/magenta] - Remove the cap and run until the model stops\n"
            "  [yellow]w/wrap[/yellow]      - Ask the model to summarise what it found so far\n"
            "  [bold red]a/abort[/bold red]     - Discard this turn (nothing saved to history)",
            title="[bold]Loop Limit Reached[/bold]", border_style="yellow", expand=False
        ))

        self.monitor_paused = True
        if os.name != 'nt':
            try:
                await asyncio.wait_for(self.monitor_paused_ack.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
        try:
            choice = Prompt.ask(
                "[bold]Choice[/bold]",
                choices=["c", "continue", "n", "number", "u", "unlimited", "w", "wrap", "a", "abort"],
                default="c",
                show_choices=False,
            ).lower()
        finally:
            self.monitor_paused = False

        if choice in ("n", "number"):
            raw = await get_input_no_autocomplete("How many more iterations?")
            try:
                extra = int((raw or "").strip())
                if extra < 1:
                    raise ValueError
            except ValueError:
                self.console.print(f"[yellow]Invalid number — granting {self.loop_limit} more iterations.[/yellow]")
                extra = self.loop_limit
            return ("continue", extra)

        if choice in ("u", "unlimited"):
            self.console.print("[magenta]🤖 Running without iteration cap for the rest of this query.[/magenta]")
            return ("unlimited", 0)

        if choice in ("w", "wrap"):
            self.console.print("[cyan]🤖 Asking the model to wrap up with what it has gathered...[/cyan]")
            return ("wrap", 0)

        if choice in ("a", "abort"):
            self.console.print("[bold red]🛑 Aborting query...[/bold red]")
            return ("abort", 0)

        # c / continue
        self.console.print(f"[green]🤖 Granting {self.loop_limit} more iterations.[/green]")
        return ("continue", self.loop_limit)

    async def _wrap_up_final_answer(self, messages, model, pending_tool_calls, supports_thinking):
        """Force one final tool-free completion so gathered context is not lost.

        At the point this is called the last assistant message contains unanswered
        tool_calls. Providers reject a follow-up call while those are dangling, so
        we append synthetic skipped-tool responses first, then request a plain text
        answer with tools=None.
        """
        for tool in pending_tool_calls:
            messages.append({
                "role": "tool",
                "content": "Tool call skipped — loop limit reached.",
                "tool_call_id": tool["id"],
            })

        messages.append({
            "role": "user",
            "content": (
                "Stop calling tools. Based on the information gathered so far, "
                "give your best final answer now."
            ),
        })

        with self.console.status(f"[cyan]waiting for {self.provider}..."):
            stream = await self.llm.acompletion(
                model=model,
                messages=apply_images(messages),
                stream=True,
                stream_options={"include_usage": True},
                tools=None,
                **self._reasoning_effort_kwargs(supports_thinking),
                **self.model_config_manager.get_completion_kwargs(self.provider),
            )

        wrap_text, _, wrap_metrics = await self.streaming_manager.process_streaming_response(
            stream,
            thinking_mode=self.thinking_mode,
            show_thinking=self.show_thinking,
            show_metrics=self.show_metrics,
            answer_render_mode=self.answer_render_mode,
            cancellation_check=lambda: self.abort_current_query,
        )

        if wrap_metrics and wrap_metrics.get("completion_tokens"):
            self.actual_token_count += wrap_metrics["completion_tokens"]

        return wrap_text

    async def set_loop_limit(self):
        """Configure the maximum number of follow-up tool loops per query."""
        user_input = await get_input_no_autocomplete(f"Set agent loop limit (current: {self.loop_limit})")

        if user_input is None:
            return

        value = user_input.strip()

        if not value:
            self.console.print("[yellow]Loop limit unchanged.[/yellow]")
            return

        try:
            new_limit = int(value)
            if new_limit < 1:
                raise ValueError
            self.loop_limit = new_limit
            self.console.print(f"[green]🤖 Agent loop limit set to {self.loop_limit}![/green]")
        except ValueError:
            self.console.print("[red]Invalid loop limit. Please enter a positive integer.[/red]")

    def clear_context(self):
        """Clear conversation history, token count, and pending resource buffer"""
        original_history_length = len(self.chat_history)
        self.chat_history = []
        self.actual_token_count = 0
        self.pending_resources = []
        self.console.print(f"[green]Context cleared! Removed {original_history_length} conversation entries.[/green]")

    def display_context_stats(self):
        """Display information about the current context window usage"""
        history_count = len(self.chat_history)

        # For thinking status, show a simplified message. The user can check model capabilities by trying to enable thinking mode
        thinking_status = ""
        if self.thinking_mode:
            thinking_status = f"Thinking mode: [green]Enabled[/green]\n"
            thinking_status += f"Show thinking text: [{'green' if self.show_thinking else 'red'}]{'Visible' if self.show_thinking else 'Hidden'}[/{'green' if self.show_thinking else 'red'}]\n"
            thinking_status += f"Reasoning effort: [cyan]{self.reasoning_effort}[/cyan]\n"
        else:
            thinking_status = f"Thinking mode: [red]Disabled[/red]\n"

        self.console.print(Panel(
            f"Context retention: [{'green' if self.retain_context else 'red'}]{'Enabled' if self.retain_context else 'Disabled'}[/{'green' if self.retain_context else 'red'}]\n"
            f"{thinking_status}"
            f"Tool execution display: [{'green' if self.show_tool_execution else 'red'}]{'Enabled' if self.show_tool_execution else 'Disabled'}[/{'green' if self.show_tool_execution else 'red'}]\n"
            f"Answer display mode: [cyan]{self.get_answer_render_mode_label()}[/cyan]\n"
            f"Chat input mode: [cyan]{self.get_input_mode_label()}[/cyan]\n"
            f"Performance metrics: [{'green' if self.show_metrics else 'red'}]{'Enabled' if self.show_metrics else 'Disabled'}[/{'green' if self.show_metrics else 'red'}]\n"
            f"Agent loop limit: [cyan]{self.loop_limit}[/cyan]\n"
            f"Human-in-the-Loop confirmations: [{'green' if self.hil_manager.is_enabled() else 'red'}]{'Enabled' if self.hil_manager.is_enabled() else 'Disabled'}[/{'green' if self.hil_manager.is_enabled() else 'red'}]\n"
            f"Conversation entries: {history_count}\n"
            f"Total tokens generated: {self.actual_token_count:,}",
            title="Context Info", border_style="cyan", expand=False
        ))

    def auto_load_default_config(self):
        """Automatically load the default configuration if it exists."""
        if self.config_manager.config_exists("default"):
            # self.console.print("[cyan]Default configuration found, loading...[/cyan]")
            # Connection identity (host/model/apiKey) is already resolved in
            # async_main before the client was built, so only apply shared settings.
            self.default_configuration_status = self.load_configuration("default", apply_connection=False)

    def print_auto_load_default_config_status(self):
        """Print the status of the auto-load default configuration."""
        if self.default_configuration_status:
            self.console.print("[green] ✓ Default configuration loaded successfully![/green]")
            self.console.print()

    def save_configuration(self, config_name=None):
        """Save current tool configuration and model settings to a file

        Args:
            config_name: Optional name for the config (defaults to 'default')
        """
        # Start from the existing config so other providers' profiles are kept,
        # then update this provider's connection profile and the shared settings.
        if self.config_manager.config_exists(config_name):
            config_data = self.config_manager.load_configuration(config_name)
        else:
            config_data = default_config()

        # Don't write env-var-sourced keys to disk; keep any previously saved key.
        existing_profile = (config_data.get("providers") or {}).get(self.provider, {})
        config_data.setdefault("providers", {})
        config_data["providers"][self.provider] = {
            "host": self.host or "",
            "model": self.model_manager.get_current_model(),
            "apiKey": (self.api_key or "") if self.persist_api_key else existing_profile.get("apiKey", ""),
        }
        # Remember the last saved provider as the default for plain `ollmcp`.
        config_data["defaultProvider"] = self.provider

        # Shared settings (apply across all providers)
        config_data.update({
            "enabledTools": self.tool_manager.get_enabled_tools(),
            "contextSettings": {
                "retainContext": self.retain_context
            },
            "modelSettings": {
                "thinkingMode": self.thinking_mode,
                "showThinking": self.show_thinking,
                "reasoningEffort": self.reasoning_effort
            },
            "agentSettings": {
                "loopLimit": self.loop_limit
            },
            "modelConfig": self.model_config_manager.get_config(),
            "displaySettings": {
                "showToolExecution": self.show_tool_execution,
                "showMetrics": self.show_metrics,
                "answerRenderMode": self.answer_render_mode
            },
            "inputSettings": {
                "inputMode": self.input_mode
            },
            "hilSettings": {
                "enabled": self.hil_manager.is_enabled()
            }
        })

        # Use the ConfigManager to save the configuration
        return self.config_manager.save_configuration(config_data, config_name)

    def load_configuration(self, config_name=None, apply_connection=True):
        """Load tool configuration and model settings from a file

        Args:
            config_name: Optional name of the config to load (defaults to 'default')
            apply_connection: When True, apply the active provider's saved
                connection profile (host/model/apiKey). At startup this is set
                to False because the connection identity is already resolved in
                async_main (with CLI flags taking precedence over the profile).

        Returns:
            bool: True if loaded successfully, False otherwise
        """
        # Use the ConfigManager to load the configuration
        config_data = self.config_manager.load_configuration(config_name)

        if not config_data:
            return False

        # Apply the active provider's saved connection profile. The provider
        # itself is fixed for the session (chosen at startup), so we only update
        # host/model/apiKey for self.provider.
        if apply_connection:
            profile = (config_data.get("providers") or {}).get(self.provider)
            if profile:
                new_host = profile.get("host") or self.host
                new_key = profile.get("apiKey") or self.api_key
                if new_host != self.host or new_key != self.api_key:
                    self.host = new_host
                    self.api_key = new_key
                    self.llm = AnyLLM.create(self.provider, api_key=self.api_key, api_base=new_host)
                    self.model_manager.llm = self.llm
                    self.model_manager.api_base = new_host
                    self.model_manager.api_key = self.api_key
                if profile.get("model"):
                    self.model_manager.set_model(profile["model"])

        # Load enabled tools if specified
        if "enabledTools" in config_data:
            loaded_tools = config_data["enabledTools"]

            # Only apply tools that actually exist in our available tools
            available_tool_names = {tool.name for tool in self.tool_manager.get_available_tools()}
            for tool_name, enabled in loaded_tools.items():
                if tool_name in available_tool_names:
                    # Update in the tool manager
                    self.tool_manager.set_tool_status(tool_name, enabled)
                    # Also update in the server connector
                    self.server_connector.set_tool_status(tool_name, enabled)

        # Load context settings if specified
        if "contextSettings" in config_data:
            if "retainContext" in config_data["contextSettings"]:
                self.retain_context = config_data["contextSettings"]["retainContext"]

        # Load model settings if specified
        if "modelSettings" in config_data:
            if "thinkingMode" in config_data["modelSettings"]:
                self.thinking_mode = config_data["modelSettings"]["thinkingMode"]
            if "showThinking" in config_data["modelSettings"]:
                self.show_thinking = config_data["modelSettings"]["showThinking"]
            if "reasoningEffort" in config_data["modelSettings"]:
                effort = str(config_data["modelSettings"]["reasoningEffort"]).lower()
                if effort in REASONING_EFFORT_LEVELS:
                    self.reasoning_effort = effort

        if "agentSettings" in config_data:
            if "loopLimit" in config_data["agentSettings"]:
                try:
                    loop_limit = int(config_data["agentSettings"]["loopLimit"])
                    self.loop_limit = max(1, loop_limit)
                except (TypeError, ValueError):
                    pass

        # Load model configuration if specified
        if "modelConfig" in config_data:
            self.model_config_manager.set_config(config_data["modelConfig"])

        # Load display settings if specified
        if "displaySettings" in config_data:
            if "showToolExecution" in config_data["displaySettings"]:
                self.show_tool_execution = config_data["displaySettings"]["showToolExecution"]
            if "showMetrics" in config_data["displaySettings"]:
                self.show_metrics = config_data["displaySettings"]["showMetrics"]
            if "answerRenderMode" in config_data["displaySettings"]:
                answer_render_mode = str(config_data["displaySettings"]["answerRenderMode"]).lower()
                if answer_render_mode in {"plain", "markdown", "both", "blocks"}:
                    self.answer_render_mode = answer_render_mode

        if "inputSettings" in config_data:
            if "inputMode" in config_data["inputSettings"]:
                input_mode = str(config_data["inputSettings"]["inputMode"]).lower()
                if input_mode in {"single", "multiline"}:
                    self.input_mode = input_mode

        # Load HIL settings if specified
        if "hilSettings" in config_data:
            if "enabled" in config_data["hilSettings"]:
                self.hil_manager.set_enabled(config_data["hilSettings"]["enabled"])

        return True

    def reset_configuration(self):
        """Reset tool configuration to default (all tools enabled)"""
        # Use the ConfigManager to get the default configuration
        config_data = self.config_manager.reset_configuration()

        # Enable all tools in the tool manager
        self.tool_manager.enable_all_tools()
        # Enable all tools in the server connector
        self.server_connector.enable_all_tools()

        # Reset the active provider's connection profile to its defaults.
        # The provider itself stays fixed for the session.
        profile = (config_data.get("providers") or {}).get(self.provider) or default_provider_profile(self.provider)
        self.api_key = profile.get("apiKey", "")
        new_host = profile.get("host") or None
        if new_host != self.host:
            self.host = new_host
            self.llm = AnyLLM.create(self.provider, api_key=self.api_key, api_base=new_host)
            self.model_manager.llm = self.llm
            self.model_manager.api_base = new_host
            self.model_manager.api_key = self.api_key
        if profile.get("model"):
            self.model_manager.set_model(profile["model"])

        # Reset context settings from the default configuration
        if "contextSettings" in config_data:
            if "retainContext" in config_data["contextSettings"]:
                self.retain_context = config_data["contextSettings"]["retainContext"]

        # Reset model settings from the default configuration
        if "modelSettings" in config_data:
            if "thinkingMode" in config_data["modelSettings"]:
                self.thinking_mode = config_data["modelSettings"]["thinkingMode"]
            else:
                # Default thinking mode to False if not specified
                self.thinking_mode = False
            if "showThinking" in config_data["modelSettings"]:
                self.show_thinking = config_data["modelSettings"]["showThinking"]
            else:
                # Default show thinking to True if not specified
                self.show_thinking = True
            if "reasoningEffort" in config_data["modelSettings"]:
                effort = str(config_data["modelSettings"]["reasoningEffort"]).lower()
                self.reasoning_effort = effort if effort in REASONING_EFFORT_LEVELS else DEFAULT_REASONING_EFFORT
            else:
                self.reasoning_effort = DEFAULT_REASONING_EFFORT

        if "agentSettings" in config_data:
            if "loopLimit" in config_data["agentSettings"]:
                try:
                    self.loop_limit = max(1, int(config_data["agentSettings"]["loopLimit"]))
                except (TypeError, ValueError):
                    self.loop_limit = 7
            else:
                self.loop_limit = 7
        else:
            self.loop_limit = 7

        # Reset display settings from the default configuration
        if "displaySettings" in config_data:
            if "showToolExecution" in config_data["displaySettings"]:
                self.show_tool_execution = config_data["displaySettings"]["showToolExecution"]
            else:
                # Default show tool execution to True if not specified
                self.show_tool_execution = True
            if "showMetrics" in config_data["displaySettings"]:
                self.show_metrics = config_data["displaySettings"]["showMetrics"]
            else:
                # Default show metrics to False if not specified
                self.show_metrics = False
            if "answerRenderMode" in config_data["displaySettings"]:
                answer_render_mode = str(config_data["displaySettings"]["answerRenderMode"]).lower()
                if answer_render_mode in {"plain", "markdown", "both", "blocks"}:
                    self.answer_render_mode = answer_render_mode
                else:
                    self.answer_render_mode = "markdown"
            else:
                self.answer_render_mode = "markdown"

        # Reset input settings from the default configuration
        if "inputSettings" in config_data:
            if "inputMode" in config_data["inputSettings"]:
                input_mode = str(config_data["inputSettings"]["inputMode"]).lower()
                if input_mode in {"single", "multiline"}:
                    self.input_mode = input_mode
                else:
                    self.input_mode = "single"
            else:
                self.input_mode = "single"
        else:
            self.input_mode = "single"

        # Reset HIL settings from the default configuration
        if "hilSettings" in config_data:
            if "enabled" in config_data["hilSettings"]:
                self.hil_manager.set_enabled(config_data["hilSettings"]["enabled"])
            else:
                # Default HIL to True if not specified
                self.hil_manager.set_enabled(True)

        return True

    async def cleanup(self):
        """Clean up resources"""
        try:
            await self.exit_stack.aclose()
        except Exception:
            # Suppress cleanup exceptions (BrokenResourceError, etc.)
            # These can occur during stdio server shutdown race conditions
            pass

    def browse_prompts(self):
        """Display all available prompts grouped by server"""
        self.clear_console()
        self.prompt_handler.browse_prompts()

        # Redisplay context
        self.clear_console()
        self.display_available_tools()
        self.display_current_model()
        self._display_chat_history()

    def browse_resources(self):
        """Display all available resources grouped by server"""
        self.clear_console()
        self.resource_handler.browse_resources()

        # Redisplay context
        self.clear_console()
        self.display_available_tools()
        self.display_current_model()
        self._display_chat_history()

    async def handle_prompt_invocation(self, user_input: str):
        """Handle prompt invocation via slash syntax.

        Args:
            user_input: Prompt token, with or without leading slash
        """
        # Accept both '/prompt' and already-stripped prompt references.
        prompt_name = user_input[1:].strip() if user_input.startswith('/') else user_input.strip()

        # Delegate to prompt handler
        await self.prompt_handler.invoke_prompt(
            prompt_name,
            self.sessions,
            self._process_query_with_monitoring,
            self._temporary_history_extension
        )

    async def _handle_inline_resources(
        self, clean_query: str, refs
    ):
        """Fetch @uri resources extracted inline from a query and process it.

        When ``clean_query`` is empty (the user typed only ``@uri`` tokens),
        resources are buffered for the next query instead of being sent
        immediately — preserving the existing standalone ``@uri`` workflow.

        Args:
            clean_query: User query with @uri tokens stripped out.
            refs: List of :class:`~resources.parser.ResourceRef` namedtuples.
        """
        fetched = []  # List of {'uri': str, 'text': str, 'images': list}
        for ref in refs:
            uri = ref.uri
            if ref.is_template:
                resolved = await self.resource_handler.resolve_template_interactive(uri)
                if resolved is None:
                    return  # User cancelled the template resolution
                uri = resolved

            result = await self.resource_handler.read_resource(uri, self.sessions)
            if result:
                fetched.append({'uri': uri, 'text': result.text, 'images': result.images})

        if not fetched:
            return  # Nothing could be read

        # Standalone @uri (no query text) → buffer for the next user query.
        if not clean_query.strip():
            self.pending_resources.extend(fetched)
            count = len(self.pending_resources)
            self.console.print(
                f"[cyan]{count} resource(s) buffered. "
                "Type your query, or include @another_uri inline.[/cyan]"
            )
            return

        # Short query guard (reuse the same 5-char rule).
        if len(clean_query.strip()) < 5:
            self.console.print("[yellow]Query must be at least 5 characters long.[/yellow]")
            return

        # Build context history entries for each resource.
        context_entries = [
            self._make_resource_context_entry(r)
            for r in fetched
        ]
        inline_images = [img for r in fetched for img in r['images']]

        # Merge any already-buffered resources (added via earlier standalone @uri).
        if self.pending_resources:
            pending_entries = [
                self._make_resource_context_entry(r)
                for r in self.pending_resources
            ]
            inline_images += [img for r in self.pending_resources for img in r.get('images', [])]
            self.pending_resources = []
            context_entries = pending_entries + context_entries

        if inline_images and not await self.supports_vision():
            self._warn_vision_not_supported(len(inline_images), "The resource(s)")
            inline_images = []

        try:
            with self._temporary_history_extension(context_entries):
                await self._process_query_with_monitoring(
                    clean_query, images=inline_images or None
                )
        except AbortQueryException:
            self.console.print("[yellow]Query aborted.[/yellow]")

    async def reload_servers(self):
        """Reload all MCP servers with the same connection parameters"""
        if not any(self.server_connection_params.values()):
            self.console.print("[yellow]No server connection parameters stored. Cannot reload.[/yellow]")
            return

        self.console.print("[cyan]🔄 Reloading MCP servers...[/cyan]")

        try:
            # Store current tool enabled states
            current_enabled_tools = self.tool_manager.get_enabled_tools().copy()

            # Disconnect from all current servers
            await self.server_connector.disconnect_all_servers()

            # Update our exit_stack reference to the new one created by ServerConnector
            self.exit_stack = self.server_connector.exit_stack

            # Reconnect using stored parameters
            await self.connect_to_servers(
                server_paths=self.server_connection_params['server_paths'],
                server_urls=self.server_connection_params['server_urls'],
                config_path=self.server_connection_params['config_path'],
                claude_desktop=self.server_connection_params['claude_desktop'],
                server_configs=self.server_connection_params.get('server_configs')
            )

            # Restore enabled tool states for tools that still exist
            available_tool_names = {tool.name for tool in self.tool_manager.get_available_tools()}
            for tool_name, enabled in current_enabled_tools.items():
                if tool_name in available_tool_names:
                    self.tool_manager.set_tool_status(tool_name, enabled)
                    self.server_connector.set_tool_status(tool_name, enabled)

            self.console.print("[green]✅ MCP servers reloaded successfully![/green]")

            # Display updated status
            self.display_available_tools()

        except Exception as e:
            self.console.print(Panel(
                f"[bold red]Error reloading servers:[/bold red] {str(e)}\n\n"
                "You may need to restart the application if servers are not working properly.",
                title="Reload Failed", border_style="red", expand=False
            ))

app = typer.Typer(help="MCP Client for Ollama", context_settings={"help_option_names": ["-h", "--help"]})
app.add_typer(mcp_app, name="mcp")

@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,

    # MCP Server Configuration
    mcp_server: Optional[List[str]] = typer.Option(
        None, "--mcp-server", "-s",
        help="Path to a server script (.py or .js)",
        rich_help_panel="MCP Server Configuration"
    ),
    mcp_server_url: Optional[List[str]] = typer.Option(
        None, "--mcp-server-url", "-u",
        help="URL for SSE or Streamable HTTP MCP server (e.g., http://localhost:8000/sse, https://domain-name.com/mcp, etc)",
        rich_help_panel="MCP Server Configuration"
    ),
    servers_json: Optional[str] = typer.Option(
        None, "--servers-json", "-j",
        help="Path to a JSON file with server configurations",
        rich_help_panel="MCP Server Configuration"
    ),
    claude_desktop: bool = typer.Option(
        False, "--claude-desktop",
        help=f"Load servers from Claude Desktop's config at {DEFAULT_CLAUDE_CONFIG}. Merged with registry servers and any other flags.",
        rich_help_panel="MCP Server Configuration"
    ),

    # Ollama Configuration
    model: Optional[str] = typer.Option(
        None, "--model", "-m",
        help="Ollama model to use. Defaults to your saved configuration's model, or the first available model.",
        rich_help_panel="Ollama Configuration"
    ),
    host: str = typer.Option(
        None, "--host", "-H",
        help="LLM host / API base URL. Defaults to Ollama's localhost:11434 for the ollama provider, or the provider's own default endpoint otherwise.",
        rich_help_panel="LLM Configuration"
    ),
    provider: Optional[str] = typer.Option(
        None, "--provider", "-p",
        help="LLM provider (e.g., ollama, openai, atlascloud, deepseek, openrouter). Defaults to your saved configuration's provider, or ollama.",
        rich_help_panel="LLM Configuration"
    ),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", "-k",
        help="API key for the LLM provider. Also read from $OLLMCP_API_KEY (works with any --provider; not written to config). Not needed for ollama.",
        rich_help_panel="LLM Configuration",
    ),

    # General Options
    version: Optional[bool] = typer.Option(
        None, "--version", "-v",
        help="Show version and exit",
    ),
    debug: bool = typer.Option(
        False, "--debug",
        help=f"Show on screen what the servers report (stderr and log notifications) as it arrives. Saved to {SERVER_LOG_DIR.replace(os.path.expanduser('~'), '~')}/ either way.",
        rich_help_panel="MCP Server Logging",
    ),
    log_level: Optional[str] = typer.Option(
        None, "--log-level", metavar="LEVEL",
        help=f"Show on screen the log notifications of this level or higher (not stderr, that is --debug): {', '.join(MCP_LOG_LEVELS)}.",
        rich_help_panel="MCP Server Logging",
    )
):
    """Run the MCP Client for Ollama with specified options."""

    if ctx.invoked_subcommand is not None:
        return

    if version:
        typer.echo(f"ollmcp {__version__}")
        raise typer.Exit()

    if log_level is not None:
        log_level = log_level.lower()
        if log_level not in MCP_LOG_LEVELS:
            typer.echo(f"Error: --log-level must be one of {', '.join(MCP_LOG_LEVELS)} (got: {log_level})", err=True)
            raise typer.Exit(code=1)

    # Run the async main function with proper cleanup
    # Use manual loop management to ensure subprocesses cleanup before loop closes
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(async_main(mcp_server, mcp_server_url, servers_json, claude_desktop, model, host, provider, api_key, debug, log_level))
    finally:
        try:
            # Ensure executor cleanup completes before closing loop
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()

async def async_main(mcp_server, mcp_server_url, servers_json, claude_desktop, model, host, provider, api_key, debug=False, log_level=None):
    """Asynchronous main function to run the MCP Client for Ollama"""

    start_client_log()
    console = Console()

    # Resolve the provider and its saved connection profile before building the
    # client, so the preflight check targets the right endpoint on the first try.
    # `provider`/`model`/`host`/`api_key` are None unless the flag was actually
    # passed, so CLI values cleanly take precedence over the saved profile
    # (and `--provider` picks the provider; plain `ollmcp` resumes the last saved).
    config_mgr = ConfigManager(console)
    saved = config_mgr.load_configuration("default") if config_mgr.config_exists("default") else {}

    effective_provider = provider or saved.get("defaultProvider") or DEFAULT_PROVIDER
    if not validate_provider(effective_provider, console):
        return

    profile = (saved.get("providers") or {}).get(effective_provider) or default_provider_profile(effective_provider)

    # Host: CLI flag > saved profile host > ollama local default / provider default.
    if host is not None:
        resolved_host = host
    elif profile.get("host"):
        resolved_host = profile["host"]
    elif effective_provider == "ollama":
        resolved_host = DEFAULT_OLLAMA_HOST
    else:
        resolved_host = None

    # API key precedence: --api-key flag > OLLMCP_API_KEY env var > saved profile.
    # Keys from the env var are never written back to the config file.
    env_api_key = os.environ.get("OLLMCP_API_KEY")
    if api_key:
        resolved_api_key = api_key
        persist_api_key = True
    elif env_api_key:
        resolved_api_key = env_api_key
        persist_api_key = False
    else:
        resolved_api_key = profile.get("apiKey") or None
        persist_api_key = True
    resolved_model = model or profile.get("model") or DEFAULT_MODEL

    try:
        client = MCPClient(model=resolved_model, host=resolved_host, provider=effective_provider, api_key=resolved_api_key, persist_api_key=persist_api_key, debug=debug, log_level=log_level)
    except MissingApiKeyError as e:
        console.print(Panel(
            f"[bold red]API key required:[/bold red] The [bold blue]{effective_provider}[/bold blue] provider needs an API key.\n\n"
            f"Provide one with [bold cyan]--api-key[/bold cyan] / [bold cyan]-k[/bold cyan], "
            f"or set [bold cyan]$OLLMCP_API_KEY[/bold cyan] or [bold cyan]${e.env_var_name}[/bold cyan].\n\n"
            "[dim]Tip: if you pass a shell variable, quote it (e.g. [/dim][bold cyan]--api-key \"$MY_KEY\"[/bold cyan][dim]) "
            "so an unset value isn't silently dropped.[/dim]",
            title="Missing API Key", border_style="red", expand=False
        ))
        return

    # Show startup banner before server discovery messages.
    client.print_welcome_ascii()

    if not await preflight_ollama(client):
        return

    # Registry is always the base layer — merge with any flag-provided sources
    config_path = None
    merged = registry.merge_scopes()
    server_configs = merged if merged else None
    if server_configs:
        console.print(f"[cyan]Using {len(server_configs)} MCP server(s) from ollmcp registry (local/project/user scopes)[/cyan]")

    if servers_json:
        if os.path.exists(servers_json):
            config_path = servers_json
        else:
            console.print(f"[bold red]Error: Specified JSON config file not found: {servers_json}[/bold red]")
            return

    if claude_desktop:
        if os.path.exists(DEFAULT_CLAUDE_CONFIG):
            console.print(f"[cyan]Loading servers from Claude Desktop config at {DEFAULT_CLAUDE_CONFIG}[/cyan]")
        else:
            console.print(f"[yellow]Warning: Claude Desktop config not found at {DEFAULT_CLAUDE_CONFIG}[/yellow]")

    if not mcp_server and not mcp_server_url and not server_configs and not config_path and not claude_desktop:
        console.print("[yellow]No servers configured. Use 'ollmcp mcp add' to register servers, or provide --mcp-server, --mcp-server-url, --servers-json, or --claude-desktop flags.[/yellow]")

    # Validate mcp-server paths exist
    if mcp_server:
        for server_path in mcp_server:
            if not os.path.exists(server_path):
                console.print(f"[bold red]Error: Server script not found: {server_path}[/bold red]")
                return
    try:
        await client.connect_to_servers(mcp_server, mcp_server_url, config_path, claude_desktop, server_configs)
        # Connection identity (provider/host/model/apiKey) was already resolved
        # above; this only applies the shared settings from the saved config.
        client.auto_load_default_config()

        # Resolve the model to use: --model flag > saved profile model > first
        # available model, validated against what's actually installed. The model
        # resolved before construction is already in model_manager as its current
        # model, so use it as the saved candidate.
        saved_model = client.model_manager.get_current_model() if client.default_configuration_status else None
        client.model_resolution_status = await client.model_manager.resolve_initial_model(model, saved_model)

        await client.chat_loop()
    finally:
        try:
            await client.cleanup()
        except Exception:
            # Suppress any cleanup errors (BrokenResourceError, etc.)
            # These can occur during stdio server shutdown race conditions
            pass

if __name__ == "__main__":
    app()
