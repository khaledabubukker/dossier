# Dossier on Windows

Written for PowerShell. The `Makefile` targets are Linux shorthand; everything
below is the same thing without `make`.

## 1. Install

```powershell
cd path\to\dossier
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

`pip install -e .` registers `dossier` as a real command, so you never need to
set `PYTHONPATH` — which is the main thing that behaves differently on Windows.

## 2. Check what works before doing anything else

```powershell
dossier doctor
```

It reports the config in use, whether the state directory is writable, whether
the sandbox can run and why not if it cannot, and which model providers have
keys. Fix anything red before moving on.

## 3. Run it

```powershell
# offline, no API key, no Docker needed
$env:DOSSIER_STUB_LLM = "1"
uvicorn dossier.api.main:app --reload --port 8080
# then open http://localhost:8080
```

With Ollama instead of the offline model:

```powershell
ollama pull llama3.2
Remove-Item Env:\DOSSIER_STUB_LLM
dossier doctor --live     # confirm Ollama answers AND returns parseable JSON
dossier eval --live       # does the quality gate still pass on this model?
uvicorn dossier.api.main:app --reload --port 8080
```

`llama3.2` is 3B. It will drive the pipeline, but expect its citation discipline
to be weak. If `eval --live` fails the citation gate, try `ollama pull qwen2.5:7b`
and set `OLLAMA_MODEL=qwen2.5:7b` before blaming the prompts.

## 4. The sandbox, with Docker Desktop

**Run the app natively on Windows and let it drive Docker.** This is the simple
path and the one to use: the Python process shells out to `docker.exe`, so there
is no socket to mount and no group to join.

```powershell
# Docker Desktop running, then:
docker pull python:3.13-alpine3.25   # ~70MB; the default sandbox image
dossier doctor                       # should now say: sandbox ready
```

That is all. If `doctor` says the sandbox is unavailable it prints the reason.

### Optionally, the app itself in a container

Only needed if you want to run the whole service in Docker rather than natively.
`DOCKER_GID` is **0** on Docker Desktop, not the Linux value:

```powershell
$env:DOCKER_GID = "0"
docker compose up --build
```

Mounting the Docker socket into a container gives that container control of your
Docker daemon. Fine on your own machine, never in a shared cluster — production
uses the gVisor RuntimeClass in `k8s/` instead.

## 5. Tests and evals

```powershell
pytest -q
python evals\run_evals.py
ruff check src tests evals
```

## 6. From the terminal, no server

```powershell
dossier triage "Checkout latency spike" `
  -d "QueuePool limit of size 10 overflow 5 reached, p95 at 4.2s" `
  -s '{\"p95_ms\": [180, 4200, 3900]}'
dossier list
dossier approve <thread-id> --by $env:USERNAME
dossier postmortem <thread-id> --learn
```

## PyCharm

- Interpreter: the `.venv` you created above.
- Run configuration for the API: module `uvicorn`, parameters
  `dossier.api.main:app --reload --port 8080`, environment `DOSSIER_STUB_LLM=1`.
- Mark `src` as a Sources Root only if you skip `pip install -e .`; with the
  editable install it is unnecessary.

## If something is wrong

| Symptom | Cause |
|---|---|
| `dossier: command not found` | The venv is not activated, or `pip install -e .` was not run |
| `disk I/O error` | The state directory is not writable. `dossier doctor` names the directory and the override. |
| `sandbox unavailable` | `dossier doctor` prints the reason. Usually Docker Desktop is not running, or `python:3.13-slim` is not pulled. |
| Sandbox runs but output looks garbled | Fixed in 1.2.1 (output is decoded as UTF-8, not the Windows codepage). Check you are on the current build. |
| Tests fail on import | Python is older than 3.13. Check with `python --version`. |
