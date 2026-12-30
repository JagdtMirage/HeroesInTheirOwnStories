"""Run with: uv run python tests/test_all.py   (no Discord or Claude account needed)"""
import asyncio, json, sys, tempfile, shutil
from pathlib import Path
from types import SimpleNamespace as NS
sys.path.insert(0, str(Path(__file__).parent.parent))
from aiohttp import web
import anthropic, discord
import bot as B
from dice import roll
from engine import Engine, DMError
from books import Library

ROOT = Path(__file__).parent.parent
seen, script = [], []

def text(t): return {"content": [{"type": "text", "text": t}], "stop_reason": "end_turn"}
def tool(**i): return {"content": [{"type": "thinking", "thinking": "", "signature": "sig"},
    {"type": "tool_use", "id": "toolu_1", "name": "roll_dice", "input": i}], "stop_reason": "tool_use"}

async def handler(request):
    seen.append(await request.json())
    r = script.pop(0)
    if "status" in r:
        return web.json_response({"type": "error", "error": {"type": "x", "message": r["message"]}}, status=r["status"])
    return web.json_response({"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "stop_sequence": None,
        "usage": {"input_tokens": r.get("tokens", 100), "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}, **r})

class Chan:
    id = 5
    def __init__(self): self.sent = []
    async def send(self, t): assert len(t) <= 2000; self.sent.append(t)
    def typing(self):
        class C:
            async def __aenter__(s): pass
            async def __aexit__(s, *a): pass
        return C()

def msg(chan, content, uid=1, name="Sam", is_bot=False, embeds=(), mentions=()):
    return NS(channel=chan, author=NS(id=uid, bot=is_bot, display_name=name), clean_content=content,
              embeds=list(embeds), mentions=list(mentions))

async def main():
    for _ in range(200):
        assert 1 <= roll("d20")[0] <= 20 and 5 <= roll("2d6 + 3")[0] <= 15 and 1 <= roll("2d20kh1")[0] <= 20
    assert roll("10-3")[0] == 7
    for bad in ("", "2d", "hello", "1d20++2", "999d6", "1d6 2d6", "2d20kh3"):
        try: roll(bad)
        except ValueError: pass
        else: raise AssertionError(bad)

    app = web.Application(); app.router.add_post("/v1/messages", handler)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    client = anthropic.AsyncAnthropic(api_key="test", base_url=url, max_retries=0)
    tmp = Path(tempfile.mkdtemp()); shutil.copytree(ROOT / "campaign", tmp / "campaign")
    (tmp / "campaign" / "campaign.md").write_text("The Duke is a vampire.", encoding="utf-8")
    e = Engine(tmp, client=client)

    # Dice loop: blocks return unchanged, history stays plain text, secret rolls stay hidden
    script[:] = [tool(expression="1d20+4", reason="Goblin attacks", secret=False),
                 tool(expression="1d20", reason="Stealth of assassin", secret=True), text("The goblin lunges!")]
    t = await e.take_turn(["Sam: I open the door"])
    assert t.text == "The goblin lunges!" and len(t.open_rolls) == 1 and t.secret_rolls == 1
    assert "vampire" in seen[0]["system"][0]["text"] and seen[1]["messages"][1]["content"][0]["signature"] == "sig"
    assert [h["kind"] for h in e.state["history"]] == ["talk", "talk", "dice"]
    # Silence
    script[:] = [text("[waiting]")]
    assert (await e.take_turn(["Ana: brb"])).text is None and e.state["history"][-1]["role"] == "user"
    # Append-only: each request extends the last, so caching works
    assert seen[3]["messages"][:1] == seen[0]["messages"]
    # Undo unanswered lines, then the full exchange
    assert e.undo() and len(e.state["history"]) == 3
    assert e.undo() and not e.state["history"] and not e.undo()
    # API failure keeps the message; /go retries it without duplicating
    script[:] = [{"status": 400, "message": "Your credit balance is too low"}, text("ok")]
    try: await e.take_turn(["Sam: hi"]); raise AssertionError
    except DMError as x: assert "out of credits" in str(x)
    await e.take_turn([]); assert len(e.state["history"]) == 2
    # Refusal
    script[:] = [{"content": [], "stop_reason": "refusal"}]
    try: await e.take_turn(["Sam: x"]); raise AssertionError
    except DMError: pass
    e.undo()
    # Compaction and reload
    for i in range(10):
        script[:] = [{**text(f"r{i}"), "tokens": 70000 if i == 9 else 10}]; await e.take_turn([f"Sam: m{i}"])
    script[:] = [text("# Chronicle\nAll of it.")]
    assert await e.compact_if_needed() and e.state["history"][0]["role"] == "user" and len(e.state["history"]) == 12
    assert not await e.compact_if_needed()
    e = Engine(tmp, client=client); assert len(e.state["history"]) == 12 and "All of it" in e._system()
    print("engine ok")

    # Books: a stand-in Open Notebook
    hits = []
    srcs = {"source:a": ("Monsters", "GOBLIN\nArmor Class 15\n" + "filler words here\n" * 200 + "PURPLE WORM\nArmor Class 18, tunnel-\ner bite\n" + "more filler\n" * 200),
            "source:b": ("Rules", "Grappling needs a free hand.\n" * 5), "source:c": ("Blank", "")}
    async def nb(request):
        hits.append(request.path_qs)
        if request.headers.get("Authorization") != "Bearer pw": return web.json_response({}, status=401)
        if request.path == "/api/notebooks": return web.json_response([{"id": "notebook:x", "name": " Tavern "}])
        if request.path == "/api/sources":
            assert request.query["notebook_id"] == "notebook:x"
            return web.json_response([{"id": i, "title": t[0], "updated": "1"} for i, t in srcs.items()])
        return web.json_response({"full_text": srcs[request.path.split("/")[-1]][1]})
    app2 = web.Application(); app2.router.add_get("/api/{x:.*}", nb); r2 = web.AppRunner(app2); await r2.setup()
    s2 = web.TCPSite(r2, "127.0.0.1", 0); await s2.start()
    u2 = f"http://127.0.0.1:{s2._server.sockets[0].getsockname()[1]}"
    lib = Library(tmp / "data" / "books", u2, "pw", "tavern"); await lib.load()
    assert list(lib.books) == ["Monsters", "Rules"]
    first = lib.search("purple worms armor").split("\n\n")[0]; assert "PURPLE WORM" in first and "tunneler" in first
    assert "Grappling" in lib.search("grappling", "rules") and "Nothing" in lib.search("zzz")
    hits.clear(); lib = Library(tmp / "data" / "books", u2 + "/", "pw", "notebook:x"); await lib.load()
    assert hits == ["/api/sources?limit=100&notebook_id=notebook:x", "/api/sources/source:c"], hits
    bad = Library(tmp / "data" / "books", u2, "wrong", "tavern"); await bad.load(); assert len(bad.books) == 2  # saved copies
    await r2.cleanup(); off = Library(tmp / "data" / "books", u2, "pw", "tavern"); await off.load(); assert len(off.books) == 2
    e.library = lib; size = len(e.state["history"])
    def use(name, **i): return {**tool(**i), "content": [{"type": "tool_use", "id": "toolu_9", "name": name, "input": i}]}
    script[:] = [{**use("search_books", query="purple worm", book=""), "tokens": 50}, use("read_book", book="Rules", passage=99, count=1), {**text("It erupts!"), "tokens": 90000}]
    t = await e.take_turn(["Sam: we dig"]); assert t.text == "It erupts!" and not t.open_rolls
    assert "PURPLE WORM" in str(seen[-2]["messages"][-1]) and "is_error" in str(seen[-1]["messages"][-1])
    assert len(seen[-1]["tools"]) == 3 and "Monsters; Rules" in seen[-1]["system"][0]["text"]
    assert len(e.state["history"]) == size + 2 and e.state["context_tokens"] == 50
    print("books ok")

    # Discord side
    b = B.DMBot(e, 5, 0.2, 99, "!"); chan = Chan(); b.get_channel = lambda i: chan
    me = NS(id=7); type(b).user = property(lambda s: me)
    await b.on_message(msg(chan, "!check stealth")); await b.on_message(msg(chan, "// pizza?"))
    await b.on_message(msg(chan, "spam", uid=50, is_bot=True)); assert not b.pending
    e.state["characters"]["1"] = "Kael"
    script[:] = [text("A long tale. " * 400)]; n = len(seen)
    await b.on_message(msg(chan, "I sneak in")); await asyncio.sleep(.1)
    emb = discord.Embed(title="Kael makes a Stealth check!", description="1d20 (14) + 5 = 19")
    await b.on_message(msg(chan, "", uid=99, is_bot=True, embeds=[emb])); await asyncio.sleep(.15)
    assert len(seen) == n  # the timer restarted
    await asyncio.sleep(1)
    last = seen[-1]["messages"][-1]["content"]; last = last if isinstance(last, str) else last[0]["text"]
    assert len(seen) == n + 1 and "Sam (playing Kael): I sneak in" in last and "= 19" in last, last
    assert len(chan.sent) >= 3
    e.state["mode"] = "manual"; await b.on_message(msg(chan, "hm")); await asyncio.sleep(.4); assert len(seen) == n + 1
    script[:] = [text("Yes?")]; await b.on_message(msg(chan, "DM?", mentions=[me])); await asyncio.sleep(.5)
    assert chan.sent[-1] == "Yes?"
    assert {c.name for c in b.tree.get_commands()} == {"go", "iam", "mode", "undo", "recap", "usage"}
    [c.to_dict(b.tree) for c in b.tree.get_commands()]
    print("discord side ok")
    await runner.cleanup(); shutil.rmtree(tmp)
asyncio.run(main())
