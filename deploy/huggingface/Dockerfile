# Hugging Face Spaces builds the repo-root Dockerfile. This file documents the
# two environment settings the Space needs; they are applied by the frontmatter
# in deploy/huggingface/README.md, which becomes the Space's README.md.
#
#   APP_ENV=demo          -> config/settings.demo.yaml is selected automatically
#                            (sandbox off: Spaces gives no Docker socket)
#   DOSSIER_STUB_LLM=1    -> offline model: no API key, no cost
#
# Both are set in that README's `env:` block. Nothing else differs from the
# root Dockerfile.
