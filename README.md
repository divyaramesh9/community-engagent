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
