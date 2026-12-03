"""Smoke test against the deployed lab MCP endpoint (TLS + bearer gate)."""

import asyncio
import os
import ssl
import sys

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = "https://dus-lab-sar.lab.dus.suse.com:9443/mcp"
TOKEN = sys.argv[1]

# Lab cert lacks the Authority Key Identifier extension; Python >=3.13
# verifies strictly by default -> relax only that flag, keep CA pinning.
CTX = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
CTX.verify_flags &= ~ssl.VERIFY_X509_STRICT


async def main():
    # mcp 2.x: the client takes a ready httpx2 client (headers, TLS) and
    # yields (read, write) without the session-id callback of 1.x
    http = httpx2.AsyncClient(
        verify=CTX, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=120
    )
    async with http, streamable_http_client(URL, http_client=http) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print("tools:", len(tools.tools), sorted(t.name for t in tools.tools)[:5], "...")
            res = await s.call_tool("list_sar_files", {})
            print("list_sar_files:", res.content[0].text.replace("\n", " ")[:150])
            res = await s.call_tool(
                "generate_chart",
                {"file": "2026-07-23_hec45v294010_2026-02-18", "header": "Load",
                 "metric": "ldavg-5", "backend": "bokeh", "format": "png"},
            )
            for block in res.content:
                if block.type == "text":
                    print("chart:", block.text)
                else:
                    print(f"inline image: {block.type}, mime={block.mime_type}")


asyncio.run(main())
