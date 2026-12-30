# Claude DM

A Discord bot that runs your campaign with Claude as Dungeon Master, alongside Avrae. It runs as a service in a small Ubuntu container on Proxmox.

You play by typing in the channel. After a short quiet, the DM answers everyone at once. It reads Avrae's results, rolls its own dice for monsters, and remembers the campaign between sessions.

## 1. Create the Discord bot

1. Open <https://discord.com/developers/applications>, choose **New Application** and name it.
2. On the **Bot** page, turn on **Message Content Intent**. Choose **Reset Token** and keep the token for step 5.
3. On **OAuth2 > URL Generator**, tick the scopes `bot` and `applications.commands`, then the permissions **View Channels**, **Send Messages** and **Read Message History**. Open the link it makes and add the bot to your server.
4. If the game channel is private, add the bot to it in the channel's permissions. Avrae must be in the same channel.
5. In Discord, turn on **Settings > Advanced > Developer Mode**. Right-click the game channel and choose **Copy Channel ID**.

## 2. Get a Claude API key

Create a key at <https://platform.claude.com>. This is a Claude Console account, separate from claude.ai, with its own billing. Leave auto-reload off if you want your balance to be a hard spending limit.

## 3. Bring the campaign over

A bot can't join an existing claude.ai chat, so the chat writes a handoff that the bot reads as its memory. Paste this into the original chat:

> We're moving this campaign to a new Dungeon Master who can't see this chat. Write a complete handoff in Markdown, as one file, so they can continue without the players noticing a change. Include: setting, tone and your narration style; house rules and rulings; each player and their character (class, level, stats, HP, inventory, gold, spells, conditions, personality, backstory, goals); every NPC with voice, attitude and what they know; places; the full story so far in order; open threads, clues and promises; and the current scene in detail, ending with your last few messages word for word. Finish with a section titled DM ONLY holding every secret, plan and hidden fact. Be thorough: anything you leave out is lost.

Save the answer as `campaign.md`. **It contains spoilers**, so copy it without reading the end. If the chat was in a Project with instructions or files that matter, add those too.

## 4. Create the Ubuntu container in Proxmox

1. Under **local > CT Templates > Templates**, download **ubuntu-26.10-standard** (the amd64 one, for Intel and AMD machines).
2. Choose **Create CT**: keep **Unprivileged container** and **Nesting** ticked (the service needs nesting), 1 core, 1024 MB memory, 8 GB disk, and your usual bridge (normally `vmbr0`) with DHCP.
3. Under **Options**, turn on **Start at boot**, then start the container.

The bot only makes outgoing connections. Don't forward any ports to it.

## 5. Install

From the folder on your PC that holds `claude-dm.tar.gz` and `campaign.md`:

    scp claude-dm.tar.gz campaign.md root@PROXMOX-ADDRESS:/root/

In the Proxmox host's shell, using your container's number in place of 105:

    pct push 105 /root/claude-dm.tar.gz /root/claude-dm.tar.gz
    pct push 105 /root/campaign.md /root/campaign.md
    pct enter 105

Then inside the container:

    cd /root
    tar xzf claude-dm.tar.gz --no-same-owner
    bash claude-dm/deploy/install.sh
    cp campaign.md /opt/claude-dm/campaign/campaign.md
    chown root:claudedm /opt/claude-dm/campaign/campaign.md
    chmod 640 /opt/claude-dm/campaign/campaign.md
    nano /opt/claude-dm/.env
    systemctl restart claude-dm
    journalctl -u claude-dm -f

(On an Alpine container, run `sh claude-dm/deploy/install-alpine.sh` instead. There the service commands are `rc-service claude-dm restart` and `tail -f /var/log/claude-dm.log`.)

In `.env`, fill in the Discord token, API key and channel ID. The log should say the bot "is at the table".

In Discord, each player runs `/iam` with their character's name. Then `/go` starts the scene.

## Playing

| In the channel | What happens |
|---|---|
| Just type | The DM answers after 12 quiet seconds; typing resets the wait |
| `!check stealth`, `!roll 1d20+5` | Avrae rolls, and the DM reads the result |
| `// text` or `(( text` | Out of character: the DM never sees it |
| Mention the bot, or `/go` | The DM answers now |
| `/mode manual` | The DM answers only when mentioned or on `/go` |
| `/undo` | The DM forgets the last exchange. The Discord messages stay |
| `/recap` | A spoiler-free reminder |
| `/usage` | Estimated cost so far |

Anyone who can type in the channel can play, and spends your API credit.

## Looking after it

- **Change how the DM behaves:** edit `/opt/claude-dm/campaign/dm_instructions.md`. It applies from the next message.
- **Memory:** when play gets long, older messages are folded into `/opt/claude-dm/data/chronicle.md` (spoilers). You can correct facts there. `data/transcript.jsonl` keeps everything word for word.
- **Books:** set the `OPEN_NOTEBOOK_` lines in `.env` to let the DM look things up in your Open Notebook sources. The bot copies their text to `data/books` when it starts, so restart it after adding a book. To test: `cd /opt/claude-dm && runuser -u claudedm -- .venv/bin/python books.py grappling`
- **Back up:** include the container in a Proxmox backup job, or copy `/opt/claude-dm/data`, `campaign` and `.env`.
- **Change model or cost:** edit `.env`, then `systemctl restart claude-dm`.
- **Update the bot:** unpack the new version and run the installer again. Your settings, campaign and history are kept.
- Messages sent while the bot is off are not picked up later.
