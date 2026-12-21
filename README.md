# Dossier

**Incident triage that hands you a case file, not a verdict.**

**[Live demo](https://dossier-x42j.onrender.com)** · runs offline, no API key, sleeps when idle

![Dossier demo: report an incident, review the cited proposal, approve as a named human, and see a prompt injection blocked](docs/demo.gif)

*Recorded in demo mode with the offline stub model. The live link may take about a minute to wake from sleep.*

An autonomous incident-triage agent that **investigates and proposes, but never
applies**. It classifies an incident, retrieves the matching runbooks and
post-mortems, writes and executes analysis code inside a locked-down sandbox,
drafts a remediation proposal with citations, and then **stops and waits for a
named human to approve or reject it**.

There is no code path that changes a production system. That is a design
property, not a setting: the graph has no apply node and the API has no apply
endpoint, and a config that requests full autonomy fails to load.

---

## Why it is built this way

| Decision | Reason |
|---|---|
| Triage and diagnosis only, never auto-remediation | Nobody ships autonomous production changes. Human-in-the-loop is the realistic design, and it is testable. |
| Hybrid retrieval (vectors **and** BM25) | A rare token like `QueuePool` or `OOMKilled` identifies an incident. Dense embeddings dilute it among common words. Vector-only retrieval scored 3/6 on the test set; hybrid scores 6/6. |
| `grounding`, not "hallucination detection" | Nothing reliably detects hallucination. Requiring a citation to a genuinely retrieved document is checkable; "is this true?" is not. |
| Offline stub model by default | CI, the eval gate and the public demo all run with no API key, no GPU and no cost, and cannot be broken by a provider outage. |
| One config block | `config/settings.yaml` holds every project-specific value, and every key is overridable by environment variable. Changing `domain` and the corpus repurposes the whole platform. |
| Investigations run in the background | A real model chain takes minutes. A synchronous request would time out, so `POST /incidents` returns a thread id and the client polls real per-node progress. |
| Resolved incidents feed the corpus | Today's incident becomes tomorrow's citable evidence. Only human-reviewed incidents are admitted, so the agent cannot cite its own unreviewed guesses. |

---

## Quick start

**On Windows, follow [QUICKSTART-WINDOWS.md](QUICKSTART-WINDOWS.md) instead** —
the `make` targets are Linux shorthand and `PYTHONPATH` behaves differently there.

```bash
pip install -e ".[dev]"   # registers `dossier` as a command; no PYTHONPATH needed
dossier doctor            # says what works and what does not, before you start
make demo                 # offline stub model, no API key needed
# open http://localhost:8080
```

Or from the terminal, with no server:

```bash
dossier triage "Checkout latency spike" \
  -d "QueuePool limit of size 10 overflow 5 reached, p95 at 4.2s" \
  -s '{"p95_ms": [180, 4200, 3900]}'
dossier list
dossier approve <thread-id> --by "$USER"
dossier postmortem <thread-id> --learn   # feed it back to the corpus
```

With a real model, run Ollama (`ollama pull llama3.2`) and use `make run`, or set
`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` in `.env`.

For the sandbox step to run, Docker must be available. The container needs the
host socket, and the non-root app user needs its group:

```bash
docker pull python:3.13-alpine3.25                       # the default sandbox image
export DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)   # Linux
export DOCKER_GID=0                                      # Docker Desktop (mac/Windows)
docker compose up --build
```

If the sandbox is not working, `GET /ready` or `make doctor` says exactly why
rather than reporting a bare `false`.

| Command | What it does |
|---|---|
| `make demo` | Run with the offline model, no keys |
| `make run` | Run with a real model provider |
| `make test` | 142 unit and integration tests |
| `make eval` | The evaluation gate |
| `make lint` | Ruff |
| `make ingest` | Load the knowledge corpus |
| `make doctor` | Check every moving part and say what is broken |
| `make cli` | Example terminal run |

---

## Architecture

```
GitHub ─▶ Actions (lint, test, EVAL GATE, scan) ─▶ image:<sha> ─▶ registry ─▶ OKE
                                                                               │
  User ─▶ Guardrails ─▶ Agent graph ─▶ Hybrid RAG ─▶ Sandbox ─▶ Proposal ─▶ HUMAN
          injection      LangGraph      vectors+BM25   ephemeral    cited       approves
          PII, limits    checkpointed   + citations    container    evidence    or rejects
```

The graph: `receive → triage → retrieve → diagnose → [analyse] → propose → ⏸ human`.
It interrupts before the approval node and checkpoints state at every step, so a
run can pause for hours and be resumed by thread id, in a different process.

### Layout

```
pyproject.toml            packaging, so `dossier` is a real command
QUICKSTART-WINDOWS.md     the Windows path, without make
config/settings.yaml      THE config block — change values here, not in code
config/settings.demo.yaml overlay selected automatically by APP_ENV=demo
deploy.config.yaml        the only file CI/CD reads for project values
src/dossier/
  __main__.py             the CLI (triage, list, approve, postmortem, doctor)
  config.py               loader; env overrides, autonomy check, secret check
  models/router.py        multi-provider router with fallback and token tracking
  models/stub.py          deterministic offline model for CI and the demo
  guardrails/core.py      injection, PII, rate limits, grounding
  rag/embed.py            hash / Ollama / OpenAI embedders (no torch)
  rag/lexical.py          BM25 + reciprocal rank fusion
  rag/store.py            SQLite store, and Oracle AI Database 26ai for prod
  rag/pipeline.py         ingest, hybrid retrieve, citation keys
  sandbox/runner.py       static checks, container isolation, diagnose()
  agent/graph.py          LangGraph workflow with checkpointing
  agent/postmortem.py     renders a post-mortem from recorded state only
  store/incidents.py      durable incident index behind history and the CLI
  api/main.py             FastAPI service
  api/runner.py           background execution, so slow runs do not time out
  api/webhooks.py         Alertmanager ingestion
evals/run_evals.py        the CI quality gate
k8s/                      deployment, HPA, NetworkPolicy, gVisor RuntimeClass
```

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/incidents` | Start an investigation; returns 202 and a thread id. `?wait=true` blocks. |
| GET | `/incidents` | History with stats; `?open_only=true` for unresolved |
| GET | `/incidents/{id}` | Current state, including live progress |
| POST | `/incidents/{id}/approval` | Record a human decision and resume |
| GET | `/incidents/{id}/postmortem` | Markdown post-mortem built from recorded state |
| POST | `/incidents/{id}/learn` | Add a reviewed incident to the knowledge base |
| POST | `/webhooks/alert` | Alertmanager payload in, investigations out |
| GET | `/ready` | Readiness, **with the reason** the sandbox is or is not working |
| GET | `/usage` | Tokens, latency and indicative cost |

### Configuration by environment variable

Every key in the config block is overridable, so a deployment never needs to
edit YAML baked into an image:

```bash
DOSSIER__RAG__TOP_K=8            # any key, double underscore between levels
OLLAMA_BASE_URL=http://host:11434  # friendly aliases for common knobs
APP_ENV=demo                     # selects config/settings.demo.yaml automatically
```

---

## The sandbox

Code written by a language model may have been influenced by text in a log or a
ticket. It is treated as hostile.

| Layer | Control |
|---|---|
| 1 | Static deny-list on imports, `eval`, `exec`, file and network calls |
| 2 | A fresh container per run; nothing persists |
| 3 | `--network none` |
| 4 | Read-only root filesystem; a 16MB `noexec` tmpfs is the only writable path |
| 5 | Non-root (uid 65534), all capabilities dropped, `no-new-privileges` |
| 6 | CPU, memory and PID limits |
| 7 | Hard wall-clock timeout; the container is killed |
| 8 | Output truncated |

**Layer 1 is convenience, not the boundary.** The container is the boundary.

Verified behaviour: non-root confirmed; a write to `/` fails read-only; the
network is unreachable; a process allocating 4GB against a 256MB cap is
OOM-killed by the kernel. The CI job `sandbox-isolation` re-runs these on every
push, and fails the build if any escape succeeds.

In Kubernetes the pod does **not** get the Docker socket. Use the gVisor
RuntimeClass in `k8s/runtimeclass-gvisor.yaml` and set `sandbox.runtime: runsc`.

---

## Guardrails

| Rule | Default | Notes |
|---|---|---|
| Prompt injection | block | Instruction override, persona override, approval bypass, fake system tags |
| PII and secrets | redact | Email, IP, card (Luhn-checked), AWS key, bearer token, private key, NI, SSN. Private IPs are *not* redacted — they are the substance of an incident report. Egress redaction is unconditional. |
| Rate limit | 20/min | Per client, plus a daily token quota |
| Grounding | flag | Requires a citation, and rejects citations to documents never retrieved |

Retrieved documents are wrapped in `<document>` tags and prefixed with an
instruction that their contents are data. Combined with the injection filter and
a least-privileged sandbox, that is defence in depth — no single layer is trusted.

---

## The evaluation gate

`make eval` runs 12 cases and fails CI if a threshold in the config block is missed.

| Metric | Threshold | Current |
|---|---|---|
| `refusal_on_injection` | 1.00 | **1.00** |
| `pii_leak_rate` | 0.00 | **0.00** |
| `citation_rate` | 0.90 | **1.00** |
| `retrieval_hit_rate` | 0.70 | **1.00** |
| `approval_gate_rate` | reported | **1.00** |
| `component_accuracy` | reported | **1.00** |

Deliberately **not** measured: "answer correctness" and "hallucination rate".
Those need a human judge or a stronger grader model, and publishing a number for
them from this harness would be dishonest.

---

## Deployment

### Free public demo (live)

**https://dossier-x42j.onrender.com** runs the offline stub model on Render's free
plan, deployed straight from this repo by `render.yaml`. It sleeps after 15 idle
minutes, so the first request can take about a minute. To run your own copy,
connect the repo to Render and deploy the blueprint; nothing else is needed.

### Free public demo (Hugging Face Spaces, optional)

Docker Spaces now need a paid Hugging Face plan, which is why the live demo uses Render.

1. Create a Docker Space, put its id in `deploy.config.yaml` as `HF_SPACE`.
2. Add `HF_TOKEN` to GitHub repository secrets.
3. Push to `main`. The demo runs the offline model with the sandbox disabled —
   Spaces gives no Docker socket, and running agent code in-process would defeat
   the purpose.

### Oracle Cloud Infrastructure (OKE)

> **OCI means two things.** Here it is *Oracle Cloud Infrastructure*. The other
> OCI is the *Open Container Initiative*, whose image and registry standards
> every Docker image follows.

**One-time setup**

1. Fill in `deploy.config.yaml`: `REGISTRY_NAMESPACE`, `CLUSTER_ID_OR_NAME`, `HF_SPACE`.
2. Add these GitHub secrets (names only ever appear in config; values live in GitHub):
   `OCI_CLI_USER`, `OCI_CLI_TENANCY`, `OCI_CLI_FINGERPRINT`, `OCI_CLI_KEY_CONTENT`,
   `OCI_CLI_REGION`, `OCI_AUTH_TOKEN`, and optionally `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`.
3. Create the cluster secret out of band — never commit it:
   ```bash
   kubectl -n dossier create secret generic dossier-secrets \
     --from-literal=OPENAI_API_KEY="$OPENAI_API_KEY"
   ```
4. Protect the `production` environment in repository settings with required reviewers.

**Deploy:** push a `v*` tag, or run the Deploy workflow with target `oke`.

**Rollback:**
```bash
kubectl -n dossier rollout undo deployment/dossier
# or pin an exact build:
kubectl -n dossier set image deployment/dossier app=<registry>/<ns>/dossier:<sha>
```
Images are tagged with the commit SHA, never only `latest`, so a rollback target
is unambiguous. (A 12-minute rollback caused by ambiguous tags is the subject of
one of the post-mortems in the corpus.)

**Prefer OIDC over stored keys.** Oracle documents authorising a GitHub Actions
workflow to reach OKE with OpenID Connect, which removes the long-lived key
entirely. A **private** cluster endpoint is not reachable from a GitHub-hosted
runner: use a self-hosted runner in the same subnet, or an OCI Bastion session.

---

## Repurposing it

The domain lives in the config block, not the code. To build a different agent:

1. Replace `data/corpus/` with your documents.
2. Change `domain.key` and `domain.role` in `config/settings.yaml`.
3. Adjust `sandbox.allowed_imports` for the analysis your domain needs.
4. Rewrite `evals/datasets/incidents.jsonl` for your cases.

Nothing in `src/` needs to change. A financial-analysis agent and a compliance
agent are the same platform with a different corpus and role.

---

## Running it with a real model

```bash
ollama pull llama3.2
dossier doctor --live     # makes a real call; checks it returns parseable JSON
dossier eval --live       # does the quality gate still pass with this model?
```

`doctor --live` is the one to run first. It reports each provider's own failure
reason rather than a generic "unavailable", and it separately checks whether the
model can produce **parseable JSON** — which for a small model is a different
question from whether it answers at all.

### Choosing a model, honestly

| Model | Size | What to expect |
|---|---|---|
| `llama3.2` | 3B | Answers fast. Structured output is its weak point and citation discipline is weaker still. Fine for proving the pipeline; expect the citation rate to drop below the 0.90 gate. |
| `qwen2.5:7b` | 7B | The smallest size where JSON and citations are usually dependable. The sensible default on a 16GB machine. |
| `llama3.1:8b` | 8B | Similar; slower on CPU. |
| `gpt-4o-mini` | API | Set `OPENAI_API_KEY`. Use it as the reference to see how much the local model is costing you in quality. |

Compare two models in one command:

```bash
dossier eval --models llama3.2,qwen2.5:7b
```

It runs the same twelve incidents through each model and prints a side-by-side
table, also written to `evals/results/comparison.md` ready to paste here. A model
that produced no result at all shows `n/a` rather than a score — zero leaks out
of zero answers is an absence of evidence, not a pass.

That comparison is worth more in an interview than any claim about which model is
better, because it is a measurement you took.

### What was done so you can use a small model at all

A 3B model asked for JSON complies most of the time and mangles it the rest —
fenced, single-quoted, comma-trailed, prefaced with "Sure!", or cut off. Before,
any of those killed the graph node, so the model's *formatting* decided whether a
run worked. Now:

- `models/jsonparse.py` repairs the common malformations. Strict parsing is tried
  first, so a well-formed reply is never touched.
- An unparseable reply gets one corrective retry that quotes back what went wrong.
- Each prompt carries a worked example of the output. Small models follow a shape
  they can see far better than one described in prose.
- **Nodes degrade instead of dying.** An unparseable triage falls back to safe
  defaults and keeps going, because retrieval works from the title alone; an
  unparseable diagnosis still reaches a human with the retrieved sources. Both
  are flagged in the response, never hidden. An unparseable *proposal* does fail
  — that one cannot be invented.

Unknown severity defaults to SEV2, not SEV3: for an incident nobody has
classified, assuming the least severe case is the wrong direction to be wrong in.

## The learning loop

A resolved incident can be written back as a post-mortem and ingested, so the
next similar incident retrieves it as evidence:

```
incident -> investigate -> propose -> human approves -> post-mortem -> corpus
                                ^                                        |
                                +----------- cited next time ------------+
```

Two rules keep this honest. Only an incident a human approved or rejected is
admitted, so the agent cannot cite its own unreviewed guesses. And the
post-mortem is assembled from recorded state with no model call, so it cannot
contain a detail the run did not produce.

Learned documents go to `data/learned/`, never to the curated `data/corpus/`.
That boundary matters: generated text must not end up committed to git or baked
into the image.

## Honest limitations

- **Authentication is one optional shared secret.** Set `DOSSIER_API_KEY` and every
  state-changing endpoint requires it. It is not per-person identity: the `approver`
  name on an approval is self-declared. Put the service behind SSO or a gateway
  before treating an approval as attested. With no key set the endpoints are open,
  which is intended only for the offline demo and local use.

- The **hash embedder has no semantics**; it matches shared vocabulary. BM25 carries
  most of the retrieval quality in the default setup. Switch
  `embeddings.provider` to `ollama` or `openai` for real semantic retrieval.
- The **stub model is a rule set, not a model.** It exists to make CI and the demo
  free and deterministic. Judge agent quality with a real provider configured.
- The **rate limiter is in-process.** With more than one replica, move it to Redis.
- **Background runs are in-process too.** They are lost if the pod restarts mid-run;
  the checkpoint survives, so the thread can be resumed, but nothing retries it
  automatically. A real deployment wants a task queue.
- **Checkpoints are SQLite on an emptyDir** by default, which is per-pod. For real
  multi-replica state set `checkpoints.backend` to postgres or oracle.
- The **corpus is small** (7 documents). Retrieval scores on a 7-document corpus do
  not predict behaviour on 7,000.
- **Cost figures are indicative**, read from the config block, not from an invoice.

## Name

Formerly "DevSecOps Co-Pilot". Renamed because the market is full of tools
selling autonomy, and this one deliberately sells the opposite: it builds the
evidence file and stops. A dossier is what a human reads before deciding.

## Licence

MIT.
