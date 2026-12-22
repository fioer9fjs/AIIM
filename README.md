# Global AI Incident Monitor & Knowledge Graph

A fully automated, zero-maintenance web platform designed to continuously harvest, analyze, classify, and visualize real-world global AI safety, security, governance, and operational incidents at machine speed.

[![Live Web Application](https://img.shields.io/badge/Vercel-Live%20App-brightgreen?style=flat&logo=vercel)](https://aiim-eight.vercel.app/)
[![Database](https://img.shields.io/badge/Supabase-PostgreSQL-blue?style=flat&logo=supabase)](https://supabase.com)
[![AI Engine](https://img.shields.io/badge/Google%20GenAI-Gemini%20Decision%202%20%2B%20Embedding%20%2B%203.5%2F3.6%20Flash-orange?style=flat&logo=google)](https://ai.google.dev)

---

## 🏛️ System Architecture & Data Flow

```text
[ Data Ingestion ] ────────────> [ Hybrid AI Pipeline (Decision 2 + Embedding + Flash) ] ──> [ Supabase PostgreSQL ] ──────────> [ Multi-View React App ]
• Multi-Lane Google News RSS     • Stage 2 Gatekeeper (Gemini Decision 2 -> Decision 1)      • Incidents Table (Hybrid JSONB)    • Daily Briefing (1-Page)
• GDELT 2.0 (GCP BigQuery)       • Stage 3A Closed Taxonomy/Compliance (Decision 2/1)        • Directed Causal Edges Table       • Incident Feed & Research Lab
• Tech/AI & Security RSS (+DACH) • Stage 3B Open Extraction (Gemini 3.5/3.6 Flash)           • Row Level Security (RLS)          • GIS World Map (Leaflet)
• Regulatory (EDPB/DOJ) & Status • Stage 4 Hybrid Dedup (Embedding + TF-IDF + Decision 2/1)  • Column-Level full_text Security   • Compliance Analytics & About
• AIID & ArXiv (Research Lab)    • Sliding-Window TPM Pacer, Cooldowns & Circuit Breaker     • Daily Source Stats Telemetry
```

---

## ⚙️ Core Components

### 1. Automated Harvester & Hybrid AI Pipeline (`scripts/ingest.py`)
- **Multi-Source Ingestion**: Automated daily harvesting focused on real-world operational AI incidents across Multi-Lane Google News RSS (with `googlenewsdecoder` URL unrolling and `seen_urls_cache.json` pre-quota deduplication), GDELT 2.0 BigQuery, direct Tech/AI & Security News RSS (including DACH feeds: heise online, Golem.de), Regulatory & Enforcement RSS (EU EDPB, EU Digital Strategy, CNIL, US DOJ, CISA), frontier Vendor Status pages (OpenAI, Anthropic, GitHub Copilot), and the AI Incident Database (AIID), plus ArXiv AI safety preprints routed exclusively to the Research Lab.
- **Resilient Hybrid AI Gateway (`scripts/llm_gateway.py`)**: Shared thread-safe rate limiting, 60-second sliding-window TPM pacing, per-model cooldowns, circuit breakers, and fallback chains across **Gemini Decision 2** (`gemini-decision-2`, primary non-autoregressive Decisions API with calibrated probabilities and automatic `gemini-decision-1` fallback), **Gemini Embedding** (`gemini-embedding-001`, 256-dim L2-normalized batch vectors), **Gemini 3.5/3.6 Flash** (`gemini-3.6-flash`, `gemini-3.5-flash`, `gemini-3.5-flash-lite`), and **Gemma 4**.
- **Stage 2 Decider Gatekeeper**: Powered by **Gemini Decision 2** (with **Gemini Decision 1** fallback) to evaluate real-world operational AI incidents and official risk warnings with calibrated probabilities while filtering out raw CVEs, product launches, market news, and non-AI events (with automatic fallback to batched **Gemini 3.5 Flash-Lite**).
- **Stage 3A/3B Hybrid Taxonomy & Damage Extraction**: Two-phase enrichment where **Gemini Decision 2** (with **Gemini Decision 1** fallback, Stage 3A) classifies all 15 closed taxonomy and regulatory compliance fields (EU AI Act, NIST AI RMF, ISO 42001, severity, harm domain, lifecycle, impact scope) with calibrated `confidence_scores`, while **Gemini 3.5/3.6 Flash** (Stage 3B) performs lean open prose, entity, failure-mode, and financial damage extraction (with seamless full-prompt generative fallback).
- **Stage 4 Hybrid Similarity & Deduplication (`scripts/dedup_engine.py`)**: Hybrid Similarity Engine combining **Gemini Embedding** (256-dim cached vectors in `config/incident_embeddings_cache.json`), TF-IDF cosine similarity, and distinctive Event/Entity anchors, with **Gemini Decision 2** pairwise verification (**Gemini Decision 1** and **Gemini 3.5/3.6 Flash** fallback) consolidating multi-source coverage, incident timelines, and directed Knowledge Graph relationships (`edges`).
- **Adaptive Keyword Learning**: Self-improving trend keyword evolution (`scripts/dynamic_keywords.py`) enriching search lanes based on detected emerging threats with strict entity blocklists.

### 2. Primary Database (Supabase Cloud PostgreSQL)
- **`incidents` Table**: Stores verified AI incidents, structured taxonomy metadata, confidence scores, and unrolled source URLs with column-level security.
- **`edges` Table**: Preserves directed causal relationships (`EVOLVED_FROM`, `RELATED_CAUSE`) for Knowledge Graph topology.
- **`daily_source_stats` Table**: Internal ingestion telemetry tracking raw candidate yield and post-filter throughput across harvest lanes.

### 3. Interactive Web Dashboard (`src/`)
- 📰 **Daily Briefing** (`DailyBriefingView`): 1-page executive dashboard summarizing top AI safety events with global date-range filtering.
- 📋 **Incident Feed** (`ExplorerView`): Multi-column tabular/grid explorer with 2-tier sidebar filters, source-channel filtering, search, and CSV/JSON data export.
- 🧪 **Research Lab** (`ResearchLabView`): Dedicated view partitioning ArXiv AI safety preprints (`source_type === 'arxiv'`) from operational incidents.
- 🗺️ **World Map** (`GeoMapView`): Interactive Leaflet map with Esri World Dark Gray Canvas tiles for geographic risk visualization.
- 📊 **Analytics** (`AnalyticsView`): Recharts-powered analytics for EU AI Act, NIST AI RMF, and ISO 42001 compliance tracking.
- ℹ️ **About & Methodology** (`AboutView`): Autonomous operation disclosure, multi-source ingestion architecture, valuation methodology, and taxonomy glossary.

---

## 📊 Taxonomy & Regulatory Standards

- **EU AI Act Tiers**: `Prohibited Risk` | `High Risk` | `Limited Risk` | `Minimal Risk` | `Unclassified (N/A)`
- **System Classification**: `High-Risk Regulated` | `General Purpose Model` | `Autonomous Agent` | `Biometric Identification` | `Critical Infrastructure` | `Dual-Use Security` | `Unclassified`
- **Harm Domains (CSET/OECD)**: `Physical Safety` | `Mental Harm` | `Fundamental Rights` | `Property & Financial` | `Environment` | `Systemic Integrity` | `Societal`
- **Enterprise Standards**: **NIST AI RMF** (GOVERN, MAP, MEASURE, MANAGE) & **ISO 42001**

---

## 📁 Repository Structure

```text
AIIM/
├── .github/workflows/
│   └── daily_ingest.yml               # Automated daily ingestion & Supabase upload (@ 04:23 UTC)
├── config/
│   ├── additional_sources.json          # Direct Tech/AI, Security, Regulatory & Vendor Status RSS feeds + EN/DE filters
│   ├── harvest_keywords.json            # Curated multi-lane static harvest subjects, incident terms & ArXiv keywords
│   ├── dynamic_keywords.json            # Adaptive self-evolving trend keywords
│   ├── seen_urls_cache.json             # Persistent Stage-2 rejected URL cache for pre-quota filtering
│   └── incident_embeddings_cache.json   # Persistent 256-dim Gemini Embedding vector cache for Stage-4 similarity
├── scripts/
│   ├── ingest.py                        # 4-stage hybrid pipeline (Scout, Decision-2/1 Gatekeeper, 3A/3B Taxonomy, Dedup)
│   ├── additional_sources.py            # Unified SSRF/XXE-hardened RSS/Atom harvester for direct feeds
│   ├── llm_gateway.py                   # Gemini Decision 2/1 & Embedding clients, TPM pacer, cooldowns & circuit breaker
│   ├── dedup_engine.py                  # Hybrid Similarity Engine (Gemini Embedding + TF-IDF + anchors) & Decision-2/1 dedup
│   ├── dynamic_keywords.py              # Self-improving trend keyword evolution system
│   ├── clean_and_enrich_incidents.py    # Dataset cleanup & enrichment utility
│   └── migrate_json_to_supabase.py      # Supabase PostgreSQL database synchronizer
├── src/
│   ├── components/                    # Web Dashboard Views (DailyBriefingView, ExplorerView, ResearchLabView, GeoMapView, AnalyticsView, AboutView)
│   ├── data/                          # Bundled static fallback datasets (incidents.json, edges.json)
│   ├── lib/supabase.ts                # Supabase Client connection & database queries
│   ├── types/incident.ts              # Authoritative TypeScript data interfaces & taxonomy schemas
│   └── App.tsx                        # Main router & global filter state
├── supabase/
│   └── migrations/                    # Versioned SQL migrations & rollback scripts
├── tests/                             # Deterministic AAA automated unit test suite
├── supabase_schema.sql                # Supabase PostgreSQL DDL schema & Row Level Security policies
└── vercel.json                        # Edge deployment configuration & hardened security headers
```
