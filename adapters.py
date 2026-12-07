import asyncio
import contextlib
import json
import os
from pathlib import Path
import secrets
import signal
import threading
import time
import tomllib
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
from fastbrowse.clients import validation
from fastbrowse.clients.environment import load_settings
from fastbrowse.models import Limits
from fastbrowse.run import run_task
from fastbrowse.safety import ScopedSecrets, origin_of

MODEL = "openai/gpt-6-luna"
LUNA_DECISIONS = "openai/gpt-6-luna-decisions"
CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"

def configure(key):
    os.environ.update(OPENROUTER_API_KEY=key, FASTBROWSE_LLM_MODEL=MODEL,
                      FASTBROWSE_LLM_REASONING="low", FASTBROWSE_JEV_SOURCE="openrouter")
    assert set(load_settings().models().values()) == {MODEL}
    validation.RETRY_DELAYS_SECONDS = ()
    previous = validation._hedged
    async def send_once(*args, **kwargs):
        kwargs["allow_hedge"] = False
        return await previous(*args, **kwargs)
    validation._hedged = send_once

def receipt(call, reply):
    usage = reply.get("usage") or {}
    call.update(generation=reply.get("id"), reported_model=reply.get("model"), cost=usage.get("cost"),
                input=usage.get("input_tokens", usage.get("prompt_tokens")),
                output=usage.get("output_tokens", usage.get("completion_tokens")))

class ResponsesRecorder(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def forward(self):
        path = self.path.partition("?")[0]
        if (self.command, path) not in {("GET", "/api/v1/models"), ("POST", "/api/v1/responses")}:
            self.send_error(404)
            return
        if self.headers.get("Authorization") != "Bearer " + self.server.token:
            self.send_error(401)
            return
        body = None
        call = {}
        if self.command == "POST":
            body = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(body)
            if payload["model"] != MODEL:
                self.send_error(400, "Unexpected model")
                return
            call = {"model": MODEL, "sent": time.time(), "output_cap": payload.get("max_output_tokens")}
            self.server.calls.append(call)
        headers = {"Authorization": "Bearer " + self.server.key, "Content-Type": "application/json",
                   "Accept": self.headers.get("Accept", "*/*")}
        request = urllib.request.Request("https://openrouter.ai" + self.path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=140) as response:
                call["status"] = response.status
                self.send_response(response.status)
                self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                self.end_headers()
                for line in response:
                    if line.startswith(b"data:") and b"response.completed" in line:
                        event = json.loads(line[5:])
                        if event.get("type") == "response.completed":
                            receipt(call, event["response"])
                    self.wfile.write(line)
                    self.wfile.flush()
        except urllib.error.HTTPError as error:
            call["status"] = error.code
            msg = error.read()
            call["error"] = msg.decode(errors="replace")[:600]
            self.send_response(error.code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(msg)
        except (OSError, ValueError) as error:
            call["error"] = type(error).__name__
        finally:
            call["ended"] = time.time()

    do_GET = do_POST = forward

def as_data(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None

async def fast(task, raw, base, ws, work, measurement, result):
    decision_model = load_settings().jev_model or "jev-1.13"
    result["decision_model"] = decision_model
    async def sending(request):
        if request.method == "POST":
            payload = json.loads(request.content)
            model = payload["model"]
            expected = {"chat/completions": MODEL, "systemone": decision_model}
            endpoint = request.url.path.removeprefix("/api/v1/")
            if model != expected.get(endpoint):
                raise ValueError(f"Unexpected model or endpoint: {model} on {endpoint}")
            call = {"model": model, "sent": time.time(),
                    "schema": ((payload.get("response_format") or {}).get("json_schema") or {}).get("name")}
            request.extensions["measurement"] = call
            result["calls"].append(call)

    async def received(response):
        call = response.request.extensions.get("measurement")
        if call is None:
            return
        await response.aread()
        call.update(status=response.status_code, ended=time.time())
        payload = response.json()
        receipt(call, payload)
        if response.status_code >= 400:
            call["error"] = str(payload.get("error", ""))[:600]

    async with httpx.AsyncClient(timeout=90, event_hooks={"request": [sending], "response": [received]}) as http:
        measurement["delivered"] = time.monotonic()
        run = await run_task(raw, start=base + task.start, cdp_url=ws, http=http, downloads=work,
                             output_schema=task.output_schema, authorization=task.authorization,
                             secrets=ScopedSecrets(task.secrets, origin_of(base)) if task.secrets else None,
                             limits=Limits(max_seconds=300))
        measurement["answer"] = time.monotonic()
        result.update(answer=run.answer or "", data=run.data, final_url=run.final_url, status=run.status.value,
                      error=run.error, sdk_cost=run.cost.known_dollars,
                      steps=[{"who":s.decided_by.value,"op":s.operation.value,"ms":s.duration_ms} for s in run.steps])

def server_options(port):
    cfg = {
        "model_provider": "openrouter", "model": MODEL, "model_reasoning_effort": "low",
        "model_providers.openrouter.name": "OpenRouter",
        "model_providers.openrouter.base_url": f"http://127.0.0.1:{port}/api/v1",
        "model_providers.openrouter.wire_api": "responses",
        "model_providers.openrouter.env_key": "BENCH_RELAY_TOKEN",
        "model_providers.openrouter.stream_max_retries": 0, "model_providers.openrouter.request_max_retries": 0,
        "project_doc_max_bytes": 0, "sandbox_workspace_write.network_access": True,
        "shell_environment_policy.inherit": "all"
    }
    config_path = Path.home()/".codex/config.toml"
    state = tomllib.loads(config_path.read_text()) if config_path.exists() else {}
    for server in state.get("mcp_servers", {}):
        cfg["mcp_servers."+server+".enabled"] = False
    for plugin in state.get("plugins", {}):
        cfg["plugins."+plugin+".enabled"] = False
    args = [CODEX, "app-server", "--listen", "stdio://"]
    for k,v in cfg.items():
        args += ["-c", k+"="+json.dumps(v)]
    return args

async def direct(task, raw, ws, work, measurement, result, key, errlog, setup_only=False):
    relay = ThreadingHTTPServer(("127.0.0.1", 0), ResponsesRecorder)
    relay.daemon_threads=True
    relay.calls, relay.key, relay.token = result["calls"], key, secrets.token_urlsafe(32)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    env = {k:os.environ[k] for k in ("HOME","USER","LOGNAME","TMPDIR","PATH","LANG","SHELL","USERPROFILE") if k in os.environ}
    env.update(BENCH_RELAY_TOKEN=relay.token, CDP_URL=ws, PATH="/Library/Frameworks/Python.framework/Versions/3.9/bin:"+env["PATH"])
    environment = "Python Playwright is available via python3. Chrome is at $CDP_URL. Use the fixture through its browser UI."
    if "password" in task.secrets:
        env["FIXTURE_VALUE"] = task.secrets["password"]
        environment += " The saved fixture password is in $FIXTURE_VALUE."
    if "new_password" in task.secrets:
        env["FIXTURE_NEW_PASSWORD"] = task.secrets["new_password"]
        environment += " The fixture replacement saved as new_password is in $FIXTURE_NEW_PASSWORD."
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(*server_options(relay.server_port), cwd=work, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errlog,
                    start_new_session=True, limit=8*1024*1024)
        async def send(obj):
            proc.stdin.write(json.dumps(obj).encode()+b"\n")
            await proc.stdin.drain()
        async def receive():
            line=await proc.stdout.readline()
            if not line:
                raise RuntimeError("Codex server closed its output")
            msg=json.loads(line)
            if msg.get("method") and "id" in msg:
                await send({"id":msg["id"],"error":{"code":-32601,"message":"No client tools available"}})
            return msg
        async def rpc(i, method, params):
            await send({"id":i,"method":method,"params":params})
            while True:
                msg=await receive()
                if msg.get("id")==i and not msg.get("method"):
                    if msg.get("error"):raise RuntimeError(str(msg["error"])[:450])
                    return msg["result"]
        await rpc(1,"initialize",{"clientInfo":{"name":"local_bench","version":"1.0"},"capabilities":{"experimentalApi":True}})
        await send({"method":"initialized"})
        thread=await rpc(2,"thread/start",{"model":MODEL,"modelProvider":"openrouter","approvalPolicy":"never",
              "sandbox":"workspace-write","ephemeral":True,"cwd":str(work),"developerInstructions":environment})
        if setup_only:return
        params={"threadId":thread["thread"]["id"],"effort":"low","input":[{"type":"text","text":raw}]}
        if task.output_schema:
            schema=task.output_schema.model_json_schema()
            schema["additionalProperties"]=False
            params["outputSchema"]=schema
        measurement["delivered"]=time.monotonic()
        await rpc(3,"turn/start",params)
        messages=[]
        while True:
            msg=await receive()
            method=msg.get("method");content=msg.get("params") or {}
            if method=="item/completed":
                item=content.get("item") or {}
                if item.get("type")=="agentMessage":
                    messages.append(item.get("text",""))
                elif item.get("type")=="commandExecution":
                    result.setdefault("commands",[]).append(item.get("command",""))
            if method=="turn/completed":
                measurement["answer"]=time.monotonic()
                turn=content["turn"]
                answer=messages[-1] if messages else ""
                result.update(status=turn["status"],answer=answer,data=as_data(answer) if task.output_schema else None,
                              error=turn.get("error"))
                break
    finally:
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):os.killpg(proc.pid,signal.SIGTERM)
            try:await asyncio.wait_for(proc.wait(),3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):os.killpg(proc.pid,signal.SIGKILL)
                await proc.wait()
        relay.shutdown()
        relay.server_close()
