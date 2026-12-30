"""Discord side of the Claude DM. On the VM it runs as the claude-dm service."""
import asyncio
import logging
import os
import sys
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv

import books
from engine import DMError, Engine

log = logging.getLogger("claude-dm")
ROOT = Path(__file__).parent
OOC = ("//", "((")  # messages starting like this never reach the DM


def split_message(text: str, limit: int = 1900) -> list[str]:
    """Discord caps messages at 2000 characters; break at paragraphs, lines, then words."""
    chunks = []
    while len(text) > limit:
        cut = max(text.rfind("\n\n", 0, limit), 0) or max(text.rfind("\n", 0, limit), 0) \
            or max(text.rfind(" ", 0, limit), 0) or limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return [c for c in [*chunks, text] if c]


def avrae_text(message) -> str:
    """Avrae answers in plain text or embeds, depending on the command. Read both."""
    parts = [message.clean_content]
    for e in message.embeds:
        parts += [e.author.name if e.author else None, e.title, e.description]
        parts += [f"{f.name}: {f.value}" for f in e.fields]
        parts.append(e.footer.text if e.footer else None)
    return "\n".join(p for p in parts if p)


class DMBot(discord.Client):
    def __init__(self, engine: Engine, channel_id: int, quiet: float, avrae_id: int, prefix: str):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.engine, self.channel_id, self.quiet = engine, channel_id, quiet
        self.avrae_id, self.prefix = avrae_id, prefix
        self.pending: list[str] = []
        self.timer: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.tree = app_commands.CommandTree(self)
        add_commands(self)

    async def setup_hook(self):
        if self.engine.library:
            await self.engine.library.load()
        channel = await self.fetch_channel(self.channel_id)
        self.tree.copy_global_to(guild=channel.guild)
        await self.tree.sync(guild=channel.guild)

    async def on_ready(self):
        log.info("%s is at the table. Mode: %s", self.user, self.engine.state["mode"])

    async def on_interaction(self, interaction: discord.Interaction):
        p = interaction.app_permissions
        log.info("Received /%s (game channel: %s, bot may view: %s, send: %s)",
                 (interaction.data or {}).get("name"), interaction.channel_id == self.channel_id,
                 p.view_channel, p.send_messages)

    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        log.info("Finished /%s", command.name)

    # --- listening ----------------------------------------------------------

    async def on_message(self, message: discord.Message):
        if message.channel.id != self.channel_id or message.author == self.user:
            return
        if message.author.bot:
            if message.author.id != self.avrae_id:
                return
            text = avrae_text(message)
            line = f"[Avrae] {text}"
        else:
            text = message.clean_content.strip()
            if text.startswith(OOC) or text.startswith(self.prefix):
                return  # out-of-character, or an Avrae command whose result will follow
            character = self.engine.state["characters"].get(str(message.author.id))
            name = message.author.display_name
            line = f"{name} (playing {character}): {text}" if character else f"{name}: {text}"
        if not text:
            return
        self.pending.append(line)
        if self.user in message.mentions and not message.author.bot:
            self.schedule(0)
        elif self.engine.state["mode"] == "auto":
            self.schedule(self.quiet)

    async def on_typing(self, channel, user, when):
        # Someone is still writing: give them time to finish.
        if channel.id == self.channel_id and not user.bot and self.timer and not self.timer.done():
            self.schedule(self.quiet)

    def schedule(self, delay: float):
        if self.timer:
            self.timer.cancel()
        self.timer = asyncio.create_task(self._after(delay))

    async def _after(self, delay: float):
        await asyncio.sleep(delay)
        self.timer = None  # from here on, new messages start a new timer instead of cancelling this
        if self.pending:
            await self.run_turn()

    # --- answering ----------------------------------------------------------

    async def run_turn(self, force: bool = False):
        channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
        async with self.lock:
            lines, self.pending = self.pending, []
            if not lines and not force:
                return
            try:
                async with channel.typing():
                    turn = await self.engine.take_turn(lines)
                rolls = [f"🎲 {r}" for r in turn.open_rolls]
                if turn.secret_rolls:
                    rolls.append("🎲 *The DM rolls behind the screen.*")
                for chunk in split_message("\n".join(rolls)) + split_message(turn.text or ""):
                    await channel.send(chunk)
                if await self.engine.compact_if_needed():
                    log.info("Older play was folded into data/chronicle.md")
            except DMError as e:
                await channel.send(f"⚠️ {e}")
            except Exception:
                log.exception("Turn failed")
                await channel.send("⚠️ Something went wrong. Details are in the bot's log; /go tries again.")


def add_commands(bot: DMBot):
    def here(interaction: discord.Interaction) -> bool:
        return interaction.channel_id == bot.channel_id

    def command(name, description):
        def wrap(fn):
            cmd = app_commands.Command(name=name, description=description, callback=fn)
            cmd.add_check(here)
            bot.tree.add_command(cmd)
            return fn
        return wrap

    @bot.tree.error
    async def on_error(interaction, error):
        if isinstance(error, app_commands.CheckFailure):
            text = "The DM only works in the game channel."
        else:
            log.error("Command failed", exc_info=error)
            text = "Something went wrong. Details are in the bot's log."
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(text, ephemeral=True)

    @command("go", "The DM answers now")
    async def go(interaction: discord.Interaction):
        await interaction.response.send_message("The DM considers...", ephemeral=True)
        if bot.timer:
            bot.timer.cancel()
        await bot.run_turn(force=True)

    @command("iam", "Tell the DM which character you play")
    async def iam(interaction: discord.Interaction, character: str):
        bot.engine.state["characters"][str(interaction.user.id)] = character
        bot.engine.save()
        await interaction.response.send_message(f"{interaction.user.display_name} is playing **{character}**.")

    @command("mode", "When the DM answers: by itself, or only on /go or an @mention")
    @app_commands.choices(when=[
        app_commands.Choice(name="auto - after a short quiet", value="auto"),
        app_commands.Choice(name="manual - only /go or @mention", value="manual"),
    ])
    async def mode(interaction: discord.Interaction, when: app_commands.Choice[str]):
        bot.engine.state["mode"] = when.value
        bot.engine.save()
        if when.value == "manual" and bot.timer:
            bot.timer.cancel()
        await interaction.response.send_message(f"DM mode: **{when.name}**")

    @command("undo", "The DM forgets the last exchange")
    async def undo(interaction: discord.Interaction):
        await interaction.response.defer()
        async with bot.lock:
            waiting, bot.pending = bool(bot.pending), []
            done = waiting or bot.engine.undo()
        await interaction.followup.send(
            "Rewound. The DM has forgotten the last exchange." if done else "Nothing left to undo.")

    @command("recap", "What happened recently, without spoilers")
    async def recap(interaction: discord.Interaction):
        await interaction.response.defer()
        try:
            async with bot.lock:
                text = await bot.engine.recap()
        except DMError as e:
            text = f"⚠️ {e}"
        for chunk in split_message(text):
            await interaction.followup.send(chunk)

    @command("usage", "Estimated Claude cost so far")
    async def usage(interaction: discord.Interaction):
        s = bot.engine.state
        await interaction.response.send_message(
            f"About **${s['cost']:.2f}** so far on {bot.engine.model}. The Claude Console has the exact figure.",
            ephemeral=True)


def fail(message: str):
    print(message, file=sys.stderr)
    sys.exit(78)  # tells systemd that restarting won't help


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    load_dotenv(ROOT / ".env")
    env = lambda key, default="": (os.environ.get(key) or default).strip()

    missing = [k for k in ("DISCORD_TOKEN", "ANTHROPIC_API_KEY", "CHANNEL_ID") if not env(k)]
    if missing:
        fail(f"Fill in {', '.join(missing)} in the .env file, then start again.")
    if not env("CHANNEL_ID").isdigit():
        fail("CHANNEL_ID should be a long number. Right-click the channel > Copy Channel ID.")
    if not (ROOT / "campaign" / "campaign.md").exists():
        log.warning("No campaign/campaign.md yet: the DM will not know your story (README, step 3).")

    engine = Engine(ROOT, model=env("MODEL", "claude-opus-5-6"), effort=env("EFFORT", "medium"),
                    compact_at=int(env("COMPACT_AT_TOKENS", "60000")),
                    library=books.from_env(ROOT / "data" / "books"))
    bot = DMBot(engine, int(env("CHANNEL_ID")), float(env("QUIET_SECONDS", "12")),
                int(env("AVRAE_ID", "261302296103747584")), env("AVRAE_PREFIX", "!"))
    try:
        bot.run(env("DISCORD_TOKEN"), log_handler=None)
    except discord.LoginFailure:
        fail("Discord rejected DISCORD_TOKEN. Reset the token in the Developer Portal and paste the new one.")
    except discord.PrivilegedIntentsRequired:
        fail("Turn on 'Message Content Intent' on the Bot page of the Developer Portal, then start again.")
    except (discord.Forbidden, discord.NotFound):
        fail("The bot can't see that channel. Check CHANNEL_ID, and that the bot was invited and can view it.")


if __name__ == "__main__":
    main()
