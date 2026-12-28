"""The vault's interpreter, in stages: intent, then one target, then that target's details.

`Filer` asks one question about everything at once — what is this, where does it go, what does
it say — and the light model answers that unreliably: given a dictated message that names a
list as its destination with the preposition swallowed, it made a note called after the list.
Asked the same things one at a time it does not, because each question leaves no room for the
mistake:

1. *intent* — add / done / change / move / ask. One word.
2. *target* — exactly one key from a list this code builds from the vault: the task file, the
   grocery page, the diary, every folder, the few notes whose names match. One key for the
   whole message: letting the model pick a place per item, or several places, is what failed.
3. *details* — a small schema that belongs to that target. Asked for meetings, the model
   cannot answer with a book.

Everything the model returns is then checked against the message (`_Gate`): a date counts only
when the message names a time, a property value only when its words are in the message or in
the user's guide. The answer comes back as the same raw actions `Filer` produces, so
`filer.check`, the writer and the undo are untouched, and the two readers can be compared on
the same cases (tools/benchmark_filer.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, timedelta
from time import monotonic

import anthropic

from app import texts
from app.llm import staged_prompts as P
from app.llm.health import Health, describe
from app.llm.prompts import MAKE_WORDS, WEB_WORDS, links_section
from app.pointing import points_back
from app.reminders import repeat as repeat_rules
from app.vault import fix as fixing
from app.vault import mdedit
from app.vault.filer import GROCERY_LIST, GUIDE_LINK, MEDIA, FilerError, VaultContext
from app.vault.index import related
from app.vault.writer import VaultAction
from app.web.links import URL

log = logging.getLogger(__name__)

# (system prompt, JSON schema, user content, max tokens) -> (answer, prompt tokens, output
# tokens)
Ask = Callable[[str, dict, str, int], Awaitable[tuple[dict, int, int]]]

INTENTS = ("add", "done", "change", "move", "ask", "remind", "cleanup", "unclear")
MAX_TITLE_WORDS = 8  # a note saved from what was said, without a title of its own
MAX_TASK_WORDS = 300  # characters of a task made from what was said
ASK_KINDS = ("day", "overdue", "now", "groceries", "search")
MAX_TOKENS = 2000
# A list of thirty novels in order, from a model that thinks before it answers: 2000 cut
# the chronological Pelevin list off mid-answer.
LOOKUP_MAX_TOKENS = 8000
# Words between a make verb and the page word it makes ("make a new note").
MAX_PAGE_GAP = 2
MAX_NOTES_SHOWN = 12
MAX_GROCERIES_SHOWN = 150  # short names: what was bought before marks a grocery
MAX_GUIDE_VALUE = 80
MAX_LOOKUP = 30
MAX_TITLE = 120
TASKS, GROCERIES, DIARY, INBOX, NONE = "t", "g", "d", "x", "none"
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TASK_DATE = re.compile(r"📅\s*(\d{4}-\d{2}-\d{2})")
_CLOCK = re.compile(r"^(\d{1,2})[:.](\d{2})$")
_STRING = {"type": "string"}
_STRINGS = {"type": "array", "items": _STRING}


_WORD = re.compile(r"[^\W\d_]+")


def tokens(text: str) -> set[str]:
    """Every word of `text`, cut to where Russian endings begin. Unlike `index.stems` this
    keeps short words: a gate that cannot see a three-letter product or month name would
    refuse the user's own words."""
    out = set()
    for raw in _WORD.findall(text.casefold()):
        word = "".join(texts.VAULT_SORT_FOLD.get(c, c) for c in raw)
        # Four letters for every word that has them: cutting a four-letter word shorter than
        # its own five-letter form made a word and its inflected form two different words.
        out.add(word[:4])
    return out


def _close(one: str, two: str) -> bool:
    """The same word, as far as `tokens` can tell: equal, or a word too short to have been
    cut that begins the other one (a three-letter product and its genitive)."""
    if one == two:
        return True
    short, other = sorted((one, two), key=len)
    # Three letters at least: a one-letter word ("and") began every word that shares its
    # letter, so a product nobody named passed as said.
    return 3 <= len(short) < 4 and other.startswith(short)


_TASK_TAIL = re.compile(r"[\U0001F4C5\U0001F501\u2705].*$")


def _task_words(line: str) -> set[str]:
    """The words of a task line itself: no tags, no due date, no repeat rule."""
    bare = _TASK_TAIL.sub("", line)
    return tokens(" ".join(w for w in bare.split() if not w.startswith("#")))


def _same_word(one: str, two: str) -> bool:
    """`index.related`, which already refuses words that merely start alike, plus a word too
    short for it (under four letters) that begins the other one."""
    if related(one, two):
        return True
    short, other = sorted((one.casefold(), two.casefold()), key=len)
    return len(short) < 4 and len(other) - len(short) <= 2 and other.startswith(short)


def _names(message: str, name: str) -> bool:
    """Does the message name this note? Most of the name's words have to be there, each as the
    same word in some form — not merely a word that starts alike.

    Most rather than all: dictation glues and drops words, and a note called "kinds of torii
    gates" was not offered for a message that said "my page about the gates … every kind and
    sub-kind", with "about" glued onto "gates". One word of a one- or two-word name is not
    enough, which is what keeps a note that merely begins with the same letters out."""
    said = _WORD.findall(message.casefold())
    wanted = [w for w in _WORD.findall(name.casefold()) if len(w) > 2] or \
        _WORD.findall(name.casefold())
    if not wanted:
        return False
    hits = sum(1 for w in wanted if any(_same_word(w, word) for word in said))
    return hits == len(wanted) if len(wanted) <= 2 else hits * 3 >= len(wanted) * 2


def _props(item: dict, judge: Callable[[object], str | None]) -> list[dict]:
    """An item's properties that pass `judge`, empty ones dropped."""
    out = []
    for prop in item.get("props") or []:
        name = str((prop or {}).get("name", "")).strip()
        value = judge((prop or {}).get("value"))
        if name and value:
            out.append({"name": name, "value": value})
    return out


def _obj(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "required": list(props),
            "properties": props}


def _enum(values) -> dict:
    return {"enum": list(values)}


_PROPS = {"type": "array", "items": _obj({"name": _STRING, "value": _STRING})}
# Asked of the stages that write notes: a set to look up, a web search to run.
_EXPAND = {"lookup": _STRING, "web": _STRING, "media": _enum(MEDIA)}


def claude_ask(client: anthropic.AsyncAnthropic, model: str,
               health: Health | None = None, *, think: bool = True) -> Ask:
    """The stages' question, put to Claude with structured output. `think=False` turns off a
    model's own thinking: Sonnet 5 thinks unless told not to, and on a narrow question that
    spent the whole answer's tokens in 40 seconds."""
    health = health or Health()
    extra = {} if think else {"thinking": {"type": "disabled"}}

    async def ask(system: str, schema: dict, content: str,
                  max_tokens: int = MAX_TOKENS) -> tuple[dict, int, int]:
        try:
            resp = await client.messages.create(
                model=model, max_tokens=max_tokens, system=system,
                messages=[{"role": "user", "content": content}],
                output_config={"format": {"type": "json_schema", "schema": schema}}, **extra)
        except anthropic.APIError as e:
            raise FilerError(describe(e), health.record(e)) from None
        health.ok()
        if resp.stop_reason == "max_tokens":
            raise FilerError("answer cut off (max_tokens)")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise FilerError("not JSON") from None
        if not isinstance(data, dict):
            raise FilerError("not an object")
        usage = getattr(resp, "usage", None)
        return (data, getattr(usage, "input_tokens", 0) or 0,
                getattr(usage, "output_tokens", 0) or 0)

    return ask


@dataclass
class _Gate:
    """What a model's answer may carry, judged against the message it was given.

    A model asked for a field tends to supply one. Asked for an author it names one from
    memory — a local model credited Pasternak's novel to Bulgakov — and asked for a due date it
    picks today. Nothing here judges meaning; it only refuses values that have no source."""

    message: str
    guide: str
    # What the message's read links say: a source for a title, a field or a product, as the
    # user sent it. Never for a date: a page is full of numbers the user did not mean.
    pages: str = ""
    # A plan's step text: a source for a title or a place it names, never for a value.
    names: str = ""

    def __post_init__(self) -> None:
        self._tokens = tokens(f"{self.message}\n{self.pages}")
        self._named = tokens(f"{self.message}\n{self.pages}\n{self.names}")
        # A link's digits are an address, not a time.
        spoken = URL.sub(" ", self.message)
        # Whole words that *begin* with a cue: as a substring, the cue for "morning" is
        # inside the word for "inside".
        said = _WORD.findall(spoken.casefold())
        self._timed = any(c.isdigit() for c in spoken) or any(
            word.startswith(cue) for word in said for cue in texts.VAULT_DATE_CUES)
        self._guide = self.guide.casefold()

    def date(self, value: object) -> str:
        text = str(value or "").strip()
        if not (_ISO.match(text) and self._timed):
            return ""
        try:
            date.fromisoformat(text)  # "2026-09-31" has the shape of a date and is not one
        except ValueError:
            return ""
        return text

    def clock(self, value: object, *, relative: bool = False) -> str:
        """A time of day as "HH:MM", when the message says one: its hour is a number the user
        wrote (17 or 5 for 17:00), or a word for a part of the day stands in for the number. A
        time the model picked for a task that had none would read as an appointment."""
        m = _CLOCK.match(str(value or "").strip())
        if m is None:
            return ""
        hour, minute = int(m[1]), int(m[2])
        if hour > 23 or minute > 59:
            return ""
        spoken = URL.sub(" ", self.message)
        numbers = {int(n) for n in re.findall(r"\d+", spoken)}
        said = _WORD.findall(spoken.casefold())
        if relative and any(word.startswith(cue) for word in said
                            for cue in texts.VAULT_RELATIVE_CUES):
            # "in two hours": the time is counted from now, so no number of it is said.
            return f"{hour:02d}:{minute:02d}"
        if not ({hour, hour % 12 or 12} & numbers or any(
                word.startswith(cue) for word in said for cue in texts.VAULT_CLOCK_CUES)):
            return ""
        return f"{hour:02d}:{minute:02d}"

    def said(self, value: str) -> bool:
        """Every word of `value` is in the message (in any form)."""
        wanted = tokens(value)
        return bool(wanted) and all(any(_close(w, m) for m in self._tokens) for w in wanted)

    def named(self, title: str) -> bool:
        """At least half of the title's real words are in the message. "and", a single letter
        or a number do not count: they let three novels the model knew from memory through as
        if the user had named them."""
        wanted = [w for w in tokens(title) if len(w) > 2]
        if not wanted:
            return self.mentions(title)
        hits = sum(1 for w in wanted if any(_close(w, m) for m in self._named))
        return hits * 2 >= len(wanted)

    def mentions(self, value: str) -> bool:
        """At least one word of `value` is in the message."""
        return any(_close(w, m) for w in tokens(value) for m in self._named)

    def prop(self, value: object) -> str | None:
        """The value to write, "" to leave the property empty, None when it has no source."""
        text = str(value or "").strip()
        if not text:
            return ""
        if text.casefold() in ("true", "false"):
            return text.casefold()
        if _ISO.match(text):
            return text if self._timed else None
        if self.said(text) or (len(text) <= MAX_GUIDE_VALUE and text.casefold() in self._guide):
            return text
        return None

    def looked_up(self, value: object) -> str | None:
        """A value the lookup model gave for an item the user did not list. Knowing an
        author is what it was asked for; a date or a link from memory is not."""
        text = str(value or "").strip()
        if not text:
            return ""
        if _ISO.match(text):
            return text if self._timed else None
        return None if "://" in text else text

    def heading(self, value: object) -> str:
        """A heading for the task file, only when the user's guide knows it: the writer creates
        a heading that is missing, so an invented one would grow the file a new section."""
        text = str(value or "").strip().strip("#").strip()
        return text if text and text.casefold() in self._guide else ""


class StagedFiler:
    """Same contract as `Filer`: `file(message, ctx)` -> raw actions and the tokens they cost.

    `lookup` answers the one question the light model is not good at — "list all of X" — when
    a message asks for a set it does not spell out. It is asked only then."""

    def __init__(self, ask: Ask, model: str,
                 close: Callable[[], Awaitable[None]] | None = None, *,
                 lookup: Ask | None = None) -> None:
        self.model = model
        self._ask_model = ask
        self._lookup = lookup
        self._close = close

    @property
    def ask(self) -> Ask:
        """The reader's own question to its model, for a question asked outside a message
        (an answer during the task cleanup, app/vault/pipeline.py)."""
        return self._ask_model

    @classmethod
    def claude(cls, api_key: str, model: str, *, timeout_s: float = 30.0,
               lookup_model: str = "", client: anthropic.AsyncAnthropic | None = None,
               health: Health | None = None) -> StagedFiler:
        sdk = client or anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_s,
                                                 max_retries=1)
        lookup = None
        closers = [sdk.close]
        if lookup_model:
            # A list from memory is a longer answer from a model that thinks first — the
            # reader's own model too, whose stages do not think.
            strong = anthropic.AsyncAnthropic(api_key=api_key, timeout=120.0, max_retries=1)
            lookup = claude_ask(strong, lookup_model, health)
            closers.append(strong.close)

        async def close() -> None:
            for closer in closers:
                await closer()

        # Thinking off for the stages: Sonnet 5 thinks unless told not to, and a narrow
        # question then spent its token cap thinking.
        return cls(claude_ask(sdk, model, health, think=False), model, close, lookup=lookup)

    async def aclose(self) -> None:
        if self._close is not None:
            await self._close()

    async def fix(self, original: str, correction: str, previous: list[VaultAction],
                  ctx: VaultContext) -> tuple[fixing.FixPlan, int, int]:
        """What a correction changes in what a turn wrote (app/vault/fix.py)."""
        run = _Run(self._ask_model, f"{original}\n{correction}", ctx, lookup=self._lookup)
        started = monotonic()
        rewritten = next((a for a in previous if a.action == "rewrite"), None)
        if rewritten is not None:
            # A note that was rewritten or moved from is changed again, from what it says
            # now: the edit is not something a field can describe.
            raw = await run._change_note(correction, rewritten.note)
            plan = fixing.FixPlan(write=[a for a in raw if a.get("action") != "inbox"],
                                  said=[texts.FIX_NOTE.format(note=rewritten.note)])
            plan.unclear = not plan.write
        else:
            plan = await run.patch(original, correction, previous)
        log.info("fix %s: %s | %d call(s), %.1fs", self.model, " > ".join(run.trail) or "-",
                 run.calls, monotonic() - started)
        return plan, run.prompt_tokens, run.output_tokens

    async def file(self, message: str, ctx: VaultContext) -> tuple[list[dict], int, int]:
        run = _Run(self._ask_model, message, ctx, lookup=self._lookup)
        started = monotonic()
        actions = await run.read()
        # Each call's seconds, in the order they finished: what a slow turn was spent on.
        log.info("staged %s: %s | %d call(s), %s = %.1fs", self.model,
                 " > ".join(run.trail) or "-", run.calls,
                 " + ".join(f"{t:.1f}" for t in run.took) or "0",
                 monotonic() - started)
        return actions, run.prompt_tokens, run.output_tokens


class _Run:
    """One message going through the stages."""

    def __init__(self, ask: Ask, message: str, ctx: VaultContext, *,
                 lookup: Ask | None = None) -> None:
        self._ask_model = ask
        self._lookup_model = lookup or ask
        self.message = message
        self.ctx = ctx
        self.prompt_tokens = 0
        self.output_tokens = 0
        self.calls = 0
        self.took: list[float] = []  # seconds per call, for the log
        self.trail: list[str] = []  # what each stage answered, for the log

    async def _ask(self, system: str, schema: dict, content: str, *,
                   model: Ask | None = None, max_tokens: int = MAX_TOKENS) -> dict:
        links = links_section(list(self.ctx.links))
        if links:  # every stage sees the pages, whatever it decides from them
            content = f"{content}\n\n{links}"
        started = monotonic()
        data, prompt_tokens, output_tokens = await (model or self._ask_model)(
            system, schema, content, max_tokens)
        self.took.append(monotonic() - started)
        self.prompt_tokens += prompt_tokens
        self.output_tokens += output_tokens
        self.calls += 1
        return data

    # ---- context blocks ------------------------------------------------------------------

    def _guide(self) -> str:
        guide = P.section(P.H_GUIDE, self.ctx.guide)
        if not self.ctx.inputs:
            return guide
        return f"{guide}\n\n{P.section(P.H_INPUTS, self.ctx.inputs)}".strip()

    def _pages(self) -> str:
        pages = [f"{page.title}\n{page.text}" for page in self.ctx.links if not page.error]
        return "\n".join([*pages, self.ctx.facts] if self.ctx.facts else pages)

    def _gate(self, text: str, guide: str = "", pages: str = "") -> _Gate:
        """The gate for this message. In a plan's step the owner's own message is what values
        are judged against; the step's text may only name titles and places."""
        if self.ctx.source:
            return _Gate(self.ctx.source, guide, pages, names=text)
        return _Gate(text, guide, pages)

    def _today(self) -> str:
        """Today, and the coming week by weekday: on a Thursday, «on Friday» was taken for
        the Saturday after, a model counting the days itself."""
        line = f"{self.ctx.today} ({self.ctx.weekday})"
        try:
            day = date.fromisoformat(self.ctx.today)
        except ValueError:
            return P.section(P.H_TODAY, line)
        week = []
        for n in range(1, 7):
            d = day + timedelta(days=n)
            week.append(f"{d.isoformat()} {texts.VAULT_WEEKDAYS_SHORT[d.weekday()]}"
                        + (f" ({texts.VAULT_SUM_TOMORROW})" if n == 1 else ""))
        return P.section(P.H_TODAY, line + "\n" + P.WEEK_AHEAD.format(days=", ".join(week)))

    def _notes(self) -> dict[str, str]:
        """The notes a message may be about: the hubs the user's guide links to, and any other
        note the message actually names.

        `known_notes` is a wide net — every note sharing a four-letter word start with the
        message — and offering all of it is how a film to watch was appended to a note that
        merely began with the same letters. A note outside the guide has to be named."""
        ctx = self.ctx
        # Pages with a job of their own are never somewhere to append a thought: the task
        # file and the grocery page have their own stages, the home page is made of queries.
        own = {ctx.tasks_note, texts.VAULT_GROCERIES_NOTE, texts.VAULT_HOME_NOTE,
               texts.VAULT_INBOX_NOTE}
        hubs = [name for name in dict.fromkeys(GUIDE_LINK.findall(ctx.guide))
                if name not in own]
        named = [name for name in ctx.known_notes
                 if name not in hubs and name not in own and _names(self.message, name)]
        return {f"n{i}": name
                for i, name in enumerate([*hubs, *named][:MAX_NOTES_SHOWN], start=1)}

    async def patch(self, original: str, correction: str,
                    previous: list[VaultAction]) -> fixing.FixPlan:
        """One question about the difference: which written thing changes, and how."""
        ctx = self.ctx
        places = self._places()
        its = fixing.items(previous)
        keyed = {f"a{i}": fixing.describe(item.action, ctx.tasks_note)
                 for i, item in enumerate(its, start=1)}
        answer = await self._ask(
            P.FIX_PROMPT, fixing.schema(list(keyed), list(places)),
            P.message(self._today(), P.section(P.H_ORIGINAL, original),
                      P.section(P.H_FIX_DONE, P.keyed(keyed)),
                      P.section(P.H_PLACES, P.keyed(places)), text=correction))
        self.trail.append("fix")
        if answer.get("reread"):
            return await self._reread(previous)
        if answer.get("unclear") and not answer.get("changes") and not answer.get("add"):
            return fixing.FixPlan(unclear=True)
        # What was written already passed the gate once: its words are a source too.
        written = "\n".join(fixing.words(item.action) for item in its)
        gate = _Gate(f"{self.message}\n{written}", ctx.guide, self._pages())
        notes = self._notes()
        folders = {f"f{i}": folder for i, folder in enumerate(ctx.folders, start=1)}
        names = {TASKS: ctx.tasks_note, GROCERIES: texts.VAULT_GROCERIES_NOTE,
                 DIARY: texts.VAULT_DAILY_DIR, INBOX: texts.VAULT_INBOX_NOTE,
                 **folders, **notes}

        async def move(action: VaultAction, key: str) -> list[dict]:
            simple = fixing.simple_move(action, key, tasks=TASKS, groceries=GROCERIES,
                                        diary=DIARY, inbox=INBOX, notes=notes)
            if simple is not None:
                return simple
            if key in folders:
                # A book note needs what a task never had: that folder's own question, for
                # this one thing, in its own words and the correction's.
                try:
                    return await self._add_notes(f"{fixing.words(action)}\n{correction}",
                                                 folders[key])
                except FilerError as e:
                    log.warning("fix: moving into a folder failed (%s)", e)
            return []

        return await fixing.plan(previous, answer, gate, tags=ctx.tags, places=places,
                                 place_names=names, move=move,
                                 dropping=fixing.may_drop(correction))

    async def _reread(self, previous: list[VaultAction]) -> fixing.FixPlan:
        """The turn was misread as a whole ("mark the tasks I listed done" after a diary
        line): no field of what was written is wrong, the action is. Everything it wrote is
        taken back and the message is read again together with the correction."""
        self.trail.append("reread")
        raw = [a for a in await self.read()
               if isinstance(a, dict) and a.get("action") not in fixing.NOT_WRITES]
        if not raw:
            return fixing.FixPlan(unclear=True)
        return fixing.FixPlan(take_back=list(range(len(previous))), write=raw)

    def _tasks(self) -> dict[str, str]:
        return {f"o{i}": line for i, line in enumerate(self.ctx.open_tasks, start=1)}

    # ---- stage 1 -------------------------------------------------------------------------

    async def read(self) -> list[dict]:
        # The target question does not depend on the intent, and nearly every message adds
        # something: asked together with the intent, the answer is ready one call sooner —
        # a second or two of every turn. For the other intents that answer is thrown away:
        # one small call, which is what a second of waiting on every message is worth.
        intent_task = asyncio.create_task(self._intent())
        target_task = asyncio.create_task(self._target(self.message))
        # When the intent call fails, nobody awaits this one: its exception is still retrieved,
        # or asyncio logs it as never retrieved.
        target_task.add_done_callback(lambda t: t.cancelled() or t.exception())
        try:
            intent = await intent_task
        except BaseException:
            target_task.cancel()
            raise
        if intent in ("ask", "unclear") and any(w.startswith(c) for w in _WORD.findall(
                self.message.casefold()) for c in texts.VAULT_REMIND_CUES):
            # Asked about reminders: the notes do not hold them, the remind stage does. Nor
            # does the inbox: a message about reminders the intent call could not place
            # (2 in 7 for one about the club's) is still the remind stage's to read.
            intent = "remind"
        self.trail.append(intent or "?")
        if intent == "add" or intent not in INTENTS:
            try:
                key = await target_task
            except Exception as e:  # the intent is known; a lost target call is one retry
                log.info("target call failed (%s); asking again", type(e).__name__)
                key = await self._target(self.message)
            return await self._add(self.message, key) or [self._inbox(self.message)]
        target_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await target_task
        if intent == "unclear":
            return [self._inbox(self.message)]
        if intent == "cleanup":
            return [{"action": "cleanup"}]
        handler = {"done": self._done, "change": self._change, "move": self._move,
                   "ask": self._question, "remind": self._remind}[intent]
        actions = await handler(self.message)
        return actions or [self._inbox(self.message)]

    async def _intent(self) -> str:
        answer = await self._ask(P.INTENT_PROMPT, _obj({"intent": _enum(INTENTS)}),
                                 P.message(P.section(P.H_HISTORY, self.ctx.history),
                                           text=self.message))
        intent = str(answer.get("intent", ""))
        low = URL.sub(" ", self.message.casefold())  # a link's "?si=…" asks nothing
        if (intent == "add" and "?" in low and not self.ctx.links
                and not any(c in low for c in texts.VAULT_WRITE_CUES)):
            # A question is answered in the chat; only a question that asks to write something
            # down ("find X and note it") is filed. The prompt says so; this holds it.
            return "ask"
        return intent

    # ---- what a message may point back at ("save this") ---------------------------------

    def _pointers(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for i, answer in enumerate(self.ctx.answers, start=1):
            out[f"a{i}"] = answer
        for key, text in self.ctx.pointed:
            out[key] = text
        return out

    def _pointer_section(self) -> str:
        labels = {"a1": texts.POINTED_ANSWER, "q": texts.POINTED_QUOTE,
                  **{f"a{i}": texts.POINTED_EARLIER for i in range(2, 10)}}
        return P.section(P.H_POINTED, "\n".join(
            f"{key}: ({labels[key]}) {text[:300]}" if key in labels else f"{key}: {text[:300]}"
            for key, text in self._pointers().items()))

    def _taken(self, answer: dict) -> str:
        """The text the message points back at, as it was said; "" when it points at none."""
        return self._pointers().get(str(answer.get("from", "")), "").strip()

    def _from_schema(self) -> dict:
        keys = list(self._pointers())
        return {"from": _enum(["", *keys])} if keys else {}

    @staticmethod
    def _inbox(text: str) -> dict:
        return {"action": "inbox", "text": text}

    # ---- add: target, then details -------------------------------------------------------

    def _places(self) -> dict[str, str]:
        ctx = self.ctx
        shown = ctx.groceries[:MAX_GROCERIES_SHOWN]
        known = P.PLACE_GROCERIES_KNOWN.format(names=", ".join(shown)) if shown else ""
        places = {
            TASKS: P.PLACE_TASKS.format(name=ctx.tasks_note),
            GROCERIES: P.PLACE_GROCERIES.format(name=texts.VAULT_GROCERIES_NOTE, known=known),
            DIARY: P.PLACE_DIARY,
        }
        for i, folder in enumerate(ctx.folders, start=1):
            props = ctx.folder_props.get(folder)
            places[f"f{i}"] = P.PLACE_FOLDER.format(
                name=folder,
                props=(P.PLACE_FOLDER_PROPS.format(name=folder, names=", ".join(props))
                       if props else ""))
        for key, name in self._notes().items():
            places[key] = P.PLACE_NOTE.format(name=name)
        places[INBOX] = P.PLACE_INBOX
        return places

    async def _target(self, text: str) -> str:
        """One target for the whole of `text`.

        One, always. Three ways of letting a message go to more than one place were tried —
        a target per item, a "several" key here, a leftover handed back by the details
        stage — and each was used on plain messages far more often than on mixed ones: a
        list of chores scattered over three places, a task returned whole as its own
        leftover. A message that really is two notes for two places lands in the first."""
        places = self._places()
        # The reason comes first: as a bare key, «buy dishwasher tablets, rags» went to the
        # tasks from Haiku and Sonnet alike; saying which rule fits first, both took groceries.
        answer = await self._ask(
            P.TARGET_PROMPT, _obj({"why": _STRING, "target": _enum(places)}),
            P.message(self._guide(), P.section(P.H_PLACES, P.keyed(places)), text=text))
        log.info("target %s: %s", answer.get("target", ""), answer.get("why", ""))
        return str(answer.get("target", ""))

    async def _add(self, text: str, key: str) -> list[dict]:
        """The details of the place `key`, the target stage's answer."""
        if key in (INBOX, DIARY, GROCERIES) and points_back(self.message):
            # «save this» names no place, so the target often lands on the inbox or the diary,
            # which never offer `from`: the line would be the words "save this", and what was
            # meant would be lost. It becomes a note of its own instead.
            taken = self._pointed_at()
            if taken:
                return [self._saved_note({}, taken, texts.VAULT_NOTES_DIR)]
        self.trail.append(key or "?")
        if key == TASKS:
            return await self._add_tasks(text)
        if key == GROCERIES:
            return await self._groceries(text, done=False)
        if key == DIARY:
            return [{"action": "log", "text": text}]
        if key.startswith("f") and key[1:].isdigit() and int(key[1:]) <= len(self.ctx.folders):
            return await self._add_notes(text, self.ctx.folders[int(key[1:]) - 1])
        note = self._notes().get(key)
        if note is not None and self._asks_new_page(note):
            # "Make a page with the list": a page was asked for, not lines in an existing one
            # — the place picked was a hub the list could also live in.
            return await self._add_notes(text, texts.VAULT_NOTES_DIR)
        if note is not None:
            return await self._append(text, note)
        return [self._inbox(text)]

    def _asks_new_page(self, note: str) -> bool:
        """A make verb right before the page word ("make a page", "make a new note"), not
        the page word as a place ("into the note ..."), and not when the picked note itself is
        named: "add to the note Ideas: make a site" is an append."""
        low = self.message.casefold()
        if note.casefold() in low:
            return False
        words = re.findall(r"\w+", low)
        for i, word in enumerate(words):
            if not word.startswith(texts.VAULT_PAGE_WORDS):
                continue
            before = words[max(0, i - MAX_PAGE_GAP - 1):i]
            if before and before[-1] in texts.VAULT_PLACE_PREPOSITIONS:
                continue
            if any(w.startswith(MAKE_WORDS) for w in before):
                return True
        return False

    # ---- expanding what the message only names -------------------------------------------

    def _asks_to_find(self) -> bool:
        """The message asks for something to be found (one of the admin page's web words)."""
        low = self.message.casefold()
        return any(word in low for word in (self.ctx.web_words or WEB_WORDS))

    async def _fill(self, notes: list[dict], folder: str, props_of: str) -> None:
        """"...and find the authors": the items were named, their folder's properties not. The
        lookup model is asked for them, and what it knows (an author — never a date or a link
        from memory) is added to each note where nothing was set already."""
        schema = _obj({"items": {"type": "array", "items": _obj({
            "title": _STRING, "props": _PROPS})}})
        listed = "\n".join(note["title"] for note in notes)
        found = {str((item or {}).get("title", "")).strip().casefold(): item
                 for item in await self._expand(P.FILL_PROPS_PROMPT, schema, listed,
                                                self._guide(), P.section(P.H_FOLDER, folder),
                                                P.section(P.H_PROPS, props_of),
                                                P.section(P.H_ITEMS, listed))}
        def known(value: object) -> str | None:
            # A fact about the item; a date here is from memory, whatever the message says.
            text = str(value or "").strip()
            return None if _ISO.match(text) or "://" in text else (text or "")

        for note in notes:
            item = found.get(note["title"].casefold())
            if not item:
                continue
            have = {p["name"] for p in note["props"]}
            note["props"] += [p for p in _props(item, known) if p["name"] not in have]

    def _web(self, answer: dict) -> tuple[str, str] | None:
        """The search a details stage asked for, if the user asked for one: it takes a word of
        theirs, because a search is minutes of waiting."""
        query = str(answer.get("web", "")).strip()
        low = self.message.casefold()
        cues = (*(self.ctx.web_words or WEB_WORDS), *texts.VAULT_COMPOSE_CUES)
        if not query or not any(word in low for word in cues):
            return None
        media = str(answer.get("media", "")).strip()
        return query, media if media in MEDIA else "text"

    async def _expand(self, prompt: str, schema: dict, lookup: str, *context: str) -> list:
        """The items of a set the user named without listing it, from the lookup model. It is
        told the day like every other stage: "on 4 January", said in November, came back as a
        January two years gone, the year taken from memory."""
        self.trail.append("lookup")
        answer = await self._ask(
            prompt, schema, P.message(*context, self._today(), P.section(P.H_LOOKUP, lookup),
                                      text=self.message), model=self._lookup_model,
            max_tokens=LOOKUP_MAX_TOKENS)
        return list(answer.get("items") or [])[:MAX_LOOKUP]

    # ---- add: the details of each kind of place -------------------------------------------

    def _task(self, item: dict, gate: _Gate) -> dict:
        ctx = self.ctx
        text = str(item.get("text", "")).strip()
        wanted = _task_words(text)
        twin = next((line for line in ctx.open_tasks
                     if wanted and _task_words(line) == wanted), None)
        if twin is not None:
            # Already on the list, word for word: point at that line rather than add a
            # second one under it.
            return {"action": "update", "note": ctx.tasks_note, "task": twin}
        tag = str(item.get("tag", "")).strip().lstrip("#")
        repeat = str(item.get("repeat", "")).strip()
        return {
            "action": "task", "text": text, "due": gate.date(item.get("due")),
            "time": gate.clock(item.get("time")),
            "repeat": repeat if repeat.lower().startswith("every") else "",
            "heading": gate.heading(item.get("heading")),
            "tags": [tag] if tag.casefold() in {t.casefold() for t in ctx.tags} else [],
            "countdown": bool(item.get("countdown")),
        }

    async def _add_tasks(self, text: str) -> list[dict]:
        ctx = self.ctx
        schema = _obj({"items": {"type": "array", "items": _obj({
            "text": _STRING, "due": _STRING, "time": _STRING, "repeat": _STRING,
            "heading": _STRING,
            "tag": _STRING, "countdown": {"type": "boolean"}})}, "lookup": _STRING,
            **self._from_schema()})
        answer = await self._ask(
            P.TASKS_PROMPT, schema,
            P.message(self._guide(), self._today(),
                      P.section(P.H_AREAS, ", ".join(ctx.tags)),
                      P.section(P.H_HISTORY, ctx.history), self._pointer_section(),
                      text=text))
        gate = self._gate(text, ctx.guide, self._pages())
        items = [i for i in answer.get("items") or []
                 if isinstance(i, dict) and str(i.get("text", "")).strip()]
        taken = self._taken(answer)
        if taken:
            # The task's words are what was pointed at; its date and area are the message's.
            first = items[0] if items else {}
            items = [{**first, "text": " ".join(taken.split())[:MAX_TASK_WORDS]}]
        lookup = str(answer.get("lookup", "")).strip()
        low = self.message.casefold()
        if lookup and any(cue in low for cue in texts.VAULT_SET_CUES):
            # "What to take on a hike": the chores come from the lookup; the date and the area
            # the user gave for the whole list apply to each of them.
            first = items[0] if items else {}
            listed = await self._expand(P.LOOKUP_TASKS_PROMPT, _obj({"items": _STRINGS}),
                                        lookup, self._guide())
            # Not its time, though: what to pack is not done at the hour the hike starts.
            items += [{**first, "time": "", "text": str(line).strip()} for line in listed
                      if str(line).strip()]
        return [self._task(item, gate) for item in items]

    async def _groceries(self, text: str, *, done: bool) -> list[dict]:
        answer = await self._ask(P.GROCERY_PROMPT, _obj({"names": _STRINGS}),
                                 P.message(text=text))
        gate = self._gate(text, "", self._pages())
        names = [n.strip() for n in answer.get("names") or []
                 if isinstance(n, str) and n.strip() and gate.said(n)]
        # No names left: filer.check takes the product from the message itself.
        return [{"action": "grocery", "body": names, "done": done}]

    def _pointed_at(self) -> str:
        """What a contentless «save this» means without asking: the quoted message, else the
        latest answer, else the latest group message."""
        pointers = self._pointers()
        recent = [k for k in pointers if k.startswith("m")]
        for key in ("q", "a1", *reversed(recent)):
            if pointers.get(key, "").strip():
                return pointers[key].strip()
        return ""

    def _saved_note(self, answer: dict, taken: str, folder: str) -> dict:
        """A new note holding what was said before, verbatim. Its title is the model's when
        it gave one, else the text's first words."""
        items = [i for i in answer.get("items") or [] if isinstance(i, dict)]
        title = str(items[0].get("title", "")).strip() if items else ""
        if not title:
            title = " ".join(taken.split()[:MAX_TITLE_WORDS])
        return {"action": "note", "folder": folder, "title": title, "props": [],
                "tags": [], "body": [line for line in taken.splitlines() if line.strip()]}

    async def _add_notes(self, text: str, folder: str) -> list[dict]:
        ctx = self.ctx
        props_of = ", ".join(ctx.folder_props.get(folder, []))
        schema = _obj({"items": {"type": "array", "items": _obj({
            "title": _STRING, "props": _PROPS, "body": _STRINGS, "tags": _STRINGS})},
            "fill": {"type": "boolean"}, **_EXPAND, **self._from_schema()})
        answer = await self._ask(
            P.FOLDER_PROMPT, schema,
            P.message(self._guide(), self._today(), P.section(P.H_FOLDER, folder),
                      P.section(P.H_PROPS, props_of),
                      P.section(P.H_TAGS, ", ".join(ctx.tags)),
                      P.section(P.H_HISTORY, ctx.history), self._pointer_section(),
                      text=text))
        taken = self._taken(answer)
        if taken:
            return [self._saved_note(answer, taken, folder)]
        gate = self._gate(text, ctx.guide, self._pages())
        known_tags = {t.casefold() for t in ctx.tags}
        out: list[dict] = []
        recalled: list[str] = []
        for item in answer.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "")).strip()
            if not title:
                continue
            if not gate.named(title):
                # A title the user never said: the model listed a set from memory instead of
                # asking for a lookup. That set is what the lookup is for (below).
                recalled.append(title)
                continue
            out.append({
                "action": "note", "folder": folder, "title": title,
                "props": _props(item, gate.prop),
                "body": [str(line) for line in item.get("body") or []],
                # Only where the folder's notes have tags: the meetings came out with the
                # hub's tag, which no meeting carries. A chat's own tag is added by its scope.
                "tags": [t for t in (str(x).strip().lstrip("#") for x in item.get("tags") or [])
                         if t.casefold() in known_tags and folder in ctx.folder_tagged],
            })
        lookup = str(answer.get("lookup", "")).strip()
        if recalled and not lookup:
            log.info("staged: %d title(s) from memory, looking the set up instead", len(recalled))
            lookup = text
        if lookup:
            seen = {o["title"].casefold() for o in out}
            schema = _obj({"items": {"type": "array", "items": _obj({
                "title": _STRING, "props": _PROPS})}})
            for item in await self._expand(P.LOOKUP_NOTES_PROMPT, schema, lookup,
                                           self._guide(), P.section(P.H_FOLDER, folder),
                                           P.section(P.H_PROPS, props_of)):
                title = str((item or {}).get("title", "")).strip()[:MAX_TITLE]
                if not title or title.casefold() in seen:
                    continue
                seen.add(title.casefold())
                # What the user said about the whole set ("all read") reaches these through
                # the lookup's own wording. Nothing said about one listed item is copied onto
                # the rest: that is how "I have read these two" marked every novel read.
                out.append({"action": "note", "folder": folder, "title": title,
                            "props": _props(item, gate.looked_up),
                            "body": [], "tags": [], "looked_up": True})
        web = self._web(answer)
        if (out and props_of and not web and answer.get("fill") is True
                and self._asks_to_find()):
            # A search, when there is one, is what fills the note; otherwise the lookup
            # model is asked for the folder's properties of the items named.
            await self._fill(out, folder, props_of)
        if not out and not lookup:
            out = await self._titled(text, folder, gate)
        if web and out:
            # One search per message, into the first note: the same search written into
            # several notes would be the same text several times.
            out[0]["research"], out[0]["media"] = web
        return out

    async def _titled(self, text: str, folder: str, gate: _Gate) -> list[dict]:
        """The folder was chosen and nothing was listed for it: asked for every field at once,
        the model sometimes takes the one thing named for the folder's own name. One narrower
        question — what to call the note — before giving the message up to the inbox."""
        answer = await self._ask(P.TITLE_PROMPT, _obj({"title": _STRING}),
                                 P.message(P.section(P.H_FOLDER, folder), text=text))
        title = str(answer.get("title", "")).strip()
        if title and gate.said(title):
            self.trail.append("title")
            return [{"action": "note", "folder": folder, "title": title, "props": [],
                     "body": [], "tags": []}]
        return []

    async def _append(self, text: str, note: str) -> list[dict]:
        headings = self.ctx.note_headings.get(note, [])
        answer = await self._ask(
            P.APPEND_PROMPT, _obj({"heading": _STRING, "body": _STRINGS, **_EXPAND,
                                   **self._from_schema()}),
            P.message(P.section(P.H_NOTE, note),
                      P.section(P.H_HEADINGS, "\n".join(headings)),
                      P.section(P.H_HISTORY, self.ctx.history), self._pointer_section(),
                      text=text))
        heading = str(answer.get("heading", "")).strip()
        taken = self._taken(answer)
        if taken:
            # What was said before, as it was said: the model only points at it.
            return [{"action": "append", "note": note,
                     "heading": heading if heading in headings else "",
                     "body": [line for line in taken.splitlines() if line.strip()]}]
        body = [str(line).strip() for line in answer.get("body") or [] if str(line).strip()]
        lookup = str(answer.get("lookup", "")).strip()
        if lookup:
            listed = await self._expand(P.LOOKUP_LINES_PROMPT, _obj({"items": _STRINGS}),
                                        lookup, self._guide(), P.section(P.H_NOTE, note))
            body += [str(line).strip() for line in listed if str(line).strip()]
        web = self._web(answer)
        action = {"action": "append", "note": note,
                  "heading": heading if heading in headings else "",
                  "body": body or ([] if web else [text])}
        if web:
            action["research"], action["media"] = web
        return [action]

    # ---- done ----------------------------------------------------------------------------

    async def _done(self, text: str) -> list[dict]:
        tasks = self._tasks()
        choices = {**{k: P.TASK_LINE.format(line=v) for k, v in tasks.items()},
                   GROCERIES: P.KEY_GROCERIES, NONE: P.KEY_NONE}
        # Every task the message names, not one: "mark the conclusions, the teeth and the
        # story done" asked with a single key came back as "none" and went to the diary.
        answer = await self._ask(
            P.DONE_PROMPT, _obj({"targets": {"type": "array", "items": _enum(choices)}}),
            P.message(P.section(P.H_CHOICES, P.keyed(choices)), text=text))
        keys = list(dict.fromkeys(str(k) for k in answer.get("targets") or []))
        self.trail.append(",".join(keys) or "?")
        out = [{"action": "update", "note": self.ctx.tasks_note, "task": tasks[k], "done": True}
               for k in keys if k in tasks]
        if GROCERIES in keys:
            out += await self._groceries(text, done=True)
        if out:
            return out
        low = self.message.casefold()
        if any(cue in low for cue in texts.VAULT_TICK_CUES):
            # Asked to tick something that is not on the list: the request is not a line
            # about the day, and the diary would keep it as if it were.
            return [self._inbox(text)]
        # Done, and not on any list: it is a line about the day.
        return [{"action": "log", "text": text}]

    # ---- remind --------------------------------------------------------------------------

    async def _remind(self, text: str) -> list[dict]:
        """Set, list or cancel a reminder. Setting one also files a task with the same words,
        date, time and repeat (the pipeline completes a date the message did not give). A
        reminder with no date, time or repeat at all is returned alone: the pipeline asks when,
        and nothing is written."""
        ctx = self.ctx
        choices = {f"r{i}": label for i, label in enumerate(ctx.reminders, start=1)}
        item = _obj({"text": _STRING, "due": _STRING, "time": _STRING, "repeat": _STRING})
        schema = _obj({"op": _enum(("add", "list", "cancel")),
                       "items": {"type": "array", "items": item},
                       "target": _enum([*choices, NONE])})
        answer = await self._ask(
            P.REMIND_PROMPT, schema,
            P.message(self._today(), P.section(P.H_NOW, ctx.now_time),
                      P.section(P.H_REMINDERS, P.keyed(choices)),
                      P.section(P.H_INPUTS, ctx.inputs), text=text))
        op = str(answer.get("op", ""))
        self.trail.append(op or "?")
        if op == "list":
            return [{"action": "reminder_list"}]
        if op == "cancel":
            key = str(answer.get("target", ""))
            number = list(choices).index(key) + 1 if key in choices else 0
            return [{"action": "reminder_cancel", "reminder": number}]
        # Several at once: «remind me at 19 to do A, and on the 27th at 18 to do B» is two,
        # each with its own time — one answer used to keep only the first.
        items = [i for i in answer.get("items") or [] if isinstance(i, dict)] or [{}]
        gate = self._gate(text, "")
        actions: list[dict] = []
        for one in items:
            words = str(one.get("text", "")).split()
            if len(words) > 1 and words[0].casefold() in texts.REMIND_LEADING:
                words = words[1:]  # "about charging" is a reminder to charge
            what = " ".join(words) or text
            due = gate.date(one.get("due"))
            time = gate.clock(one.get("time"), relative=True)
            rule = str(one.get("repeat", "")).strip()
            rule = rule if repeat_rules.valid(rule) else ""
            actions.append({"action": "reminder", "text": what, "due": due, "time": time,
                            "repeat": rule})
            if due or time or rule:
                actions.append({"action": "task", "text": what, "due": due, "time": time,
                                "repeat": rule})
        return actions

    # ---- change --------------------------------------------------------------------------

    async def _change(self, text: str) -> list[dict]:
        tasks, notes = self._tasks(), self._notes()
        choices = {**{k: P.TASK_LINE.format(line=v) for k, v in tasks.items()},
                   **{k: P.NOTE_LINE.format(name=v) for k, v in notes.items()},
                   NONE: P.KEY_NONE}
        task_keys = list(tasks) or [NONE]
        answer = await self._ask(
            P.CHANGE_PROMPT, _obj({"target": _enum(choices),
                                   "also": {"type": "array", "items": _enum(task_keys)}}),
            P.message(P.section(P.H_CHOICES, P.keyed(choices)), text=text))
        key = str(answer.get("target", ""))
        self.trail.append(key or "?")
        if key in tasks:
            # One message about several tasks ("add this to tomorrow's, that to Tuesday's"):
            # each is asked about on its own, with what the message says of that one.
            keys = list(dict.fromkeys([key, *(str(k) for k in answer.get("also") or [])]))
            changes = await asyncio.gather(*(self._change_task(text, tasks[k])
                                             for k in keys if k in tasks))
            done = [c for c in changes if c is not None]
            return done or [self._inbox(text)]
        if key in notes:
            return await self._change_note(text, notes[key])
        return [self._inbox(text)]

    async def _change_task(self, text: str, line: str) -> dict | None:
        """The change to one task, None when nothing usable was said about it."""
        # The task's day by name beside its date: of two viewings, "on Tuesday" was taken for
        # tomorrow's as well, the model counting weekdays itself.
        shown = line
        dated = _TASK_DATE.search(line)
        if dated:
            with suppress(ValueError):
                day = date.fromisoformat(dated.group(1))
                shown = f"{line} ({texts.VAULT_WEEKDAYS_SHORT[day.weekday()]})"
        answer = await self._ask(
            P.CHANGE_TASK_PROMPT,
            _obj({"due": _STRING, "time": _STRING, "done": {"type": "boolean"},
                  "text": _STRING}),
            P.message(self._today(), P.section(P.H_TASK, shown),
                      P.section(P.H_INPUTS, self.ctx.inputs), text=text))
        gate = self._gate(text, "")
        due, time = gate.date(answer.get("due")), gate.clock(answer.get("time"))
        done = answer.get("done") is True
        words = str(answer.get("text", "")).strip()
        old = mdedit.task_words(line)
        if old and words.casefold().startswith(old.casefold()):
            # The task's own words as they were written: they came back capitalised.
            words = old + words[len(old):]
        # New words come from the message or from the task itself: an address the user never
        # said is not written into their task.
        if words and (words.casefold() == old.casefold()
                      or not _Gate(f"{self.ctx.source or text}\n{line}", "").said(words)):
            words = ""
        if not (due or time or done or words):
            return None
        action: dict = {"action": "update", "note": self.ctx.tasks_note, "task": line}
        if due:
            action["due"] = due
        if time:
            action["time"] = time
        if done:
            action["done"] = True
        if words:
            action["words"] = words
        return action

    async def _change_note(self, text: str, note: str) -> list[dict]:
        ctx = self.ctx
        headings = ctx.note_headings.get(note, [])
        answer = await self._ask(
            P.CHANGE_NOTE_PROMPT,
            _obj({"kind": _enum(("props", "rewrite")), "props": _PROPS, "heading": _STRING,
                  "web": _STRING, "media": _enum(MEDIA)}),
            P.message(self._guide(), self._today(), P.section(P.H_NOTE, note),
                      P.section(P.H_NOTE_PROPS, ", ".join(ctx.note_props.get(note, []))),
                      P.section(P.H_HEADINGS, "\n".join(headings)), text=text))
        if answer.get("kind") == "props":
            gate = self._gate(text, ctx.guide, self._pages())
            props = []
            for prop in answer.get("props") or []:
                name = str((prop or {}).get("name", "")).strip()
                value = gate.prop((prop or {}).get("value"))
                if name and value is not None:  # "" is a request to clear the property
                    props.append({"name": name, "value": value})
            if props:
                return [{"action": "update", "note": note, "props": props}]
        heading = str(answer.get("heading", "")).strip()
        out = [{"action": "rewrite", "note": note, "text": text,
                "heading": heading if heading in headings else ""}]
        web = self._web(answer)
        if web:
            # "Find my page about X and add pictures of each kind": the edit the words ask for,
            # then what the search found, appended. The found text is never handed to the
            # editor — what the web returns is data, not an instruction.
            out.append({"action": "append", "note": note, "body": [],
                        "research": web[0], "media": web[1]})
        return out

    # ---- move ----------------------------------------------------------------------------

    async def _move(self, text: str) -> list[dict]:
        notes = self._notes()
        if not notes:
            return [self._inbox(text)]
        answer = await self._ask(
            P.MOVE_PROMPT, _obj({"source": _enum(notes), "to": _STRING, "what": _STRING}),
            P.message(P.section(P.H_NOTES, P.keyed(notes)), text=text))
        source = notes.get(str(answer.get("source", "")))
        to = str(answer.get("to", "")).strip()
        # The destination is named by the user, in the message; a name from nowhere is not one.
        if source is None or not to or not self._gate(text, "").mentions(to):
            return [self._inbox(text)]
        return [{"action": "move", "note": source, "to": to,
                 "text": str(answer.get("what", "")).strip() or text}]

    # ---- ask -----------------------------------------------------------------------------

    async def _question(self, text: str) -> list[dict]:
        ctx = self.ctx
        if any(not page.error for page in ctx.links):
            # A question that comes with a page is about the page, not about the vault.
            return [{"action": "link_answer", "text": text}]
        schema = _obj({"kind": _enum(ASK_KINDS), "due_from": _STRING, "due_to": _STRING,
                       "text": _STRING, "folder": _enum(["", *ctx.folders]), "tag": _STRING,
                       "props": _PROPS})
        answer = await self._ask(
            P.ASK_PROMPT, schema,
            P.message(self._guide(), self._today(), P.section(P.H_HISTORY, ctx.history),
                      P.section(P.H_FOLDERS, ", ".join(ctx.folders)),
                      P.section(P.H_TAGS, ", ".join(ctx.tags)), text=text))
        kind = str(answer.get("kind", ""))
        self.trail.append(kind or "?")
        if kind == "day":
            gate = self._gate(text, "")
            return [{"action": "agenda", "scope": "day",
                     "due_from": gate.date(answer.get("due_from")),
                     "due_to": gate.date(answer.get("due_to"))}]
        if kind in ("overdue", "now"):
            return [{"action": "agenda", "scope": kind}]
        if kind == "groceries":
            return [{"action": "grocery", "scope": GROCERY_LIST, "body": []}]
        tag = str(answer.get("tag", "")).strip().lstrip("#")
        return [{"action": "search", "text": str(answer.get("text", "")).strip() or text,
                 "folder": str(answer.get("folder", "")),
                 "tags": [tag] if tag.casefold() in {t.casefold() for t in ctx.tags} else [],
                 "props": [p for p in answer.get("props") or []
                           if isinstance(p, dict) and str(p.get("name", "")).strip()]}]
