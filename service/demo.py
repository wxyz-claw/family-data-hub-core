"""Read synthetic data via the official MCP client. Upload only with explicit --seed."""

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def inspect(client, url, mode="auto"):
    async with Client(
        streamable_http_client(url + "/mcp", http_client=client), mode=mode, cache=None
    ) as mcp:
        names = {t.name for t in (await mcp.list_tools()).tools}
        if names != {
            "list_datasets",
            "query_dataset",
            "get_dataset",
            "get_dataset_version",
        }:
            raise RuntimeError("Unexpected catalog")
        result = await mcp.call_tool(
            "query_dataset",
            {
                "dataset": "rain_lab",
                "table": "rows",
                "where": {"zone": "north"},
                "select": ["sample", "mm"],
                "limit": 1,
            },
        )
        if result.is_error:
            raise RuntimeError("Query failed")
        return result.structured_content


async def run(args):
    url = args.url.rstrip("/")
    u = urlsplit(url)
    if (
        not u.hostname
        or u.username
        or u.password
        or u.query
        or u.fragment
        or u.path
        or (
            u.scheme != "https"
            and not (u.scheme == "http" and u.hostname == "127.0.0.1")
        )
    ):
        raise ValueError("Expected trusted HTTPS or loopback origin")

    def auth(role):
        headers = {
            "Authorization": "Bearer " + (args.directory / role).read_text().strip()
        }
        if args.identity_file:
            headers["X-Serverless-Authorization"] = (
                "Bearer " + args.identity_file.read_text().strip()
            )
        return headers

    if args.seed:
        async with httpx2.AsyncClient(
            trust_env=False, follow_redirects=False
        ) as writer:
            resp = await writer.put(
                url + "/v1/datasets/rain_lab/snapshot",
                headers={
                    **auth("publish"),
                    "Content-Type": "text/csv",
                    "X-Sequence": "1",
                    "If-None-Match": "*",
                },
                content=Path("deploy/rain.csv").read_bytes(),
                timeout=30,
            )
            resp.raise_for_status()
    async with httpx2.AsyncClient(
        headers=auth("read"), trust_env=False, follow_redirects=False, timeout=30
    ) as reader:
        page = await inspect(reader, url)
        if page["items"] != [{"sample": "A", "mm": 7}] or not page["next_cursor"]:
            raise RuntimeError("Unexpected synthetic sample")
        print(json.dumps(page, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--identity-file", type=Path)
    parser.add_argument("--seed", action="store_true")
    asyncio.run(run(parser.parse_args()))
