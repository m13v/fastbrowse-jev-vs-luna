import argparse
import asyncio
from collections import Counter
from pathlib import Path
import contextlib
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time

import adapters
from fastbrowse.adapters.local_chrome import local_chrome
from fastbrowse.evals.compare_mock import comparison_task
from fastbrowse.evals.live_tasks import Outcome, prompt
from fastbrowse.evals.mock import mock_server
from fastbrowse.evals.mock_tasks import TASKS
from fastbrowse.models import LocalChrome

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
TASK_IDS = ["mock-cheapest-product", "mock-basket", "mock-report-total"]
TASK_MAP = {t.id:t for t in TASKS}
def lid_open():
    data = subprocess.check_output(["ioreg", "-r", "-k", "AppleClamshellState", "-d", "4"], text=True)
    return re.search(r'"AppleClamshellState"\s*=\s*No\b',data) is not None

def system_sleep_stamp():
    return subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.sleeptime"], text=True).strip()

def grade(task, row, state):
    if row.get("status") not in ("completed", "complete", "unverified", "stuck", "needs_confirmation"):
        return str(row.get("error") or row.get("status","No response"))
    data=row.get("data")
    if task.output_schema:
        try:
            data=task.output_schema.model_validate(data).model_dump()
        except ValueError:
            return "Answer did not satisfy the benchmark product schema."
    return task.check(Outcome(row.get("answer",""),data,row.get("final_url")),state)

async def one(task, arm, rep, base, fresh, key):
    state=fresh()
    raw=prompt(comparison_task(task,base))
    row={"task":task.id,"arm":arm,"rep":rep,"prompt":raw,"calls":[]}
    marks={}
    sleep_stamp = system_sleep_stamp()
    with tempfile.TemporaryDirectory(prefix="raw-browser-task-") as work, tempfile.TemporaryFile(mode="w+") as err:
        row["wall_started"]=time.time()
        start=time.monotonic()
        try:
            with local_chrome(LocalChrome(binary=CHROME,headed=False)) as conn:
                row["chrome_s"]=time.monotonic()-start
                async with asyncio.timeout(max(0.01,300-(time.monotonic()-start))):
                    if arm=="fast":
                        await adapters.fast(task,raw,base,conn.cdp_url,Path(work),marks,row)
                    else:
                        await adapters.direct(task,raw,conn.cdp_url,Path(work),marks,row,key,err)
        except Exception as exc:
            row.update(status="error",error=type(exc).__name__+": "+str(exc)[:500])
            err.seek(0);row["runtime_diagnostic"]=err.read()[-800:]
        answered=marks.get("answer",time.monotonic())
        row["e2e_s"]=answered-start
        row["task_s"]=answered-marks["delivered"] if "delivered" in marks else None
        row["wall_ended"]=time.time()
    row["reason"]=grade(task,row,state)
    row["passed"]=row["reason"] is None
    row["paths"]=list(state.paths)
    row["reported_usd"]=sum(q["cost"] for q in row["calls"] if q.get("cost") is not None)
    row["unpriced"]=sum(q.get("cost") is None for q in row["calls"])
    name=f"{rep}-{task.id}-{arm}"
    text=json.dumps(row,indent=2)
    for value in task.secrets.values():
        text=text.replace(value,"[fixture value]")
    suspended=row["wall_ended"]-row["wall_started"]-row["e2e_s"]>8 and not lid_open()
    suspended = suspended or sleep_stamp != system_sleep_stamp()
    dest=RESULTS / ("interrupted" if suspended else "scored")
    dest.mkdir(exist_ok=True)
    path=dest/(name+("-"+str(time.time_ns()) if suspended else "")+".json")
    tmp=path.with_suffix(".tmp")
    tmp.write_text(text);tmp.replace(path)
    print(name,"INTERRUPTED" if suspended else ("PASS" if row["passed"] else "FAIL"),round(row["e2e_s"],2),
          str(row.get("reason") or "")[:170],flush=True)
    return row,suspended

async def main(luna_only=False):
    key=subprocess.check_output(["/usr/bin/security","find-generic-password","-s","openrouter","-w"],text=True).strip()
    if luna_only:
        os.environ["FASTBROWSE_JEV_MODEL"] = adapters.LUNA_DECISIONS
    adapters.configure(key)
    if luna_only:
        settings = adapters.load_settings()
        assert settings.jev_model == adapters.LUNA_DECISIONS and settings.jev_route()[1] is None
    last_request=0.
    with mock_server() as (base,fresh):
        for rep in (1,2,3):
            for pos in range(3):
                task=TASK_MAP[TASK_IDS[(pos+rep-1)%3]]
                arms=("fast","direct") if (pos+rep)%2 else ("direct","fast")
                for arm in (("fast",) if luna_only else arms):
                    tag=f"{rep}-{task.id}-{arm}"
                    if (RESULTS/"scored"/(tag+".json")).exists():continue
                    while True:
                        while not luna_only and not lid_open():await asyncio.sleep(30)
                        await asyncio.sleep(max(0,62+last_request-time.time()))
                        if not luna_only and not lid_open():continue
                        row,suspended=await one(task,arm,rep,base,fresh,key)
                        last_request=max((c["sent"] for c in row["calls"] if c["model"] in (adapters.MODEL, adapters.LUNA_DECISIONS)),default=time.time())
                        if not suspended:break
    print("Finished all trials.",flush=True)

if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--luna-only", action="store_true")
    args = parser.parse_args()
    if args.luna_only:
        RESULTS = RESULTS / "luna-only"
    RESULTS.mkdir(parents=True, exist_ok=True)
    with (RESULTS/"run.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        asyncio.run(main(args.luna_only))
