from __future__ import annotations

import pytest

from app.core.leads import lead_repository
from app.schemas.lead import LeadUpsertRequest


@pytest.mark.asyncio
async def test_duplicate_imports_merge_into_existing_lead_with_count():
    """Re-creating a lead for a known domain merges and records the count."""
    first = await lead_repository.create_lead(
        LeadUpsertRequest(
            companyName="Dup Co", websiteUrl="https://dup-merge.example.com"
        ),
        user_id="test-user",
    )
    assert first.created is True
    assert first.merged is False
    assert first.lead.duplicateMergeCount == 0

    second = await lead_repository.create_lead(
        LeadUpsertRequest(
            companyName="Dup Co Updated",
            websiteUrl="https://www.dup-merge.example.com",
        ),
        user_id="test-user",
    )
    assert second.created is False
    assert second.merged is True
    assert second.lead.id == first.lead.id
    assert second.lead.duplicateMergeCount == 1
    assert second.lead.companyName == "Dup Co"

    third = await lead_repository.create_lead(
        LeadUpsertRequest(
            companyName="Dup Co Again", websiteUrl="https://dup-merge.example.com"
        ),
        user_id="test-user",
    )
    assert third.merged is True
    assert third.lead.id == first.lead.id
    assert third.lead.duplicateMergeCount == 2


@pytest.mark.asyncio
async def test_list_items_expose_duplicate_merge_count():
    """Lead list responses carry the merge count for UI badges."""
    created = await lead_repository.create_lead(
        LeadUpsertRequest(
            companyName="Badge Co", websiteUrl="https://badge-dup.example.com"
        ),
        user_id="test-user",
    )
    await lead_repository.create_lead(
        LeadUpsertRequest(
            companyName="Badge Co", websiteUrl="https://badge-dup.example.com"
        ),
        user_id="test-user",
    )

    listing = await lead_repository.list_leads(q="badge-dup.example.com", limit=10)
    matches = [item for item in listing.items if item.id == created.lead.id]
    assert len(matches) == 1
    assert matches[0].duplicateMergeCount == 1
