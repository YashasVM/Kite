"""Hermes-derived sliding-window turn compactor & action sanitizer.

Decoupled from persistent storage so in-run context compaction works even when
persistent memory is disabled:
- Protected head: turn 1 (initial attempt & grounding).
- Compacted middle: deterministic summary of middle turns (actions tried,
  refusals/errors encountered so the model does not repeat failed approaches).
- Protected tail: the most recent N turns in full detail, bounded by a strict
  character budget without ever slicing mid-line or dropping a turn label.
- Action & feedback sanitization: strips ALL typed payloads (quoted,
  single-quoted, unquoted, uppercase, ``write``, ``type #N``) and raw
  ``memory`` payloads before storing, logging, or replaying.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Matches any type/write/el_type command regardless of case or quoting:
#   type "secret" (ok) | type 'secret' | TYPE "secret" | type secret | type #4 "secret" | write "secret"
_TYPE_ANY_RE = re.compile(
    r"^(?:type|write|el_type)(\s+#\d+)?\s+(.+)$",
    re.I | re.S,
)
_TYPE_ALREADY_SAFE_RE = re.compile(r"^type(?:\s+#\d+)?\s+\(\d+\s+chars\)$", re.I)
_TRAILING_STATUS_RE = re.compile(
    r"^(.*?)\s+(\((?:ok|error:|refused:|denied:|skipped:|not |failed:|saved|updated|removed|already|dry-run)[^)]*\))\s*$",
    re.I | re.S,
)
_MEMORY_ANY_RE = re.compile(
    r"^memory(?:\s+(user))?(?:\s+(add|patch|remove))?\b(.*)$",
    re.I | re.S,
)
# Feedback lines that embed a raw command prefix like:
#   type "secret" refused: ...  /  type 'secret' failed: ...  /  memory remove "secret" failed: ...
_FEEDBACK_CMD_RE = re.compile(
    r'^((?:type|write|el_type|memory)\b.+?)\s+(refused:|failed:|denied:|not drawn:|skipped:|did not run\b)(.*)$',
    re.I | re.S,
)


def _strip_outer_quotes(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    return s


def sanitize_action_line(line: str, *, max_len: int = 140) -> str:
    """Return a privacy-safe, compact summary of one executed/refused command line.

    Sanitizes ALL typing variants (``type "x"``, ``type 'x'``, ``TYPE "x"``,
    ``type x``, ``type #N "x"``, ``write "x"``) and ALL ``memory`` variants.
    """
    s = " ".join(str(line or "").split()).strip()
    if not s:
        return ""

    # Separate trailing parenthesized status like "(ok)" or "(error: no_target_app)".
    core, status_suffix = s, ""
    if sm := _TRAILING_STATUS_RE.match(s):
        core, status_suffix = sm.group(1).strip(), " " + sm.group(2).strip()

    if _TYPE_ALREADY_SAFE_RE.match(core):
        s = f"{core}{status_suffix}"
    elif m := _TYPE_ANY_RE.match(core):
        el_part = m.group(1) or ""
        payload = _strip_outer_quotes(m.group(2))
        s = f"type{el_part} ({len(payload)} chars){status_suffix}"
    elif m := _MEMORY_ANY_RE.match(core):
        target = m.group(1).lower() if m.group(1) else "memory"
        action = m.group(2).lower() if m.group(2) else "add"
        s = f"memory {action} ({target}){status_suffix}"

    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


def sanitize_feedback_line(line: str, *, max_len: int = 160) -> str:
    """Sanitize feedback lines so rejected/refused `type` or `memory` commands
    never leak raw typed payloads or memory search strings into SQLite or lessons."""
    s = " ".join(str(line or "").split()).strip()
    if not s:
        return ""
    if m := _FEEDBACK_CMD_RE.match(s):
        cmd_part, verb_part, rest = m.group(1), m.group(2), m.group(3)
        s = f"{sanitize_action_line(cmd_part)} {verb_part}{rest}"
    elif re.match(r"^rejected\s+(.+?):\s*(.*)$", s, re.I):
        rm = re.match(r"^rejected\s+(.+?):\s*(.*)$", s, re.I)
        raw_part = _strip_outer_quotes(rm.group(1))
        reason_part = rm.group(2)
        if re.match(r"^(?:type|write|el_type|memory)\b", raw_part, re.I):
            s = f"rejected {sanitize_action_line(raw_part)!r}: {reason_part}"
    elif re.match(r"^(?:type|write|el_type|memory)\b", s, re.I):
        s = sanitize_action_line(s, max_len=max_len)
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


@dataclass
class TurnRecord:
    turn: int
    actions: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    feedback: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    takeover: bool = False

    def is_empty(self) -> bool:
        return not (self.actions or self.refusals or self.feedback or self.notes or self.takeover)


class TurnCompactor:
    """Head + compacted middle + protected tail turn history."""

    def __init__(
        self,
        *,
        protect_tail_turns: int = 3,
        max_chars: int = 1800,
    ):
        self.protect_tail_turns = max(1, int(protect_tail_turns))
        self.max_chars = max(400, int(max_chars))
        self.turns: list[TurnRecord] = []

    def reset(self) -> None:
        self.turns.clear()

    def record_turn(
        self,
        turn: int,
        *,
        actions: list[str] | None = None,
        refusals: list[str] | None = None,
        feedback: list[str] | None = None,
        notes: list[str] | None = None,
        takeover: bool = False,
    ) -> TurnRecord | None:
        rec = TurnRecord(
            turn=turn,
            actions=[s for a in (actions or []) if (s := sanitize_action_line(a))],
            refusals=[s for r in (refusals or []) if (s := sanitize_action_line(r))],
            feedback=[s for f in (feedback or []) if (s := sanitize_feedback_line(f))],
            notes=[n.strip()[:120] for n in (notes or []) if n and n.strip()],
            takeover=bool(takeover),
        )
        if rec.is_empty():
            return None
        if self.turns and self.turns[-1].turn == turn:
            self.turns[-1] = rec
        else:
            self.turns.append(rec)
        return rec

    @staticmethod
    def _format_full(rec: TurnRecord, *, max_line_chars: int = 320) -> str:
        parts = []
        if rec.actions:
            parts.append("ran: " + "; ".join(rec.actions[:6]))
        if rec.refusals:
            parts.append("failed/refused: " + "; ".join(rec.refusals[:4]))
        if rec.feedback:
            parts.append("feedback: " + " | ".join(f[:120] for f in rec.feedback[:2]))
        if rec.takeover:
            parts.append("user interrupted")
        line = f"Turn {rec.turn}: " + " ; ".join(parts)
        if len(line) > max_line_chars:
            return line[: max_line_chars - 3] + "..."
        return line

    @staticmethod
    def _compact_middle(middle: list[TurnRecord], *, max_line_chars: int = 320) -> str:
        total_actions = sum(len(r.actions) for r in middle)
        failed_items: list[str] = []
        seen_fail: set[str] = set()
        for r in middle:
            for item in r.refusals:
                short = item[:80]
                if short not in seen_fail:
                    seen_fail.add(short)
                    failed_items.append(short)
        t_start, t_end = middle[0].turn, middle[-1].turn
        span = f"Turns {t_start}-{t_end}" if t_start != t_end else f"Turn {t_start}"
        summary = f"[EARLIER {span} COMPACTED]: {total_actions} action(s) ran"
        if failed_items:
            summary += "; failed: " + "; ".join(failed_items[:4])
        if any(r.takeover for r in middle):
            summary += "; user intervened"
        if len(summary) > max_line_chars:
            return summary[: max_line_chars - 3] + "..."
        return summary

    def format_for_prompt(self) -> str:
        """Render the turn history within ``max_chars`` without ever breaking turn labels."""
        if not self.turns:
            return ""
        if len(self.turns) <= self.protect_tail_turns + 1:
            lines = [self._format_full(r) for r in self.turns]
        else:
            head = self.turns[0]
            middle = self.turns[1 : -self.protect_tail_turns]
            tail = self.turns[-self.protect_tail_turns :]
            lines = [self._format_full(head), self._compact_middle(middle)] + [self._format_full(r) for r in tail]

        while len(lines) > 1 and len("\n".join(lines)) > self.max_chars:
            lines.pop(0)
        text = "\n".join(lines)
        if len(text) > self.max_chars:
            return text[: self.max_chars - 3] + "..."
        return text

    def all_refusals(self) -> list[str]:
        out: list[str] = []
        for r in self.turns:
            out.extend(r.refusals)
        return out

    def step_rows(self) -> list[tuple[int, str, str, str]]:
        return [
            (
                r.turn,
                "; ".join(r.actions),
                "; ".join(r.refusals),
                " | ".join(r.feedback),
            )
            for r in self.turns
        ]
