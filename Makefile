.PHONY: help install run demo test lint eval ingest docker clean doctor cli
help:
	@grep -E '^[a-z-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "};{printf "  \033[36m%-10s\033[0m %s\n",$$1,$$2}'
install:  ## install as an editable package (gives you the `dossier` command)
	pip install -e ".[dev]"
ingest:   ## load the knowledge corpus into the vector store
	PYTHONPATH=src python -c "from dossier.rag.pipeline import RagPipeline; p=RagPipeline.build(); print('chunks:', p.ingest_dir())"
run:      ## run the API (needs Ollama, or a provider key)
	PYTHONPATH=src python -m uvicorn dossier.api.main:app --reload --port 8080
demo:     ## run with the offline stub model, no keys needed
	DOSSIER_STUB_LLM=1 PYTHONPATH=src python -m uvicorn dossier.api.main:app --reload --port 8080
test:     ## run the test suite
	python -m pytest tests -q
lint:     ## lint
	ruff check src tests evals
eval:     ## run the evaluation gate
	DOSSIER_STUB_LLM=1 python evals/run_evals.py
doctor:   ## check that every moving part actually works
	PYTHONPATH=src python -m dossier doctor
cli:      ## example CLI run (offline)
	DOSSIER_STUB_LLM=1 PYTHONPATH=src python -m dossier triage "Checkout latency spike" \
	  -d "QueuePool limit of size 10 overflow 5 reached, p95 at 4.2s" -s '{"p95":[180,4200,3900]}'
docker:   ## build the image (DOCKER_GID must match your socket group)
	docker build --build-arg DOCKER_GID=$$(stat -c '%g' /var/run/docker.sock 2>/dev/null || echo 999) -t dossier:dev .
clean:    ## remove local state (keeps the curated corpus)
	rm -rf data/vectors.db* data/checkpoints.db* data/incidents.db* data/traces.jsonl data/learned
