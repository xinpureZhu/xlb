#!/usr/bin/env python3
"""Read-only Prometheus through the observability MCP (streamable HTTP).

The Grafana datasource proxy needs a browser SSO cookie that dies every few
weeks; when it does, the whole daily inspection fails. The MCP answers with the
same Prometheus result shapes and authenticates with a read-only PAT, so it is
the fallback backend.
"""

import datetime as dt
import json
import os
import urllib.error
import urllib.request

from grafana_prom import GrafanaAuthError, GrafanaError

DEFAULT_URL = "https://observability-mcp.xlbsoft.com/mcp"
DEFAULT_ENV = "prod"
CRED_FILE = os.path.expanduser("~/.xlb/credentials/observability-mcp.json")
PROTOCOL_VERSION = "2025-06-18"


def config(env=None, cred_path=None):
    """{url, token, environment} or None when no token is available."""
    env = os.environ if env is None else env
    path = CRED_FILE if cred_path is None else cred_path
    url = env.get("OBS_MCP_URL")
    token = env.get("OBS_MCP_TOKEN")
    name = env.get("OBS_MCP_ENVIRONMENT")
    if not token and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        token = d.get("token") or None
        url = url or d.get("url")
        name = name or d.get("environment")
    if not token:
        return None
    return {"url": url or DEFAULT_URL, "token": token,
            "environment": name or DEFAULT_ENV}


def rfc3339(stamp):
    return dt.datetime.fromtimestamp(float(stamp), dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class McpProm:
    """query/query_range with the same return shape as grafana_prom.Prom."""

    def __init__(self, cfg, timeout=45, transport=None):
        self.url = cfg["url"]
        self.token = cfg["token"]
        self.environment = cfg.get("environment") or DEFAULT_ENV
        self.host = self.url
        self.timeout = timeout
        self._transport = transport or self._http_post
        self._session = None
        self._ready = False
        self._id = 0

    def query(self, expr, when=None):
        args = {"query": expr}
        if when is not None:
            args["time"] = rfc3339(when)
        return self._result(self._call_tool("promql_query", args))

    def query_range(self, expr, start, end, step=60):
        return self._result(self._call_tool("promql_range", {
            "query": expr, "start": rfc3339(start), "end": rfc3339(end),
            "step": str(int(step)),
        }))

    def _http_post(self, body):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + self.token,
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                sid = r.headers.get("Mcp-Session-Id")
                if sid:
                    self._session = sid
                return r.headers.get("Content-Type", ""), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:200]
            if e.code in (401, 403):
                raise GrafanaAuthError(
                    "observability MCP token rejected (HTTP %s); refresh %s"
                    % (e.code, CRED_FILE))
            raise GrafanaError("observability MCP HTTP %s: %s" % (e.code, text))
        except (urllib.error.URLError, OSError) as e:
            raise GrafanaError("observability MCP unreachable: %s" % e)

    @staticmethod
    def _decode(content_type, text):
        if content_type.startswith("text/event-stream"):
            chunks = [ln[6:] for ln in text.splitlines() if ln.startswith("data: ")]
            if not chunks:
                raise GrafanaError("observability MCP returned an empty event stream")
            text = chunks[-1]
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except ValueError:
            raise GrafanaError("observability MCP returned non-JSON: %s" % text[:160])

    def _rpc(self, method, params=None, notify=False):
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            self._id += 1
            body["id"] = self._id
        payload = self._decode(*self._transport(body))
        if notify:
            return {}
        if payload.get("error"):
            raise GrafanaError("observability MCP error: %s" % str(payload["error"])[:200])
        return payload.get("result") or {}

    def _ensure_session(self):
        if self._ready:
            return
        self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "xlb-daily-inspection", "version": "1"},
        })
        self._rpc("notifications/initialized", notify=True)
        selected = self._rpc("tools/call", {
            "name": "select_environment", "arguments": {"environment": self.environment}})
        if selected.get("isError"):
            raise GrafanaError("observability MCP cannot select environment %r"
                               % self.environment)
        self._ready = True

    def _call_tool(self, name, args):
        self._ensure_session()
        try:
            return self._rpc("tools/call", {"name": name, "arguments": args})
        except GrafanaError as e:
            if "HTTP 404" not in str(e):
                raise
            self._ready = False
            self._session = None
            self._ensure_session()
            return self._rpc("tools/call", {"name": name, "arguments": args})

    @staticmethod
    def _result(tool):
        content = tool.get("content") or []
        text = ""
        for part in content:
            if part.get("type") == "text":
                text = part.get("text") or ""
                break
        if tool.get("isError"):
            raise GrafanaError("observability MCP query failed: %s" % text[:200])
        try:
            payload = json.loads(text)
        except ValueError:
            raise GrafanaError("observability MCP returned non-JSON: %s" % text[:160])
        if payload.get("status") != "success":
            raise GrafanaError("observability MCP query failed: %s" % str(payload)[:200])
        return (payload.get("data") or {}).get("result", [])