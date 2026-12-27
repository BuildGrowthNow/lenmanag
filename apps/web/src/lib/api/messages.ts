import { request, safeRequest } from "@/lib/api/client";
import type {
  ChannelConfig,
  CtaVariant,
  MessageCopyResponse,
  MessageDraft,
  MessageDraftBulkGeneratePayload,
  MessageDraftCreatePayload,
  MessageDraftListResponse,
  MessageDraftPatchPayload,
  PreviewContextResponse,
  TonePreset,
} from "@/lib/types";

const FALLBACK_TONE_PRESETS: TonePreset[] = [
  { id: "professional", name: "Professional", description: "Formal and business-focused tone", example: "I hope this message finds you well. I would like to discuss…" },
  { id: "casual", name: "Casual", description: "Relaxed and conversational tone", example: "Hey! Just wanted to reach out about…" },
  { id: "urgent", name: "Urgent", description: "Time-sensitive and action-oriented tone", example: "Quick update - time is of the essence for…" },
  { id: "friendly", name: "Friendly", description: "Warm and approachable tone", example: "Hi there! I'm excited to share with you…" },
];

const FALLBACK_CTA_VARIANTS: CtaVariant[] = [
  { id: "primary", name: "Primary CTA", description: "Main call-to-action for the message", label: "Review the preview", position: "bottom" },
  { id: "secondary", name: "Secondary CTA", description: "Alternative call-to-action", label: "See source notes", position: "bottom" },
  { id: "tertiary", name: "Tertiary CTA", description: "Additional call-to-action option", label: "Learn more", position: "inline" },
];

const FALLBACK_CHANNEL_CONFIG: ChannelConfig = {
  characterLimit: 5000,
  formatting: "plain",
  supportsHtml: false,
  supportsLinks: true,
  description: "Generic message format",
};

export async function getTonePresets(): Promise<TonePreset[]> {
  return safeRequest<TonePreset[]>("/api/messages/tone-presets", FALLBACK_TONE_PRESETS);
}

export async function getCtaVariants(): Promise<CtaVariant[]> {
  return safeRequest<CtaVariant[]>("/api/messages/cta-variants", FALLBACK_CTA_VARIANTS);
}

export async function getChannelConfig(channel: string): Promise<ChannelConfig> {
  return safeRequest<ChannelConfig>(
    `/api/messages/channels/${encodeURIComponent(channel)}/config`,
    FALLBACK_CHANNEL_CONFIG
  );
}

export async function listMessageDrafts(leadId: string): Promise<MessageDraftListResponse> {
  return safeRequest<MessageDraftListResponse>(`/api/leads/${leadId}/messages`, { leadId, items: [] });
}

export async function createMessageDraft(leadId: string, payload: MessageDraftCreatePayload = {}): Promise<MessageDraft> {
  return request(`/api/leads/${leadId}/messages`, { method: "POST", body: payload });
}

export async function updateMessageDraft(draftId: string, payload: MessageDraftPatchPayload): Promise<MessageDraft> {
  return request(`/api/messages/${draftId}`, { method: "PATCH", body: payload });
}

export async function markMessageDraftReady(draftId: string): Promise<MessageDraft> {
  return request(`/api/messages/${draftId}/ready`, { method: "POST" });
}

export async function copyMessageDraft(draftId: string, channel?: string): Promise<MessageCopyResponse> {
  const query = channel ? `?channel=${encodeURIComponent(channel)}` : "";
  return request(`/api/messages/${draftId}/copy${query}`);
}


export async function markMessageSent(draftId: string): Promise<MessageDraft> {
  return request(`/api/messages/${draftId}/mark-sent`, { method: "POST" });
}

export async function resetMessageToDraft(draftId: string): Promise<MessageDraft> {
  return request(`/api/messages/${draftId}/reset-to-draft`, { method: "POST" });
}

export async function getPreviewContext(draftId: string): Promise<PreviewContextResponse> {
  return request(`/api/messages/${draftId}/preview-context`);
}

export async function bulkGenerateMessageDrafts(
  leadId: string,
  payload: MessageDraftBulkGeneratePayload = {}
): Promise<MessageDraftListResponse> {
  return request(`/api/leads/${leadId}/messages/generate`, { method: "POST", body: payload });
}
