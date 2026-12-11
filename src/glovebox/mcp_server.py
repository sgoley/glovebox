"""Minimal JSON-RPC MCP server transports for the trusted host broker."""

from __future__ import annotations

import json
import socketserver
import sys
from pathlib import Path
from typing import Any, TextIO

from glovebox.broker import HostBroker
from glovebox.envelope import DataEnvelope


class GloveboxMcpServer:
    """Expose only the broker's role-filtered governed tools using MCP JSON-RPC."""

    def __init__(self, broker: HostBroker, role: str | None = None) -> None:
        self.broker = broker
        self.role = role
        self.envelope = broker.envelope or DataEnvelope()

    def handle_request(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one JSON-RPC request, notification, or method error."""
        request_id = payload.get("id")
        method = payload.get("method")
        if not isinstance(method, str):
            if "id" not in payload:
                return None
            return self._rpc_error(request_id, -32600, "Invalid Request")
        if method == "notifications/initialized":
            return None
        if "id" not in payload:
            return None
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return self._rpc_error(request_id, -32602, "Invalid params")
        try:
            if method == "initialize":
                from glovebox import __version__

                result: dict[str, Any] = {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "glovebox-mcp", "version": __version__},
                    "capabilities": {"tools": {}},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.broker.list_tools(role=self.role)}
            elif method == "tools/call":
                result = self._call_tool(params)
            else:
                return self._rpc_error(request_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            # MCP clients should receive a tool error and keep the stdio/socket session alive.
            if method == "tools/call":
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }
            return self._rpc_error(request_id, -32603, str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str):
            raise ValueError("tools/call requires a string tool name")
        if not isinstance(arguments, dict):
            raise ValueError("tools/call arguments must be an object")
        result = self.broker.call_tool(name, arguments, role=self.role)
        metadata = result.get("metadata") or {}
        framed = metadata.get("framed_output")
        if isinstance(framed, str):
            text = framed
        else:
            output = result.get("output")
            if isinstance(output, str):
                serialized = output
            else:
                serialized = json.dumps(output, sort_keys=True, default=str)
            text = self.envelope.wrap(serialized)
        if result.get("error"):
            return {
                "content": [{"type": "text", "text": str(result["error"])}],
                "isError": True,
            }
        return {
            "content": [{"type": "text", "text": text}],
            "isError": not bool(result.get("success", True)),
        }

    @staticmethod
    def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }

    def serve_stdio(
        self, in_stream: TextIO | None = None, out_stream: TextIO | None = None
    ) -> None:
        """Serve line-delimited JSON-RPC until stdin reaches EOF."""
        reader = in_stream or sys.stdin
        writer = out_stream or sys.stdout
        for line in reader:
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
                if not isinstance(payload, dict):
                    response = self._rpc_error(None, -32600, "Invalid Request")
                else:
                    response = self.handle_request(payload)
            except json.JSONDecodeError as exc:
                response = self._rpc_error(None, -32700, f"Parse error: {exc.msg}")
            if response is not None:
                writer.write(json.dumps(response, sort_keys=True, default=str) + "\n")
                writer.flush()

    def serve_uds(self, socket_path: str | Path) -> None:
        """Serve newline-framed JSON-RPC on a local Unix domain socket."""
        path = Path(socket_path).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not path.is_socket():
                raise FileExistsError(f"Refusing to replace non-socket path: {path}")
            path.unlink()
        server_instance = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                for raw in self.rfile:
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                        response = (
                            server_instance.handle_request(payload)
                            if isinstance(payload, dict)
                            else server_instance._rpc_error(None, -32600, "Invalid Request")
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        response = server_instance._rpc_error(None, -32700, str(exc))
                    if response is not None:
                        encoded = json.dumps(response, sort_keys=True, default=str).encode("utf-8")
                        self.wfile.write(encoded + b"\n")
                        self.wfile.flush()

        class UnixServer(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
            allow_reuse_address = True

        with UnixServer(str(path), Handler) as listener:
            path.chmod(0o600)
            try:
                listener.serve_forever()
            finally:
                listener.server_close()


__all__ = ["GloveboxMcpServer"]
