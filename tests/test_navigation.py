"""Доступ к фильтрам без системного меню команд Telegram."""

import unittest
from unittest.mock import patch

import core
import setup_bot
from api import telegram
from finderjob import icons, profile, tg, wizard


class NavigationTests(unittest.TestCase):
    def test_filters_keyboard_stays_available(self):
        keyboard = wizard.menu_keyboard()
        self.assertEqual(keyboard["keyboard"], [[{"text": "Фильтры"}]])
        self.assertTrue(keyboard["is_persistent"])
        self.assertFalse(keyboard["one_time_keyboard"])

    def test_existing_menu_tap_does_not_send_service_message(self):
        chosen = profile.blank()
        chosen["grades"] = ["middle"]
        user = {"chat_id": 42, "profile": chosen, "menu_installed": 2}
        with patch.object(telegram, "_user", return_value=user), \
             patch.object(telegram.store, "save_user"), \
             patch.object(telegram.stats, "track"), \
             patch.object(telegram.tg, "delete") as delete, \
             patch.object(telegram.tg, "send") as send:
            telegram.handle_message({
                "chat": {"id": 42}, "message_id": 7, "text": "Фильтры",
            })
            self.assertEqual(send.call_count, 1)
            self.assertEqual(user["menu_installed"], 2)

            telegram.handle_message({
                "chat": {"id": 42}, "message_id": 8, "text": "🎛️ Фильтры",
            })
            self.assertEqual(send.call_count, 2)  # только карточки настроек
            self.assertEqual(delete.call_count, 2)

    def test_new_user_gets_setup_button_before_persistent_filters(self):
        user = profile.new_user(42, None, "2026-10-18")
        with patch.object(telegram, "_user", return_value=user), \
             patch.object(telegram.stats, "track"), \
             patch.object(telegram.tg, "send") as send:
            telegram.handle_message({"chat": {"id": 42}, "text": "/start"})
        send.assert_called_once_with(42, wizard.WELCOME, [[{
            "text": "Настроить подборку", "callback_data": "onb:start",
        }]])

    def test_commands_restore_keyboard_even_when_marked_installed(self):
        for command in ("/start", "/filters", "/settings"):
            with self.subTest(command=command):
                user = {"chat_id": 42, "profile": profile.blank(),
                        "setup_complete": True, "menu_installed": wizard.MENU_VERSION}
                with patch.object(telegram, "_user", return_value=user), \
                     patch.object(telegram.store, "save_user"), \
                     patch.object(telegram.stats, "track"), \
                     patch.object(telegram.tg, "send") as send:
                    telegram.handle_message({"chat": {"id": 42}, "text": command})
                self.assertEqual(send.call_count, 2)
                self.assertEqual(send.call_args_list[0].args,
                                 (42, wizard.HELP, wizard.menu_keyboard()))
                self.assertEqual(send.call_args_list[1].args,
                                 (42, *wizard.render_settings(user["profile"])))

    def test_review_menu_opens_filters_even_with_empty_legacy_grades(self):
        user = {"chat_id": 42, "profile": profile.blank(),
                "pending_first_search": True}
        with patch.object(telegram, "_user", return_value=user), \
             patch.object(telegram.store, "save_user"), \
             patch.object(telegram.stats, "track"), \
             patch.object(telegram.tg, "send") as send:
            telegram.handle_message({"chat": {"id": 42}, "text": "Фильтры"})
        send.assert_called_once_with(42, *wizard.render_settings(user["profile"], True))

    def test_first_digest_uses_inline_paging_without_extra_prompt(self):
        user = {"chat_id": 42, "profile": profile.blank(), "seen": {},
                "menu_installed": 2}
        with patch.object(telegram.store, "load_pool", return_value=([{}], "2000-01-01")), \
             patch.object(telegram.core, "from_rows", return_value=[]), \
             patch.object(telegram.core, "build_pages", return_value=["Стр. 1/2", "Стр. 2/2"]), \
             patch.object(telegram.store, "save_digest") as save_digest, \
             patch.object(telegram.store, "save_user"), \
             patch.object(telegram.stats, "track"), \
             patch.object(telegram.tg, "send", return_value=123) as send:
            telegram.first_digest(user)
        send.assert_called_once()
        save_digest.assert_called_once_with(42, ["Стр. 1/2", "Стр. 2/2"])
        self.assertEqual(send.call_args.args[2], core.digest_keyboard(0, 2))
        self.assertNotIn("digest_message_id", user)

    def test_digest_only_shows_page_navigation(self):
        self.assertTrue(core.is_beta(341911274))
        self.assertFalse(core.is_beta(42))
        self.assertEqual(core.PER_PAGE, 8)
        self.assertEqual(core.LEGACY_PER_PAGE, 10)
        self.assertEqual(core.digest_keyboard(0, 1), [])
        self.assertEqual(core.digest_keyboard(0, 1, beta=True), [])

        # Обычным подписчикам — прежняя навигация без изменений
        legacy = core.digest_keyboard(0, 2, beta=False)
        self.assertEqual(legacy, [[{"text": "Далее →", "callback_data": "dg:1"}]])

        # Аккаунту Андрея (beta=True) — кликабельные страницы до 8 в ряду + счётчик со стрелками
        keyboard = core.digest_keyboard(0, 2, beta=True)
        self.assertEqual(
            keyboard[0],
            [
                {"text": "1", "callback_data": "dg:here"},
                {"text": "2", "callback_data": "dg:1"},
            ],
        )
        self.assertEqual(
            keyboard[1],
            [
                {"text": "1 / 2", "callback_data": "dg:here"},
                {"text": "❯", "callback_data": "dg:1"},
            ],
        )
        many = core.digest_keyboard(0, 19, beta=True)
        self.assertEqual([b["text"] for b in many[0]], [str(i) for i in range(1, 9)])
        self.assertEqual([b["text"] for b in many[1]], ["1 / 19", "❯"])
        mid = core.digest_keyboard(10, 19, beta=True)
        self.assertEqual(len(mid[0]), 8)
        self.assertIn("11", [b["text"] for b in mid[0]])
        self.assertEqual([b["text"] for b in mid[1]], ["❮", "11 / 19", "❯"])

        # В мастере новые направления тоже видит только beta-аккаунт
        reg_dirs = [b for r in wizard.keyboard("direction", profile.blank(), "setup", beta=False) for b in r if b["callback_data"].startswith("td:")]
        beta_dirs = [b for r in wizard.keyboard("direction", profile.blank(), "setup", beta=True) for b in r if b["callback_data"].startswith("td:")]
        self.assertEqual(len(reg_dirs), 4)
        self.assertEqual(len(beta_dirs), 7)
        self.assertFalse(any(button["callback_data"] == "filters:open"
                             for row in keyboard for button in row))

    def test_next_page_edits_digest_without_sending_another_message(self):
        callback = {"id": "callback", "data": "dg:1",
                    "message": {"chat": {"id": 42}, "message_id": 9}}
        with patch.object(telegram.store, "load_digest",
                          return_value=["Стр. 1/2", "Стр. 2/2"]), \
             patch.object(telegram.tg, "edit") as edit, \
             patch.object(telegram.tg, "send") as send, \
             patch.object(telegram.tg, "answer_callback") as answer:
            telegram.handle_callback(callback)
        edit.assert_called_once_with(42, 9, "Стр. 2/2", core.digest_keyboard(1, 2))
        send.assert_not_called()
        answer.assert_called_once_with("callback")

    def test_filters_card_and_custom_button_icons(self):
        chosen = profile.blank()
        chosen.update({
            "roles": ["design.product_designer", "design.product"],
            "grades": ["intern", "middle"],
            "salary_min": 150_000,
            "formats": ["remote", "hybrid"],
            "sources": ["hh"],
        })
        text, keyboard = wizard.render_settings(chosen)
        self.assertEqual(text, (
            "<b>Фильтры</b>\n\n"
            "• Продуктовый дизайнер, UX/UI-дизайнер\n"
            "⚡️ Грейд: стажёр, middle\n"
            "💰 Вилка: от 150 000 ₽\n"
            "🏠 Формат: удалёнка, гибрид\n"
            "📍 Регион: любой\n"
            "🔎 Источники: hh.ru\n\nЧто изменить?"
        ))
        labels = ["Профессия", "Грейд", "Вилка", "Формат", "Регион", "Источники"]
        keys = ["profession", "grade", "salary", "format", "region", "sources"]
        for button, label, key in zip((b for row in keyboard[:3] for b in row), labels, keys):
            self.assertEqual(button["text"], label)
            self.assertEqual(button["icon_custom_emoji_id"], icons.FILTER_ICONS[key][1])

    def test_sources_have_no_select_all_button(self):
        chosen = profile.blank()
        keyboard = wizard.keyboard("sources", chosen, "edit")
        self.assertFalse(any(button["callback_data"] == "sk:sources"
                             for row in keyboard for button in row))
        chosen["sources"] = ["hh"]
        notice = wizard.apply("tsrc:hh", {"profile": chosen})
        self.assertEqual(notice, "Оставь включённым хотя бы один источник.")
        self.assertEqual(chosen["sources"], ["hh"])
        notice = wizard.apply("tsrcgrp:hh", {"profile": chosen})
        self.assertEqual(notice, "Оставь включённой хотя бы одну группу источников.")
        self.assertEqual(chosen["sources"], ["hh"])
        self.assertIn("🔎 Источники: все", profile.summary(profile.blank()))

    def test_salary_buttons_show_rubles_and_region_has_no_any_button(self):
        salary = wizard.keyboard("salary", profile.blank(), "edit")
        self.assertEqual(salary[0][0]["text"], "от 100 000 ₽")
        self.assertEqual(salary[1][1]["text"], "от 250 000 ₽")
        region = wizard.keyboard("region", profile.blank(), "edit")
        self.assertFalse(any(button["callback_data"] == "sk:region"
                             for row in region for button in row))

    def test_reset_edits_card_without_extra_message(self):
        user = {"chat_id": 42, "profile": profile.blank(), "setup_complete": True}
        callback = {
            "id": "callback", "data": "reset:confirm",
            "message": {"chat": {"id": 42}, "message_id": 9},
        }
        with patch.object(telegram, "_user", return_value=user), \
             patch.object(telegram.store, "save_user"), \
             patch.object(telegram.tg, "edit") as edit, \
             patch.object(telegram.tg, "send") as send, \
             patch.object(telegram.tg, "answer_callback"):
            telegram.handle_callback(callback)
        edit.assert_called_once()
        self.assertIn("Шаг 1 из 6. Направление", edit.call_args.args[2])
        send.assert_not_called()

    def test_first_search_review_can_be_reopened_after_back_and_edit(self):
        chosen = profile.blank()
        chosen.update({"directions": ["design"],
                       "roles": ["design.product"], "grades": ["middle"]})
        user = {"chat_id": 42, "profile": chosen, "mode": "setup",
                "step": "region", "menu_installed": True}

        def press(data):
            telegram.handle_callback({
                "id": "callback", "data": data,
                "message": {"chat": {"id": 42}, "message_id": 9},
            })
            return edit.call_args.args[2:]

        with patch.object(telegram, "_user", return_value=user), \
             patch.object(telegram.store, "save_user"), \
             patch.object(telegram.tg, "edit") as edit, \
             patch.object(telegram.tg, "send") as send, \
             patch.object(telegram.tg, "answer_callback"), \
             patch.object(telegram, "first_digest") as digest:
            body, keyboard = press("nx:region")
            self.assertIn("Проверь критерии", body)
            self.assertEqual(keyboard[0][0]["callback_data"], "search:find")

            body, keyboard = press("search:edit")
            self.assertEqual(keyboard[-1][0]["callback_data"], "search:review")
            press("ed:grade")
            body, keyboard = press("bk:grade")
            self.assertEqual(keyboard[-1][0]["text"], "Вернуться к проверке")
            body, keyboard = press("search:review")
            self.assertIn("Проверь критерии", body)
            self.assertEqual(keyboard[0][0]["callback_data"], "search:find")

            press("search:edit")
            press("ed:salary")
            press("ts:150000")
            body, keyboard = press("nx:salary")
            self.assertIn("от 150 000 ₽", body)
            self.assertEqual(user["mode"], "review")
            self.assertEqual(keyboard[0][0]["callback_data"], "search:find")
            digest.assert_not_called()
            send.assert_called_once_with(42, wizard.HELP, wizard.menu_keyboard())

            press("search:find")
            digest.assert_called_once_with(user)
            self.assertFalse(user["pending_first_search"])
            body, keyboard = press("search:find")
            self.assertIn("Фильтры", body)
            self.assertEqual(keyboard[-1][0]["callback_data"], "filters:close")
            digest.assert_called_once()

    def test_filters_reply_button_keeps_return_to_pending_review(self):
        user = {"chat_id": 42, "profile": profile.blank(),
                "pending_first_search": True, "menu_installed": True}
        with patch.object(telegram.tg, "send") as send, \
             patch.object(telegram.store, "save_user"):
            telegram._show_filters(user, 42)
        self.assertEqual(
            send.call_args.args[2][-1][0]["callback_data"], "search:review"
        )

    def test_single_page_digest_has_no_empty_inline_markup(self):
        with patch.object(tg, "call", return_value={"message_id": 1}) as call:
            tg.send(42, "Дайджест", core.digest_keyboard(0, 1))
        self.assertNotIn("reply_markup", call.call_args.kwargs)

    def test_custom_button_icons_fall_back_without_sending_live_message(self):
        keyboard = wizard.settings_keyboard()
        with patch.object(tg, "call", side_effect=[RuntimeError("custom emoji unavailable"),
                                                   {"message_id": 1}]) as call:
            self.assertEqual(tg.send(42, "Фильтры", keyboard), 1)
        first = call.call_args_list[0].kwargs["reply_markup"]["inline_keyboard"][0][0]
        second = call.call_args_list[1].kwargs["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(first["icon_custom_emoji_id"], icons.FILTER_ICONS["profession"][1])
        self.assertEqual(second["text"], "💼 Профессия")
        self.assertNotIn("icon_custom_emoji_id", second)

    def test_custom_button_icons_fall_back_when_editing_card(self):
        keyboard = wizard.settings_keyboard()
        with patch.object(tg, "call", side_effect=[RuntimeError("custom emoji unavailable"),
                                                   True]) as call:
            tg.edit(42, 1, "Фильтры", keyboard)
        second = call.call_args_list[1].kwargs["reply_markup"]["inline_keyboard"][1][0]
        self.assertEqual(second["text"], "🪙 Вилка")
        self.assertNotIn("icon_custom_emoji_id", second)

    def test_menu_button_sends_without_custom_emoji(self):
        with patch.object(tg, "call", return_value={"message_id": 1}) as call:
            self.assertEqual(tg.send(42, "Меню", wizard.menu_keyboard()), 1)
        self.assertEqual(call.call_count, 1)
        button = call.call_args.kwargs["reply_markup"]["keyboard"][0][0]
        self.assertEqual(button, {"text": "Фильтры"})

    def test_digest_button_opens_current_filters(self):
        callback = {
            "id": "callback",
            "data": "filters:open",
            "message": {"chat": {"id": 42}, "message_id": 1},
        }
        user = {"chat_id": 42, "profile": {}, "setup_complete": True}
        with patch.object(telegram, "_user", return_value=user), \
             patch.object(telegram, "_show_filters") as show, \
             patch.object(telegram.tg, "answer_callback") as answer:
            telegram.handle_callback(callback)
            show.assert_called_once_with(user, 42)
            answer.assert_called_once_with("callback")

    def test_setup_removes_commands_without_messages(self):
        with patch.object(setup_bot, "load_env"), \
             patch.object(setup_bot.store, "all_users", return_value=[{"chat_id": 42}]), \
             patch.object(setup_bot.tg, "call", return_value={"description": "bot"}) as call, \
             patch.object(setup_bot.tg, "send") as send, \
             patch.object(setup_bot.time, "sleep"):
            self.assertEqual(setup_bot.main(), 0)
            self.assertIn("deleteMyCommands", [c.args[0] for c in call.call_args_list])
            self.assertNotIn("setMyCommands", [c.args[0] for c in call.call_args_list])
            call.assert_any_call("setChatMenuButton", menu_button={"type": "default"})
            call.assert_any_call("deleteMyCommands", scope={"type": "chat", "chat_id": 42})
            send.assert_not_called()

    def test_linkedin_is_opt_in_rotated_and_capped(self):
        import linkedin_sync
        item = core.Vacancy(
            id="linkedin:1", source="linkedin", title="Product Designer",
            company="Acme", grade=None, salary=None, work_format="remote",
            city="London", country=None, url="https://linkedin.com/jobs/view/1",
            posted_at="2026-12-13", experience_months=None, description="", skills="",
        )
        blank = profile.blank()
        # По умолчанию LinkedIn выключен и в фильтре, и на кнопке источников
        self.assertEqual(core.check(item, profile.to_filters(blank)), "source")
        src_kb = wizard.keyboard("sources", blank, "edit")
        li_btn = next(b for row in src_kb for b in row if b["callback_data"] == "tsrcgrp:linkedin")
        self.assertFalse(li_btn["text"].startswith("✓ "))

        # Включаем LinkedIn кнопкой — начинает проходить и виден в сводке
        wizard.apply("tsrcgrp:linkedin", {"profile": blank})
        self.assertIsNone(core.check(item, profile.to_filters(blank)))
        self.assertIn("все, LinkedIn", profile.summary(blank))

        # Лимит доли LinkedIn в одном дайджесте — не более 8 карточек
        batch = [
            core.replace(item, id=f"linkedin:{i}", posted_at=f"2026-12-{i:02d}")
            for i in range(1, 15)
        ] + [core.replace(item, id="hh:1", source="hh")]
        capped = core.cap_source(batch)
        self.assertEqual(sum(1 for v in capped if v.source == "linkedin"), 8)
        self.assertEqual(sum(1 for v in capped if v.source == "hh"), 1)

        # Ротация запросов в linkedin_sync обходит все роли, а не застревает на первых трёх
        routes = [f"role-{i}" for i in range(10)]
        covered = set()
        for slot in range(4):
            covered.update(linkedin_sync.pick_window(routes, 3, slot, day_ordinal=100))
        self.assertEqual(len(covered), 10)

    def test_expanded_sources_geo_and_telegram_cards(self):
        import json
        from pathlib import Path
        from finderjob import geo
        from sources import telegram as tg_src

        self.assertEqual(geo.where("Nicosia"), "abroad")
        self.assertEqual(geo.where("Porto"), "abroad")

        card = tg_src._pin_card(["User Research Trainee", "Infineon", "📍Porto"])
        self.assertEqual(card, ("User Research Trainee", "Infineon", "Porto"))
        self.assertTrue(tg_src._SKIP_POST_RE.search("#резюме Ищу работу UX/UI дизайнером"))

        root = Path(core.__file__).resolve().parent
        roles = json.loads((root / "roles.json").read_text("utf-8"))["directions"]
        self.assertEqual(len(roles), 7)
        registry = json.loads((root / "ats_registry.json").read_text("utf-8"))["companies"]
        keys = [(c["platform"], c["slug"]) for c in registry]
        self.assertEqual(len(keys), len(set(keys)))

    def test_beta_freelance_branch_short_flow_and_isolation(self):
        fulltime_job = core.Vacancy(
            id="hh:10", source="hh", title="Product Designer",
            company="Яндекс", grade="senior", salary=250_000, work_format="remote",
            city="Москва", country="RU", url="https://hh.ru/vacancy/10",
            posted_at="2026-12-13", experience_months=36, description="", skills="",
            employment="fulltime",
        )
        freelance_job = core.Vacancy(
            id="tg:20", source="telegram", title="UX/UI дизайнер на проект лендинга",
            company="@freelancechoice", grade=None, salary=80_000, work_format="unknown",
            city=None, country=None, url="https://t.me/freelancechoice/20",
            posted_at="2026-12-13", experience_months=None,
            description="Формат работы: проектная занятость", skills="",
            employment="freelance",
        )

        # 1. Обычный подписчик (chat_id=42): фриланс-заказы отсекаются, мастер остаётся 6-шаговым
        regular = profile.blank()
        regular.update({"roles": ["design.product"], "grades": ["senior"], "formats": ["remote"]})
        self.assertIsNone(core.check(fulltime_job, profile.to_filters(regular)))
        self.assertEqual(core.check(freelance_job, profile.to_filters(regular)), "employment")
        reg_body, reg_kb = wizard.render("direction", regular, "setup", beta=False)
        self.assertIn("Шаг 1 из 6. Направление", reg_body)
        reg_settings_kb = wizard.settings_keyboard(False, regular, beta=False)
        self.assertFalse(any(b["callback_data"] == "ed:employment" for r in reg_settings_kb for b in r))

        # 2. Аккаунт Андрея (chat_id=341911274): старт с «Занятость» и короткая ветка 4 шага для фриланса
        andrey_user = {"chat_id": 341911274, "profile": profile.blank(), "mode": "setup"}

        def press_andrey(data):
            telegram.handle_callback({
                "id": "cb", "data": data,
                "message": {"chat": {"id": 341911274}, "message_id": 55},
            })
            return edit.call_args.args[2:]

        with patch.object(telegram, "_user", return_value=andrey_user), \
             patch.object(telegram.store, "save_user"), \
             patch.object(telegram.tg, "edit") as edit, \
             patch.object(telegram.tg, "send"), \
             patch.object(telegram.tg, "answer_callback"):
            body, _ = press_andrey("onb:start")
            self.assertIn("Шаг 1 из 7. Занятость", body)

            body, _ = press_andrey("te:freelance")
            self.assertIn("Шаг 1 из 4. Занятость", body)

            body, _ = press_andrey("nx:employment")
            self.assertIn("Шаг 2 из 4. Направление", body)

            press_andrey("td:design")
            body, _ = press_andrey("nx:direction")
            self.assertIn("Шаг 3 из 4. Роли", body)

            press_andrey("tr:design.product")
            body, _ = press_andrey("nx:role")
            self.assertIn("Шаг 4 из 4. Оплата", body)

            body, kb = press_andrey("sk:salary")
            self.assertIn("Проверь критерии", body)
            self.assertIn("🧩 Занятость: фриланс и проекты", body)
            self.assertNotIn("⚡️ Грейд:", body)
            self.assertEqual(kb[0][0]["callback_data"], "search:find")

        # 3. Фильтрация во фриланс-режиме и в режиме «Оба формата»
        fl_filters = profile.to_filters(andrey_user["profile"])
        self.assertEqual(core.check(fulltime_job, fl_filters), "employment")
        self.assertIsNone(core.check(freelance_job, fl_filters))

        andrey_user["profile"]["employment"] = "both"
        andrey_user["profile"]["grades"] = ["senior"]
        andrey_user["profile"]["formats"] = ["remote"]
        both_filters = profile.to_filters(andrey_user["profile"])
        self.assertIsNone(core.check(fulltime_job, both_filters))
        self.assertIsNone(core.check(freelance_job, both_filters))
        self.assertIn("фриланс / проект", core.build_digest([freelance_job]))


if __name__ == "__main__":
    unittest.main()
