"""Authenticated FAC JSON-RPC transport and native read tools for a worker's code."""
import json
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class FacMcpClient:
    def __init__(self, url, authorization):
        self.url = url
        self.headers = {"Authorization": authorization, "Accept": "application/json, text/event-stream",
                        "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}
        self.opener = urllib.request.build_opener(_NoRedirect())
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "hv-fac-client", "version": "1"}})

    def rpc(self, method, params=None):
        data = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        request = urllib.request.Request(self.url, data=json.dumps(data).encode(), headers=self.headers)
        with self.opener.open(request, timeout=30) as response:
            result = json.load(response)
        if result.get("error"):
            raise RuntimeError(f"{method}: FAC-MCP-Fehler {result['error'].get('code')}")
        return result["result"]

    def read(self, tool, **arguments):
        if tool not in ("list_documents", "get_document"):
            raise ValueError("Die native Leseoperation muss list_documents oder get_document sein.")
        reply = self.rpc("tools/call", {"name": tool, "arguments": arguments})
        if reply.get("isError"):
            raise RuntimeError("FAC hat die Leseoperation abgelehnt.")
        payload = json.loads(reply["content"][0]["text"])
        result = payload.get("result") or {}
        if payload.get("success") is not True or result.get("success") is not True:
            raise RuntimeError("Das Dokument oder die Dokumentliste ist für diesen Benutzer nicht verfügbar.")
        return result
