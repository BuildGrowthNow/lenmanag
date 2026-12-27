# Phase 18 Implementation Prompt: Outreach Message Completion

## Overview

Phase 17 closed the visual pipeline end-to-end: deep crawl, premium redesign, screenshot QA, auto-improvement, and operator refinement. Phase 18 completes the step that turns those previews into booked meetings: the outreach message workspace. The message backend (drafts, tone presets, CTA variants, channel configs, status transitions, AI generation) and most of the workspace UI already exist, but the workspace is disconnected from the data it needs. The messages page hardcodes `brief: null` and `site: null` for every lead, so leads without drafts show a false "No brief found" state, the "Generate all 3 with AI" action is unreachable from the UI, and the preview link never renders. Tone presets, CTA variants, and channel constraints are duplicated as static frontend strings instead of read from the backend, per-channel character limits are never surfaced or enforced, and the message pipeline has zero test coverage.

## Status: ✅ Complete

## Goal

- Make the messages workspace reference the live approved brief, generated site, and platform channel configuration instead of hardcoded values.
- Surface channel-specific delivery constraints (character limits per WhatsApp/LinkedIn/email/generic) in the editor, and enforce them when a draft is marked ready.
- Unlock draft creation for leads that have no drafts yet by loading real brief approval state.
- Add backend test coverage for the full message draft lifecycle.

## Deliverables

- Messages page and workspace load the selected lead's master brief and site variants through the existing APIs (`/leads/{id}/master-brief`, `/sites/variants/{leadId}`) with honest loading, empty, and not-approved states.
- Tone presets and CTA variants in the editor come from `/messages/tone-presets` and `/messages/cta-variants` instead of duplicated frontend constants.
- The editor shows a live character counter for the active delivery channel using `/messages/channels/{channel}/config`, warns when the message exceeds the limit, and blocks "Mark ready" while over.
- `validate_ready_status` on the backend rejects drafts whose subject and body exceed the configured channel character limit.
- Backend tests covering: draft creation gating on approved briefs, AI generation success and fallback paths, editing, ready validation (including channel limits), sent, reset, copy, and preview context.

## Exit criteria

- A lead with an approved brief and no drafts shows the generate actions in the messages workspace (not "No brief found").
- A lead whose brief is missing or unapproved shows the corresponding honest state.
- The workspace header preview link renders when a site variant exists.
- The character counter reflects the active delivery channel's configured limit and "Mark ready" is rejected server-side when exceeded.
- Message pipeline tests pass alongside the rest of the backend suite.

## Implementation tasks

1. Frontend: brief and site context
   - Update `apps/web/src/app/app/messages/page.tsx` summary types so `brief` is `MasterBrief | null` and `site` is `GeneratedSite | null`.
   - In `MessageDraftsWorkspace`, lazily fetch the selected lead's master brief and site variants (first variant mirrors the backend's `sites[0]` choice in `create_draft`), cache per lead, and merge into the selected entry.
   - Distinguish "loading", "no brief", "brief not approved", and "ready to draft" states using the fetch result rather than hardcoded nulls.

2. Frontend: live presets, variants, and channel constraints
   - Add `getTonePresets`, `getCtaVariants`, and `getChannelConfig` to `apps/web/src/lib/api/messages.ts` using the existing backend endpoints, with typed responses.
   - Replace the hardcoded `TONE_PRESETS` and `CTA_VARIANTS` workspace constants with data fetched on mount (the previous constants move into the API layer as `safeRequest` fallbacks only).
   - Fetch the channel config whenever the active draft's `deliveryChannel` changes; render a live character counter (subject + body length vs. configured limit) near the body editor; disable "Mark ready" while over the limit.

3. Backend: channel-aware ready validation
   - In `MessageRepository.validate_ready_status`, add a check that subject + body length fits `get_channel_config(draft.deliveryChannel)["characterLimit"]`, with an error naming the channel and the limit.

4. Backend tests
   - Add `apps/backend/tests/test_message_drafts.py` following the existing repository-level test style: create lead → create brief → approve → create draft (mock LLM) → edit → validate ready (including over-limit rejection) → ready → sent → reset; plus copy, preview context, and the tone/CTA/channel config provider functions.

5. Documentation
   - Update the Phase 6 section of `docs/08-delivery-phases.md` so its checklist and details reflect the completed state.
   - Link this prompt from `docs/README.md`.

## Testing requirements

- Repository tests for the full draft lifecycle as described above.
- Existing quality gates must stay green: `ruff check`, `ruff format`, `pyright`, `pytest` on the backend; `eslint`, `tsc --noEmit`, `next build` on the frontend.

## Approximate timeline

- Backend channel limit validation + tests: 0.5–1 day
- Workspace brief/site wiring and honest states: 0.5–1 day
- Live presets/channel config + counter: 0.5 day
- Quality suite, docs, and delivery phases update: 0.5 day

## Notes and constraints

- Do not change the message API contract; this phase only wires existing endpoints into the UI and tightens ready validation.
- Keep the workspace's per-draft preview-context fetch; brief/site loading complements it, it does not replace it.
- Drafts are only created through the platform's existing endpoints; no new admin surfaces beyond the current workspace.

---

Phase 18 closes the last open core-pipeline phase (Phase 6) so the platform can carry a lead from import to a sent, channel-valid outreach message without leaving the admin.
