"""Opt-in local Codex picker probe. Never print RPC payloads or identifiers."""
import argparse
import asyncio
import json
import os
import time
from pathlib import Path

CALLS = {
    "remoteControl/status/read": None,
    "model/list": {},
    "config/read": {"includeLayers": False},
    "collaborationMode/list": {},
    "modelProvider/capabilities/read": {},
}


def summarize(method, result):
    if not isinstance(result, dict):
        return {"status": "error"}
    if method == "remoteControl/status/read":
        state = result.get("status")
        return {"status": state if state in ("connected", "connecting", "disabled", "errored") else "unknown"}
    if method == "config/read":
        config = result.get("config")
        if not isinstance(config, dict):
            return {"status": "error"}
        features = config.get("features", {})
        if not isinstance(features, dict):
            return {"status": "error"}
        value = features.get("omit_app_server_notification_media")
        return {"status": "ok", "omit_notification_media": value if type(value) is bool else None}
    if method == "model/list":
        data = result.get("data")
        if not isinstance(data, list) or not all(isinstance(x, dict) for x in data):
            return {"status": "error"}
        return {"status": "ok" if data else "empty", "count": len(data),
                "defaults": sum(x.get("isDefault") is True for x in data),
                "more": bool(result.get("nextCursor"))}
    return {"status": "ok"}


async def probe(socket, timeout=8, project=None):
    results = {}
    start = time.monotonic()
    methods = list(CALLS)
    try:
        import aiohttp
        # The managed daemon can point this path at a per-user runtime directory.
        if socket.lstat().st_uid != os.getuid():
            raise OSError
        socket = socket.resolve(strict=True)
        if not socket.is_socket() or socket.stat().st_uid != os.getuid():
            raise OSError
        async with asyncio.timeout(timeout), aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=str(socket)), trust_env=False
        ) as session, session.ws_connect("http://localhost/") as ws:
            await ws.send_json(dict(id=0, method="initialize", params=dict(
                clientInfo=dict(name="remote_picker_probe", version="1.0"),
                capabilities=dict(experimentalApi=True))))
            while True:
                reply = await ws.receive_json()
                if type(reply.get("id")) is int and reply["id"] == 0 and "method" not in reply:
                    if "error" in reply or not isinstance(reply.get("result"), dict):
                        return {"initialize": {"status": "error"}}
                    break
            await ws.send_json(dict(method="initialized"))
            for idx, method in enumerate(methods, 1):
                msg = dict(id=idx, method=method)
                if CALLS[method] is not None:
                    msg["params"] = CALLS[method].copy()
                    if method == "config/read" and project is not None:
                        msg["params"]["cwd"] = str(project)
                await ws.send_json(msg)
            while len(results) < len(methods):
                reply = await ws.receive_json()
                idx = reply.get("id")
                if "method" in reply or type(idx) is not int or not 1 <= idx <= len(methods):
                    continue
                method = methods[idx-1]
                if method in results:
                    continue
                results[method] = summarize(method, None if "error" in reply else reply.get("result"))
                results[method]["elapsed_ms"] = round((time.monotonic()-start)*1000, 1)
    except TimeoutError:
        for method in methods:
            results.setdefault(method, {"status": "timeout"})
    except Exception as exc:
        results["transport"] = {"status": "unavailable", "kind": type(exc).__name__}
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, help="Check the effective configuration for this directory")
    args = parser.parse_args()
    try:
        project = args.project.expanduser().resolve(strict=True) if args.project else None
        if project is not None and not project.is_dir():
            raise OSError
    except (OSError, RuntimeError):
        print('{"status":"invalid_project"}')
        return 2
    socket = Path.home()/".codex/app-server-control/app-server-control.sock"
    if not socket.is_socket():
        print('{"transport":{"status":"missing_socket"}}')
        return 2
    result = asyncio.run(probe(socket, project=project))
    print(json.dumps(result, sort_keys=True))
    return int(any(x["status"] not in ("ok", "connected") for x in result.values()))


if __name__ == "__main__":
    raise SystemExit(main())
