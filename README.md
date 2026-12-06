# Global AI Incident Monitor & Knowledge Graph

A fully automated, zero-maintenance web platform designed to continuously harvest, analyze, classify, and visualize real-world global AI safety, security, governance, and operational incidents at machine speed.

[![Live Web Application](https://img.shields.io/badge/Vercel-Live%20App-brightgreen?style=flat&logo=vercel)](https://aiim-eight.vercel.app/)
[![Database](https://img.shields.io/badge/Supabase-PostgreSQL-blue?style=flat&logo=supabase)](https://supabase.com)
[![AI Engine](https://img.shields.io/badge/Google%20GenAI-Gemini%203.5%2F3.6%20%26%20Gemma%204-orange?style=flat&logo=google)](https://ai.google.dev)

---

## 🏛️ System Architecture & Data Flow

```text
[ Data Ingestion ] ──────────> [ AI Pipeline (Gemini 3.5/3.6 & Gemma 4) ] ──> [ Supabase PostgreSQL ] ──────────> [ Multi-View React App ]
• Multi-Lane Google News RSS     • Operational Incident Gatekeeper              • Incidents Table (Hybrid JSONB)    • Daily Briefing (1-Page)
• GDELT 2.0 (GCP BigQuery)       • EU AI Act & NIST Classification              • Directed Causal Edges Table       • Incident Feed & Research Lab
• Tech/AI & Security RSS (+DACH) • Hybrid Semantic Deduplication                • Row Level Security (RLS)          • GIS World Map (Leaflet)
• Regulatory (EDPB/DOJ) & Status • Adaptive Trend Keyword Evolution             • Column-Level full_text Security   • Compliance Analytics & About
• AIID & ArXiv (Research Lab)    • Per-Model Cooldowns & Circuit Breaker        • Daily Source Stats Telemetry
```

---

## ⚙️ Core Components

### 1. Automated Harvester & AI Pipeline (`scripts/ingest.py`)
- **Multi-Source Ingestion**: Automated daily harvesting focused on real-world operational AI incidents across Multi-Lane Google News RSS (with `googlenewsdecoder` URL unrolling and `seen_urls_cache.json` pre-quota deduplication), GDELT 2.0 BigQuery, direct Tech/AI & Security News RSS (including DACH feeds: heise online, Golem.de), Regulatory & Enforcement RSS (EU EDPB, EU Digital Strategy, CNIL, US DOJ, CISA), frontier Vendor Status pages (OpenAI, Anthropic, GitHub Copilot), and the AI Incident Database (AIID), plus ArXiv AI safety preprints routed exclusively to the Research Lab.
- **Resilient LLM Gateway (`scripts/llm_gateway.py`)**: Shared thread-safe rate limiting, per-model cooldowns, circuit breakers, and fallback chains across **Gemini 3.5 Flash-Lite**, **Gemini 3.6 Flash**, and **Gemma 4**.
- **Binary Gatekeeper**: Batched LLM verification separating genuine real-world operational AI incidents from pure product launches, speculative commentary, or routine corporate chatter.
- **Deep Taxonomy & Damage Extraction**: Multi-model extraction mapping incidents to international regulatory standards (EU AI Act, NIST AI RMF, ISO 42001) with financial damage guardrails.
- **Event Correlation & Knowledge Graph Deduplication**: Hybrid TF-IDF and LLM semantic deduplication (`scripts/dedup_engine.py`) consolidating multi-source coverage, incident timelines, and directed Knowledge Graph relationships (`edges`).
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
│   ├── additional_sources.json        # Direct Tech/AI, Security, Regulatory & Vendor Status RSS feeds + EN/DE filters
│   ├── harvest_keywords.json          # Curated multi-lane static harvest subjects, incident terms & ArXiv keywords
│   ├── dynamic_keywords.json          # Adaptive self-evolving trend keywords
│   └── seen_urls_cache.json           # Persistent Stage-2 rejected URL cache for pre-quota filtering
├── scripts/
│   ├── ingest.py                      # 4-stage automated pipeline (Scout, Gatekeeper, Taxonomy, Dedup)
│   ├── additional_sources.py          # Unified SSRF/XXE-hardened RSS/Atom harvester for direct feeds
│   ├── llm_gateway.py                 # Thread-safe LLM rate limiter, per-model cooldowns & circuit breaker
│   ├── dedup_engine.py                # Hybrid TF-IDF & LLM semantic deduplication engine
│   ├── dynamic_keywords.py            # Self-improving trend keyword evolution system
│   ├── clean_and_enrich_incidents.py  # Dataset cleanup & enrichment utility
│   └── migrate_json_to_supabase.py    # Supabase PostgreSQL database synchronizer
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
