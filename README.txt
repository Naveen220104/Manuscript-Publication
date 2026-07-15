Interactive Rewrite Dashboard pack
=================================

Primary UI (what you edit for the dashboard):
  document_optimizer/ui/rewrite_workspace.html
  document_optimizer/ui/js/rewrite_workspace.js
  document_optimizer/ui/js/tiptap_section_editor.mjs
  document_optimizer/ui/css/*
  document_optimizer/ui/viewers/*

Backend included so Accept / Generate / Preview can run when mounted in the optimizer app:
  document_optimizer/rewrite_routes.py
  document_optimizer/rewrite_engine/
  document_optimizer/rewrite_pipeline/
  document_optimizer/main.py (+ supporting modules)

Not included (generated / large / machine-local):
  evidence/, reports/, uploads/, .venv, real .env secrets

On the other machine: place document_optimizer under backend/, install requirements.txt,
copy .env.example to .env and add LLM keys, then run the optimizer/main app as usual.
