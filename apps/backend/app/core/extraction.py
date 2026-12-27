from __future__ import annotations

import asyncio
import hashlib
import importlib
import logging
import os
import re
import ssl
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup

from app.core import asset_metadata
from app.core.asset_downloader import AssetDownloader
from app.core.config import get_settings
from app.core.generation_policy import stylesheet_color_cues, rendered_brand_cues
from app.core.extraction_storage import compact_extraction_for_storage

USER_AGENT = "LenQuantBot/0.3 (+internal extraction)"
BROWSER_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
FETCH_TIMEOUT = 12

settings = get_settings()
logger = logging.getLogger(__name__)


def _max_pages() -> int:
    return int(get_settings().crawl_max_pages or 6)


def _origin_key(raw_url: str) -> tuple[str, int | None]:
    parsed = urlparse(raw_url)
    hostname = (parsed.hostname or "").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    return hostname, parsed.port


def _same_origin(base_url: str, candidate_url: str) -> bool:
    return bool(candidate_url) and _origin_key(base_url) == _origin_key(candidate_url)


def normalize_site_url(raw_url: str) -> tuple[str, str]:
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("website_url_required")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", cleaned):
        cleaned = f"https://{cleaned}"

    parsed = urlparse(cleaned)
    if not parsed.netloc:
        raise ValueError("website_url_invalid")
    hostname = parsed.hostname.lower() if parsed.hostname else ""
    if not hostname:
        raise ValueError("website_url_invalid")
    if hostname.startswith("www."):
        hostname = hostname[4:]

    normalized = parsed._replace(
        scheme=parsed.scheme.lower() or "https",
        netloc=(parsed.hostname or "").lower()
        + (f":{parsed.port}" if parsed.port else ""),
        path=parsed.path.rstrip("/") or "",
        params="",
        query="",
        fragment="",
    )
    normalized_url = urlunparse(normalized)
    if normalized_url.endswith("/"):
        normalized_url = normalized_url[:-1]
    return normalized_url, hostname


@dataclass
class PageSignals:
    title: str | None = None
    meta_description: str | None = None
    canonical_url: str | None = None
    theme_color: str | None = None
    font_family: str | None = None
    h1: list[str] = field(default_factory=list)
    h2: list[str] = field(default_factory=list)
    h3: list[str] = field(default_factory=list)
    ctas: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)
    logo_candidates: list[str] = field(default_factory=list)
    body_text: list[str] = field(default_factory=list)
    sections: list[dict[str, Any]] = field(default_factory=list)
    assets: list[dict[str, Any]] = field(default_factory=list)
    # Enhanced extraction fields
    font_files: list[dict[str, Any]] = field(default_factory=list)
    testimonials: list[dict[str, Any]] = field(default_factory=list)
    client_logos: list[dict[str, Any]] = field(default_factory=list)
    categorized_images: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _SectionState:
    tag_name: str
    attrs: dict[str, str]
    selector: str | None
    text: list[str] = field(default_factory=list)
    headings: list[str] = field(default_factory=list)
    ctas: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)


class _SignalParser(HTMLParser):
    SECTION_TAGS = {"header", "main", "section", "article", "aside", "footer"}
    TEXT_TAGS = {
        "title",
        "h1",
        "h2",
        "h3",
        "p",
        "li",
        "button",
        "a",
        "strong",
        "em",
        "span",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.signals = PageSignals()
        self._current_tag: str | None = None
        self._text_buffer: list[str] = []
        self._text_target: str | None = None
        self._in_style = False
        self._style_chunks: list[str] = []
        self._section_stack: list[_SectionState] = []
        self._section_index = 0

    def _selector(self, tag: str, attrs: dict[str, str | None]) -> str | None:
        ident = (attrs.get("id") or "").strip()
        classes = (attrs.get("class") or "").strip().split()
        if ident:
            return f"{tag}#{ident}"
        if classes:
            return f"{tag}." + ".".join(classes[:3])
        return tag

    def _asset(self, kind: str, url: str, label: str | None, source: str) -> None:
        value = (url or "").strip()
        if not value or value.startswith("data:"):
            return
        asset = {"kind": kind, "url": value, "label": label, "source": source}
        if asset not in self.signals.assets:
            self.signals.assets.append(asset)
        if self._section_stack:
            self._section_stack[-1].assets.append(value)

    def _section_type(self, state: _SectionState) -> str:
        hint = " ".join(
            filter(
                None,
                [
                    state.tag_name,
                    state.attrs.get("id"),
                    state.attrs.get("class"),
                    " ".join(state.headings[:2]),
                    " ".join(state.ctas[:2]),
                ],
            )
        ).lower()
        if state.tag_name == "header" or any(
            w in hint for w in ["hero", "masthead", "banner"]
        ):
            return "hero" if state.tag_name != "header" or state.headings else "header"
        if state.tag_name == "footer":
            return "footer"
        rules = [
            (
                "services",
                ["service", "offering", "solution", "treatment", "practice area"],
            ),
            (
                "proof",
                [
                    "testimonial",
                    "review",
                    "case",
                    "client",
                    "result",
                    "trusted",
                    "award",
                ],
            ),
            ("about", ["about", "story", "mission", "team", "who we are"]),
            ("process", ["process", "how it works", "method", "approach", "steps"]),
            ("pricing", ["pricing", "plans", "packages", "rates"]),
            ("gallery", ["gallery", "portfolio", "work", "projects", "photos"]),
            ("contact", ["contact", "book", "schedule", "quote", "location"]),
        ]
        for section_type, terms in rules:
            if any(term in hint for term in terms):
                return section_type
        return "unknown"

    def _finish_section(self, state: _SectionState) -> None:
        text = " ".join(dict.fromkeys(t.strip() for t in state.text if t.strip()))
        # Less strict filtering: allow sections with headings even if text is short
        if len(text) < 20 and not state.headings and not state.images:
            return
        notes: list[str] = []
        if not state.headings:
            notes.append("Add a clearer section headline.")
        if not state.ctas and self._section_type(state) in {
            "hero",
            "services",
            "contact",
        }:
            notes.append("Clarify the next action for this section.")
        if len(text) > 900:
            notes.append("Condense dense copy into a sharper premium narrative.")
        confidence = min(
            92,
            38
            + len(state.headings) * 14
            + len(state.ctas) * 10
            + min(len(text), 500) // 20,
        )

        section_type = self._section_type(state)

        # Extract testimonials from proof sections
        if section_type == "proof":
            self._extract_testimonials_from_section(state, text)
            self._extract_client_logos_from_section(state)

        # Categorize images based on section type
        self._categorize_section_images(state, section_type)

        self.signals.sections.append(
            {
                "id": f"section-{self._section_index}",
                "index": self._section_index,
                "type": section_type,
                "tagName": state.tag_name,
                "selector": state.selector,
                "heading": state.headings[0] if state.headings else None,
                "text": text[:1800],
                "ctas": list(dict.fromkeys(state.ctas))[:6],
                "imageUrls": list(dict.fromkeys(state.images))[:10],
                "assetUrls": list(dict.fromkeys(state.assets))[:15],
                "improvementNotes": notes,
                "confidence": confidence,
            }
        )
        self._section_index += 1

    def _extract_testimonials_from_section(
        self, state: _SectionState, section_text: str
    ) -> None:
        """Extract testimonial data from a proof/testimonial section."""
        # Look for quote patterns in section text
        # Common patterns: "quote" - Name, Title at Company
        # Or: blockquote content followed by citation

        # Split text into potential testimonial blocks (by double newlines or long gaps)
        text_blocks = re.split(r"\n{2,}|\s{4,}", section_text)

        for block in text_blocks:
            block = block.strip()
            if len(block) < 30:  # Too short to be a testimonial
                continue

            testimonial: dict[str, Any] = {"confidence": 60}

            # Look for quoted text
            quote_match = re.search(r'["""]([^"""]{30,500})["""]', block, re.DOTALL)
            if quote_match:
                testimonial["quote"] = quote_match.group(1).strip()
                testimonial["confidence"] = 75
            elif len(block) > 50 and block[0].isupper():
                # Might be an unquoted testimonial
                testimonial["quote"] = block[:500]
                testimonial["confidence"] = 55

            if not testimonial.get("quote"):
                continue

            # Look for author attribution patterns
            # Pattern: "- Name" or "— Name" at end
            author_patterns = [
                r"[-—–]\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s*(?:,\s*(.+))?$",
                r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s*,\s*([^,]+?)(?:,\s*(.+?))?$",
            ]
            remaining_text = block[len(testimonial.get("quote", "")) :].strip()

            for pattern in author_patterns:
                author_match = re.search(pattern, remaining_text)
                if author_match:
                    testimonial["authorName"] = author_match.group(1).strip()
                    if author_match.lastindex and author_match.lastindex >= 2:
                        title_or_company = author_match.group(2)
                        if title_or_company:
                            # Determine if it's a title or company
                            if any(
                                kw in title_or_company.lower()
                                for kw in [
                                    "ceo",
                                    "founder",
                                    "director",
                                    "manager",
                                    "owner",
                                ]
                            ):
                                testimonial["authorTitle"] = title_or_company.strip()
                            else:
                                testimonial["authorCompany"] = title_or_company.strip()
                    if author_match.lastindex and author_match.lastindex >= 3:
                        testimonial["authorCompany"] = author_match.group(3).strip()
                    testimonial["confidence"] = min(90, testimonial["confidence"] + 15)
                    break

            # Look for star ratings (★ or "5/5" or "5 stars")
            rating_match = re.search(r"(\d)\s*(?:/\s*5|★|stars?)", block, re.IGNORECASE)
            if rating_match:
                testimonial["rating"] = int(rating_match.group(1))

            # Look for result metrics ("50% increase", "3x growth", "$100k saved")
            metric_match = re.search(
                r"(\d+[%xX]|\$[\d,]+[kKmM]?)\s*(?:increase|growth|saved|more|better|faster)",
                block,
                re.IGNORECASE,
            )
            if metric_match:
                testimonial["resultMetric"] = metric_match.group(0)

            # Associate image from section if it looks like a headshot
            for img in state.images[:3]:
                img_lower = img.lower()
                if any(
                    kw in img_lower
                    for kw in [
                        "headshot",
                        "avatar",
                        "portrait",
                        "team",
                        "person",
                        "author",
                    ]
                ):
                    testimonial["authorPhotoUrl"] = img
                    break

            if testimonial.get("quote"):
                self.signals.testimonials.append(testimonial)

    def _extract_client_logos_from_section(self, state: _SectionState) -> None:
        """Extract client/partner logos from proof sections."""
        hint = " ".join(
            filter(
                None,
                [state.attrs.get("id"), state.attrs.get("class"), *state.headings[:2]],
            )
        ).lower()

        # Check if this is a "trusted by" / "our clients" section
        is_client_section = any(
            kw in hint
            for kw in [
                "client",
                "partner",
                "trusted",
                "logo",
                "customer",
                "work with",
                "featured",
            ]
        )

        if not is_client_section:
            return

        for img_url in state.images:
            img_lower = img_url.lower()
            # Filter out UI icons and generic images
            if any(
                pattern in img_lower
                for pattern in [
                    "/icon",
                    "icon-",
                    "icon_",
                    "/ui/",
                    "/icons/",
                    "material",
                    "fa-",
                    "feather",
                ]
            ):
                continue

            # Likely a client logo if in this section
            self.signals.client_logos.append(
                {
                    "imageUrl": img_url,
                    "altText": None,  # Would need to track alt from img parsing
                    "confidence": 65,
                }
            )

    def _categorize_section_images(
        self, state: _SectionState, section_type: str
    ) -> None:
        """Categorize images based on the section they appear in."""
        category_map = {
            "hero": "hero",
            "header": "hero",
            "about": "team",
            "gallery": "gallery",
            "proof": "testimonial",
            "services": "product",
        }
        default_category = category_map.get(section_type, "unknown")

        for img_url in state.images:
            img_lower = img_url.lower()

            # Determine category based on image URL patterns
            if any(kw in img_lower for kw in ["team", "staff", "employee", "about"]):
                category = "team"
            elif any(kw in img_lower for kw in ["product", "item", "service"]):
                category = "product"
            elif any(
                kw in img_lower for kw in ["office", "building", "facility", "location"]
            ):
                category = "facility"
            elif any(kw in img_lower for kw in ["logo", "client", "partner"]):
                category = "client_logo"
            elif any(kw in img_lower for kw in ["hero", "banner", "header"]):
                category = "hero"
            elif any(
                kw in img_lower
                for kw in ["icon", "ui", "arrow", "check", "decoration", "pattern"]
            ):
                category = "decorative"
            else:
                category = default_category

            self.signals.categorized_images.append(
                {
                    "url": img_url,
                    "category": category,
                    "inSection": section_type,
                    "confidence": 60 if category == default_category else 70,
                }
            )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key.lower(): value for key, value in attrs}
        self._current_tag = tag.lower()

        if self._current_tag in self.SECTION_TAGS:
            self._section_stack.append(
                _SectionState(
                    tag_name=self._current_tag,
                    attrs={k: v or "" for k, v in attr_map.items()},
                    selector=self._selector(self._current_tag, attr_map),
                )
            )

        if self._current_tag in self.TEXT_TAGS:
            self._text_target = self._current_tag
            self._text_buffer = []

        if self._current_tag == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").lower()
            content = attr_map.get("content") or ""
            if (
                name in {"description", "og:description"}
                and content
                and not self.signals.meta_description
            ):
                self.signals.meta_description = content.strip()
            if (
                name in {"theme-color", "msapplication-tilecolor"}
                and content
                and not self.signals.theme_color
            ):
                self.signals.theme_color = content.strip()
            if name in {"og:image", "twitter:image"} and content:
                self.signals.images.append(content.strip())
                self._asset("image", content, name, "meta")

        if self._current_tag == "link":
            rel = (attr_map.get("rel") or "").lower()
            href = attr_map.get("href") or ""
            if rel == "canonical" and href and not self.signals.canonical_url:
                self.signals.canonical_url = href.strip()
            if rel in {"icon", "shortcut icon", "apple-touch-icon"} and href:
                self.signals.images.append(href.strip())
                self._asset("icon", href, rel, "link")
            if "stylesheet" in rel and href:
                self._asset("stylesheet", href, rel, "link")
                # Detect Google Fonts
                if "fonts.googleapis.com" in href.lower():
                    self._extract_google_fonts(href)
                # Detect Adobe Fonts (Typekit)
                if "use.typekit.net" in href.lower():
                    self.signals.font_files.append(
                        {
                            "fontFamily": "Adobe Fonts (Typekit)",
                            "fontUrl": href.strip(),
                            "sourceType": "adobe_fonts",
                            "confidence": 70,
                        }
                    )
            if "font" in rel and href:
                self.signals.font_family = href.strip()
                self._asset("font", href, rel, "link")
            # Direct font file links (preload)
            if rel == "preload" and href:
                href_lower = href.lower()
                if any(
                    ext in href_lower for ext in [".woff2", ".woff", ".ttf", ".otf"]
                ):
                    self.signals.font_files.append(
                        {
                            "fontFamily": "Preloaded Font",
                            "fontUrl": href.strip(),
                            "sourceType": "link_tag",
                            "confidence": 80,
                        }
                    )
                    self._asset("font", href, "preload", "link")

        if self._current_tag == "script":
            src = attr_map.get("src") or ""
            if src:
                self._asset("script", src, None, "script")

        if self._current_tag in {"img", "source", "video"}:
            src = (
                attr_map.get("src")
                or attr_map.get("srcset")
                or attr_map.get("poster")
                or ""
            )
            if src and "," in src:
                src = src.split(",", 1)[0].strip().split(" ", 1)[0]
            alt = attr_map.get("alt") or ""
            title = attr_map.get("title") or ""
            class_attr = attr_map.get("class") or ""
            id_attr = attr_map.get("id") or ""
            candidate = src.strip() or alt.strip() or title.strip()
            if candidate:
                self.signals.images.append(candidate)
                if self._section_stack:
                    self._section_stack[-1].images.append(candidate)
            kind = "video" if self._current_tag == "video" else "image"
            self._asset(kind, src, alt or title or None, self._current_tag)

            # Enhanced logo detection with multiple strategies
            hint = f"{alt} {title} {src} {class_attr} {id_attr}".lower()

            # Filter out Material Design icons and generic UI icons
            material_design_patterns = [
                "material-icons",
                "material_icon",
                "mui-icon",
                "/settings.svg",
                "/settings_",
                "/humidity",
                "/temperature",
                "/menu.svg",
                "/menu_",
                "/close.svg",
                "/search.svg",
                "/arrow",
                "/chevron",
                "/check",
                "/cross",
                "/plus",
                "/minus",
                "/info",
                "/warning",
                "/error",
                "/success",
                "icon-font",
                "font-awesome",
                "fa-",
                "feather-",
            ]

            # Skip if this looks like a generic icon
            if any(
                pattern in hint or pattern in src.lower()
                for pattern in material_design_patterns
            ):
                pass  # Skip this image, not a logo
            # Strategy 1: Direct "logo" keyword in multiple attributes
            elif "logo" in hint:
                self.signals.logo_candidates.append(candidate or src.strip())
            # Strategy 2: Common logo file naming patterns
            elif any(
                pattern in src.lower()
                for pattern in [
                    "/logo.",
                    "-logo.",
                    "_logo.",
                    "logo-",
                    "logo_",
                    "/brand.",
                    "-brand.",
                    "_brand.",
                    "/favicon.",
                    "/apple-touch-icon",
                ]
            ):
                self.signals.logo_candidates.append(candidate or src.strip())
            # Strategy 3: CDN logo patterns (common for company logos)
            elif any(
                cdn_pattern in src.lower()
                for cdn_pattern in [
                    "cdn.sanity.io",
                    "cloudfront.net",
                    "s3.amazonaws.com",
                    "imgix.net",
                    "cloudinary.com",
                ]
            ) and any(logo_hint in hint for logo_hint in ["logo", "brand", "company"]):
                self.signals.logo_candidates.append(candidate or src.strip())
            # Strategy 4: SVG files in header (often logos) but NOT generic icon names
            elif (
                ".svg" in src.lower()
                and self._section_stack
                and self._section_stack[-1].tag_name == "header"
                and not any(
                    generic in src.lower()
                    for generic in [
                        "/icon",
                        "_icon",
                        "icon-",
                        "icon_",
                        "/ui/",
                        "/icons/",
                        "/assets/icons",
                    ]
                )
            ):
                self.signals.logo_candidates.append(candidate or src.strip())

        if self._current_tag in {"a", "button"}:
            href = attr_map.get("href") or ""
            self.signals.links.append((href.strip(), ""))
            class_text = " ".join(
                filter(None, [attr_map.get("class"), attr_map.get("id")])
            ).lower()
            if "cta" in class_text or "btn" in class_text or "button" in class_text:
                self._text_target = "cta"
                self._text_buffer = []

        if self._current_tag == "style":
            self._in_style = True
            self._style_chunks = []

    def _extract_google_fonts(self, url: str) -> None:
        """Extract font families from Google Fonts URL."""
        try:
            parsed = urlparse(url)
            query = parsed.query

            # CSS2 API format
            if "css2" in parsed.path:
                family_matches = re.findall(r"family=([^&]+)", query)
                for family in family_matches:
                    font_name = family.split(":")[0].replace("+", " ")
                    weights = re.findall(r"wght@([\d;]+)", family)
                    self.signals.font_files.append(
                        {
                            "fontFamily": font_name,
                            "fontUrl": url,
                            "fontWeight": weights[0] if weights else "400",
                            "sourceType": "google_fonts",
                            "confidence": 85,
                        }
                    )
            else:
                # CSS1 API format
                family_param = re.search(r"family=([^&]+)", query)
                if family_param:
                    families = family_param.group(1).split("|")
                    for family in families:
                        font_name = family.split(":")[0].replace("+", " ")
                        weights = family.split(":")[1] if ":" in family else "400"
                        self.signals.font_files.append(
                            {
                                "fontFamily": font_name,
                                "fontUrl": url,
                                "fontWeight": weights,
                                "sourceType": "google_fonts",
                                "confidence": 85,
                            }
                        )
        except Exception:
            pass

    def handle_data(self, data: str) -> None:
        text = re.sub(r"\s+", " ", data.strip())
        if not text:
            return
        if self._text_target:
            self._text_buffer.append(text)
        # Capture ALL visible text content (not just specific containers)
        # This ensures we get text from divs, paragraphs, spans, etc.
        if self._current_tag not in {"script", "style", "noscript", "head"}:
            self.signals.body_text.append(text)
        if self._section_stack and self._current_tag not in {
            "script",
            "style",
            "noscript",
        }:
            self._section_stack[-1].text.append(text)
        if self._in_style:
            self._style_chunks.append(text)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._text_target == tag or self._text_target == "cta":
            text = " ".join(self._text_buffer).strip()
            if tag == "title" and text and not self.signals.title:
                self.signals.title = text
            elif tag == "h1" and text:
                self.signals.h1.append(text)
                if self._section_stack:
                    self._section_stack[-1].headings.append(text)
            elif tag in {"h2", "h3"} and text:
                if tag == "h2":
                    self.signals.h2.append(text)
                if self._section_stack:
                    self._section_stack[-1].headings.append(text)
            elif tag in {"a", "button"} and text:
                if self.signals.links:
                    href, _ = self.signals.links[-1]
                    self.signals.links[-1] = (href, text)
                if self._text_target == "cta" or _looks_like_cta(text):
                    self.signals.ctas.append(text)
                    if self._section_stack:
                        self._section_stack[-1].ctas.append(text)
            elif text:
                self.signals.body_text.append(text)
            self._text_target = None
            self._text_buffer = []

        if tag == "style" and self._in_style:
            style_text = " ".join(self._style_chunks)
            if not self.signals.font_family:
                font_match = re.search(
                    r"font-family\s*:\s*([^;]+)", style_text, re.IGNORECASE
                )
                if font_match:
                    self.signals.font_family = font_match.group(1).strip().strip("\"'")
            # Extract @font-face declarations with actual font file URLs
            self._extract_font_faces(style_text)
            self._in_style = False
            self._style_chunks = []

        if tag in self.SECTION_TAGS and self._section_stack:
            state = self._section_stack.pop()
            if state.tag_name == tag:
                self._finish_section(state)
            elif self._section_stack:
                self._section_stack.append(state)

    def _extract_font_faces(self, css_text: str) -> None:
        """Extract @font-face declarations from CSS."""
        font_face_pattern = re.compile(
            r"@font-face\s*\{([^}]+)\}", re.IGNORECASE | re.DOTALL
        )
        for match in font_face_pattern.finditer(css_text):
            block = match.group(1)
            font_data: dict[str, Any] = {"sourceType": "css"}

            # Extract font-family
            family_match = re.search(
                r"font-family\s*:\s*['\"]?([^;'\"]+)['\"]?", block, re.IGNORECASE
            )
            if family_match:
                font_data["fontFamily"] = family_match.group(1).strip()

            # Extract font-weight
            weight_match = re.search(
                r"font-weight\s*:\s*(\d+|normal|bold)", block, re.IGNORECASE
            )
            if weight_match:
                font_data["fontWeight"] = weight_match.group(1)

            # Extract font-style
            style_match = re.search(
                r"font-style\s*:\s*(normal|italic|oblique)", block, re.IGNORECASE
            )
            if style_match:
                font_data["fontStyle"] = style_match.group(1)

            # Extract font URL from src (prioritize woff2, then woff, then ttf)
            src_match = re.search(r"src\s*:\s*([^;]+)", block, re.IGNORECASE)
            if src_match:
                src_value = src_match.group(1)
                # Find URL patterns
                url_patterns = re.findall(
                    r"url\(['\"]?([^)'\"]+)['\"]?\)", src_value, re.IGNORECASE
                )
                # Prioritize by format
                best_url = None
                for url in url_patterns:
                    if ".woff2" in url.lower():
                        best_url = url
                        break
                    elif ".woff" in url.lower() and not best_url:
                        best_url = url
                    elif (
                        ".ttf" in url.lower() or ".otf" in url.lower()
                    ) and not best_url:
                        best_url = url
                if best_url:
                    font_data["fontUrl"] = best_url

            if font_data.get("fontFamily"):
                font_data["confidence"] = 75 if font_data.get("fontUrl") else 50
                self.signals.font_files.append(font_data)

    def close(self) -> None:
        super().close()
        while self._section_stack:
            self._finish_section(self._section_stack.pop())


def _looks_like_cta(text: str) -> bool:
    lowered = text.lower()
    return any(
        keyword in lowered
        for keyword in [
            "contact",
            "get started",
            "book",
            "demo",
            "quote",
            "learn more",
            "consult",
            "talk",
            "call",
            "schedule",
            "get free",
            "request",
            "try",
            "sign up",
            "register",
            "download",
            "subscribe",
            "join",
            "buy",
            "order",
            "shop",
            "view",
            "explore",
            "discover",
            "estimate",
            "consultation",
            "appointment",
            "start",
            "begin",
            "apply",
            "enroll",
            "reserve",
            "claim",
        ]
    )


def _fetch_url(url: str) -> tuple[str, str, dict[str, str]]:
    request = Request(
        url,
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    context = ssl.create_default_context()
    with urlopen(request, timeout=FETCH_TIMEOUT, context=context) as response:
        body = response.read().decode("utf-8", errors="replace")
        final_url = response.geturl()
        headers = {key.lower(): value for key, value in response.headers.items()}
        return body, final_url, headers


def _playwright_fetch(url: str) -> dict[str, Any] | None:
    """Fetch a page using Playwright to get JS-rendered content.
    Returns None if Playwright is unavailable so caller can fall back."""
    if not get_settings().extraction_enable_visual_capture:
        return None
    try:
        sync_playwright = importlib.import_module("playwright.sync_api").sync_playwright
    except Exception:
        return None

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            )
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                user_agent=BROWSER_USER_AGENT,
                locale="en-US",
                timezone_id="America/New_York",
            )
            # Chromium sets transport and fetch metadata per resource. Forcing
            # document navigation headers onto CSS/font requests prevented those
            # requests from loading, leaving source styles unavailable.
            context.set_extra_http_headers({"Accept-Language": "en-US,en;q=0.9"})
            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=20000)
            if urlparse(url).path in {"", "/"}:
                # Theme CSS and web fonts can arrive after DOMContentLoaded.
                # Bound the wait so analytics cannot stall brand extraction.
                try:
                    page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    logger.debug(
                        "Homepage remained busy while waiting for theme styles: %s", url
                    )
                page.evaluate("""async () => {
                    if (document.fonts) await Promise.race([
                        document.fonts.ready,
                        new Promise(resolve => setTimeout(resolve, 3000))
                    ]);
                }""")
                page.wait_for_timeout(1500)

            # Handle Cloudflare/bot challenge pages: wait for challenge to complete
            # Cloudflare usually redirects within 5-10 seconds if the challenge passes
            initial_status = response.status if response else 0
            if initial_status == 403 or "just a moment" in (page.title() or "").lower():
                try:
                    # Wait for URL change (challenge redirect) or timeout
                    page.wait_for_url(
                        lambda url_str: "__cf_chl" not in url_str, timeout=10000
                    )
                    time.sleep(1)  # Brief settle time after redirect
                except Exception:
                    # Challenge didn't pass or timed out - proceed with what we have
                    logger.warning(f"Cloudflare challenge may have failed for {url}")

            final_url = page.url
            # If we're still on a challenge page after waiting, return 403
            # Otherwise assume the page loaded successfully
            title_lower = (page.title() or "").lower()
            if "just a moment" in title_lower or "__cf_chl" in final_url:
                status = 403
            else:
                status = 200 if initial_status == 403 else initial_status

            rendered_html = page.content()

            page_data = page.evaluate(r"""
            () => {
                const getStyle = (el, prop) => window.getComputedStyle(el)[prop];
                const sections = Array.from(document.querySelectorAll('header, main > section, section, article, footer'));

                // Enhanced logo detection - find all potential logo images with filtering
                const logoImages = [];
                const headerEl = document.querySelector('header, nav, .header, .navbar');

                // Filter patterns for Material Design icons and generic UI icons
                const materialDesignPatterns = [
                    'material-icons', 'material_icon', 'mui-icon',
                    '/settings.svg', '/settings_', '/humidity', '/temperature',
                    '/menu.svg', '/menu_', '/close.svg', '/search.svg',
                    '/arrow', '/chevron', '/check', '/cross', '/plus', '/minus',
                    '/info', '/warning', '/error', '/success',
                    'icon-font', 'font-awesome', 'fa-', 'feather-'
                ];

                const isGenericIcon = (src, hint) => {
                    return /\b(?:facebook|instagram|twitter|linkedin|youtube|pinterest|tiktok)\b/i.test(hint) || materialDesignPatterns.some(pattern =>
                        src.toLowerCase().includes(pattern) || hint.includes(pattern)
                    );
                };

                // Strategy 1: Images in header/nav with logo-related attributes
                if (headerEl) {
                    const headerImages = Array.from(headerEl.querySelectorAll('img'));
                    headerImages.forEach(img => {
                        const src = img.src || '';
                        const alt = (img.alt || '').toLowerCase();
                        const className = (img.className || '').toLowerCase();
                        const id = (img.id || '').toLowerCase();
                        const hint = `${alt} ${className} ${id} ${src}`.toLowerCase();

                        // Skip generic icons
                        if (isGenericIcon(src, hint)) {
                            return;
                        }

                        let score = 40;
                        const reasons = [];

                        if (/logo/i.test(hint)) {
                            score += 40;
                            reasons.push('contains "logo" keyword');
                        }
                        if (/brand/i.test(hint)) {
                            score += 30;
                            reasons.push('brand asset');
                        }
                        // CDN logo patterns (high confidence for company logos)
                        if (/(cdn\.sanity\.io|cloudfront\.net|s3\.amazonaws|imgix\.net|cloudinary\.com)/i.test(src)) {
                            score += 25;
                            reasons.push('from logo CDN');
                        }
                        if (/[.]svg/i.test(src) && !/(\/icon|_icon|icon-|icon_|\/ui\/|\/icons\/|\/assets\/icons)/i.test(src)) {
                            score += 20;
                            reasons.push('SVG format (non-icon path)');
                        }
                        if (headerEl.contains(img) && headerImages.indexOf(img) === 0) {
                            score += 15;
                            reasons.push('first image in header');
                        }

                        if (score >= 50) {
                            logoImages.push({
                                src: img.src,
                                alt: img.alt || '',
                                score: score,
                                reason: reasons.join(', '),
                                width: img.width,
                                height: img.height
                            });
                        }
                    });
                }

                // Strategy 2: All images with logo/brand in attributes (anywhere on page)
                Array.from(document.querySelectorAll('img')).forEach(img => {
                    const src = img.src || '';
                    const alt = (img.alt || '').toLowerCase();
                    const className = (img.className || '').toLowerCase();
                    const id = (img.id || '').toLowerCase();
                    const hint = `${alt} ${className} ${id} ${src}`.toLowerCase();

                    // Skip generic icons
                    if (isGenericIcon(src, hint)) {
                        return;
                    }

                    if ((/logo/i.test(alt) || /logo/i.test(className) || /logo/i.test(id) || /[/]logo[._-]/i.test(src)) &&
                        !logoImages.some(l => l.src === img.src)) {
                        logoImages.push({
                            src: img.src,
                            alt: img.alt || '',
                            score: 70,
                            reason: 'direct logo reference in attributes',
                            width: img.width,
                            height: img.height
                        });
                    }
                });

                // Strategy 3: SVG elements (often used for logos) but not generic icons
                const svgElements = Array.from(document.querySelectorAll('svg'));
                if (headerEl && svgElements.length > 0) {
                    const headerSvgs = svgElements.filter(svg => {
                        const svgClass = (svg.className?.baseVal || '').toLowerCase();
                        const svgId = (svg.id || '').toLowerCase();
                        const hint = `${svgClass} ${svgId}`;
                        return headerEl.contains(svg) && !isGenericIcon('', hint);
                    });
                    headerSvgs.slice(0, 2).forEach(svg => {
                        logoImages.push({
                            src: 'inline-svg',
                            alt: 'Inline SVG logo',
                            score: 75,
                            reason: 'SVG in header (likely logo)',
                            width: svg.getBoundingClientRect().width,
                            height: svg.getBoundingClientRect().height
                        });
                    });
                }

                return {
                    meta: Array.from(document.querySelectorAll('meta')).reduce((acc, meta) => {
                        const name = meta.getAttribute('name') || meta.getAttribute('property');
                        if (name) acc[name] = meta.getAttribute('content');
                        return acc;
                    }, {}),
                    cleanedText: document.body ? document.body.innerText : "",
                    fonts: Array.from(new Set(Array.from(document.querySelectorAll('*')).slice(0, 500).map(el => getStyle(el, 'fontFamily')))),
                    colors: Array.from(new Set(
                        Array.from(document.querySelectorAll('*')).slice(0, 500).map(el => getStyle(el, 'backgroundColor'))
                        .concat(Array.from(document.querySelectorAll('*')).slice(0, 500).map(el => getStyle(el, 'color')))
                    )),
                    headings: Array.from(document.querySelectorAll('h1, h2, h3, h4')).map(el => el.innerText),
                    links: Array.from(document.querySelectorAll('a[href]')).map(el => ({href: el.href, text: el.innerText.trim()})).filter(l => l.href),
                    images: Array.from(document.querySelectorAll('img[src]')).map(el => ({src: el.src, alt: el.alt || ''})),
                    testimonials: Array.from(document.querySelectorAll('[itemprop="reviewBody"], .ti-review-content, .wp-google-text, .review-text, .testimonial-text, .et_pb_testimonial_content')).map(el => {
                        const card = el.closest('.ti-review-item, .review, .testimonial, [itemtype*="Review"], .testimonial-card, .et_pb_testimonial');
                        const author = card?.querySelector('.ti-name, .review-author, .testimonial-author, [itemprop="author"], .et_pb_testimonial_author');
                        return {quote:el.innerText.trim(), authorName:author?.innerText.trim() || null, confidence:95};
                    }).filter(record => record.quote.length >= 30),
                    logoImages: logoImages.sort((a, b) => b.score - a.score),
                    brandVariables: [document.body, document.documentElement].filter(Boolean).flatMap(el =>
                        ['--brand-primary', '--brand-color', '--primary-color', '--color-primary', '--primary']
                            .map(name => window.getComputedStyle(el).getPropertyValue(name).trim()).filter(Boolean)
                    ),
                    actionColors: Array.from(document.querySelectorAll('a, button')).filter(el => {
                        const rect = el.getBoundingClientRect();
                        const href = el.getAttribute('href') || '';
                        if (el.closest('[class*="social"], [class*="cookie"], [class*="consent"]') ||
                            /facebook\.com|instagram\.com|twitter\.com|x\.com|youtube\.com|youtu\.be|pinterest\./i.test(href)) return false;
                        return rect.width > 0 && rect.height > 0 && window.getComputedStyle(el).visibility !== 'hidden' &&
                            (/^(?:tel|mailto):/i.test(href) ||
                             /\b(?:estimate|quote|call|book|schedule|request|contact|services|orçamento|contacto|contato|ligue)\b|get started|learn more/i.test(el.innerText));
                    }).slice(0, 50).map(el => getStyle(el, 'backgroundColor')),
                    headingColors: Array.from(document.querySelectorAll('h1, h2, h3')).filter(el => {
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0 && window.getComputedStyle(el).visibility !== 'hidden';
                    }).slice(0, 30).map(el => getStyle(el, 'color')),
                    sectionsData: sections.map((sec, idx) => ({
                        index: idx,
                        tagName: sec.tagName.toLowerCase(),
                        id: sec.id || '',
                        className: sec.className || '',
                        html: sec.outerHTML.slice(0, 8000),
                        text: sec.innerText.slice(0, 2000),
                        headings: Array.from(sec.querySelectorAll('h1,h2,h3,h4')).map(h => h.innerText),
                        ctas: Array.from(sec.querySelectorAll('a, button')).filter(el =>
                            /contact|get started|book|demo|quote|learn more|consult|schedule|call|talk|sign up|try|free/i.test(el.innerText)
                        ).map(el => el.innerText.trim()),
                        images: Array.from(sec.querySelectorAll('img[src]')).map(el => el.src),
                        computedStyles: {
                            backgroundColor: getStyle(sec, 'backgroundColor'),
                            color: getStyle(sec, 'color'),
                            fontFamily: getStyle(sec, 'fontFamily'),
                            padding: getStyle(sec, 'padding'),
                        }
                    }))
                };
            }
            """)

            page.close()
            context.close()
            browser.close()

            if status >= 400:
                return {
                    "ok": False,
                    "body": rendered_html,
                    "finalUrl": final_url,
                    "headers": {},
                    "error": f"http_{status}",
                    "pageData": page_data,
                    "renderedByPlaywright": True,
                }

            return {
                "ok": True,
                "body": rendered_html,
                "finalUrl": final_url,
                "headers": {},
                "error": None,
                "pageData": page_data,
                "renderedByPlaywright": True,
            }
    except Exception as exc:
        logger.warning("Playwright fetch failed for %s: %s", url, exc)
        return None


def _safe_fetch(url: str) -> dict[str, Any]:
    # Try Playwright first to get JS-rendered content
    pw_result = _playwright_fetch(url)
    if pw_result is not None and pw_result.get("ok"):
        return pw_result

    # Fallback to urllib for raw HTML
    try:
        body, final_url, headers = _fetch_url(url)
        return {
            "ok": True,
            "body": body,
            "finalUrl": final_url,
            "headers": headers,
            "error": None,
            "renderedByPlaywright": False,
        }
    except HTTPError as exc:
        return {
            "ok": False,
            "body": None,
            "finalUrl": url,
            "headers": {},
            "error": f"http_{exc.code}",
            "renderedByPlaywright": False,
        }
    except URLError as exc:
        return {
            "ok": False,
            "body": None,
            "finalUrl": url,
            "headers": {},
            "error": f"url_{getattr(exc, 'reason', 'fetch_failed')}",
            "renderedByPlaywright": False,
        }
    except Exception as exc:  # pragma: no cover - network edge cases
        return {
            "ok": False,
            "body": None,
            "finalUrl": url,
            "headers": {},
            "error": str(exc),
            "renderedByPlaywright": False,
        }


def _parse_html(body: str) -> PageSignals:
    parser = _SignalParser()
    parser.feed(body)
    parser.close()
    if "et_pb_testimonial_content" in body:
        document = BeautifulSoup(body, "html.parser")
        for card in document.select(".et_pb_testimonial"):
            content = card.select_one(".et_pb_testimonial_content")
            author = card.select_one(".et_pb_testimonial_author")
            quote = content.get_text(" ", strip=True) if content else ""
            if len(quote) >= 30:
                parser.signals.testimonials.append(
                    {
                        "quote": quote,
                        "authorName": author.get_text(" ", strip=True)
                        if author
                        else None,
                        "confidence": 95,
                    }
                )
    return parser.signals


def _parse_sitemap_urls(body: str) -> list[str]:
    urls: list[str] = []
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return urls

    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1].lower()
        if tag == "loc" and element.text:
            urls.append(element.text.strip())
    return urls


def _absolute_url(page_url: str, value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned or cleaned.startswith("data:"):
        return cleaned
    return urljoin(page_url, cleaned)


def _normalize_assets(
    page_url: str, assets: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for asset in assets:
        url = _absolute_url(page_url, str(asset.get("url") or ""))
        if not url or url.startswith("data:"):
            continue
        kind = str(asset.get("kind") or "unknown")
        key = (kind, url)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "kind": kind,
                "url": url,
                "label": asset.get("label"),
                "source": asset.get("source"),
            }
        )
    return normalized


def _normalize_sections(
    page_url: str, sections: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    max_sections = int(get_settings().extraction_max_sections_per_page or 14)
    normalized: list[dict[str, Any]] = []
    for index, section in enumerate(sections[:max_sections]):
        images = [
            _absolute_url(page_url, value) for value in section.get("imageUrls", [])
        ]
        assets = [
            _absolute_url(page_url, value) for value in section.get("assetUrls", [])
        ]
        normalized.append(
            {
                **section,
                "id": f"section-{index}",
                "index": index,
                "imageUrls": list(dict.fromkeys(filter(None, images))),
                "assetUrls": list(dict.fromkeys(filter(None, assets))),
            }
        )
    return normalized


def _raw_html_payload(body: str) -> dict[str, Any]:
    encoded = body.encode("utf-8", errors="ignore")
    limit = int(get_settings().extraction_raw_html_max_chars or 0)
    should_store = bool(get_settings().extraction_store_raw_html)
    stored = body if should_store else None
    truncated = False
    if stored is not None and limit > 0 and len(stored) > limit:
        stored = stored[:limit]
        truncated = True
    return {
        "rawHtml": stored,
        "rawHtmlHash": hashlib.sha256(encoded).hexdigest(),
        "rawHtmlBytes": len(encoded),
        "rawHtmlTruncated": truncated,
    }


def _page_priority(url: str, source: str, depth: int) -> tuple[int, int, str]:
    parsed = urlparse(url)
    path = parsed.path.lower().strip("/")
    if source == "homepage" or not path:
        return (0, depth, url)
    positive = [
        ("about", 10),
        ("service", 11),
        ("solution", 12),
        ("product", 13),
        ("pricing", 14),
        ("case", 15),
        ("work", 16),
        ("portfolio", 17),
        ("testimonial", 18),
        ("review", 19),
        ("contact", 20),
        ("book", 21),
        ("location", 22),
        ("industry", 23),
    ]
    negative = [
        "privacy",
        "terms",
        "cookie",
        "login",
        "wp-json",
        "tag",
        "author",
        "feed",
    ]
    if any(term in path for term in negative):
        return (90, depth, url)
    for term, score in positive:
        if term in path:
            return (score, depth, url)
    if source == "internal_link":
        return (45, depth, url)
    return (55, depth, url)


def _extract_page_summary(
    url: str, body: str, source: str, depth: int
) -> dict[str, Any]:
    signals = _parse_html(body)
    title = signals.title
    description = signals.meta_description
    primary_heading = signals.h1[0] if signals.h1 else None
    cta_text = signals.ctas[0] if signals.ctas else None

    summary_parts: list[str] = []
    citations: list[dict[str, Any]] = []

    if title:
        summary_parts.append(f"Title: {title}")
        citations.append(
            {
                "pageUrl": url,
                "evidenceType": "title",
                "label": "Page title",
                "excerpt": title,
                "confidence": 86,
            }
        )
    if description:
        summary_parts.append(f"Description: {description}")
        citations.append(
            {
                "pageUrl": url,
                "evidenceType": "meta",
                "label": "Meta description",
                "excerpt": description,
                "confidence": 80,
            }
        )
    if primary_heading:
        summary_parts.append(f"H1: {primary_heading}")
        citations.append(
            {
                "pageUrl": url,
                "evidenceType": "heading",
                "label": "Primary heading",
                "excerpt": primary_heading,
                "confidence": 76,
            }
        )
    if cta_text:
        citations.append(
            {
                "pageUrl": url,
                "evidenceType": "cta",
                "label": "CTA text",
                "excerpt": cta_text,
                "confidence": 78,
            }
        )

    sections = _normalize_sections(url, signals.sections)
    assets = _normalize_assets(url, signals.assets)
    if sections:
        citations.extend(
            {
                "pageUrl": url,
                "evidenceType": "section",
                "label": section.get("heading") or f"Section {section['index'] + 1}",
                "excerpt": section.get("text", "")[:220],
                "confidence": int(section.get("confidence", 55)),
            }
            for section in sections[:5]
            if section.get("text") or section.get("heading")
        )

    richness = sum(
        1 for value in [title, description, signals.h1[:1], cta_text, sections] if value
    )
    confidence = min(95, 35 + richness * 15 + min(len(citations), 3) * 4)
    errors: list[str] = []
    if not title:
        errors.append("title_missing")
    if not description and not signals.h1:
        errors.append("summary_sparse")

    return {
        "url": url,
        "source": source,
        "status": "crawled",
        "title": title,
        "summary": " | ".join(summary_parts) if summary_parts else None,
        "depth": depth,
        "ctaCount": len(signals.ctas),
        "confidence": confidence,
        "citations": citations,
        "errors": errors,
        "sections": sections,
        "assets": assets,
        **_raw_html_payload(body),
        "signals": signals,
    }


def _extract_brand_asset_cues(
    page_url: str, signals: PageSignals
) -> list[dict[str, Any]]:
    """Extract brand assets with enhanced logo detection and scoring."""
    cues: list[dict[str, Any]] = []

    if signals.logo_candidates:
        # Score logo candidates to pick the most likely actual logo
        scored_logos: list[tuple[str, int, str]] = []

        for candidate in signals.logo_candidates[:10]:  # Limit to top 10 candidates
            if (
                candidate.startswith("data:")
                or candidate == "inline-svg"
                or re.search(
                    r"cookie|gdpr|poweredbt|termly|juicer|trustindex|recaptcha|cloudflare|"
                    r"linguist-flags|/assets/flags/|/wp-content/themes/bridge/img/logo(?:_|\.)|"
                    r"xpel[-_]authorised[-_]installer|specsavers[-_]logo|fensalogo|hpc[_-]reg[-_]logo|"
                    r"livro[_-]reclamacoes[_-]logo",
                    candidate,
                    re.I,
                )
            ):
                continue
            candidate = urljoin(page_url, candidate)
            if urlparse(candidate).scheme not in {"http", "https"}:
                continue
            score = 50  # Base score
            note_parts = []

            candidate_lower = candidate.lower()

            # Uploaded business artwork is stronger evidence than a theme's
            # bundled example logo, even when both have a generic filename.
            if "/wp-content/uploads/" in candidate_lower:
                score += 15
                note_parts.append("uploaded business artwork")
            elif "/wp-content/themes/" in candidate_lower:
                score -= 15
                note_parts.append("theme asset; prefer uploaded business artwork")

            # High-confidence patterns (direct logo naming)
            if (
                "/logo." in candidate_lower
                or "-logo." in candidate_lower
                or "_logo." in candidate_lower
            ):
                score += 35
                note_parts.append("filename contains 'logo'")
            elif "logo-" in candidate_lower or "logo_" in candidate_lower:
                score += 30
                note_parts.append("filename starts with 'logo'")

            # Brand-related patterns
            if "/brand." in candidate_lower or "-brand." in candidate_lower:
                score += 25
                note_parts.append("brand asset")

            # Format preferences (SVG is highest quality for logos)
            if ".svg" in candidate_lower:
                score += 20
                note_parts.append("vector format (SVG)")
            elif ".png" in candidate_lower:
                score += 10
                note_parts.append("PNG format")

            # Avoid testimonial/client logos (lower score for these)
            if any(
                term in candidate_lower
                for term in ["testimonial", "client", "partner", "customer"]
            ):
                score -= 40
                note_parts.append("possibly client/partner logo")

            # Favicon paths (moderate confidence)
            if "favicon" in candidate_lower or "apple-touch-icon" in candidate_lower:
                score += 15
                note_parts.append("icon asset")

            # Prefer shorter paths (usually in header/root)
            path_depth = candidate.count("/")
            if path_depth <= 3:
                score += 10
            elif path_depth > 5:
                score -= 10

            note = (
                "; ".join(note_parts) if note_parts else "Detected from image metadata"
            )
            scored_logos.append((candidate, score, note))

        # Sort by score descending and take the best candidate
        scored_logos.sort(key=lambda x: x[1], reverse=True)

        if scored_logos:
            best_logo, best_score, best_note = scored_logos[0]
            # Confidence based on score (50-95 range)
            confidence = min(95, max(50, best_score))

            cues.append(
                {
                    "assetType": "logo",
                    "label": "Primary logo",
                    "value": best_logo,
                    "sourceUrl": page_url,
                    "confidence": confidence,
                    "note": best_note,
                }
            )

            # Add secondary logo candidate if score is decent
            if len(scored_logos) > 1:
                second_logo, second_score, second_note = scored_logos[1]
                if second_score >= 60 and second_logo != best_logo:
                    cues.append(
                        {
                            "assetType": "logo",
                            "label": "Secondary logo",
                            "value": second_logo,
                            "sourceUrl": page_url,
                            "confidence": min(85, max(45, second_score - 10)),
                            "note": f"Alternative: {second_note}",
                        }
                    )
    if signals.theme_color:
        cues.append(
            {
                "assetType": "color",
                "label": "Theme color",
                "value": signals.theme_color,
                "sourceUrl": page_url,
                "confidence": 78,
                "note": "From meta theme-color.",
            }
        )
    if signals.images:
        cues.append(
            {
                "assetType": "image",
                "label": "Image asset reference",
                "value": signals.images[0],
                "sourceUrl": page_url,
                "confidence": 60,
                "note": "Public image or icon reference discovered on the page.",
            }
        )
    if signals.font_family:
        cues.append(
            {
                "assetType": "typography",
                "label": "Typography cue",
                "value": signals.font_family,
                "sourceUrl": page_url,
                "confidence": 52,
                "note": "Detected from font-family or font resource hints.",
            }
        )
    return cues


def _collect_audience_clues(text_chunks: Iterable[str]) -> list[str]:
    clues: list[str] = []
    joined = " ".join(text_chunks).lower()
    for phrase in [
        "for teams",
        "for businesses",
        "for startups",
        "for agencies",
        "for enterprises",
        "for homeowners",
        "for patients",
        "for contractors",
        "for founders",
        "for brands",
        "for developers",
        "for creators",
        "for marketers",
        "for retailers",
        "for platforms",
        "for saas",
        "for e-commerce",
        "for healthcare",
        "for finance",
        "for restaurants",
        "for freelancers",
        "for small business",
        "for professionals",
    ]:
        if phrase in joined:
            clues.append(phrase.title())
    return list(dict.fromkeys(clues))


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", value).strip("-._")
    return cleaned[:80] or "capture"


def _capture_page_visuals(
    urls: list[str], *, crawl_id: str, lead_key: str | None
) -> dict[str, dict[str, Any]]:
    if not get_settings().extraction_enable_visual_capture:
        return {}
    try:
        sync_playwright = importlib.import_module("playwright.sync_api").sync_playwright
    except Exception:
        return {
            url: {"error": "playwright_not_installed", "sections": []} for url in urls
        }

    captures: dict[str, dict[str, Any]] = {}
    root = os.path.abspath(get_settings().asset_local_path)
    target_dir = os.path.join(
        root,
        "visual-captures",
        _safe_filename(lead_key or "lead"),
        _safe_filename(crawl_id),
    )
    os.makedirs(target_dir, exist_ok=True)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            )
            context = browser.new_context(
                viewport={
                    "width": int(get_settings().extraction_screenshot_width),
                    "height": int(get_settings().extraction_screenshot_height),
                },
                user_agent=BROWSER_USER_AGENT,
                locale="en-US",
                timezone_id="America/New_York",
            )
            context.set_extra_http_headers(
                {
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept-Encoding": "gzip, deflate, br",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "none",
                    "Sec-Fetch-User": "?1",
                    "Upgrade-Insecure-Requests": "1",
                }
            )
            context.set_default_timeout(8_000)
            visual_page_limit = max(
                1, int(get_settings().extraction_visual_capture_max_pages)
            )
            for page_index, url in enumerate(urls[:visual_page_limit]):
                base_name = (
                    f"{page_index:02d}-{_safe_filename(urlparse(url).path or 'home')}"
                )
                capture: dict[str, Any] = {"sections": []}
                try:
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    desktop_path = os.path.join(target_dir, f"{base_name}-desktop.png")
                    page.screenshot(
                        path=desktop_path,
                        full_page=True,
                        timeout=8_000,
                        animations="disabled",
                    )
                    capture.update(
                        {
                            "desktopScreenshotUrl": desktop_path,
                            "capturedAt": datetime.now(timezone.utc).isoformat(),
                            "width": int(get_settings().extraction_screenshot_width),
                            "height": int(get_settings().extraction_screenshot_height),
                        }
                    )
                    eval_script = """
                    () => {
                        const getStyle = (el, prop) => window.getComputedStyle(el)[prop];
                        const sections = Array.from(document.querySelectorAll('header, main > section, section, article, footer')).slice(0, 80);
                        const elements = Array.from(document.querySelectorAll('*')).slice(0, 2_000);
                        return {
                            meta: Array.from(document.querySelectorAll('meta')).reduce((acc, meta) => {
                                const name = meta.getAttribute('name') || meta.getAttribute('property');
                                if (name) acc[name] = meta.getAttribute('content');
                                return acc;
                            }, {}),
                            cleanedText: document.body ? document.body.innerText : "",
                            fonts: Array.from(new Set(elements.map(el => getStyle(el, 'fontFamily')))),
                            colors: Array.from(new Set(elements.map(el => getStyle(el, 'backgroundColor')).concat(elements.map(el => getStyle(el, 'color'))))),
                            headings: Array.from(document.querySelectorAll('h1, h2, h3, h4')).map(el => el.innerText),
                            links: Array.from(document.querySelectorAll('a')).map(el => el.href).filter(Boolean),
                            sectionsData: sections.map((sec, idx) => {
                                return {
                                    index: idx,
                                    html: sec.outerHTML.slice(0, 8_000),
                                    text: sec.innerText.slice(0, 3_000),
                                    computedStyles: {
                                        backgroundColor: getStyle(sec, 'backgroundColor'),
                                        color: getStyle(sec, 'color'),
                                        fontFamily: getStyle(sec, 'fontFamily'),
                                        padding: getStyle(sec, 'padding'),
                                        margin: getStyle(sec, 'margin'),
                                        fontSize: getStyle(sec, 'fontSize')
                                    }
                                };
                            })
                        };
                    }
                    """
                    page_data = page.evaluate(eval_script)
                    capture["pageData"] = page_data

                    section_limit = int(
                        get_settings().extraction_section_screenshot_limit or 0
                    )
                    if section_limit > 0:
                        locators = page.locator(
                            "header, main > section, section, article, footer"
                        )
                        count = min(locators.count(), section_limit)
                        for section_index in range(count):
                            locator = locators.nth(section_index)
                            box = locator.bounding_box()
                            if not box or box.get("height", 0) < 80:
                                continue
                            section_path = os.path.join(
                                target_dir,
                                f"{base_name}-section-{section_index:02d}.png",
                            )
                            locator.screenshot(
                                path=section_path, timeout=3_000, animations="disabled"
                            )
                            capture["sections"].append(
                                {
                                    "index": section_index,
                                    "screenshotUrl": section_path,
                                    "boundingBox": box,
                                }
                            )
                    page.set_viewport_size(
                        {
                            "width": int(
                                get_settings().extraction_mobile_screenshot_width
                            ),
                            "height": int(
                                get_settings().extraction_mobile_screenshot_height
                            ),
                        }
                    )
                    mobile_path = os.path.join(target_dir, f"{base_name}-mobile.png")
                    page.screenshot(
                        path=mobile_path,
                        full_page=True,
                        timeout=8_000,
                        animations="disabled",
                    )
                    capture["mobileScreenshotUrl"] = mobile_path
                    page.close()
                except Exception as exc:
                    capture["error"] = str(exc)[:240]
                captures[url] = capture
            context.close()
            browser.close()
    except Exception as exc:
        return {url: {"error": str(exc)[:240], "sections": []} for url in urls}
    return captures


def crawl_website(
    website_url: str, *, lead_company_name: str | None = None
) -> dict[str, Any]:
    canonical_url, hostname = normalize_site_url(website_url)
    homepage_result = _safe_fetch(canonical_url)

    if not homepage_result["ok"]:
        return {
            "crawlStatus": "failed",
            "sitemapStatus": "unknown",
            "canonicalWebsiteUrl": canonical_url,
            "detectedWebsiteUrl": None,
            "pagesDiscovered": 0,
            "pagesCrawled": 0,
            "pageInventory": [],
            "sourceCitations": [],
            "brandAssetCues": [],
            "assetManifest": [],
            "sectionInventory": [],
            "visualCaptureSummary": {},
            "sitemapUrls": [],
            "confidenceScore": 0,
            "gapItems": ["homepage_unreachable"],
            "errors": [homepage_result["error"] or "homepage_fetch_failed"],
            "summary": {
                "companyName": lead_company_name,
                "canonicalWebsiteUrl": canonical_url,
                "detectedWebsiteUrl": None,
                "positioningSummary": None,
                "audienceClues": [],
                "serviceClues": [],
                "ctaClues": [],
                "toneClues": [],
            },
            # Enhanced extraction data (empty on failure)
            "extractedTestimonials": [],
            "extractedClientLogos": [],
            "extractedFonts": [],
            "extractedImages": [],
        }

    homepage_url = homepage_result["finalUrl"]
    homepage_signals = _parse_html(homepage_result["body"])
    detected_url = homepage_url if homepage_url != canonical_url else None

    # Build sitemap candidates list
    # 1. Custom sitemap URL from settings (if configured)
    # 2. Standard sitemap locations
    # 3. Compressed sitemap variants (.gz) if enabled
    sitemap_candidates: list[str] = []

    # Add custom sitemap URL if configured
    if settings.sitemap_url:
        sitemap_candidates.append(settings.sitemap_url)

    # Add standard sitemap locations
    sitemap_candidates.extend(
        [
            urljoin(homepage_url, "/sitemap.xml"),
            urljoin(homepage_url, "/sitemap_index.xml"),
        ]
    )

    # Add .gz variants if enabled
    if settings.sitemap_gz_enabled:
        sitemap_candidates.extend(
            [
                urljoin(homepage_url, "/sitemap.xml.gz"),
                urljoin(homepage_url, "/sitemap_index.xml.gz"),
            ]
        )

    sitemap_urls: list[str] = []
    sitemap_status = "missing"
    sitemap_errors: list[str] = []

    for sitemap_url in sitemap_candidates:
        sitemap_result = _safe_fetch(sitemap_url)
        if not sitemap_result["ok"]:
            sitemap_errors.append(sitemap_result["error"] or "sitemap_fetch_failed")
            continue

        # Handle compressed sitemaps
        sitemap_body = sitemap_result["body"] or ""
        if sitemap_url.endswith(".gz"):
            # Try to decompress
            try:
                import gzip

                sitemap_body = gzip.decompress(sitemap_body.encode("latin-1")).decode(
                    "utf-8"
                )
            except Exception:
                # If decompression fails, try to parse as-is (some servers return uncompressed)
                pass

        parsed_urls = _parse_sitemap_urls(sitemap_body)
        if parsed_urls:
            sitemap_status = "found"
            sitemap_urls.extend(parsed_urls)
            if "sitemap_index" in sitemap_url:
                # Expand the first sitemap index layer so operators can see more than the top-level file.
                for nested_url in parsed_urls[:3]:
                    nested_result = _safe_fetch(nested_url)
                    if nested_result["ok"]:
                        nested_body = nested_result["body"] or ""
                        if nested_url.endswith(".gz"):
                            try:
                                import gzip

                                nested_body = gzip.decompress(
                                    nested_body.encode("latin-1")
                                ).decode("utf-8")
                            except Exception:
                                pass
                        if nested_result["ok"]:
                            sitemap_urls.extend(_parse_sitemap_urls(nested_body))
            break
    sitemap_urls = [
        url for url in dict.fromkeys(sitemap_urls) if _same_origin(canonical_url, url)
    ]
    if sitemap_urls and sitemap_status != "found":
        sitemap_status = "found"
    if not sitemap_urls and sitemap_errors:
        sitemap_status = "error"

    discovered_urls: list[tuple[str, str, int]] = [(homepage_url, "homepage", 0)]
    homepage_links = []
    max_pages = _max_pages()
    if sitemap_urls:
        remaining = max_pages - 1
        for sitemap_url in sitemap_urls[:remaining]:
            discovered_urls.append((sitemap_url, "sitemap", 1))
        for href, _ in homepage_signals.links:
            if not href:
                continue
            candidate = urljoin(homepage_url, href)
            if _same_origin(canonical_url, candidate):
                homepage_links.append(candidate)
    else:
        # No sitemap found, fall back to internal links
        for href, _ in homepage_signals.links:
            if not href:
                continue
            candidate = urljoin(homepage_url, href)
            if _same_origin(canonical_url, candidate):
                homepage_links.append(candidate)
                # Only add to discovered_urls if we don't have sitemap
                if len(discovered_urls) < max_pages:
                    discovered_urls.append((candidate, "internal_link", 1))
    discovered_map: dict[str, tuple[str, str, int]] = {}
    for url, source, depth in discovered_urls:
        discovered_map.setdefault(url, (url, source, depth))

    ordered_candidates = sorted(
        discovered_map.values(),
        key=lambda item: _page_priority(item[0], item[1], item[2]),
    )[: _max_pages()]
    # Crawl budget and timing
    crawl_start = time.time()
    crawl_id = f"crawl-{uuid.uuid4().hex}"
    total_bytes_downloaded = 0
    downloader = AssetDownloader()
    page_inventory: list[dict[str, Any]] = []
    source_citations: list[dict[str, Any]] = []
    brand_asset_cues: list[dict[str, Any]] = []
    asset_manifest: list[dict[str, Any]] = []
    section_inventory: list[dict[str, Any]] = []
    visual_capture_summary = {
        "pagesAttempted": 0,
        "pagesCaptured": 0,
        "sectionsCaptured": 0,
        "errors": 0,
    }
    service_clues: list[str] = []
    cta_clues: list[str] = []
    tone_clues: list[str] = []
    body_text_for_audience: list[str] = []
    crawled_count = 0
    # Enhanced extraction collections
    extracted_testimonials: list[dict[str, Any]] = []
    extracted_client_logos: list[dict[str, Any]] = []
    extracted_fonts: list[dict[str, Any]] = []
    extracted_images: list[dict[str, Any]] = []

    for url, source, depth in ordered_candidates:
        # time budget enforcement
        elapsed = time.time() - crawl_start
        if elapsed > settings.crawl_time_limit_seconds:
            # stop crawling due to time budget
            break
        # estimated page size heuristic to check budget
        estimated_page_size = 50_000
        if not downloader.enforce_aggregate_limit(
            total_bytes_downloaded + estimated_page_size, settings.crawl_budget_bytes
        ):
            # stop due to crawl budget
            break
        result = homepage_result if url == homepage_url else _safe_fetch(url)
        if not result["ok"]:
            page_inventory.append(
                {
                    "url": url,
                    "source": source,
                    "status": "failed",
                    "title": None,
                    "summary": None,
                    "depth": depth,
                    "ctaCount": 0,
                    "confidence": 0,
                    "citations": [],
                    "errors": [result["error"] or "fetch_failed"],
                }
            )
            continue

        crawled_count += 1
        page_data = _extract_page_summary(url, result["body"] or "", source, depth)
        signals: PageSignals = page_data.pop("signals")

        # Enrich with Playwright pageData if available
        if result.get("renderedByPlaywright") and result.get("pageData"):
            pw_data = result["pageData"]
            page_data["renderedByPlaywright"] = True
            signals.testimonials.extend(pw_data.get("testimonials", []))

            # Merge Playwright's enhanced logo detection
            if pw_data.get("logoImages"):
                for logo_data in pw_data["logoImages"]:
                    logo_src = logo_data.get("src", "")
                    if logo_src and logo_src not in signals.logo_candidates:
                        signals.logo_candidates.append(logo_src)
            page_data["meta"] = pw_data.get("meta", {})
            page_data["cleanedText"] = pw_data.get("cleanedText", "")
            page_data["fonts"] = pw_data.get("fonts", [])
            page_data["colors"] = list(set(pw_data.get("colors", [])))
            page_data["headings"] = pw_data.get("headings", [])
            page_data["playwrightLinks"] = pw_data.get("links", [])
            page_data["playwrightImages"] = pw_data.get("images", [])

            # Enrich sections with Playwright-extracted data
            pw_sections = pw_data.get("sectionsData", [])
            for section in page_data.get("sections", []):
                section_index = section.get("index")
                pw_section = next(
                    (s for s in pw_sections if s.get("index") == section_index), None
                )
                if pw_section:
                    section["html"] = pw_section.get("html", "")
                    section["text"] = pw_section.get("text", section.get("text", ""))
                    section["playwrightHeadings"] = pw_section.get("headings", [])
                    section["playwrightCtas"] = pw_section.get("ctas", [])
                    section["computedStyles"] = pw_section.get("computedStyles", {})
                    if pw_section.get("images"):
                        section["imageUrls"] = list(
                            dict.fromkeys(
                                section.get("imageUrls", []) + pw_section["images"]
                            )
                        )

        page_inventory.append(page_data)
        source_citations.extend(page_data["citations"])
        for asset in page_data.get("assets", []):
            if asset not in asset_manifest:
                asset_manifest.append(asset)
        for section in page_data.get("sections", []):
            section_inventory.append({**section, "pageUrl": url})

        if page_data.get("sections"):
            logger.info(f"Extracted {len(page_data['sections'])} sections from {url}")
        brand_asset_cues.extend(_extract_brand_asset_cues(url, signals))

        if source == "homepage":
            brand_asset_cues.extend(
                rendered_brand_cues(result.get("pageData") or {}, url)
            )
            # Sites often keep their brand color in external CSS rather than theme-color metadata.
            stylesheets = [
                asset["url"]
                for asset in page_data.get("assets", [])
                if asset.get("kind") == "stylesheet"
                and asset.get("url", "").startswith(("http://", "https://"))
                and not re.search(
                    r"wp-content/plugins/|wp-includes/|website\.components\.|bootstrap|font-awesome|normalize|animate\.min",
                    asset["url"],
                    re.I,
                )
            ]
            stylesheets.sort(
                key=lambda stylesheet: (
                    not bool(
                        re.search(
                            r"skin|custom|/themes/|versioned-site-css|/site\.css",
                            stylesheet,
                            re.I,
                        )
                    ),
                    not _same_origin(url, stylesheet),
                )
            )
            for stylesheet_url in list(dict.fromkeys(stylesheets))[:3]:
                try:
                    request = Request(
                        stylesheet_url,
                        headers={
                            "User-Agent": BROWSER_USER_AGENT,
                            "Accept": "text/css",
                        },
                    )
                    with urlopen(
                        request,
                        timeout=FETCH_TIMEOUT,
                        context=ssl.create_default_context(),
                    ) as response:
                        css_body = response.read(256_000).decode(
                            "utf-8", errors="replace"
                        )
                    if not css_body.lstrip().startswith("<"):
                        brand_asset_cues.extend(
                            stylesheet_color_cues(css_body, stylesheet_url)
                        )
                except (OSError, ValueError) as exc:
                    logger.info(
                        "Source stylesheet unavailable for color extraction: %s", exc
                    )
            # Inline styles are equally authoritative source evidence.
            for inline_css in re.findall(
                r"<style\b[^>]*>(.*?)</style\s*>", result.get("body") or "", re.I | re.S
            ):
                brand_asset_cues.extend(
                    stylesheet_color_cues(inline_css[:256_000], url)
                )

        # Collect enhanced extraction data from signals
        for testimonial in signals.testimonials:
            if testimonial.get("confidence", 0) < 85:
                continue
            testimonial["sourceUrl"] = url
            extracted_testimonials.append(testimonial)

        for client_logo in signals.client_logos:
            client_logo["sourceUrl"] = url
            extracted_client_logos.append(client_logo)

        for font in signals.font_files:
            font["sourceUrl"] = url
            # Resolve relative font URLs
            if font.get("fontUrl") and not font["fontUrl"].startswith(
                ("http", "data:")
            ):
                font["fontUrl"] = _absolute_url(url, font["fontUrl"])
            extracted_fonts.append(font)

        for img in signals.categorized_images:
            img["sourceUrl"] = url
            # Resolve relative image URLs
            if img.get("url") and not img["url"].startswith(("http", "data:")):
                img["url"] = _absolute_url(url, img["url"])
            extracted_images.append(img)
        if url == homepage_url:
            asset_urls = [
                value
                for cue in brand_asset_cues
                for value in [cue.get("value")]
                if cue.get("assetType") in {"logo", "image", "typography"}
                and isinstance(value, str)
                and value.startswith("http")
            ]
            if asset_urls and settings.asset_download_enabled:
                try:
                    lead_id_for_download = lead_company_name or "unknown"
                    dl_results = asyncio.run(
                        downloader.download_batch(asset_urls, lead_id_for_download)
                    )
                    for result_item in dl_results:
                        for cue in brand_asset_cues:
                            if cue.get("value") != result_item.source_url:
                                continue
                            if not result_item.success:
                                cue.setdefault("note", "")
                                cue["note"] = (
                                    cue.get("note") or ""
                                ) + f";download_error:{result_item.error}"
                                continue

                            try:
                                asyncio.run(
                                    asset_metadata.reserve_crawl_budget(
                                        crawl_id,
                                        int(result_item.bytes or 0),
                                        settings.crawl_budget_bytes,
                                    )
                                )
                            except Exception:
                                if result_item.cached_uri:
                                    try:
                                        downloader.storage.delete(
                                            result_item.cached_uri
                                        )
                                    except Exception:
                                        pass
                                cue.setdefault("note", "")
                                cue["note"] = (
                                    cue.get("note") or ""
                                ) + ";download_error:budget_exceeded"
                                continue

                            doc = {
                                "leadId": lead_company_name or "unknown",
                                "sourceUrl": result_item.source_url,
                                "cachedUri": result_item.cached_uri,
                                "cachedAt": result_item.cached_at,
                                "expiresAt": result_item.expires_at,
                                "bytes": int(result_item.bytes or 0),
                                "checksum": result_item.checksum,
                                "contentType": result_item.content_type,
                                "pinned": False,
                                "error": None,
                            }
                            try:
                                asyncio.run(asset_metadata.create_asset_doc(doc))
                            except Exception:
                                if result_item.cached_uri:
                                    try:
                                        downloader.storage.delete(
                                            result_item.cached_uri
                                        )
                                    except Exception:
                                        pass
                                cue.setdefault("note", "")
                                cue["note"] = (
                                    cue.get("note") or ""
                                ) + ";metadata_error"
                                continue

                            cue["cachedUri"] = result_item.cached_uri
                            cue["cachedAt"] = (
                                result_item.cached_at.isoformat()
                                if result_item.cached_at
                                else None
                            )
                            cue["expiresAt"] = (
                                result_item.expires_at.isoformat()
                                if result_item.expires_at
                                else None
                            )
                            cue["bytes"] = result_item.bytes
                            cue["checksum"] = result_item.checksum
                            total_bytes_downloaded += result_item.bytes or 0
                    if total_bytes_downloaded > settings.crawl_budget_bytes:
                        break
                except Exception as e:
                    logger.warning(f"Asset download failed: {e}")
            # Enhanced service extraction - prioritize actual descriptions over bare headings
            for section in page_data.get("sections", []):
                section_type = section.get("type")
                section_text = section.get("text") or ""
                heading = section.get("heading")

                # For services sections, extract service descriptions
                if section_type == "services":
                    # Look for list-like service descriptions (bullets, numbered items)
                    lines = section_text.split("\n")
                    for line in lines[:12]:
                        line = line.strip()
                        # Service description patterns: short sentences, bullet points, feature lists
                        if 10 < len(line) < 80 and (
                            line[0].isupper()
                            or line.startswith(("•", "-", "*", "→"))
                            or line[0].isdigit()
                        ):
                            # Remove bullet/number prefixes
                            cleaned = line.lstrip("•-*→0123456789. ")
                            if len(cleaned) > 10 and cleaned not in service_clues:
                                service_clues.append(cleaned)

                    # Add heading only if we didn't find good descriptions
                    if (
                        heading
                        and len([c for c in service_clues if section_text[:50] in c])
                        < 2
                    ):
                        if heading not in service_clues:
                            service_clues.append(heading)

                # For homepage hero/header sections, look for value propositions
                elif section_type in ("hero", "header") and url == homepage_url:
                    # Extract short, descriptive sentences from hero section
                    sentences = [
                        s.strip() for s in section_text.split(".") if s.strip()
                    ]
                    for sentence in sentences[:3]:
                        # Value propositions are usually 15-100 chars
                        if 15 < len(sentence) < 100 and sentence[0].isupper():
                            if sentence not in service_clues:
                                service_clues.append(sentence)

                # Process/workflow sections often describe services
                elif section_type == "process":
                    lines = section_text.split("\n")
                    for line in lines[:8]:
                        line = line.strip()
                        if 15 < len(line) < 70 and line[0].isupper():
                            cleaned = line.lstrip("•-*→0123456789. ")
                            if cleaned not in service_clues:
                                service_clues.append(cleaned)

            # Fallback: If we still don't have enough services, use headings as hints
            if len(service_clues) < 3:
                if url == homepage_url:
                    if signals.h1:
                        service_clues.extend(
                            h for h in signals.h1[:2] if h not in service_clues
                        )
                    if signals.h2:
                        service_clues.extend(
                            h for h in signals.h2[:4] if h not in service_clues
                        )
                else:
                    if signals.h1:
                        service_clues.extend(
                            h for h in signals.h1[:1] if h not in service_clues
                        )
                    if signals.h2:
                        service_clues.extend(
                            h for h in signals.h2[:2] if h not in service_clues
                        )

            if signals.ctas:
                cta_clues.extend(signals.ctas[:3])
            body_text_for_audience.extend(signals.body_text[:10])
            if signals.meta_description:
                body_text_for_audience.append(signals.meta_description)
            if signals.title:
                body_text_for_audience.append(signals.title)

            # Enhanced tone detection from actual content
            all_text = " ".join(signals.body_text[:50]).lower()

            # Professional/formal tone indicators
            if any(
                word in all_text
                for word in [
                    "we provide",
                    "our services",
                    "expertise",
                    "professional",
                    "industry-leading",
                    "certified",
                ]
            ):
                tone_clues.append(
                    "Professional/formal tone with emphasis on expertise and credentials"
                )

            # Friendly/conversational tone indicators
            if any(
                word in all_text
                for word in [
                    "we're here",
                    "let's",
                    "you'll love",
                    "welcome",
                    "excited",
                    "happy to",
                ]
            ):
                tone_clues.append(
                    "Friendly/conversational tone with welcoming language"
                )

            # Action-oriented/urgent tone
            if any(
                word in all_text
                for word in [
                    "now",
                    "today",
                    "don't wait",
                    "limited",
                    "act fast",
                    "hurry",
                ]
            ):
                tone_clues.append(
                    "Action-oriented/urgent tone encouraging immediate engagement"
                )

            # Trust/authority tone
            if any(
                word in all_text
                for word in [
                    "trusted",
                    "award",
                    "years of experience",
                    "proven",
                    "guarantee",
                    "certified",
                ]
            ):
                tone_clues.append(
                    "Trust/authority-focused tone highlighting credibility"
                )

            # Premium/luxury tone
            if any(
                word in all_text
                for word in [
                    "exclusive",
                    "premium",
                    "luxury",
                    "bespoke",
                    "curated",
                    "exceptional",
                ]
            ):
                tone_clues.append("Premium/luxury tone emphasizing high-end quality")

            # Typography hint (keep as fallback)
            if signals.font_family and not tone_clues:
                tone_clues.append(f"Typography cue: {signals.font_family[:50]}")

    crawled_urls = [
        item["url"] for item in page_inventory if item.get("status") == "crawled"
    ]
    if crawled_urls:
        captures = _capture_page_visuals(
            crawled_urls,
            crawl_id=crawl_id,
            lead_key=lead_company_name or hostname,
        )
        for item in page_inventory:
            capture = captures.get(item["url"])
            if not capture:
                continue

            page_data = capture.get("pageData", {})
            if page_data:
                item["meta"] = page_data.get("meta", {})
                item["cleanedText"] = page_data.get("cleanedText", "")
                item["fonts"] = page_data.get("fonts", [])
                item["colors"] = list(set(page_data.get("colors", [])))
                item["headings"] = page_data.get("headings", [])
                item["links"] = page_data.get("links", [])
                item["rawHtmlRef"] = item.get("rawHtmlHash")

                section_data_map = {
                    s.get("index"): s for s in page_data.get("sectionsData", [])
                }
                for section in item.get("sections", []):
                    sd = section_data_map.get(section.get("index"))
                    if sd:
                        section["html"] = sd.get("html")
                        section["computedStyles"] = sd.get("computedStyles")
                        if sd.get("text"):
                            section["text"] = sd.get("text")

            visual_capture_summary["pagesAttempted"] += 1
            if capture.get("error"):
                visual_capture_summary["errors"] += 1
            if capture.get("desktopScreenshotUrl"):
                visual_capture_summary["pagesCaptured"] += 1
            visual_capture_summary["sectionsCaptured"] += len(
                capture.get("sections", [])
            )
            item["visualCapture"] = {
                "desktopScreenshotUrl": capture.get("desktopScreenshotUrl"),
                "mobileScreenshotUrl": capture.get("mobileScreenshotUrl"),
                "capturedAt": capture.get("capturedAt"),
                "width": capture.get("width"),
                "height": capture.get("height"),
                "error": capture.get("error"),
            }
            section_captures = {
                section.get("index"): section for section in capture.get("sections", [])
            }
            for section in item.get("sections", []):
                section_capture = section_captures.get(section.get("index"))
                if section_capture:
                    section["screenshotUrl"] = section_capture.get("screenshotUrl")
                    section["boundingBox"] = section_capture.get("boundingBox")
        section_inventory = [
            {**section, "pageUrl": item["url"]}
            for item in page_inventory
            for section in item.get("sections", [])
        ]

    page_urls = [item["url"] for item in page_inventory]
    pages_discovered = len(page_urls)
    pages_crawled = crawled_count
    if page_urls:
        logger.info(
            "Crawled %s pages (%s discovered): %s",
            pages_crawled,
            pages_discovered,
            ", ".join(page_urls),
        )
    confidence_score = 0
    if page_inventory:
        confidence_score = min(
            95,
            round(
                sum(item["confidence"] for item in page_inventory) / len(page_inventory)
            ),
        )
    if homepage_signals.meta_description:
        confidence_score = min(95, confidence_score + 5)
    if sitemap_status == "found":
        confidence_score = min(95, confidence_score + 5)

    gaps: list[str] = []
    if sitemap_status in {"missing", "error"}:
        gaps.append("sitemap_unavailable")
    if not brand_asset_cues:
        gaps.append("brand_assets_missing")
    if (
        all(item["confidence"] < 60 for item in page_inventory)
        if page_inventory
        else True
    ):
        gaps.append("low_confidence_extraction")
    if not any(item["summary"] for item in page_inventory):
        gaps.append("page_summaries_sparse")
    if not section_inventory:
        gaps.append("section_structure_sparse")
    if not asset_manifest:
        gaps.append("asset_manifest_sparse")

    errors = list(
        dict.fromkeys(
            [
                *sitemap_errors,
                *[error for item in page_inventory for error in item.get("errors", [])],
            ]
        )
    )

    service_clues = list(dict.fromkeys(service_clues[:12]))
    cta_clues = list(dict.fromkeys(cta_clues[:4]))
    tone_clues = list(dict.fromkeys(tone_clues))
    audience_clues = _collect_audience_clues(body_text_for_audience)
    if not audience_clues and homepage_signals.meta_description:
        audience_clues.append(
            "Audience not explicit in public metadata; review manually."
        )

    positioning_summary = None
    if homepage_signals.title or homepage_signals.meta_description:
        parts = []
        if homepage_signals.title:
            parts.append(f"Homepage title: {homepage_signals.title}")
        if homepage_signals.meta_description:
            parts.append(f"Meta description: {homepage_signals.meta_description}")
        positioning_summary = " ".join(parts)

    summary = {
        "companyName": lead_company_name,
        "canonicalWebsiteUrl": canonical_url,
        "detectedWebsiteUrl": detected_url,
        "positioningSummary": positioning_summary,
        "audienceClues": audience_clues,
        "serviceClues": service_clues,
        "ctaClues": cta_clues,
        "toneClues": tone_clues,
    }

    non_critical_gaps = {"sitemap_unavailable", "llm_enriched", "brand_assets_missing"}
    critical_gaps = [g for g in gaps if g not in non_critical_gaps]

    crawl_status: str
    if pages_crawled == 0:
        crawl_status = "failed"
    elif critical_gaps:
        crawl_status = "partial"
    else:
        crawl_status = "completed"

    asset_cache_stats: dict[str, int] = {}
    for cue in brand_asset_cues:
        t = cue.get("assetType") or "unknown"
        if cue.get("cachedUri"):
            asset_cache_stats[t] = asset_cache_stats.get(t, 0) + 1

    logger.info(
        f"Crawl complete: {pages_crawled} pages crawled, {pages_discovered} discovered, "
        f"status={crawl_status}, sitemap={sitemap_status}"
    )

    # Deduplicate enhanced extraction results
    seen_testimonials: set[tuple[str, str | None]] = set()
    unique_testimonials = []
    for t in extracted_testimonials:
        key = (t.get("quote", "")[:100], t.get("authorName"))
        if key not in seen_testimonials:
            seen_testimonials.add(key)
            unique_testimonials.append(t)

    seen_logos: set[str] = set()
    unique_client_logos = []
    for logo in extracted_client_logos:
        if logo.get("imageUrl") not in seen_logos:
            seen_logos.add(logo.get("imageUrl", ""))
            unique_client_logos.append(logo)

    seen_fonts: set[tuple[str, str | None]] = set()
    unique_fonts = []
    for font in extracted_fonts:
        key = (font.get("fontFamily", ""), font.get("fontUrl"))
        if key not in seen_fonts:
            seen_fonts.add(key)
            unique_fonts.append(font)

    seen_images: set[str] = set()
    unique_images = []
    for img in extracted_images:
        if img.get("url") not in seen_images:
            seen_images.add(img.get("url", ""))
            unique_images.append(img)

    logger.info(
        f"Enhanced extraction: {len(unique_testimonials)} testimonials, "
        f"{len(unique_client_logos)} client logos, {len(unique_fonts)} fonts, "
        f"{len(unique_images)} categorized images"
    )

    return compact_extraction_for_storage(
        {
            "crawlStatus": crawl_status,
            "sitemapStatus": sitemap_status,
            "canonicalWebsiteUrl": canonical_url,
            "detectedWebsiteUrl": detected_url,
            "pagesDiscovered": pages_discovered,
            "pagesCrawled": pages_crawled,
            "pageInventory": page_inventory,
            "sourceCitations": source_citations,
            "brandAssetCues": brand_asset_cues,
            "assetManifest": asset_manifest[:120],
            "sectionInventory": section_inventory[:80],
            "visualCaptureSummary": visual_capture_summary,
            "sitemapUrls": sitemap_urls,
            "confidenceScore": confidence_score,
            "gapItems": gaps,
            "errors": errors,
            "summary": summary,
            "assetCacheStats": asset_cache_stats,
            "crawlBudgetUsed": total_bytes_downloaded,
            "crawlBudgetLimit": settings.crawl_budget_bytes,
            "crawlTimeElapsedSeconds": int(time.time() - crawl_start),
            # Enhanced extraction data
            "extractedTestimonials": unique_testimonials[:20],
            "extractedClientLogos": unique_client_logos[:30],
            "extractedFonts": unique_fonts[:15],
            "extractedImages": unique_images[:50],
        }
    )
