"""Reminders set, listed and cancelled by message: the remind stage, the pipeline, Undo."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import texts
from app.audit.store import AuditStore
from app.chats import ChatRef, ChatScope
from app.reminders.store import ReminderStore
from app.reminders.timing import first_due
from app.vault.index import VaultIndex
from app.vault.pipeline import VaultPipeline
from app.vault.staged import StagedFiler
from app.vault.writer import VaultWriter
from tests.test_vault_scoped_pipeline import Script

TZ = ZoneInfo("Europe/Athens")
NOW = datetime(2026, 10, 15, 21, 0)  # a Thursday evening, local wall clock
ME = ChatRef(chat_id=42, user_id=1, event_id=None, owner=True)


def local(*a) -> datetime:
    return datetime(*a, tzinfo=TZ)


def test_first_due_fills_in_what_the_message_left_out():
    now = local(2026, 10, 15, 21, 0)
    assert first_due("2026-10-16", "", "", now) == local(2026, 10, 16, 9, 0)  # 09:00
    assert first_due("", "22:30", "", now) == local(2026, 10, 15, 22, 30)  # later today
    assert first_due("", "18:00", "", now) == local(2026, 10, 16, 18, 0)  # passed: tomorrow
    assert first_due("2026-10-15", "18:00", "", now) is None  # a dated moment already past
    assert first_due("", "08:00", "every week on Monday", now) == local(2026, 10, 19, 8, 0)
    assert first_due("", "", "every day", now) == local(2026, 10, 16, 9, 0)


@pytest.fixture
def setup(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / f"{texts.VAULT_TASKS_NOTE}.md").write_text("## дом\n\n- [ ] счета #home\n",
                                                         encoding="utf-8")
    db = tmp_path / "bot.sqlite"
    audit = AuditStore(db)
    audit.migrate()
    audit.close()
    store = ReminderStore(db)
    index = VaultIndex(vault)
    index.refresh()
    yield index, store
    store.close()


def pipe(index, store, script, **kw) -> VaultPipeline:
    return VaultPipeline(index, VaultWriter(index, now=lambda: NOW),
                         StagedFiler(script, "haiku"), now=lambda: NOW, reminders=store,
                         zone="Europe/Athens", **kw)


def add(text, due="", time="", repeat="") -> Script:
    return Script(INTENT_PROMPT={"intent": "remind"},
                  REMIND_PROMPT={"op": "add", "items": [{"text": text, "due": due,
                                                          "time": time, "repeat": repeat}],
                                 "target": "none"})


async def test_a_reminder_is_stored_and_its_task_filed_with_the_same_date(setup):
    index, store = setup
    turn = await pipe(index, store, add("купить хлеб", due="2026-10-16")).handle(
        "напомни завтра купить хлеб", chat=ME)
    [reminder] = store.pending(42)
    assert reminder.text == "купить хлеб" and reminder.due_at == local(2026, 10, 16, 9, 0)
    assert turn.reminders == [reminder.id]
    assert "- [ ] купить хлеб 📅 2026-10-16" in index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    # The task's own line, then the reminder's.
    said = texts.REMIND_SET.format(when="завтра в 09:00", text="купить хлеб")
    assert said in turn.reply_line()


async def test_a_repeating_reminder_gets_its_first_date_and_a_repeating_task(setup):
    index, store = setup
    await pipe(index, store, add("зарядка", time="08:00", repeat="every week on Monday")).handle(
        "напоминай каждый понедельник в 8 про зарядку", chat=ME)
    [reminder] = store.pending(42)
    assert reminder.due_at == local(2026, 10, 19, 8, 0) and reminder.repeat == \
        "every week on Monday"
    assert "08:00 зарядка 🔁 every week on Monday 📅 2026-10-19" in index.read(
        f"{texts.VAULT_TASKS_NOTE}.md")


async def test_with_no_time_at_all_it_asks_when_and_writes_nothing(setup):
    index, store = setup
    before = index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    turn = await pipe(index, store, add("купить хлеб")).handle("напомни купить хлеб", chat=ME)
    assert turn.reply_line() == texts.REMIND_WHEN and store.pending() == []
    assert index.read(f"{texts.VAULT_TASKS_NOTE}.md") == before


async def test_a_moment_already_past_is_refused_with_its_task(setup):
    index, store = setup
    before = index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    turn = await pipe(index, store, add("позвонить", due="2026-10-15", time="18:00")).handle(
        "напомни сегодня в 18 позвонить", chat=ME)
    assert turn.reply_line().startswith(texts.REMIND_PAST.split("{")[0])
    assert store.pending() == [] and index.read(f"{texts.VAULT_TASKS_NOTE}.md") == before


async def test_in_two_hours_is_counted_from_now(setup):
    index, store = setup
    await pipe(index, store, add("выключить духовку", time="23:00")).handle(
        "напомни через 2 часа выключить духовку", chat=ME)
    assert store.pending(42)[0].due_at == local(2026, 10, 15, 23, 0)


async def test_list_and_cancel_by_key(setup):
    index, store = setup
    store.add(42, 1, "купить хлеб", local(2026, 10, 16, 9, 0))
    store.add(42, 1, "позвонить маме", local(2026, 10, 17, 9, 0))
    script = Script(INTENT_PROMPT={"intent": "remind"},
                    REMIND_PROMPT={"op": "list", "items": [], "target": "none"})
    listed = (await pipe(index, store, script).handle("какие напоминания", chat=ME)).reply_line()
    assert listed.startswith(texts.REMIND_LIST) and "позвонить маме" in listed
    assert "купить хлеб" in script.shown[-1]  # the stage is shown the chat's reminders

    script = Script(INTENT_PROMPT={"intent": "remind"},
                    REMIND_PROMPT={"op": "cancel", "items": [], "target": "r2"})
    turn = await pipe(index, store, script).handle("отмени про маму", chat=ME)
    assert turn.reply_line() == texts.REMIND_CANCELLED.format(text="позвонить маме")
    assert [r.text for r in store.pending(42)] == ["купить хлеб"]


async def test_in_a_group_a_member_cancels_only_their_own(setup):
    index, store = setup
    store.add(-100, 501, "печенье", local(2026, 10, 16, 9, 0))
    scope = ChatScope(chat_id=-100, rights=frozenset({"remind"}), tag="клуб", folder="Клуб")
    script = Script(INTENT_PROMPT={"intent": "remind"},
                    REMIND_PROMPT={"op": "cancel", "items": [], "target": "r1"})
    bob = ChatRef(chat_id=-100, user_id=502, owner=False)
    turn = await pipe(index, store, script).scoped(scope).handle("отмени печенье", chat=bob)
    assert turn.reply_line() == texts.SCOPE_NOT_YOURS and len(store.pending(-100)) == 1


CLUB = ChatScope(chat_id=-100, rights=frozenset({"remind"}), tag="клуб", folder="Клуб")
TITLES = {-100: "кнуб"}.get


def list_script() -> Script:
    return Script(INTENT_PROMPT={"intent": "remind"},
                  REMIND_PROMPT={"op": "list", "items": [], "target": "none"})


async def test_the_owners_private_chat_lists_every_chats_reminders_with_the_chats_name(setup):
    """The owner's private chat is master of all: «какие есть напоминания» there listed only
    the private chat's own, and the club's «писательский чекпоинт» could not be found."""
    index, store = setup
    store.add(42, 1, "купить хлеб", local(2026, 10, 16, 9, 0))
    store.add(-100, 1, "приближается писательский чекпоинт", local(2027, 1, 10, 9, 0),
              repeat="every year")
    script = list_script()
    listed = (await pipe(index, store, script, chat_title=TITLES).handle(
        "какие вообще есть напоминания", chat=ME)).reply_line()
    assert "купить хлеб" in listed and "приближается писательский чекпоинт" in listed
    club_line = next(ln for ln in listed.splitlines() if "чекпоинт" in ln)
    assert "кнуб" in club_line  # another chat's reminder says whose it is
    assert "кнуб" not in next(ln for ln in listed.splitlines() if "хлеб" in ln)
    # The remind stage is shown them too, so «отмени чекпоинт кнуба» can name it.
    assert "чекпоинт" in script.shown[-1] and "кнуб" in script.shown[-1]


async def test_a_group_still_sees_only_its_own_reminders(setup):
    index, store = setup
    store.add(42, 1, "купить хлеб", local(2026, 10, 16, 9, 0))
    store.add(-100, 1, "печенье", local(2026, 10, 16, 9, 0))
    member = ChatRef(chat_id=-100, user_id=501, owner=False)
    script = list_script()
    listed = (await pipe(index, store, script, chat_title=TITLES).scoped(CLUB).handle(
        "какие напоминания", chat=member)).reply_line()
    assert "печенье" in listed and "хлеб" not in listed and "хлеб" not in script.shown[-1]
    # The owner writing in the group is still in the group: its own reminders only.
    owner_there = ChatRef(chat_id=-100, user_id=1, owner=True)
    listed = (await pipe(index, store, list_script(), chat_title=TITLES).scoped(CLUB).handle(
        "какие напоминания", chat=owner_there)).reply_line()
    assert "печенье" in listed and "хлеб" not in listed


async def test_the_owner_cancels_a_groups_reminder_from_the_private_chat(setup):
    index, store = setup
    store.add(42, 1, "купить хлеб", local(2026, 10, 16, 9, 0))
    store.add(-100, 501, "печенье", local(2026, 10, 17, 9, 0))
    script = Script(INTENT_PROMPT={"intent": "remind"},
                    REMIND_PROMPT={"op": "cancel", "items": [], "target": "r2"})
    turn = await pipe(index, store, script, chat_title=TITLES).handle(
        "отмени печенье в кнубе", chat=ME)
    assert turn.reply_line() == texts.REMIND_CANCELLED.format(text="печенье")
    assert store.pending(-100) == [] and len(store.pending(42)) == 1


async def test_a_group_without_the_right_cannot_set_one(setup):
    index, store = setup
    scope = ChatScope(chat_id=-100, rights=frozenset({"ask", "tasks"}), tag="клуб",
                      folder="Клуб")
    member = ChatRef(chat_id=-100, user_id=501, owner=False)
    turn = await pipe(index, store, add("печенье", due="2026-10-16")).scoped(scope).handle(
        "напомни завтра про печенье", chat=member)
    assert store.pending() == [] and texts.SCOPE_KINDS["reminder"] in turn.reply_line()


# ---- through the orchestrator ------------------------------------------------------------------

from tests.test_orchestrator import (  # noqa: E402
    CHAT,
    USER,
    bot,  # noqa: F401 (a fixture)
    staged_bot,  # noqa: F401 (a fixture)
)


async def test_undo_cancels_the_reminder_and_takes_the_task_back(staged_bot, tmp_path):  # noqa: F811
    store = ReminderStore(staged_bot.db)
    staged_bot.vault._reminders = store
    staged_bot.vault._zone = TZ
    staged_bot.script.answers.update(
        INTENT_PROMPT={"intent": "remind"},
        REMIND_PROMPT={"op": "add", "items": [{"text": "купить хлеб", "due": "2026-09-23",
                                               "time": "", "repeat": ""}], "target": "none"})
    reply = await staged_bot.orch.handle_text(CHAT, USER, "напомни завтра купить хлеб")
    assert len(store.pending(CHAT)) == 1 and reply.undo_id
    assert "купить хлеб" in staged_bot.index.read(f"{texts.VAULT_TASKS_NOTE}.md")

    undone = await staged_bot.orch.handle_callback(CHAT, USER, f"u:{reply.undo_id}")
    assert undone.text == texts.UNDONE and store.pending() == []
    assert "купить хлеб" not in staged_bot.index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    store.close()


async def test_a_question_about_reminders_is_the_remind_stages(setup):
    index, store = setup
    store.add(42, 1, "купить хлеб", local(2026, 10, 16, 9, 0))
    script = Script(INTENT_PROMPT={"intent": "ask"},
                    REMIND_PROMPT={"op": "list", "items": [], "target": "none"})
    turn = await pipe(index, store, script).handle("какие у меня напоминания?", chat=ME)
    assert turn.reply_line().startswith(texts.REMIND_LIST)


async def test_an_unclear_message_about_reminders_is_the_remind_stages_too(setup):
    """«не в выводах, а напоминания в контексте чата кнуба» was read as unclear 2 times in 7
    and filed into the inbox; a message about reminders is the remind stage's to read."""
    index, store = setup
    store.add(-100, 1, "приближается писательский чекпоинт", local(2027, 1, 10, 9, 0))
    script = Script(INTENT_PROMPT={"intent": "unclear"},
                    REMIND_PROMPT={"op": "list", "items": [], "target": "none"})
    turn = await pipe(index, store, script, chat_title=TITLES).handle(
        "не в выводах, а напоминания в контексте чата кнуба", chat=ME)
    assert turn.reply_line().startswith(texts.REMIND_LIST) and turn.writes == []


async def test_about_is_not_part_of_what_to_remind(setup):
    index, store = setup
    await pipe(index, store, add("про зарядку", time="08:00", repeat="every day")).handle(
        "напоминай каждый день в 8 про зарядку", chat=ME)
    assert store.pending(42)[0].text == "зарядку"


def test_a_date_that_does_not_exist_is_not_a_date():
    from app.vault.staged import _Gate

    assert _Gate("напомни 31 сентября", "").date("2026-09-31") == ""
    assert _Gate("напомни 30 сентября", "").date("2026-09-30") == "2026-09-30"
    assert first_due("2026-02-30", "", "", local(2026, 1, 1, 9, 0)) is None


async def test_today_without_a_time_after_nine_asks_when(setup):
    index, store = setup
    turn = await pipe(index, store, add("позвонить", due="2026-10-15")).handle(
        "напомни сегодня позвонить", chat=ME)
    assert turn.reply_line() == texts.REMIND_WHEN and store.pending() == []


def test_a_reminder_set_while_the_task_write_failed_is_still_reported():
    from app.vault.pipeline import VaultTurn

    turn = VaultTurn(error="PermissionError", reminders=[5], answer="⏰ Напомню завтра: x")
    assert "⏰ Напомню завтра: x" in turn.reply_line()


async def _remind_then_fix(vault_bot, change: dict, correction: str):
    """«напомни завтра в 19:00 купить хлеб», then Fix with `change` to its task."""
    store = ReminderStore(vault_bot.db)
    vault_bot.vault._reminders = store
    vault_bot.vault._zone = TZ
    vault_bot.script.answers.update(
        INTENT_PROMPT={"intent": "remind"},
        REMIND_PROMPT={"op": "add", "items": [{"text": "купить хлеб", "due": "2026-09-23",
                                               "time": "19:00", "repeat": ""}],
                       "target": "none"})
    first = await vault_bot.orch.handle_text(CHAT, USER, "напомни завтра в 19:00 купить хлеб")
    assert len(store.pending(CHAT)) == 1
    vault_bot.script.answers["FIX_PROMPT"] = {"changes": [{"key": "a1", "prop": "", "to": "",
                                                     **change}],
                                        "add": [], "unclear": False}
    await vault_bot.orch.handle_callback(CHAT, USER, f"f:{first.undo_id}")
    return store, await vault_bot.orch.handle_text(CHAT, USER, correction)


async def test_a_fix_of_the_task_s_words_fixes_the_reminder_and_undo_still_cancels_it(
        staged_bot):  # noqa: F811
    store, fixed = await _remind_then_fix(
        staged_bot, {"op": "set", "field": "text", "value": "купить хлеб и молоко"},
        "купить хлеб и молоко")

    [reminder] = store.pending(CHAT)
    assert reminder.text == "купить хлеб и молоко"
    assert reminder.due_at == local(2026, 9, 23, 19, 0)  # the time is left as it was
    assert texts.REMIND_SET.format(when="завтра в 19:00", text="купить хлеб и молоко") \
        in fixed.text
    await staged_bot.orch.handle_callback(CHAT, USER, f"u:{fixed.undo_id}")
    assert store.pending() == []
    store.close()


async def test_a_fix_of_the_task_s_date_moves_the_reminder_at_the_same_time(
        staged_bot):  # noqa: F811
    store, fixed = await _remind_then_fix(
        staged_bot, {"op": "set", "field": "due", "value": "2026-09-25"}, "на пятницу")

    [reminder] = store.pending(CHAT)
    assert reminder.due_at == local(2026, 9, 25, 19, 0) and reminder.text == "купить хлеб"
    assert "📅 2026-09-25" in staged_bot.index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    assert "купить хлеб" in fixed.text and "19:00" in fixed.text
    store.close()


async def test_a_fix_that_drops_the_task_cancels_the_reminder(staged_bot):  # noqa: F811
    store, fixed = await _remind_then_fix(
        staged_bot, {"op": "drop", "field": "", "value": ""}, "убери это")

    assert store.pending() == []
    assert texts.REMIND_CANCELLED.format(text="купить хлеб") in fixed.text
    store.close()


async def test_a_fix_of_the_time_moves_the_task_s_time_and_the_reminder(
        staged_bot):  # noqa: F811
    """«не в 19, а в 20»: the time in front of the task's words and the reminder, both."""
    store, fixed = await _remind_then_fix(
        staged_bot, {"op": "set", "field": "time", "value": "20:00"}, "не в 19, а в 20")

    [reminder] = store.pending(CHAT)
    assert reminder.due_at == local(2026, 9, 23, 20, 0) and reminder.text == "купить хлеб"
    tasks = staged_bot.index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    assert "20:00 купить хлеб" in tasks and "19:00" not in tasks
    assert texts.REMIND_SET.format(when="завтра в 20:00", text="купить хлеб") in fixed.text
    store.close()


async def test_a_time_the_correction_does_not_say_is_not_set(staged_bot):  # noqa: F811
    store, fixed = await _remind_then_fix(
        staged_bot, {"op": "set", "field": "time", "value": "21:00"}, "попозже")

    [reminder] = store.pending(CHAT)
    assert reminder.due_at == local(2026, 9, 23, 19, 0)
    assert "21:00" not in staged_bot.index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    store.close()


async def test_one_message_sets_each_of_its_reminders(setup):
    """«напомни сегодня в 19:00 заняться выводами, а 27 числа в 18:00 — дизайном шагомера»:
    one answer kept only the first; each item is its own reminder, with its own task."""
    index, store = setup
    script = Script(INTENT_PROMPT={"intent": "remind"}, REMIND_PROMPT={
        "op": "add", "target": "none", "items": [
            {"text": "заняться выводами", "due": "2026-10-16", "time": "19:00", "repeat": ""},
            {"text": "заняться дизайном шагомера", "due": "2026-10-27", "time": "18:00",
             "repeat": ""}]})

    turn = await pipe(index, store, script).handle(
        "напомни завтра в 19:00 заняться выводами, а 27 числа в 18:00 заняться дизайном "
        "шагомера", chat=ME)

    assert sorted(r.text for r in store.pending(42)) == ["заняться выводами",
                                                         "заняться дизайном шагомера"]
    assert len(turn.reminders) == 2 and len(turn.writes) == 2


VIEWINGS = ("## дом\n\n- [ ] 16:30 просмотр квартиры 📅 2026-10-16\n"
            "- [ ] 16:30 просмотр квартиры 📅 2026-10-20\n")


def reword(first: dict, second: dict) -> Script:
    blank = {"due": "", "time": "", "done": False, "text": ""}
    return Script(INTENT_PROMPT={"intent": "change"},
                  CHANGE_PROMPT={"target": "o1", "also": ["o2"]},
                  CHANGE_TASK_PROMPT=[{**blank, **first}, {**blank, **second}])


async def test_changed_tasks_take_their_reminders_along_and_undo_puts_them_back(setup):
    """e393: «добавь к напоминаниям о просмотре квартир …» — two viewings of the same words,
    a reminder for each. A task's reminder is the one with its words on its day."""
    index, store = setup
    (index.root / f"{texts.VAULT_TASKS_NOTE}.md").write_text(VIEWINGS, encoding="utf-8")
    index.refresh()
    friday = store.add(42, 1, "просмотр квартиры", local(2026, 10, 16, 16, 30))
    tuesday = store.add(42, 1, "просмотр квартиры", local(2026, 10, 20, 16, 30))
    elsewhere = store.add(99, 1, "просмотр квартиры", local(2026, 10, 16, 16, 30))
    vault = pipe(index, store, reword({"text": "просмотр квартиры, Садовая 10"},
                                      {"text": "просмотр квартиры, Лесная 28",
                                       "time": "17:00"}))

    turn = await vault.handle("добавь к напоминаниям о просмотре квартир: на завтра допиши "
                              "адрес садовая 10, на вторник лесная 28 и в 17:00", chat=ME)

    tasks = index.read(f"{texts.VAULT_TASKS_NOTE}.md")
    assert "- [ ] 16:30 просмотр квартиры, Садовая 10 📅 2026-10-16" in tasks
    assert "- [ ] 17:00 просмотр квартиры, Лесная 28 📅 2026-10-20" in tasks
    now = {r.id: r for r in store.pending()}
    assert (now[friday].text, now[friday].due_at) == (
        "просмотр квартиры, Садовая 10", local(2026, 10, 16, 16, 30))
    assert (now[tuesday].text, now[tuesday].due_at) == (
        "просмотр квартиры, Лесная 28", local(2026, 10, 20, 17, 0))
    assert now[elsewhere].text == "просмотр квартиры"  # another chat's is not this one's
    assert "Лесная 28" in turn.reply_line()

    vault.put_back_reminders(turn.moved)
    back = {r.id: r for r in store.pending()}
    assert (back[tuesday].text, back[tuesday].due_at) == (
        "просмотр квартиры", local(2026, 10, 20, 16, 30))
    assert back[friday].text == "просмотр квартиры"


async def test_a_reminder_shared_by_two_undated_tasks_is_not_guessed(setup):
    index, store = setup
    (index.root / f"{texts.VAULT_TASKS_NOTE}.md").write_text(
        "- [ ] просмотр квартиры\n- [ ] просмотр квартиры #home\n", encoding="utf-8")
    index.refresh()
    one = store.add(42, 1, "просмотр квартиры", local(2026, 10, 16, 16, 30))
    other = store.add(42, 1, "просмотр квартиры", local(2026, 10, 20, 16, 30))
    vault = pipe(index, store, reword({"text": "просмотр квартиры, Садовая 10"}, {}))

    turn = await vault.handle("к просмотру квартиры допиши адрес садовая 10", chat=ME)

    assert {r.text for r in store.pending() if r.id in (one, other)} == {"просмотр квартиры"}
    assert turn.moved == []


async def test_undo_of_a_changed_task_puts_its_reminder_back(staged_bot):  # noqa: F811
    store = ReminderStore(staged_bot.db)
    staged_bot.vault._reminders = store
    staged_bot.vault._zone = TZ
    tasks = staged_bot.index.root / f"{texts.VAULT_TASKS_NOTE}.md"
    tasks.write_text("- [ ] 16:30 просмотр квартиры 📅 2026-09-23\n", encoding="utf-8")
    staged_bot.index.refresh()
    rid = store.add(CHAT, USER, "просмотр квартиры", local(2026, 9, 23, 16, 30))
    staged_bot.script.answers.update(
        INTENT_PROMPT={"intent": "change"}, CHANGE_PROMPT={"target": "o1", "also": []},
        CHANGE_TASK_PROMPT={"due": "", "time": "18:00", "done": False,
                            "text": "просмотр квартиры, Садовая 10"})

    reply = await staged_bot.orch.handle_text(
        CHAT, USER, "к просмотру квартиры допиши адрес садовая 10 и перенеси на 18:00")
    [moved] = store.pending(CHAT)
    assert (moved.text, moved.due_at) == ("просмотр квартиры, Садовая 10",
                                          local(2026, 9, 23, 18, 0))

    undone = await staged_bot.orch.handle_callback(CHAT, USER, f"u:{reply.undo_id}")
    assert undone.text == texts.UNDONE
    [back] = store.pending(CHAT)
    assert (back.id, back.text, back.due_at) == (rid, "просмотр квартиры",
                                                 local(2026, 9, 23, 16, 30))
    assert "- [ ] 16:30 просмотр квартиры 📅 2026-09-23" in tasks.read_text(encoding="utf-8")
    store.close()
