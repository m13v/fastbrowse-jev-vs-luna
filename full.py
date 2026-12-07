import asyncio
import fcntl
import json
import os
import subprocess
import time

import adapters
import run


async def main():
    previous = []
    scored = run.RESULTS / "scored"
    for path in scored.glob("*.json"):
        previous.extend(json.loads(path.read_text())["calls"])
    last = max((c["sent"] for c in previous if c["model"] == adapters.MODEL), default=0)
    key = subprocess.check_output(["/usr/bin/security","find-generic-password","-s","openrouter","-w"],text=True).strip()
    os.environ["FASTBROWSE_JEV_MODEL"] = "jev-1.13"
    adapters.configure(key)
    settings = adapters.load_settings()
    assert settings.jev_model == "jev-1.13" and settings.jev_route()[1] is None
    tasks = list(run.TASKS)
    assert len({t.id for t in tasks}) == len(tasks) == 20
    assert all(set(t.secrets) <= {"password", "new_password"} for t in tasks)
    with run.mock_server() as (base, fresh):
        for rep in (1, 2, 3):
            offset = (rep - 1) * 7
            for pos in range(len(tasks)):
                index = (pos + offset) % len(tasks)
                task = tasks[index]
                arms = ("fast", "direct") if (index + rep) % 2 else ("direct", "fast")
                for arm in arms:
                    slot = f"{rep}-{task.id}-{arm}"
                    if (scored / (slot + ".json")).exists():
                        continue
                    while True:
                        await asyncio.sleep(max(0., 62 + last - time.time()))
                        row, suspended = await run.one(task, arm, rep, base, fresh, key)
                        last = max((c["sent"] for c in row["calls"] if c["model"] == adapters.MODEL), default=time.time())
                        if not suspended:
                            break
    print("Finished all 120 trials.", flush=True)


if __name__ == "__main__":
    run.RESULTS = run.RESULTS / "full-20x3"
    run.RESULTS.mkdir(parents=True, exist_ok=True)
    with (run.RESULTS / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(main())
