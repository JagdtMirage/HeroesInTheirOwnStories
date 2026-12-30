"""Honest dice for the DM: 2d6+3, 1d20+5, 2d20kh1+4, 4d6kl3-1 ..."""
import re
import secrets

_TERM = re.compile(r"([+-]?)(?:(\d*)d(\d+)(?:k([hl])(\d+))?|(\d+))")


def roll(expression: str) -> tuple[int, str]:
    """Return (total, breakdown). Raises ValueError on anything it can't read."""
    text = re.sub(r"\s+", "", expression.lower())
    pos, total, parts = 0, 0, []
    while pos < len(text):
        m = _TERM.match(text, pos)
        if not m or (pos > 0 and not m[1]):
            raise ValueError(f"Can't read dice expression {expression!r}")
        sign = -1 if m[1] == "-" else 1
        if m[6]:
            value, shown = int(m[6]), m[6]
        else:
            count, sides = int(m[2] or 1), int(m[3])
            if not (1 <= count <= 100 and 1 <= sides <= 1000):
                raise ValueError("Use 1-100 dice with 1-1000 sides")
            rolls = [secrets.randbelow(sides) + 1 for _ in range(count)]
            kept = rolls
            if m[4]:
                keep = int(m[5])
                if not 1 <= keep <= count:
                    raise ValueError("Can't keep that many dice")
                kept = sorted(rolls, reverse=m[4] == "h")[:keep]
            value = sum(kept)
            shown = f"{m[0].lstrip('+-')} ({', '.join(map(str, rolls))})"
        total += sign * value
        parts.append((("- " if sign < 0 else "+ ") if parts or sign < 0 else "") + shown)
        pos = m.end()
    if not parts:
        raise ValueError("Empty dice expression")
    return total, " ".join(parts)
