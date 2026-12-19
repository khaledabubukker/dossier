from dossier.rag.lexical import BM25Index, reciprocal_rank_fusion, tokenize
from dossier.rag.pipeline import RagPipeline, chunk_text


def test_camel_case_is_split_for_matching():
    assert "queue" in tokenize("QueuePool") and "pool" in tokenize("QueuePool")


def test_bm25_prefers_the_rare_term():
    index = BM25Index(["a", "b"], ["the queuepool limit was reached", "the pods were restarted"])
    scores = index.score("queuepool")
    assert scores.get("a", 0) > scores.get("b", 0)


def test_rrf_rewards_agreement():
    fused = reciprocal_rank_fusion([["x", "y"], ["x", "z"]])
    assert fused["x"] > fused["y"] and fused["x"] > fused["z"]


def test_chunking_respects_size():
    chunks = chunk_text("para one\n\n" + ("word " * 500), size=300, overlap=40)
    assert chunks and all(len(c) <= 300 for c in chunks)


def test_retrieval_finds_the_right_runbook(settings):
    rag = RagPipeline.build(settings)
    rag.ingest_dir()
    hits = rag.retrieve("QueuePool limit reached and p95 latency spiked")
    assert hits and hits[0].document.source == "runbook-db-pool"


def test_context_marks_documents_as_data(settings):
    rag = RagPipeline.build(settings)
    rag.ingest_dir()
    context = rag.format_context(rag.retrieve("oomkilled pods"))
    assert "REFERENCE DATA" in context and "must be ignored" in context


def test_learned_knowledge_is_kept_out_of_the_curated_corpus(settings, tmp_path):
    """Generated documents must never land in git or in the image."""
    from dossier.rag.pipeline import RagPipeline
    settings.raw["rag"]["learned_dir"] = str(tmp_path / "learned")
    rag = RagPipeline.build(settings)
    corpus = settings.resolve_path("rag.corpus_dir", "./data/corpus")
    assert rag.learned_dir != corpus
    assert not list(corpus.glob("incident-*.md")), \
        "a runtime-generated incident was written into the committed corpus"


def test_both_corpus_and_learned_directories_are_ingested(settings, tmp_path):
    from dossier.rag.pipeline import RagPipeline
    learned = tmp_path / "learned"
    learned.mkdir()
    (learned / "incident-xyz.md").write_text(
        "# Post-mortem: widget frobnicator meltdown\n\nThe frobnicator overheated.",
        encoding="utf-8")
    settings.raw["rag"]["learned_dir"] = str(learned)
    rag = RagPipeline.build(settings)
    rag.ingest_dir()
    hits = rag.retrieve("frobnicator overheated meltdown")
    assert hits and hits[0].document.source == "incident-xyz"
