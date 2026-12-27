from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.core.leads import lead_repository
from app.core.messages import (
    get_channel_config,
    get_cta_variants,
    get_tone_presets,
    message_repository,
)
from app.schemas.brief import MasterBrief
from app.schemas.lead import LeadUpsertRequest
from app.schemas.message import MessageDraftCreateRequest, MessageDraftPatchRequest


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _approved_brief(lead_id: str) -> MasterBrief:
    now = _now()
    return MasterBrief(
        id=f"brief-{lead_id}",
        leadId=lead_id,
        sourceExtractionId="ex-message-test",
        sourceExtractionVersion=1,
        version=1,
        approvalState="approved",
        businessGoal="Win a redesign engagement",
        primaryAudience="Local business owners",
        conversionAction="Book a design review call",
        valueProposition="Premium redesigns that convert visitors",
        toneAndVoice="friendly",
        visualStyle="modern editorial",
        colorStrategy="brand accents",
        motionLevel="subtle",
        headline="A sharper web presence",
        subheadline="Built around your brand",
        ctaStrategy="Preview first, book second",
        confidenceScore=90,
        aiReasoning="Deterministic test brief",
        extractedContent={"pain_points": ["Outdated website"]},
        createdAt=now,
        updatedAt=now,
        approvedAt=now,
        approvedBy="tester",
    )


def _mock_llm(payload: dict[str, Any]) -> AsyncMock:
    client = AsyncMock()
    client.generate_text = AsyncMock(return_value="{}")
    client.extract_json_from_response = lambda _: payload
    return client


async def _create_test_lead(name: str) -> str:
    action = await lead_repository.create_lead(
        LeadUpsertRequest(
            companyName=name, websiteUrl=f"https://{name.lower()}.example.com"
        ),
        user_id="test-user",
    )
    return action.lead.id


@pytest.mark.asyncio
async def test_create_draft_requires_approved_brief():
    """Drafts cannot be created without an approved brief."""
    lead_id = await _create_test_lead("Message Gate Co")

    with patch.object(
        lead_repository, "get_master_brief", new=AsyncMock(return_value=None)
    ):
        draft = await message_repository.create_draft(
            lead_id, MessageDraftCreateRequest(channel="email"), user_id="test-user"
        )
    assert draft is None

    unapproved = _approved_brief(lead_id)
    unapproved.approvalState = "draft"
    with patch.object(
        lead_repository, "get_master_brief", new=AsyncMock(return_value=unapproved)
    ):
        draft = await message_repository.create_draft(
            lead_id, MessageDraftCreateRequest(channel="email"), user_id="test-user"
        )
    assert draft is None


@pytest.mark.asyncio
async def test_message_draft_lifecycle():
    """Create → edit → ready → sent → reset covers the full status transitions."""
    lead_id = await _create_test_lead("Message Life Co")
    brief = _approved_brief(lead_id)
    llm_payload = {
        "subject": "A sharper preview for you",
        "body": "I built a custom landing page preview for your business.",
        "angle": "curiosity preview",
    }

    with (
        patch.object(
            lead_repository, "get_master_brief", new=AsyncMock(return_value=brief)
        ),
        patch(
            "app.core.llm.get_llm_client",
            return_value=_mock_llm(llm_payload),
        ),
    ):
        draft = await message_repository.create_draft(
            lead_id, MessageDraftCreateRequest(channel="email"), user_id="test-user"
        )
        assert draft is not None
        assert draft.channel == "email"
        assert draft.subject == "A sharper preview for you"
        assert draft.body == "I built a custom landing page preview for your business."
        assert draft.angle == "curiosity preview"
        assert draft.status == "draft"
        assert draft.version == 1
        assert draft.previewUrl is not None
        assert draft.compareUrl is not None
        assert draft.ctaPrimaryHref is not None

        updated = await message_repository.update_draft(
            draft.id, MessageDraftPatchRequest(body="Edited body for the send.")
        )
        assert updated is not None
        assert updated.status == "edited"
        assert updated.version == 2
        assert updated.body == "Edited body for the send."

        ready = await message_repository.mark_ready(draft.id)
        assert ready is not None
        assert ready.status == "ready"

        sent = await message_repository.mark_sent(draft.id)
        assert sent is not None
        assert sent.status == "sent"

        with pytest.raises(ValueError):
            await message_repository.mark_sent(draft.id)

        reset = await message_repository.reset_to_draft(draft.id)
        assert reset is not None
        assert reset.status == "draft"


@pytest.mark.asyncio
async def test_ready_validation_enforces_channel_limits():
    """Ready validation rejects messages that exceed the delivery channel limit."""
    lead_id = await _create_test_lead("Message Limit Co")
    brief = _approved_brief(lead_id)
    llm_payload = {
        "subject": "Preview ready",
        "body": "Short body.",
        "angle": "direct",
    }

    with (
        patch.object(
            lead_repository, "get_master_brief", new=AsyncMock(return_value=brief)
        ),
        patch(
            "app.core.llm.get_llm_client",
            return_value=_mock_llm(llm_payload),
        ),
    ):
        draft = await message_repository.create_draft(
            lead_id, MessageDraftCreateRequest(channel="whatsapp"), user_id="test-user"
        )
        assert draft is not None
        assert draft.deliveryChannel == "whatsapp"

        over_limit = await message_repository.update_draft(
            draft.id,
            MessageDraftPatchRequest(
                subject="Hi",
                body="x" * 1200,
                deliveryChannel="whatsapp",
            ),
        )
        assert over_limit is not None

        is_valid, errors = await message_repository.validate_ready_status(draft.id)
        assert not is_valid
        assert any("whatsapp limit of 1000" in error for error in errors)

        with pytest.raises(ValueError):
            await message_repository.mark_ready(draft.id)

        within_limit = await message_repository.update_draft(
            draft.id, MessageDraftPatchRequest(body="Short body.")
        )
        assert within_limit is not None
        is_valid, _ = await message_repository.validate_ready_status(draft.id)
        assert is_valid


@pytest.mark.asyncio
async def test_create_draft_falls_back_when_llm_fails():
    """A failed LLM call still produces a usable fallback draft."""
    lead_id = await _create_test_lead("Message Fallback Co")
    brief = _approved_brief(lead_id)
    failing_llm = AsyncMock()
    failing_llm.generate_text = AsyncMock(side_effect=RuntimeError("quota exceeded"))

    with (
        patch.object(
            lead_repository, "get_master_brief", new=AsyncMock(return_value=brief)
        ),
        patch("app.core.llm.get_llm_client", return_value=failing_llm),
    ):
        draft = await message_repository.create_draft(
            lead_id, MessageDraftCreateRequest(channel="email"), user_id="test-user"
        )
        assert draft is not None
        assert draft.status == "draft"
        assert "Message Fallback Co" in draft.subject
        assert draft.previewUrl is not None
        assert draft.previewUrl in draft.body
        assert draft.angle == brief.conversionAction


@pytest.mark.asyncio
async def test_copy_and_preview_context():
    """Copy and preview-context payloads expose the links operators paste."""
    lead_id = await _create_test_lead("Message Copy Co")
    brief = _approved_brief(lead_id)
    llm_payload = {
        "subject": "Copy subject",
        "body": "Copy body.",
        "angle": "plain",
    }

    with (
        patch.object(
            lead_repository, "get_master_brief", new=AsyncMock(return_value=brief)
        ),
        patch(
            "app.core.llm.get_llm_client",
            return_value=_mock_llm(llm_payload),
        ),
    ):
        draft = await message_repository.create_draft(
            lead_id, MessageDraftCreateRequest(channel="email"), user_id="test-user"
        )
        assert draft is not None

        copy = await message_repository.get_copy(draft.id, channel="whatsapp")
        assert copy is not None
        assert copy.channel == "whatsapp"
        assert copy.subject == "Copy subject"
        assert copy.ctaPrimaryHref is not None
        assert copy.previewUrl is not None

        context = await message_repository.get_preview_context(draft.id)
        assert context is not None
        assert context["draftId"] == draft.id
        assert context["leadId"] == lead_id
        assert context["briefSummary"] == brief.valueProposition
        assert context["ctaPrimaryLabel"] == draft.ctaPrimaryLabel


def test_channel_configs_and_presets():
    """Channel config, tone presets, and CTA variants stay consistent."""
    presets = get_tone_presets()
    assert {"professional", "casual", "urgent", "friendly"} <= {
        preset.id for preset in presets
    }

    variants = get_cta_variants()
    assert {"primary", "secondary", "tertiary"} <= {v.id for v in variants}

    linkedin_config = get_channel_config("linkedin")
    assert linkedin_config["characterLimit"] == 3000
    whatsapp_config = get_channel_config("whatsapp")
    assert whatsapp_config["characterLimit"] == 1000
    email_config = get_channel_config("email")
    assert email_config["characterLimit"] == 10000

    unknown_config = get_channel_config("carrier-pigeon")
    assert unknown_config["characterLimit"] == 5000
    assert unknown_config["description"] == "Generic message format"
