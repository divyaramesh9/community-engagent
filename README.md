# NYC Community EngAgent

A conversational assistant that helps users discover civic and community engagement opportunities across New York City’s five boroughs, based on their interests, location, and availability.

## Project Goals

- Make local civic participation easier to discover and plan.
- Personalize event recommendations using user preferences and conversation history.
- Prioritize civic and community engagement over general social events.

## Planned Features

- **Event collection:** Collect and clean publicly available event data, store it in a database, and refresh it daily.
- **User profiles:** Store interests, location, availability, and saved or scheduled events.
- **Personalized retrieval:** Find relevant opportunities based on user preferences and event details.
- **Conversational assistance:** Let users ask questions, refine recommendations, and explore opportunities through dialogue.
- **Event planning:** Help users keep track of selected events and identify scheduling conflicts.
- **Source transparency:** Include original event links so users can verify details and registration requirements.

## Approach

Public event sources → Data cleaning and storage → Personalized retrieval → Conversational recommendations

## Scope

The initial prototype focuses on NYC civic and community engagement opportunities. Source coverage and supported features will expand as development progresses.

## Status

In development as part of the COMS 4995 course project.
Setup, API contracts, refresh instructions and evaluation guidance are in [the Person 1 handoff](person1_handoff_notes.md).

The review bundle includes a dated public event catalog and a standalone Gemini metadata pilot. See the handoff for optional Gemini enrichment during the daily refresh, model setup, and the routing rules for event locations.

## Stage 1 agent demo

A working conversational event-search flow with a minimal inspection UI.
New files: `code/agent.py` (session state, validated interpretation,
preference merge, grounded responses), `code/interpreter.py` (Gemini
interpreter plus an offline rule fallback), `code/server.py` (stdlib web
UI), `code/make_fixture_catalog.py` (synthetic dev catalog), and
`code/test_agent_checks.py` (offline tests).

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python code/download_models.py          # ONNX ranker models
# Until the real catalog snapshot is available:
.venv/bin/python code/make_fixture_catalog.py
.venv/bin/python code/server.py --no-verify        # fixture catalog only
```

Open http://localhost:8000. With the real `data/events.sqlite`, drop
`--no-verify` so live publisher verification stays on. Optional env vars:
`GEMINI_API_KEY` (enables the Gemini interpreter; otherwise a documented
rule-based fallback parses simple phrasing), `GOOGLE_MAPS_API_KEY`
(enables travel/weather checks). Without them the demo still runs —
travel and weather constraints simply report as unverified.

```bash
.venv/bin/python -m unittest discover -s code
.venv/bin/python code/check_integration.py
```
