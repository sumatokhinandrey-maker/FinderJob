"""Комплексные тесты направления «Фриланс и проекты» FinderJob."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
import urllib.error
from unittest.mock import patch
from xml.etree import ElementTree as ET

import core
import freelance_sync
from api import telegram as tg_api
from finderjob import budget as budget_mod
from finderjob import daily, diag, profile, store, taxonomy, wizard
from sources import fl, hh, kwork, remotive, telegram as tg_src, workspace


class FreelanceClassificationTests(unittest.TestCase):
    def test_employment_kinds_recognized(self):
        cases = [
            ("Сделать лендинг на Tilda", "Разовый заказ на лендинг, бюджет: 25 000 ₽", None, "freelance", "one_off"),
            ("UX/UI-дизайнер (на проект)", "Проектная занятость на 2 месяца", None, "freelance", "project"),
            ("Senior Product Designer (Contract)", "B2B-contract на 6 месяцев", None, "freelance", "contract"),
            ("Веб-дизайнер (Part-Time)", "Частичная занятость, 2-4 часа в день", None, "freelance", "part_time"),
            ("Дизайнер интерфейсов", "Почасовая оплата 2 000 ₽/час", None, "freelance", "hourly"),
            ("Копирайтер на фриланс", "Долгосрочное сотрудничество, регулярные заказы", None, "freelance", "retainer"),
            ("Product Designer", "", "PART_TIME", "freelance", "part_time"),
            ("Backend Developer", "", "CONTRACTOR", "freelance", "contract"),
        ]
        for title, body, raw_type, exp_emp, exp_kind in cases:
            with self.subTest(title=title):
                emp, kind = core.classify_employment(title, body, raw_type)
                self.assertEqual(emp, exp_emp)
                self.assertEqual(kind, exp_kind)

    def test_false_positive_staff_vacancies_stay_fulltime(self):
        staff_cases = [
            ("Product Designer", "Работа над интересным проектом в дружной проектной команде. Оформление по ТК РФ, 5/2."),
            ("Руководитель проекта", "Управление проектами разработки. Официальное трудоустройство по ТК, ДМС."),
            ("Senior UX Designer", "We offer a permanent contract and full-time employment contract with benefits."),
            ("Frontend Developer", "Проект: NDA. Полная занятость, 5/2, бессрочный трудовой договор."),
            ("Менеджер проектов", "Участие в крупных проектах, проектный офис."),
        ]
        for title, body in staff_cases:
            with self.subTest(title=title):
                emp, kind = core.classify_employment(title, body)
                self.assertEqual(emp, "fulltime")
                self.assertEqual(kind, "fulltime")


class FreelanceRoleMatchingTests(unittest.TestCase):
    def _match(self, title: str, roles: list[str], desc: str = "", category: str = "") -> str | None:
        v = core.Vacancy(
            id="fl:1", source="fl", title=title, company="FL.ru", grade=None,
            salary=None, work_format="remote", city=None, country="RU",
            url="https://www.fl.ru/projects/1/", posted_at="2026-12-14",
            experience_months=None, description=desc, skills="",
            employment="freelance", employment_kind="one_off", category=category,
        )
        return taxonomy.match_vacancy(v, roles, for_freelance=True)

    def test_design_task_based_examples_from_spec(self):
        ux_examples = [
            "Нужен дизайн мобильного приложения",
            "Отрисовать интерфейс в Figma",
            "Редизайн личного кабинета",
            "Разработать прототип SaaS-сервиса",
            "Спроектировать пользовательский сценарий",
        ]
        for title in ux_examples:
            with self.subTest(title=title):
                self.assertIn(
                    self._match(title, ["design.product_designer", "design.product"]),
                    ("design.product_designer", "design.product"),
                )

        web_examples = [
            "Сделать лендинг",
            "Разработать сайт на Tilda",
            "Редизайн сайта",
            "Сверстать сайт на Webflow",
        ]
        for title in web_examples:
            with self.subTest(title=title):
                self.assertEqual(self._match(title, ["design.web"]), "design.web")

    def test_all_seven_directions_covered(self):
        cases = [
            ("Написать Telegram-бота с интеграцией Битрикс24", "", "", ["dev.backend"], "dev.backend"),
            ("Мобильная вёрстка лендинга на React", "", "", ["dev.frontend"], "dev.frontend"),
            ("Разработка AI-агента для обработки обращений", "", "", ["dev.ml"], "dev.ml"),
            ("SEO-продвижение сайта интернет-магазина", "", "", ["content.seo"], "content.seo"),
            ("Настройка и ведение Яндекс Директ", "", "", ["content.paid"], "content.paid"),
            ("Написать продающий текст для лендинга", "", "", ["content.copywriter"], "content.copywriter"),
            ("Собрать дашборд в Power BI и настроить сквозную аналитику", "", "", ["product.data_analyst"], "product.data_analyst"),
            ("Провести CustDev и продуктовый аудит MVP", "", "", ["product.manager"], "product.manager"),
            ("Холодные звонки и лидогенерация B2B клиентов", "", "", ["sales.sales"], "sales.sales"),
            ("Точечный подбор Python-разработчика", "", "", ["hr.recruiter"], "hr.recruiter"),
            ("Собрать финансовую модель и расчёт юнит-экономики", "", "", ["finance.analyst"], "finance.analyst"),
            ("Ведение бухгалтерии и сдача отчётности УСН для ИП", "", "", ["finance.accounting"], "finance.accounting"),
        ]
        for title, desc, cat, roles, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(self._match(title, roles, desc=desc, category=cat), expected)

    def test_noise_and_cross_domain_rejected(self):
        all_roles = taxonomy.all_role_keys()
        noise = [
            ("Дизайн интерьера детской комнаты", "", "Дизайн / Интерьеры"),
            ("Нужно сделать чертеж в Нанокаде", "", "Инжиниринг / Чертежи/Схемы"),
            ("Разместить готовый отзыв на картах", "", "Тексты / Постинг"),
            ("Написать курсовую работу по экономике", "", ""),
            ("Списание налогов по сроку через приставов", "", ""),
        ]
        for title, desc, cat in noise:
            with self.subTest(title=title):
                self.assertIsNone(self._match(title, all_roles, desc=desc, category=cat))

        # Бэкенд-заказ не должен утекать дизайнеру, если в теле упомянут макет/сайт
        self.assertIsNone(
            self._match(
                "Интеграция Б24 и Инфодент на Python и REST API",
                ["design.product", "design.web"],
                desc="Нужно связать CRM с базой, на сайте уже есть дизайн",
                category="Программирование / Интеграция по API",
            )
        )


class BudgetParsingAndFilteringTests(unittest.TestCase):
    def test_parse_budget_variants(self):
        b1 = budget_mod.parse_budget("Бюджет: 25 000 ₽", default_kind="fixed")
        self.assertEqual((b1.min_amount, b1.max_amount, b1.currency, b1.kind), (25000, 25000, "RUB", "fixed"))

        b2 = budget_mod.parse_budget("Оплата: 15 000 - 30 000 руб", default_kind="fixed")
        self.assertEqual((b2.min_amount, b2.max_amount, b2.currency, b2.kind), (15000, 30000, "RUB", "fixed"))

        b3 = budget_mod.parse_budget("Ставка 2 000 ₽/час", default_kind="fixed")
        self.assertEqual((b3.min_amount, b3.currency, b3.kind), (2000, "RUB", "hourly"))

        b4 = budget_mod.parse_budget("Оплата 12 000 ₽/день", default_kind="fixed")
        self.assertEqual((b4.min_amount, b4.currency, b4.kind), (12000, "RUB", "daily"))

        b5 = budget_mod.parse_budget("$30 - $50/hour", default_kind="fixed")
        self.assertEqual((b5.min_amount, b5.max_amount, b5.currency, b5.kind), (30, 50, "USD", "hourly"))

        b6 = budget_mod.parse_budget("Бюджет: до 300 000 руб", default_kind="fixed")
        self.assertEqual((b6.min_amount, b6.max_amount, b6.kind), (None, 300000, "fixed"))

        b7 = budget_mod.parse_budget("Оплата по договорённости", default_kind="fixed")
        self.assertEqual(b7.kind, "negotiable")

        clean, b_fl = budget_mod.parse_fl_title_budget("Доработка сайта (Бюджет: 10 ₽)")
        self.assertEqual(clean, "Доработка сайта")
        self.assertEqual(b_fl.kind, "negotiable")

        clean2, b_fl2 = budget_mod.parse_fl_title_budget("Дизайн лендинга (Бюджет: 35 000 ₽, для всех)")
        self.assertEqual(clean2, "Дизайн лендинга")
        self.assertEqual((b_fl2.min_amount, b_fl2.kind), (35000, "fixed"))

    def test_hourly_currency_and_missing_budget_never_cut_by_rub_threshold(self):
        # Фиксированный ниже порога — отсекается
        self.assertFalse(budget_mod.matches_freelance_budget(
            budget_min=5000, budget_max=5000, budget_currency="RUB", budget_kind="fixed",
            salary=None, threshold_min=25000,
        ))
        # Диапазон, где max >= порога — проходит
        self.assertTrue(budget_mod.matches_freelance_budget(
            budget_min=10000, budget_max=30000, budget_currency="RUB", budget_kind="fixed",
            salary=None, threshold_min=25000,
        ))
        # Почасовая 2000 ₽/час НЕ сравнивается с порогом проекта 25 000 ₽
        self.assertTrue(budget_mod.matches_freelance_budget(
            budget_min=2000, budget_max=2000, budget_currency="RUB", budget_kind="hourly",
            salary=None, threshold_min=25000,
        ))
        # Валютный $2000 НЕ сравнивается с рублёвым 25 000 ₽
        self.assertTrue(budget_mod.matches_freelance_budget(
            budget_min=2000, budget_max=2000, budget_currency="USD", budget_kind="fixed",
            salary=None, threshold_min=25000,
        ))
        # Без бюджета и договорной — проходят
        self.assertTrue(budget_mod.matches_freelance_budget(
            budget_min=None, budget_max=None, budget_currency="RUB", budget_kind="unknown",
            salary=None, threshold_min=25000,
        ))
        self.assertTrue(budget_mod.matches_freelance_budget(
            budget_min=None, budget_max=None, budget_currency="RUB", budget_kind="negotiable",
            salary=None, threshold_min=25000,
        ))

    def test_both_mode_applies_salary_and_budget_independently(self):
        user_prof = profile.blank()
        user_prof.update({
            "employment": "both",
            "roles": ["design.product", "design.web"],
            "grades": ["senior"],
            "salary_min": 200_000,
            "freelance_budget_min": 25_000,
            "formats": ["remote"],
        })
        flt = profile.to_filters(user_prof)

        staff_low = core.Vacancy(
            id="hh:1", source="hh", title="Senior UX/UI дизайнер", company="A",
            grade="senior", salary=150_000, work_format="remote", city="Москва",
            country="RU", url="https://hh.ru/vacancy/1", posted_at="2026-12-14",
            experience_months=None, description="", skills="",
            employment="fulltime", employment_kind="fulltime",
            budget_min=150_000, budget_currency="RUB", budget_kind="monthly",
        )
        staff_ok = core.replace(staff_low, id="hh:2", salary=220_000, budget_min=220_000)

        fl_low = core.Vacancy(
            id="kwork:1", source="kwork", title="Сделать лендинг на Tilda", company="Kwork",
            grade=None, salary=None, work_format="remote", city=None, country="RU",
            url="https://kwork.ru/projects/1", posted_at="2026-12-14",
            experience_months=None, description="", skills="",
            employment="freelance", employment_kind="one_off",
            budget_min=5_000, budget_max=10_000, budget_currency="RUB", budget_kind="fixed",
        )
        fl_ok = core.replace(fl_low, id="kwork:2", budget_min=30_000, budget_max=40_000)

        self.assertEqual(core.check(staff_low, flt), "salary")
        self.assertIsNone(core.check(staff_ok, flt))
        self.assertEqual(core.check(fl_low, flt), "budget")
        self.assertIsNone(core.check(fl_ok, flt))


class SourceParsersAndDedupeTests(unittest.TestCase):
    def test_fl_kwork_workspace_remotive_parsers(self):
        # FL.ru XML item
        fl_xml = ET.fromstring(
            "<item><title>Редизайн лендинга на Tilda (Бюджет: 30 000 ₽)</title>"
            "<link>https://www.fl.ru/projects/555/redesign.html</link>"
            "<category>Сайты / Тильда</category>"
            "<pubDate>Mon, 14 Dec 2026 10:00:00 GMT</pubDate>"
            "<description>Нужен редизайн сайта в Figma и перенос на Тильду</description></item>"
        )
        v_fl = fl.parse_item(fl_xml)
        self.assertIsNotNone(v_fl)
        self.assertEqual(v_fl.id, "fl:555")
        self.assertEqual(v_fl.budget_min, 30000)
        self.assertEqual(v_fl.employment, "freelance")
        self.assertEqual(v_fl.category, "Сайты / Тильда")

        # Kwork want JSON
        v_kw = kwork.parse_want({
            "id": 3126856,
            "isWantActive": True,
            "isWantArchive": False,
            "name": "Полный редизайн лендинга",
            "description": "Собрать макеты в Figma и перенести на Tilda",
            "priceLimit": "15000.00",
            "possiblePriceLimit": 30000,
            "wantDates": {"dateActive": "14 декабря, 12:00", "dateExpire": "20 декабря, 12:00"},
        }, cat_label="Дизайн")
        self.assertIsNotNone(v_kw)
        self.assertEqual(v_kw.id, "kwork:3126856")
        self.assertEqual((v_kw.budget_min, v_kw.budget_max), (15000, 30000))
        self.assertEqual(v_kw.url, "https://kwork.ru/projects/3126856")

        # Workspace RSS item
        future = (date.today() + timedelta(days=5)).strftime("%d.%m.%Y")
        ws_xml = ET.fromstring(
            f"<item><title>Разработка корпоративного сайта.</title>"
            f"<link>https://workspace.ru/tenders/site-19254/</link>"
            f"<pubDate>Mon, 14 Dec 2026 12:00:00 GMT</pubDate>"
            f"<description>Организатор : юридическое лицо&lt;br/&gt;"
            f"Требуемая услуга : разработка сайтов под ключ&lt;br/&gt;"
            f"Крайний срок приема заявок : {future}&lt;br/&gt;"
            f"Бюджет : до 400 000 руб</description></item>"
        )
        v_ws = workspace.parse_item(ws_xml)
        self.assertIsNotNone(v_ws)
        self.assertEqual(v_ws.id, "workspace:19254")
        self.assertEqual((v_ws.budget_min, v_ws.budget_max), (None, 400000))
        self.assertEqual(v_ws.employment_kind, "project")

        # Remotive JSON (contract passes, full_time ignored)
        self.assertIsNone(remotive.parse_job({"id": 1, "title": "Designer", "url": "https://r/1", "job_type": "full_time"}))
        v_rm = remotive.parse_job({
            "id": 2, "title": "Freelance Product Designer", "url": "https://r/2",
            "job_type": "contract", "company_name": "Acme", "salary": "$50-$70/hour",
            "publication_date": "2026-12-12T10:00:00", "category": "Design", "description": "Figma SaaS",
        })
        self.assertIsNotNone(v_rm)
        self.assertEqual((v_rm.budget_min, v_rm.budget_max, v_rm.budget_currency, v_rm.budget_kind), (50, 70, "USD", "hourly"))

    def test_dedupe_merges_fulltime_and_freelance_into_both_and_dedupes_tg_crossposts(self):
        v1 = core.Vacancy(
            id="hh:100", source="hh", title="UX/UI дизайнер", company="Acme",
            grade="senior", salary=200_000, work_format="remote", city="Москва",
            country="RU", url="https://hh.ru/vacancy/100", posted_at="2026-12-14",
            experience_months=None, description="", skills="", employment="fulltime",
        )
        v2 = core.replace(v1, id="hirehi:100", source="hirehi", employment="freelance", employment_kind="project")
        merged = core.dedupe([v1, v2])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].employment, "both")
        self.assertEqual(merged[0].source, "hh")

        # Кросс-пост в двух Telegram-каналах
        t1 = core.Vacancy(
            id="telegram:designoffers/1", source="telegram",
            title="UI/UX дизайнер в iGaming", company="@designoffers",
            grade=None, salary=None, work_format="remote", city=None, country=None,
            url="https://t.me/designoffers/1", posted_at="2026-12-14",
            experience_months=None,
            description="#удаленно Проект: NDA Формат работы: проектная занятость Ищем UI/UX дизайнера",
            skills="", employment="freelance", employment_kind="project",
        )
        t2 = core.replace(t1, id="telegram:design_vacancy/2", company="@design_vacancy",
                          url="https://t.me/design_vacancy/2")
        self.assertEqual(len(core.dedupe([t1, t2])), 1)

    def test_telegram_skips_editorial_noise_and_cleans_bracket_titles(self):
        self.assertTrue(tg_src._SKIP_POST_RE.search("[Свежий отчёт] Итак, про ИИ-видимость..."))
        self.assertTrue(tg_src._SKIP_POST_RE.search("💬 Новый пакет вакансий можно увидеть здесь"))
        title = tg_src._title_of([
            "[Свежий проект]",
            "[А под вечер — #вакансия по #SMM от Labyket24.ru]",
        ])
        self.assertIn("SMM", title)
        self.assertNotIn("Свежий проект", title)

    def test_expired_project_rejected_in_check(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        v = core.Vacancy(
            id="ws:1", source="workspace", title="Дизайн сайта", company="Workspace",
            grade=None, salary=None, work_format="remote", city=None, country="RU",
            url="https://workspace.ru/tenders/1/", posted_at="2026-12-10",
            experience_months=None, description="", skills="",
            employment="freelance", employment_kind="project", expires_at=yesterday,
        )
        p = profile.blank()
        p.update({"employment": "freelance", "roles": ["design.web"]})
        self.assertEqual(core.check(v, profile.to_filters(p)), "expired")


class FreelanceWizardAndBackwardCompatTests(unittest.TestCase):
    def test_custom_budget_input_and_mode_switching_preserves_staff_fields(self):
        self.assertEqual(wizard.parse_custom_budget("15000"), 15000)
        self.assertEqual(wizard.parse_custom_budget("30к"), 30000)
        self.assertEqual(wizard.parse_custom_budget("от 25 000 ₽"), 25000)
        self.assertIsNone(wizard.parse_custom_budget("привет"))
        self.assertIsNone(wizard.parse_custom_budget("100"))

        andrey = {"chat_id": 341911274, "profile": profile.blank(), "mode": "setup"}
        andrey["profile"].update({
            "grades": ["senior"],
            "salary_min": 250_000,
            "formats": ["remote"],
            "regions": ["ru"],
        })

        def press(data):
            tg_api.handle_callback({
                "id": "cb", "data": data,
                "message": {"chat": {"id": 341911274}, "message_id": 77},
            })
            return edit.call_args.args[2:]

        with patch.object(tg_api, "_user", return_value=andrey), \
             patch.object(tg_api.store, "save_user"), \
             patch.object(tg_api.tg, "edit") as edit, \
             patch.object(tg_api.tg, "send"), \
             patch.object(tg_api.tg, "answer_callback"):
            press("te:freelance")
            press("nx:employment")
            press("td:design")
            press("nx:direction")
            press("tr:design.web")
            body, kb = press("nx:role")
            self.assertIn("Шаг 4 из 4. Оплата", body)
            cbs = [b["callback_data"] for r in kb for b in r]
            self.assertIn("tb:5000", cbs)
            self.assertIn("tb:100000", cbs)
            self.assertIn("bi:budget", cbs)

            # Нажимаем «Своя сумма» и вводим «35к»
            press("bi:budget")
            self.assertEqual(andrey["awaiting"], "budget")
            tg_api.handle_message({"chat": {"id": 341911274}, "text": "35к"})
            self.assertIsNone(andrey["awaiting"])
            self.assertEqual(andrey["profile"]["freelance_budget_min"], 35000)
            # Прежние штатные настройки сохранились
            self.assertEqual(andrey["profile"]["salary_min"], 250_000)
            self.assertEqual(andrey["profile"]["grades"], ["senior"])
            self.assertEqual(andrey["profile"]["regions"], ["ru"])

        # В режиме «Оба формата» оба порога видны и редактируются отдельно
        andrey["profile"]["employment"] = "both"
        text, kb = wizard.render_settings(andrey["profile"], beta=True)
        self.assertIn("Вилка (штат): от 250 000 ₽", text)
        self.assertIn("Бюджет (проекты): от 35 000 ₽", text)
        cbs = [b["callback_data"] for r in kb for b in r]
        self.assertIn("ed:salary", cbs)
        self.assertIn("ed:budget", cbs)

    def test_legacy_profile_backward_compatibility(self):
        legacy = {
            "roles": ["design.product"],
            "grades": ["middle"],
            "salary_min": 150_000,
            "formats": ["remote"],
            "regions": ["ru"],
        }
        flt = profile.to_filters(legacy)
        self.assertEqual(flt["employment"], ["fulltime"])
        self.assertIsNone(flt["freelance_budget_min"])
        # Обычный пользователь не видит группу «Биржи фриланса»
        src_kb = wizard.keyboard("sources", legacy, "edit", beta=False)
        cbs = [b["callback_data"] for r in src_kb for b in r]
        self.assertNotIn("tsrcgrp:freelance_boards", cbs)
        # Beta-пользователь видит «Биржи фриланса»
        beta_kb = wizard.keyboard("sources", legacy, "edit", beta=True)
        beta_cbs = [b["callback_data"] for r in beta_kb for b in r]
        self.assertIn("tsrcgrp:freelance_boards", beta_cbs)

    def test_digest_compact_format_preserved(self):
        v = core.Vacancy(
            id="kwork:9", source="kwork", title="Редизайн лендинга", company="Kwork",
            grade=None, salary=None, work_format="remote", city=None, country="RU",
            url="https://kwork.ru/projects/9", posted_at="2026-12-14",
            experience_months=None, description="Figma", skills="",
            employment="freelance", employment_kind="one_off",
            budget_min=15000, budget_max=30000, budget_currency="RUB", budget_kind="fixed",
        )
        digest = core.build_digest([v], ["design.web", "design.product"])
        self.assertIn("▸ <b>Редизайн лендинга</b>", digest)
        self.assertIn("Kwork · фриланс / проект · 15 000–30 000 ₽", digest)
        self.assertIn('<a href="https://kwork.ru/projects/9">Kwork ↗</a>', digest)


class _MemRedis:
    def __init__(self):
        self.values = {}

    def command(self, *args):
        op = args[0]
        if op == "GET":
            return self.values.get(args[1])
        if op == "SET":
            if "NX" in args and args[1] in self.values:
                return None
            self.values[args[1]] = args[2]
            return "OK"
        if op == "SADD":
            return 1
        if op == "EVAL":
            key, claim = args[3:5]
            if self.values.get(key) != claim:
                return None
            if "'DEL'" in args[1]:
                del self.values[key]
            else:
                self.values[key] = "sent"
            return "OK"
        raise AssertionError(args)


class FreelanceWorkflowAndDiagnosticsTests(unittest.TestCase):
    def _proj(self, vid: str, title: str, source: str = "fl", *,
              company: str = "FL.ru", desc: str = "Дизайн сайта в Figma",
              expires_at: str | None = None,
              published_ts: str | None = "2026-12-14T10:00:00Z") -> core.Vacancy:
        return core.Vacancy(
            id=vid, source=source, title=title, company=company,
            grade=None, salary=None, work_format="remote", city=None, country="RU",
            url=f"https://example.com/{vid}", posted_at="2026-12-14",
            experience_months=None, description=desc, skills="",
            employment="freelance", employment_kind="one_off",
            budget_min=20000, budget_max=30000, budget_currency="RUB",
            budget_kind="fixed", expires_at=expires_at, published_ts=published_ts,
        )

    def test_source_diagnostics_distinguishes_all_outcomes(self):
        # 1. blocked (HTTP 403)
        exc_403 = urllib.error.HTTPError("https://x", 403, "Forbidden", {}, None)
        self.assertEqual(diag.classify_exception(exc_403)[0], diag.STATUS_BLOCKED)
        # 2. http_error (HTTP 502)
        exc_502 = urllib.error.HTTPError("https://x", 502, "Bad Gateway", {}, None)
        self.assertEqual(diag.classify_exception(exc_502)[0], diag.STATUS_HTTP_ERROR)
        # 3. parse_error (XML)
        with patch.object(fl, "_fetch", return_value="<html>broken xml"):
            found, sd = diag.run_source("fl", lambda: fl.collect("2026-12-01", routes=["2"]))
            self.assertEqual(found, [])
            self.assertEqual(sd.status, diag.STATUS_PARSE_ERROR)
        # 4. empty (валидный RSS без item)
        with patch.object(fl, "_fetch", return_value="<rss><channel></channel></rss>"):
            found, sd = diag.run_source("fl", lambda: fl.collect("2026-12-01", routes=["2"]))
            self.assertEqual(found, [])
            self.assertEqual(sd.status, diag.STATUS_EMPTY)
        # 5. Kwork blocked (Cloudflare HTML) vs parse_error (нет stateData)
        with patch.object(kwork, "_fetch", return_value="<html><title>Just a moment...</title>cf-browser-verification</html>"):
            found, sd = diag.run_source("kwork", lambda: kwork.collect("2026-12-01", routes=["15"]))
            self.assertEqual(found, [])
            self.assertEqual(sd.status, diag.STATUS_BLOCKED)
        with patch.object(kwork, "_fetch", return_value="<html><body>обычная страница без JSON</body></html>"):
            found, sd = diag.run_source("kwork", lambda: kwork.collect("2026-12-01", routes=["15"]))
            self.assertEqual(found, [])
            self.assertEqual(sd.status, diag.STATUS_PARSE_ERROR)

    def test_unified_history_idempotency_silence_and_per_message_paging(self):
        redis = _MemRedis()
        user = {
            "chat_id": 341911274,
            "username": "andrey",
            "profile": {
                "employment": "both",
                "directions": ["design"],
                "roles": ["design.web"],
                "grades": ["senior"],
                "salary_min": 250000,
                "freelance_budget_min": 15000,
                "formats": ["remote"],
                "regions": ["ru"],
                "sources": [],
            },
            "seen": {},
            "seen_fp": {},
        }
        p1 = self._proj("telegram:designoffers/10", "Дизайн лендинга в Figma", source="telegram", company="@designoffers")
        p1_cross = self._proj("telegram:design_vacancy/99", "Дизайн лендинга в Figma", source="telegram", company="@design_vacancy")
        p2 = self._proj("fl:200", "Сделать лендинг на Tilda", source="fl")
        p_expired = self._proj("kwork:300", "Редизайн сайта", source="kwork", expires_at="2020-01-01")

        sent_calls = []

        def fake_send(chat_id, text, kb=None):
            sent_calls.append((chat_id, text, kb))
            return 1000 + len(sent_calls)

        with patch.object(store, "_command", side_effect=redis.command), \
             patch("finderjob.tg.send", side_effect=fake_send), \
             patch.object(daily.stats, "track"):
            store.save_user(user)

            # 09:00 основной дайджест доставляет p1 (и ставит seen + seen_fp)
            morning_user = store.load_user(341911274)
            with patch.object(core, "build_pages", return_value=["Утро стр 1", "Утро стр 2"]):
                self.assertEqual(daily.deliver(morning_user, [p1]), 1)
            self.assertEqual(len(sent_calls), 1)
            morning_msg_id = 1001

            # 14:00 фриланс-слот получает p1_cross (кросс-пост того же заказа!), p2 и p_expired
            # Должен доставить ТОЛЬКО p2 (p1_cross отсечён по seen_fp, p_expired по expires_at)
            day = daily.moscow_day()
            metrics: dict = {}
            with patch.object(core, "build_pages", return_value=["День стр 1", "День стр 2"]):
                count = freelance_sync.deliver_freelance(
                    store.load_user(341911274),
                    [p1_cross, p2, p_expired],
                    day=day,
                    slot="14",
                    metrics=metrics,
                )
            self.assertEqual(count, 1)
            self.assertEqual(metrics["already_seen"], 1)
            self.assertEqual(metrics["rejected"].get("expired"), 1)
            self.assertEqual(len(sent_calls), 2)
            day_msg_id = 1002

            # Пагинация утреннего и дневного сообщений независима!
            self.assertEqual(store.load_digest(341911274, morning_msg_id), ["Утро стр 1", "Утро стр 2"])
            self.assertEqual(store.load_digest(341911274, day_msg_id), ["День стр 1", "День стр 2"])

            # Повторный запуск того же слота 14 идемпотентен — ничего не отправляет
            count_dup = freelance_sync.deliver_freelance(
                store.load_user(341911274), [p2], day=day, slot="14"
            )
            self.assertEqual(count_dup, 0)
            self.assertEqual(len(sent_calls), 2)

            # В слоте 19 при отсутствии новых проектов — полная тишина (0 сообщений)
            count_19 = freelance_sync.deliver_freelance(
                store.load_user(341911274), [p1, p1_cross, p2], day=day, slot="19"
            )
            self.assertEqual(count_19, 0)
            self.assertEqual(len(sent_calls), 2)

    def test_non_beta_and_fulltime_users_skipped_in_freelance_sync(self):
        non_beta = {"chat_id": 999999, "profile": {"employment": "freelance", "roles": ["design.web"]}, "seen": {}}
        ft_beta = {"chat_id": 341911274, "profile": {"employment": "fulltime", "roles": ["design.web"]}, "seen": {}}
        p = self._proj("fl:1", "Сделать лендинг на Tilda")
        with patch("finderjob.tg.send") as send:
            self.assertEqual(freelance_sync.deliver_freelance(non_beta, [p], day="2026-12-14", slot="14", dry_run=True), 0)
            self.assertEqual(freelance_sync.deliver_freelance(ft_beta, [p], day="2026-12-14", slot="14", dry_run=True), 0)
            send.assert_not_called()

    def test_slot_window_and_age_metrics(self):
        self.assertEqual(freelance_sync.resolve_slot("auto", datetime(2026, 12, 14, 14, 5, tzinfo=daily.MOSCOW)), "14")
        self.assertEqual(freelance_sync.resolve_slot("auto", datetime(2026, 12, 14, 19, 2, tzinfo=daily.MOSCOW)), "19")
        self.assertFalse(freelance_sync.window_open(datetime(2026, 12, 14, 9, 0, tzinfo=daily.MOSCOW)))
        self.assertTrue(freelance_sync.window_open(datetime(2026, 12, 14, 14, 0, tzinfo=daily.MOSCOW)))
        self.assertTrue(freelance_sync.window_open(datetime(2026, 12, 14, 19, 0, tzinfo=daily.MOSCOW)))
        self.assertFalse(freelance_sync.window_open(datetime(2026, 12, 14, 23, 0, tzinfo=daily.MOSCOW)))

        now = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)  # 14:00 МСК
        v1 = self._proj("fl:1", "A", published_ts="2026-12-14T10:00:00Z")  # 1.0 ч
        v2 = self._proj("fl:2", "B", published_ts="2026-12-14T07:00:00Z")  # 4.0 ч
        age = diag.delivery_age_stats([v1, v2], now_utc=now)
        self.assertEqual(age["hours_min"], 1.0)
        self.assertEqual(age["hours_max"], 4.0)
        self.assertEqual(age["hours_median"], 2.5)
        self.assertEqual(age["today_count"], 2)

    def test_quality_audit_regressions_fixed(self):
        # 1. Год вроде «с 2018 года» не должен парситься как бюджет 2018 ₽
        b = budget_mod.parse_budget(
            "Удалённо, оплата в USD или RUB Embacy — дизайн-партнёр с 2018 года 300+ проектов",
            default_kind="fixed",
        )
        self.assertIsNone(b.min_amount)
        self.assertIsNone(b.max_amount)

        # 2. Ложноположительные из production-аудита отсечены, релевантные спасены
        def m(title: str, desc: str, cat: str, roles: list[str]) -> str | None:
            v = self._proj("t:1", title, desc=desc)
            v = core.replace(v, category=cat)
            return taxonomy.match_vacancy(v, roles, for_freelance=True)

        self.assertIsNone(m("Автомобильный копирайтер", "", "", ["dev.mobile"]))
        self.assertEqual(m("Автомобильный копирайтер", "", "", ["content.copywriter"]), "content.copywriter")
        self.assertIsNone(m("Видео в нейросети на 3.5 минуты в стиле gta6", "", "Аудио, видео, съемка", ["dev.ml"]))
        self.assertEqual(m("Видео в нейросети на 3.5 минуты в стиле gta6", "", "Аудио, видео, съемка", ["design.motion"]), "design.motion")
        self.assertIsNone(m("Интеграция 1С с e-com площадками и честным знаком", "этикетки и маркетплейсы", "разработка и поддержка 1c", ["design.graphic"]))
        self.assertEqual(m("Интеграция 1С с e-com площадками и честным знаком", "", "разработка и поддержка 1c", ["dev.backend"]), "dev.backend")
        self.assertIsNone(m("Амбассадор бренда «Бухгалтерия Сервис»", "", "", ["finance.accounting"]))
        self.assertIsNone(m("сценарист покерных Reels", "сценарии для Reels", "", ["design.motion"]))
        self.assertEqual(m("сценарист покерных Reels", "сценарии для Reels", "", ["content.copywriter"]), "content.copywriter")
        self.assertEqual(m("Разработка сайта-каталога лифтового оборудования", "", "проектирование сайта, программирование сайта", ["dev.fullstack"]), "dev.fullstack")
        self.assertEqual(m("Senior+ Digital Designers в Embacy", "брендинг, сайт, дизайн-система, UI", "", ["design.product", "design.web"]), "design.product")
        self.assertEqual(m("Контекстолог", "", "", ["content.paid"]), "content.paid")

        # 3. Чистка префикса «ОБЪЯВЛЕНИЕ Требуется ...» и отсев «Дайджест выходного дня»
        self.assertEqual(tg_src._title_of(["🌕 ОБЪЯВЛЕНИЕ Требуется дизайнер анимации"]), "дизайнер анимации")
        self.assertIsNotNone(tg_src._SKIP_POST_RE.search("Дайджест выходного дня 💬"))

    def test_recovery_after_failed_and_partial_delivery_and_lock_contention(self):
        redis = _MemRedis()
        day = daily.moscow_day()
        user = {
            "chat_id": 341911274,
            "username": "andrey",
            "profile": {
                "employment": "freelance",
                "directions": ["design"],
                "roles": ["design.web"],
                "sources": [],
            },
            "seen": {},
            "seen_fp": {},
        }
        p1 = self._proj("fl:501", "Сделать лендинг на Tilda")
        p2 = self._proj("fl:502", "Редизайн сайта в Figma")

        with patch.object(store, "_command", side_effect=redis.command):
            store.save_user(user)

            # 1. Сбой tg.send: замки снимаются, seen не тронут, повтор успешно доставляет
            with patch("finderjob.tg.send", side_effect=RuntimeError("Telegram 502")):
                with self.assertRaises(RuntimeError):
                    freelance_sync.deliver_freelance(
                        store.load_user(341911274), [p1], day=day, slot="14"
                    )
            self.assertNotIn(f"{store.DELIVERY_KEY}:{day}:fl:14:341911274", redis.values)
            self.assertNotIn(f"{store.USER_LOCK_KEY}:341911274", redis.values)
            self.assertEqual(store.load_user(341911274)["seen"], {})

            # Повторная попытка того же слота после сбоя — успешно доставляет p1
            with patch("finderjob.tg.send", return_value=2001) as send_ok, \
                 patch.object(store, "save_digest_for_message", side_effect=store.StoreError("Redis blip")):
                # 2. Частичный сбой save_digest_for_message после успешного tg.send:
                # слот всё равно фиксируется 'sent' и seen сохраняется (нет дубля и потерь)
                count = freelance_sync.deliver_freelance(
                    store.load_user(341911274), [p1], day=day, slot="14"
                )
            self.assertEqual(count, 1)
            send_ok.assert_called_once()
            self.assertEqual(redis.values.get(f"{store.DELIVERY_KEY}:{day}:fl:14:341911274"), "sent")
            self.assertIn("fl:501", store.load_user(341911274)["seen"])
            self.assertNotIn(f"{store.USER_LOCK_KEY}:341911274", redis.values)

            # 3. Занятый user_lock: слот 19 отпускает свой claim (не залипает),
            # после освобождения user_lock повторно доставляет p2 без потерь
            held_token = store.acquire_user_lock(341911274)
            self.assertIsNotNone(held_token)
            with patch("finderjob.tg.send", return_value=2002) as send_blocked:
                c_busy = freelance_sync.deliver_freelance(
                    store.load_user(341911274), [p1, p2], day=day, slot="19"
                )
            self.assertEqual(c_busy, 0)
            send_blocked.assert_not_called()
            # claim слота 19 снят — не блокирует повторный запуск!
            self.assertNotIn(f"{store.DELIVERY_KEY}:{day}:fl:19:341911274", redis.values)
            store.release_user_lock(341911274, held_token)

            # 4. Частичный сбой save_user после успешного tg.send в слоте 19:
            # слот НЕ откатывается (остаётся 'sent'), user_lock снимается, дубль невозможен
            with patch("finderjob.tg.send", return_value=2003) as send_19, \
                 patch.object(store, "save_user", side_effect=store.StoreError("Redis down")):
                with self.assertRaises(store.StoreError):
                    freelance_sync.deliver_freelance(
                        store.load_user(341911274), [p1, p2], day=day, slot="19"
                    )
            send_19.assert_called_once()
            self.assertEqual(redis.values.get(f"{store.DELIVERY_KEY}:{day}:fl:19:341911274"), "sent")
            self.assertNotIn(f"{store.USER_LOCK_KEY}:341911274", redis.values)
            # Повторный запуск слота 19 не шлёт дубль
            with patch("finderjob.tg.send") as send_dup:
                self.assertEqual(
                    freelance_sync.deliver_freelance(
                        store.load_user(341911274), [p1, p2], day=day, slot="19"
                    ),
                    0,
                )
                send_dup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
