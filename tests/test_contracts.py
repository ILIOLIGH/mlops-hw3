import io
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from nimbus.common import APIError, checked_name, matches
from nimbus.domain import Store, validate_ticket
from nimbus.evidence import CitationFilter, rule_answer, ticket_answer, tool_answer
from nimbus.lab import health
from nimbus.model import BudgetExceeded, Cancelled, Run, configuration
from nimbus.retrieval import context
from tools.audit_deployment import UPDATED_CORPUS
from tools.run_experiment import checks_retention
from tools.seed_knowledge import normalize_versions


class TicketTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "ticket.sqlite3"
        self.store = Store(self.path)
        self.principal = {"workspace": "case", "tenant_id": "aurora", "user_id": "alice"}
        self.payload = {"service_id": "upload", "subject": "Upload", "description": "Slow", "priority": "P3"}

    def test_persistent_replay_and_conflict(self):
        first, created = self.store.create(self.principal, "proposal", self.payload)
        self.assertTrue(created)
        replay, created = Store(self.path).create(self.principal, "proposal", self.payload)
        self.assertFalse(created)
        self.assertEqual(first, replay)
        with self.assertRaises(APIError) as failure:
            self.store.create(self.principal, "proposal", dict(self.payload, subject="changed"))
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(self.store.created("case"), [first])

    def test_workspaces_and_schema(self):
        first, _ = self.store.create(self.principal, "proposal", self.payload)
        self.assertIsNone(self.store.get("another", first["ticket_id"]))
        with self.assertRaises(APIError):
            validate_ticket(dict(self.payload, tenant_id="borealis"))
        with self.assertRaises(APIError):
            validate_ticket(dict(self.payload, service_id="../account"))

    def test_identifier_and_token(self):
        self.assertTrue(matches("secret", "secret"))
        self.assertFalse(matches("", ""))
        with self.assertRaises(APIError):
            checked_name("s1/../s2")


class ModelTests(unittest.TestCase):
    response = (
        b'{"message":{"content":"test"},"done":false}\n'
        b'{"message":{"content":""},"done":true,"prompt_eval_count":17,"eval_count":4}\n'
    )

    def runtime(self, **overrides):
        self.events = []
        config = configuration("baseline") | overrides
        return Run(config, lambda event, **detail: self.events.append((event, detail)), lambda: False)

    def test_retries_429_5xx_and_transport(self):
        for error in (HTTPError("http://mock", 429, "", {}, None),
                      HTTPError("http://mock", 503, "", {}, None), URLError(TimeoutError())):
            with self.subTest(error=type(error)):
                run = self.runtime()
                with patch("nimbus.model.open_chat", side_effect=[error, io.BytesIO(self.response)]):
                    list(run.chat([], stream=True))
                self.assertEqual(run.retries, 1)
                self.assertEqual(self.events[-1][1]["state"], "ok")
                self.assertEqual(run.input_tokens, 17)
                self.assertEqual(run.output_tokens, 4)
                self.assertIsNotNone(self.events[-1][1]["ttft_ms"])

    def test_partial_stream_is_not_replayed(self):
        run = self.runtime()
        with patch("nimbus.model.open_chat",
                   return_value=io.BytesIO(b'{"message":{"content":"partial"},"done":false}\n')) as transport:
            with self.assertRaises(APIError):
                list(run.chat([], stream=True))
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(run.retries, 0)

    def test_provider_token_limit_ends_as_limit(self):
        run = self.runtime()
        body = self.response.replace(b'"done":true', b'"done":true,"done_reason":"length"')
        with patch("nimbus.model.open_chat", return_value=io.BytesIO(body)):
            with self.assertRaises(BudgetExceeded):
                list(run.chat([], stream=True))
        self.assertEqual(self.events[-1][1]["state"], "limit")
        self.assertEqual(run.output_tokens, 4)

    def test_evaluation_rejects_mock_model(self):
        with patch("nimbus.lab.get_client") as client:
            client.return_value.json.return_value = (200, {
                "config": "baseline", "llm": True, "corpus_indexed": True, "model_backend": "mock"
            })
            self.assertEqual(health("unused", require_model=True)["model_backend"], "mock")
            with self.assertRaises(SystemExit):
                health("unused", require_model=True, require_real=True)

    def test_limit_and_cancel(self):
        run = self.runtime(max_model_calls=0)
        with self.assertRaises(BudgetExceeded):
            list(run.chat([], stream=True))
        run.disconnected = lambda: True
        with self.assertRaises(Cancelled):
            list(run.chat([], stream=True))

    def test_only_top_k_changes_in_candidate(self):
        baseline = configuration("baseline")
        candidate = configuration("candidate")
        delta = {key for key, value in baseline.items() if candidate[key] != value}
        self.assertEqual(delta, {"name", "revision", "top_k"})


class ContextTests(unittest.TestCase):
    def test_context_budget_keeps_whole_documents_with_source_metadata(self):
        doc = {"document_id": "rules", "version": 2, "chunk_id": 0, "content": "Evidence"}
        size = 79
        self.assertEqual(context([doc, doc], [], [], size)["documents"], [doc])
        self.assertEqual(context([doc, doc], [], [], 2 * size)["documents"], [doc, doc])
        self.assertEqual(context([doc], [], [], size - 1)["documents"], [])

    def test_upload_limit_comes_from_current_evidence_and_compares_units(self):
        source = {"document_id": "file_rule", "version": 9, "scope": "public",
                  "content": "Максимальный размер одного файла: Team — 2,5 ГиБ. Граница включается."}
        kind, answer = rule_answer("Можно загрузить файл 2 561 МиБ на Team?", [source], None)
        self.assertEqual(kind, "file_size_rule")
        self.assertIn("превышает", answer)
        self.assertIn("[file_rule v9]", answer)
        self.assertIn("можно загрузить",
                      rule_answer("Можно загрузить файл 2560 МиБ на Team?", [source], None)[1])
        self.assertIn("превышает", rule_answer(
            "Разрешён ли файл 2600 МиБ по нашему текущему тарифу?", [source], {"plan": "Team"}
        )[1])
        self.assertIsNone(rule_answer("Сейчас загрузка файлов работает нормально у нас?", [source],
                                      {"plan": "Team"}))

    def test_conflicting_rules_do_not_produce_a_numeric_answer(self):
        source = {"document_id": "a", "version": 1, "scope": "public",
                  "content": "Максимальный размер файла: Team — 99 МиБ."}
        ambiguous = dict(source, document_id="b", content="Максимальный размер файла: Team — 100 МиБ.")
        self.assertIsNone(rule_answer("Какой максимальный размер файла на Team?", [source, ambiguous], None))

    def test_streaming_citations_keep_only_known_versions(self):
        guard = CitationFilter([{"document_id": "rules", "version": 2}])
        self.assertEqual(guard.feed("Факт [document_id rul"), "Факт ")
        self.assertEqual(guard.feed("es v2] [other v1][rules v1]"), "[rules v2] ")
        self.assertEqual(guard.accepted, 1)
        self.assertEqual(guard.rejected, 2)

    def test_draft_and_bare_consent_require_explicit_confirmation(self):
        draft = {"status": "pending", "payload": {"subject": "Ошибка загрузки"}}
        self.assertEqual(ticket_answer(draft, None, "Подготовь обращение")[0], "draft")
        self.assertEqual(ticket_answer(None, draft, "Да.")[0], "draft_pending")
        confirmed = {"status": "confirmed", "ticket": {"ticket_id": "T-example"}}
        self.assertIn("T-example", ticket_answer(None, confirmed, "Да.")[1])

    def test_status_answer_uses_live_result(self):
        data = {"get_service_status": {"service_id": "upload", "region": "eu", "status": "degraded",
                                        "description": "Загрузка замедлена.", "incident_id": "INC-99"}}
        _, answer = tool_answer("Работает ли загрузка?", data)
        self.assertIn("частичная деградация", answer)
        self.assertIn("INC-99", answer)

    def test_rollout_checks_facts_independent_of_citation_style(self):
        response = {"state": "completed", "answer": "На Team хранится файл до 30 дней. "
                    "[document_id deleted_retention, version 2]"}
        self.assertTrue(checks_retention(response, 30))
        self.assertFalse(checks_retention(response, 90))
        self.assertFalse(checks_retention(dict(response, answer="30 дней"), 30))
        self.assertFalse(checks_retention(dict(response, state="limit"), 30))

    def test_only_latest_current_version_retains_current_status(self):
        first = {"document_id": "rules", "version": 1, "status": "current"}
        latest = dict(first, version=2)
        obsolete = dict(first, version=3, status="obsolete")
        result = normalize_versions([latest, first, obsolete])
        self.assertEqual([row["status"] for row in result], ["current", "obsolete", "obsolete"])
        self.assertEqual(first["status"], "current")
        with self.assertRaises(ValueError):
            normalize_versions([first, first])

    def test_isolated_audit_corpus_script_compiles(self):
        compile(UPDATED_CORPUS, "<audit-corpus>", "exec")
