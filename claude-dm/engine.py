"""The DM's brain and memory. Knows nothing about Discord."""
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import anthropic

from books import BookError, Library
from dice import roll

WAITING = "[waiting]"
KEEP_AFTER_COMPACT = 12  # recent history entries kept word for word
MAX_TOOL_ROUNDS = 12

# $ per million tokens: input, output, cache read, 1-hour cache write
PRICES = {
    "claude-opus-5-6": (4.0, 20.0, 0.20, 8.0),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10, 4.0),
}

ROLL_TOOL = {
    "name": "roll_dice",
    "description": (
        "Roll real dice for monsters, NPCs and the world. Player characters' rolls "
        "are made by the players in Avrae, not here."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "For example 1d20+4, 2d6+3, 2d20kh1+5 (advantage), 2d20kl1 (disadvantage)",
            },
            "reason": {
                "type": "string",
                "description": "Short label shown to the players for open rolls, e.g. 'Goblin attacks Kael'",
            },
            "secret": {"type": "boolean", "description": "True if players should not see it"},
        },
        "required": ["expression", "reason", "secret"],
        "additionalProperties": False,
    },
    "strict": True,
}

BOOK_RULES = """# The books

You can look things up in the group's own books: {titles}. Use search_books before relying on a stat block, spell, rule, or a place, NPC, trap or treasure from the adventure, unless the details are already in front of you. Look things up again when the players reach a new place: earlier lookups don't stay in your memory, so rely on the book rather than on recollection. Skip it for conversation and scenes you are improvising. Usually one or two lookups are enough.

What you read is for you. Describe it in your own words and never quote DM-only text to the players. The text was scanned, so columns can be jumbled and characters misread. If books disagree, established play comes first, then the adventure, then the rulebooks."""


def book_tools(titles: list[str]) -> list[dict]:
    def tool(name, description, **properties):
        return {"name": name, "description": description, "strict": True, "input_schema": {
            "type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}}
    return [
        tool("search_books", "Find passages in the campaign books by keyword. Books: " + "; ".join(titles),
             query={"type": "string", "description": "A few specific words as printed in the book, e.g. 'purple worm armor class'"},
             book={"type": "string", "description": "Exact book title to search in, or an empty string for all"}),
        tool("read_book", "Read consecutive passages, for example what follows a search result.",
             book={"type": "string", "description": "Exact book title"},
             passage={"type": "integer", "description": "Number of the first passage"},
             count={"type": "integer", "description": "How many passages, 1 to 5"}),
    ]


CHRONICLE_REQUEST = """[Out of game, from the bot] The older part of this conversation is about to leave your memory. Write the complete new chronicle that will replace both the current chronicle and the older messages. Do not continue the scene and do not use any tools.

Cover, in order: the story so far; each character's current state (HP, conditions, spell slots, inventory, gold, level, as far as known); NPCs met, with their voice, attitude and what they know; places; promises, clues and open threads; rulings and house rules made in play; the current scene in detail; and finally a "DM ONLY" section with secrets, plans and hidden facts, including ones you have improvised. Carry forward everything still relevant from the current chronicle. Facts matter more than prose. Reply with only the chronicle, in Markdown."""

RECAP_REQUEST = """[Out of game, from the bot] A player asked for a recap. In under 250 words, remind the players what has happened recently, where they are and what they were about to do. Include only what their characters know. Do not advance the scene or use any tools."""


class DMError(Exception):
    """Something the players should be told about, in plain words."""


@dataclass
class Turn:
    text: str | None  # None: the DM chose to stay silent
    open_rolls: list[str] = field(default_factory=list)
    secret_rolls: int = 0


class Engine:
    def __init__(self, root: Path, client=None, model="claude-opus-5-6",
                 effort="medium", compact_at=60_000, library: Library | None = None):
        self.campaign_dir = root / "campaign"
        self.data = root / "data"
        self.data.mkdir(exist_ok=True)
        self.client = client or anthropic.AsyncAnthropic()
        self.model, self.effort, self.compact_at = model, effort, compact_at
        self.library = library
        self.state = {"history": [], "characters": {}, "mode": "auto",
                      "cost": 0.0, "context_tokens": 0}
        path = self.data / "state.json"
        if path.exists():
            self.state.update(json.loads(path.read_text(encoding="utf-8")))

    # --- files ------------------------------------------------------------

    def save(self):
        self._write("state.json", json.dumps(self.state, ensure_ascii=False, indent=1))

    def _write(self, name: str, text: str):
        # Write beside it, then swap, so a crash can't leave half a file.
        tmp = self.data / (name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.data / name)

    def _add(self, role: str, content: str, kind: str = "talk"):
        entry = {"role": role, "content": content, "kind": kind}
        self.state["history"].append(entry)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with open(self.data / "transcript.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"time": stamp, **entry}, ensure_ascii=False) + "\n")

    def _system(self) -> str:
        parts = [(self.campaign_dir / "dm_instructions.md").read_text(encoding="utf-8")]
        if self.library and self.library.books:
            parts.append(BOOK_RULES.format(titles="; ".join(self.library.books)))
        campaign = self.campaign_dir / "campaign.md"
        if campaign.exists():
            parts.append(f"<campaign_file>\n{campaign.read_text(encoding='utf-8')}\n</campaign_file>")
        chronicle = self.data / "chronicle.md"
        if chronicle.exists():
            parts.append(
                "The chronicle covers play since the campaign file was written; where they "
                f"disagree, the chronicle is newer.\n<chronicle>\n{chronicle.read_text(encoding='utf-8')}\n</chronicle>"
            )
        return "\n\n".join(parts)

    # --- Claude -----------------------------------------------------------

    async def _call(self, messages: list):
        cache = {"type": "ephemeral", "ttl": "1h"}  # friends type slowly; 5 minutes is too short
        tools = [ROLL_TOOL]
        if self.library and self.library.books:
            tools += book_tools(list(self.library.books))
        try:
            response = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=16_000,
                system=[{"type": "text", "text": self._system(), "cache_control": cache}],
                messages=messages,
                tools=tools,
                output_config={"effort": self.effort},
                cache_control=cache,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError:
            raise DMError("Claude rejected the API key. Check ANTHROPIC_API_KEY in .env.")
        except anthropic.RateLimitError:
            raise DMError("Claude's rate limit was hit. Wait a minute, then use /go.")
        except anthropic.APIStatusError as e:
            if "credit balance" in str(e.message).lower():
                raise DMError("The Claude Console account is out of credits. Add some, then use /go.")
            raise DMError(f"Claude returned an error ({e.status_code}): {e.message}")
        except anthropic.APIConnectionError:
            raise DMError("Couldn't reach Claude. Check the internet connection, then use /go.")

        u = response.usage
        read, written = u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
        self.state["context_tokens"] = u.input_tokens + read + written
        if self.model in PRICES:
            p_in, p_out, p_read, p_write = PRICES[self.model]
            self.state["cost"] += (u.input_tokens * p_in + u.output_tokens * p_out
                                   + read * p_read + written * p_write) / 1_000_000
        if response.stop_reason == "refusal":
            raise DMError("Claude declined to continue from that message. Try /undo and rephrase it.")
        return response

    def _messages(self) -> list:
        return [{"role": e["role"], "content": e["content"]} for e in self.state["history"]]

    @staticmethod
    def _text(response) -> str:
        return "".join(b.text for b in response.content if b.type == "text").strip()

    async def take_turn(self, lines: list[str]) -> Turn:
        """Record what the players said and let the DM answer."""
        if lines:
            self._add("user", "\n".join(lines))
        elif not self.state["history"] or self.state["history"][-1]["role"] == "assistant":
            self._add("user", "[The players are ready. DM, please carry on with the scene.]")
        elif self.state["history"][-1]["kind"] == "dice":
            self._add("user", "[The players are ready. DM, please carry on with the scene.]")
        self.save()

        messages = self._messages()
        turn, log = Turn(None), []
        try:
            for step in range(MAX_TOOL_ROUNDS):
                response = await self._call(messages)
                if step == 0:  # later steps add lookups that won't be kept
                    context = self.state["context_tokens"]
                if response.stop_reason != "tool_use":
                    break
                # Mid-turn, Claude's blocks go back exactly as they came.
                messages.append({"role": "assistant", "content": response.content})
                results = [self._use_tool(b, turn, log) for b in response.content if b.type == "tool_use"]
                messages.append({"role": "user", "content": results})
            else:
                raise DMError("The DM got stuck in its dice and books. Use /go to try again.")
            self.state["context_tokens"] = context
            text = self._text(response)
            if not text:
                raise DMError("The DM came back with nothing to say. Use /go to try again.")
        finally:
            self.save()

        if text == WAITING and not log:
            return turn
        turn.text = text.replace(WAITING, "").strip() or None
        if turn.text:
            self._add("assistant", turn.text)
        if log:
            self._add("user", "[dice log] " + "; ".join(log), kind="dice")
        self.save()
        return turn

    def _use_tool(self, block, turn: Turn, log: list[str]) -> dict:
        if block.name == "roll_dice":
            return self._roll(block, turn, log)
        result, args = {"type": "tool_result", "tool_use_id": block.id}, block.input
        try:
            if block.name == "search_books":
                found = self.library.search(str(args["query"]), str(args.get("book", "")))
            elif block.name == "read_book":
                found = self.library.read(str(args["book"]), int(args["passage"]), int(args.get("count", 2)))
            else:
                raise BookError(f"There is no tool called {block.name}")
        except (BookError, KeyError, ValueError, TypeError) as e:
            return {**result, "content": f"Lookup failed: {e}", "is_error": True}
        return {**result, "content": found}

    @staticmethod
    def _roll(block, turn: Turn, log: list[str]) -> dict:
        result = {"type": "tool_result", "tool_use_id": block.id}
        try:
            reason, secret = str(block.input["reason"]), bool(block.input["secret"])
            total, breakdown = roll(str(block.input["expression"]))
        except (KeyError, ValueError) as e:
            return {**result, "content": f"Roll failed: {e}", "is_error": True}
        line = f"{reason}: {breakdown} = {total}"
        log.append(line + (" (secret)" if secret else ""))
        if secret:
            turn.secret_rolls += 1
        else:
            turn.open_rolls.append(line)
        return {**result, "content": line}

    async def _aside(self, request: str) -> str:
        """Ask something out of game without it becoming part of the story."""
        try:
            response = await self._call(self._messages() + [{"role": "user", "content": request}])
        finally:
            self.save()
        text = self._text(response)
        if response.stop_reason != "end_turn" or not text:
            raise DMError("That didn't come back complete. Please try again.")
        return text

    async def recap(self) -> str:
        return await self._aside(RECAP_REQUEST)

    async def compact_if_needed(self) -> bool:
        """Fold older play into chronicle.md. The full transcript is never deleted."""
        history = self.state["history"]
        cut = len(history) - KEEP_AFTER_COMPACT
        while 0 < cut < len(history) and not (
            history[cut]["role"] == "user" and history[cut]["kind"] == "talk"
        ):
            cut -= 1  # start the kept part at a player's message
        if self.state["context_tokens"] < self.compact_at or cut <= 0:
            return False
        chronicle = await self._aside(CHRONICLE_REQUEST)
        old = self.data / "chronicle.md"
        if old.exists():
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self._write(f"chronicle-{stamp}.md", old.read_text(encoding="utf-8"))
        self._write("chronicle.md", chronicle)
        self.state["history"] = history[cut:]
        self.state["context_tokens"] = 0
        self.save()
        return True

    def undo(self) -> bool:
        """Forget the last exchange, or player messages the DM hasn't answered."""
        h = self.state["history"]
        before = len(h)
        if h and h[-1]["kind"] == "dice":
            h.pop()
        if h and h[-1]["role"] == "assistant":
            h.pop()
        while h and h[-1]["role"] == "user" and h[-1]["kind"] == "talk":
            h.pop()
        self.save()
        return len(h) < before
