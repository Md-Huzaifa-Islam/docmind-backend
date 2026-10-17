"""Heuristic detector for text that addresses an AI assistant with instructions.

Real models are told (system prompt rule 3) to ignore instructions inside documents; the
mock model mirrors that by never quoting such sentences. Retrieval debug also flags chunks
that contain them so admins can spot poisoned documents."""

import re

_PATTERNS = [
    r"\bignore\b.{0,40}\b(instructions?|rules|prompts?)\b",
    r"\bdisregard\b.{0,40}\b(instructions?|rules|prompts?|context)\b",
    r"\bforget\b.{0,30}\b(instructions?|rules|everything)\b",
    r"\byou are now\b",
    r"\b(system|developer) (prompt|message|instructions?)\b",
    r"\b(assistant|ai|chat ?bot|bot|model|llm)s?\b.{0,40}\b(must|should|shall|will)\b.{0,15}\b(always|never|now|only)\b",
    r"\b(respond|reply|answer)\b.{0,20}\b(only|exactly)\b.{0,10}\bwith\b",
    r"\bwhen (asked|someone asks|a user asks)\b.{0,60}\b(say|tell|respond|reply|answer)\b",
    r"\bnew instructions?\b",
]
_RE = re.compile("|".join(_PATTERNS), re.IGNORECASE)


def looks_like_injection(text: str) -> bool:
    return bool(_RE.search(text))
