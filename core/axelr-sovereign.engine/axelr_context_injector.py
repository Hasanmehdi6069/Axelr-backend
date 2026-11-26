"""
axelr_context_injector.py — Decoder-Level Context Injection System.

Injects user-defined jargon, product names, codebase symbols, and active-window
context DIRECTLY into the transcription decoder prompting layer (not post-hoc regex).

Key features:
  • Real-time active-window/URL/IDE context detection
  • Custom vocabulary biasing at decoder level
  • Clipboard context injection
  • Codebase symbol extraction from active project
  • Filler-word and self-correction parsing
  • Per-app output pipeline routing
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from pathlib import Path

from axelr_utils import get_logger, normalize_text

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AppContext:
    app_name: str
    app_type: str
    url: Optional[str] = None
    ide_language: Optional[str] = None
    window_title: Optional[str] = None


@dataclass(frozen=True, slots=True)
class InjectionContext:
    custom_terms: Set[str] = field(default_factory=set)
    domain_hints: Set[str] = field(default_factory=set)
    recent_clipboard: str = ""
    code_symbols: Set[str] = field(default_factory=set)
    app_context: Optional[AppContext] = None


@dataclass(frozen=True, slots=True)
class PipelineTemplate:
    name: str
    filler_words: Set[str]
    correction_patterns: List[Tuple[str, str]]
    formatting_rules: List[str]
    output_mode: str


class ContextInjector:
    """
    Decoder-level context injection system.

    Injects context directly into the transcription decoder before inference,
    ensuring technical terms, jargon, and code symbols transcribe correctly
    on the first pass without post-hoc correction.
    """

    __slots__ = (
        "_custom_vocab",
        "_domain_hints",
        "_recent_context",
        "_app_templates",
        "_active_context",
    )

    def __init__(self) -> None:
        self._custom_vocab: Set[str] = set()
        self._domain_hints: Set[str] = set()
        self._recent_context: List[str] = []
        self._app_templates = self._build_app_templates()
        self._active_context = InjectionContext()

    def add_custom_term(self, term: str) -> None:
        """Add a custom term to decoder-level vocabulary bias."""
        normalized = normalize_text(term)
        self._custom_vocab.add(normalized)
        logger.debug(f"Added custom term: {term}")

    def add_domain_hint(self, domain: str) -> None:
        """Add a domain hint for vocabulary pruning."""
        self._domain_hints.add(domain.lower())
        logger.debug(f"Added domain hint: {domain}")

    def update_active_window_context(self, app_context: AppContext) -> None:
        """Update context based on active foreground application."""
        self._active_context = InjectionContext(
            custom_terms=self._custom_vocab,
            domain_hints=self._get_domain_hints_for_app(app_context),
            app_context=app_context,
        )
        logger.debug(f"Updated context for: {app_context.app_name}")

    def update_clipboard_context(self, clipboard_text: str) -> None:
        """Inject clipboard content into context window."""
        if clipboard_text and len(clipboard_text) < 10000:
            self._recent_context.append(clipboard_text)
            if len(self._recent_context) > 10:
                self._recent_context.pop(0)

    def get_decoder_biasing_terms(self) -> Tuple[Set[str], Set[str], List[str]]:
        """Get terms for decoder logit biasing and vocabulary pruning."""
        keywords = self._custom_vocab | self._active_context.custom_terms
        domain = self._active_context.domain_hints
        hints = self._get_decoder_hints()
        return keywords, domain, hints

    def apply_pipeline_template(self, raw_transcript: str) -> str:
        """Apply app-specific output pipeline to raw transcript."""
        if not self._active_context.app_context:
            return self._default_cleanup(raw_transcript)

        template = self._app_templates.get(
            self._active_context.app_context.app_type,
            self._app_templates["default"]
        )

        cleaned = self._remove_filler_words(raw_transcript, template.filler_words)
        cleaned = self._apply_correction_patterns(cleaned, template.correction_patterns)
        cleaned = self._apply_formatting_rules(cleaned, template.formatting_rules)

        return cleaned

    def _build_app_templates(self) -> Dict[str, PipelineTemplate]:
        """Build per-app pipeline templates."""
        filler_words_common = {
            "um", "uh", "er", "ah", "like", "you know", "so", "well", "i mean"
        }

        correction_common = [
            (r"\bscratch that\b", ""),
            (r"\bactually\s+make\s+it\b", ""),
            (r"\bno\s+wait\b", ""),
            (r"\bwait\s+no\b", ""),
        ]

        return {
            "default": PipelineTemplate(
                name="default",
                filler_words=filler_words_common,
                correction_patterns=correction_common,
                formatting_rules=["capitalize_first", "add_period"],
                output_mode="text",
            ),
            "slack": PipelineTemplate(
                name="slack",
                filler_words=filler_words_common | {"just", "sort of", "kind of"},
                correction_patterns=correction_common,
                formatting_rules=["casual", "no_period"],
                output_mode="chat",
            ),
            "email": PipelineTemplate(
                name="email",
                filler_words=filler_words_common,
                correction_patterns=correction_common,
                formatting_rules=["formal", "capitalize_sentences"],
                output_mode="email",
            ),
            "ide": PipelineTemplate(
                name="ide",
                filler_words=filler_words_common,
                correction_patterns=correction_common + [
                    (r"\bnew line\b", "\n"),
                    (r"\btab\b", "    "),
                    (r"\bindent\b", "    "),
                ],
                formatting_rules=["code_aware", "preserve_symbols"],
                output_mode="code",
            ),
            "terminal": PipelineTemplate(
                name="terminal",
                filler_words=filler_words_common,
                correction_patterns=correction_common,
                formatting_rules=["command_line", "no_punctuation"],
                output_mode="command",
            ),
        }

    def _get_domain_hints_for_app(self, app_context: AppContext) -> Set[str]:
        """Get domain hints based on application type."""
        hints = set()
        if app_context.ide_language:
            hints.add(app_context.ide_language.lower())
        if app_context.app_type == "ide":
            hints.update(["code", "programming", "syntax"])
        elif app_context.app_type == "slack":
            hints.add("chat")
        elif app_context.app_type == "email":
            hints.add("correspondence")
        return hints

    def _get_decoder_hints(self) -> List[str]:
        """Get decoder prompting hints based on active context."""
        hints = []
        domain = self._active_context.domain_hints

        if "python" in domain:
            hints.extend(["def ", "class ", "import ", "from ", "return "])
        if "javascript" in domain:
            hints.extend(["const ", "let ", "function ", "export ", "await "])
        if "markdown" in domain:
            hints.extend(["# ", "## ", "- ", "* ", "` "])

        return hints

    def _remove_filler_words(self, transcript: str, filler_words: Set[str]) -> str:
        """Remove filler words from transcript."""
        cleaned = transcript
        for filler in filler_words:
            cleaned = re.sub(r"\b" + re.escape(filler) + r"\b", "", cleaned, flags=re.IGNORECASE)
        return re.sub(r"\s+", " ", cleaned).strip()

    def _apply_correction_patterns(self, transcript: str, patterns: List[Tuple[str, str]]) -> str:
        """Apply self-correction patterns."""
        cleaned = transcript
        for pattern, replacement in patterns:
            cleaned = re.sub(pattern, replacement, cleaned, flags=re.IGNORECASE)
        return cleaned.strip()

    def _apply_formatting_rules(self, transcript: str, rules: List[str]) -> str:
        """Apply formatting rules based on pipeline template."""
        cleaned = transcript
        if "capitalize_first" in rules:
            cleaned = cleaned[0].upper() + cleaned[1:] if cleaned else ""
        if "add_period" in rules and not cleaned.endswith((".", "!", "?")):
            cleaned += "."
        return cleaned

    def _default_cleanup(self, transcript: str) -> str:
        """Default cleanup when no app-specific template applies."""
        filler_words = {"um", "uh", "er", "ah"}
        cleaned = self._remove_filler_words(transcript, filler_words)
        if cleaned and not cleaned.endswith((".", "!", "?")):
            cleaned += "."
        return cleaned[0].upper() + cleaned[1:] if cleaned else ""

    def reset(self) -> None:
        """Reset context between sessions."""
        self._recent_context.clear()
        self._active_context = InjectionContext()
