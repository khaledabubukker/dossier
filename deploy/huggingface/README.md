---
title: Dossier
emoji: 🛠️
colorFrom: blue
colorTo: gray
sdk: docker
app_port: 8080
pinned: false
env:
  - APP_ENV: demo
  - DOSSIER_STUB_LLM: "1"
---

# Dossier

**Incident triage that hands you a case file, not a verdict.**

An incident triage agent. It investigates, retrieves matching runbooks, writes
and runs analysis code in an isolated sandbox, and proposes a fix — then stops
and waits for a human decision. It never applies a change to any system.

## About this public demo

- Runs on an **offline rule-based stub model**, so it needs no API key and costs
  nothing. Responses are deterministic, not model-generated.
- The **sandbox is disabled** here: Hugging Face Spaces does not give a container
  the Docker socket, and running agent-written code in the application process
  would defeat the point. Run it locally with Docker to see that step work.
- Guardrails, hybrid retrieval, citations, checkpointing and the human approval
  gate are all live and are the parts worth looking at.

Source and local setup: see the repository.
