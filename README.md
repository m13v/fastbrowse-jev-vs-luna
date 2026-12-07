# Fastbrowse with Jev vs. direct GPT-6 Luna, 20 tasks × 3 attempts

This folder holds the code and raw results behind the blog post "Do decision models like Jev actually pay off in computer use?"

We ran Fastbrowse's 20 mock-site browser tasks two ways and made three attempts at each task in each run:

- **Jev run.** [Fastbrowse](https://github.com/agent-labs-dev/fastbrowse) (Nebula's browser engine) with TypeSafe's Jev decision model (`jev-1.13`) choosing the browser actions and GPT-6 Luna planning and reading pages.
- **Direct run.** GPT-6 Luna in Codex, driving the same Chrome through Python Playwright, with no decision model.

Both runs used the same prompts, the same graders, and the same mock site. The site was reset and Chrome started with a fresh profile before every attempt. Everything ran locally on one Mac on December 1, 2026.

## Results

| | Jev run | Direct run |
|---|---|---|
| Attempts passed | 53 of 60 | 58 of 60 |
| Median time per attempt | 13.60 s | 16.39 s |
| Total model cost, all 60 attempts | $0.160 | $0.556 |

- Time is measured from the moment Chrome starts launching until the answer comes back (`e2e_s` in each trace).
- Cost is the sum of the costs OpenRouter reported for every model call in the run.
- 15 of the 20 tasks passed all three attempts in both runs.
- Misses in the Jev run: cheapest product 0/3, most expensive product 1/3, report total 2/3, sign out 2/3.
- Misses in the direct run: cheapest product 2/3, sign in one digit at a time 2/3.

## What's in the folder

- `full.py` runs the whole experiment: 20 tasks × 3 attempts × 2 runs = 120 attempts. It alternates which run goes first and waits until 62 seconds after the previous attempt's last Luna call before starting the next attempt. It skips any attempt that already has a result file, so an interrupted run resumes where it stopped.
- `run.py` runs a single attempt, grades it, and saves the trace. It moves an attempt aside and repeats it if the Mac went to sleep during it.
- `adapters.py` connects the two runs. `fast()` calls Fastbrowse with Jev. `direct()` starts a Codex app server with your MCP servers, plugins, and project docs turned off, and sends Luna's requests through a local relay that records each call's tokens and cost.
- `requirements.txt` lists the pinned Python packages.
- `vendor/fastbrowse-4e7143c8.../` is an unchanged copy of Fastbrowse at commit `4e7143c85b5b04d90d3793ad0da75415405fbc62` (MIT license). The tasks, graders, and mock site come from `src/fastbrowse/evals/`.
- `results/full-20x3/scored/` has one JSON trace per attempt, named `<attempt>-<task>-<run>.json`, where the run is `fast` (Jev) or `direct`.
- `results/full-20x3/startup-failures/` has 5 attempts where Chrome crashed before it could start. Those attempts were run again, and the reruns are in `scored/`.
- `results/full-20x3/progress.log` is the runner's log, with one PASS or FAIL line per attempt.

## What a trace contains

Every trace includes:

- `prompt`: the exact task prompt.
- `calls`: every model call, with the response format (`schema`), start and end times, OpenRouter generation id, input and output tokens, and cost.
- `answer` and `data`: the agent's answer and structured output.
- `status`, `passed`, `reason`: the result and, for failures, why the grader rejected it.
- `final_url` and `paths`: where the browser ended and which pages the mock site served.

Jev-run traces also include `steps`: each browser step, which model chose it, what it did, and how long it took. Direct-run traces include `commands`: every shell command Codex ran.

The traces record token counts and cost for each model call, but not the text of the prompts or responses.

## Running it

You need:

- macOS with Google Chrome in `/Applications`.
- The ChatGPT app, which provides the Codex CLI that `adapters.py` calls (`/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`).
- Python 3.13 or later for Fastbrowse.
- Python Playwright for the direct run, under the Python 3.9 framework path set in `adapters.py`. Change that path if yours differs.
- An OpenRouter API key with access to `openai/gpt-6-luna` and `jev-1.13`, saved in the macOS Keychain under the service name `openrouter`.

Then:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e vendor/fastbrowse-4e7143c85b5b04d90d3793ad0da75415405fbc62
python full.py
```

Results are written to `results/full-20x3/`. To start over, move the existing `scored/` folder out of the way first, because `full.py` skips attempts that already have a result.
