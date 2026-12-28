import datetime
import io
import json
import ssl
import sys
import unittest
from unittest.mock import patch

import pncp_radar


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestPncpRadarRetry(unittest.TestCase):
    def test_retries_transient_timeout_and_recovers(self):
        calls = {"count": 0}
        payload = {
            "totalPaginas": 1,
            "data": [
                {
                    "numeroControlePNCP": "00394502000144-1-000001/2026",
                    "objetoCompra": "Elaboração de laudo técnico PMOC e climatização",
                    "orgaoEntidade": {"razaoSocial": "Órgão Teste"},
                    "unidadeOrgao": {"ufSigla": "RJ", "municipioNome": "Rio de Janeiro"},
                    "valorTotalEstimado": 15000.0,
                    "dataEncerramentoProposta": "2099-12-10T10:00:00",
                }
            ],
        }

        def fake_opener(req, timeout=None, context=None):
            calls["count"] += 1
            if calls["count"] <= 2:
                raise TimeoutError("The read operation timed out")
            if "codigoModalidadeContratacao=8" in req.full_url:
                return _FakeResp(json.dumps(payload).encode("utf-8"))
            return _FakeResp(json.dumps({"totalPaginas": 1, "data": []}).encode("utf-8"))

        results, errors, scanned = pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=1,
            timeout=5,
            retries=3,
            opener=fake_opener,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(errors, [])
        self.assertEqual(scanned, 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "00394502000144-1-000001/2026")
        self.assertGreaterEqual(calls["count"], 3)

    def test_reports_error_after_exhausting_retries(self):
        def always_timeout(req, timeout=None, context=None):
            raise TimeoutError("The read operation timed out")

        results, errors, scanned = pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=1,
            timeout=5,
            retries=2,
            opener=always_timeout,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(results, [])
        self.assertEqual(scanned, 0)
        self.assertEqual(len(errors), 2)
        self.assertIn("timed out", errors[0])

    def test_global_budget_stops_before_wrapper_timeout_and_preserves_partial_results(self):
        now = {"t": 0.0}

        def fake_monotonic():
            return now["t"]

        def fake_opener(req, timeout=None, context=None):
            now["t"] += 46.0
            mod = "8" if "codigoModalidadeContratacao=8" in req.full_url else "6"
            payload = {
                "totalPaginas": 3,
                "data": [
                    {
                        "numeroControlePNCP": f"00394502000144-1-00000{mod}/2026",
                        "objetoCompra": f"Contratação de laudo técnico PMOC mod {mod}",
                        "orgaoEntidade": {"razaoSocial": "Órgão Teste"},
                        "unidadeOrgao": {"ufSigla": "RJ", "municipioNome": "Rio de Janeiro"},
                        "valorTotalEstimado": 10000.0,
                        "dataEncerramentoProposta": "2099-12-10T10:00:00",
                    }
                ],
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        results, errors, scanned = pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=3,
            timeout=25,
            retries=2,
            opener=fake_opener,
            sleep_fn=lambda _: None,
            max_total_seconds=90.0,
            monotonic_fn=fake_monotonic,
        )
        self.assertEqual(scanned, 2)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(errors), 1)
        self.assertIn("limite global", errors[0])

    def test_interleaved_round_robin_covers_both_modalities_on_page_1_first(self):
        requested_urls = []

        def fake_opener_with_items(req, timeout=None, context=None):
            requested_urls.append(req.full_url)
            payload = {
                "totalPaginas": 2,
                "data": [
                    {
                        "numeroControlePNCP": f"id-{len(requested_urls)}",
                        "objetoCompra": "Aquisição de material de escritório",
                    }
                ],
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=2,
            timeout=10,
            retries=1,
            opener=fake_opener_with_items,
            sleep_fn=lambda _: None,
            max_total_seconds=60.0,
        )
        self.assertEqual(len(requested_urls), 4)
        self.assertIn("codigoModalidadeContratacao=8", requested_urls[0])
        self.assertIn("pagina=1", requested_urls[0])
        self.assertIn("codigoModalidadeContratacao=6", requested_urls[1])
        self.assertIn("pagina=1", requested_urls[1])
        self.assertIn("codigoModalidadeContratacao=8", requested_urls[2])
        self.assertIn("pagina=2", requested_urls[2])
        self.assertIn("codigoModalidadeContratacao=6", requested_urls[3])
        self.assertIn("pagina=2", requested_urls[3])

    def test_attempt_timeout_clamped_to_remaining_budget_and_skips_backoff_past_deadline(self):
        times = iter([4.0, 9.0, 9.0])
        seen_timeouts = []
        sleeps = []

        def fake_monotonic():
            return next(times)

        def failing_opener(req, timeout=None, context=None):
            seen_timeouts.append(timeout)
            raise TimeoutError("The read operation timed out")

        with self.assertRaises(TimeoutError):
            pncp_radar._fetch_page_json(
                "https://pncp.gov.br/test",
                timeout=25,
                ctx=None,
                retries=2,
                opener=failing_opener,
                sleep_fn=sleeps.append,
                deadline=10.0,
                monotonic_fn=fake_monotonic,
            )

        self.assertEqual(len(seen_timeouts), 1)
        self.assertLessEqual(seen_timeouts[0], 6.0)
        self.assertEqual(sleeps, [])

    def test_main_returns_nonzero_when_budget_exhausted_with_zero_scanned(self):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["pncp_radar.py", "--uf", "RJ"]), patch.object(
            pncp_radar,
            "fetch_pncp_opportunities",
            return_value=([], ["mod=8 p=1: limite global de 150s atingido"], 0),
        ), patch("sys.stdout", buf):
            rc = pncp_radar.main()
        self.assertEqual(rc, 1)
        self.assertIn("API Indisponível/Timeout", buf.getvalue())

        buf_partial = io.StringIO()
        partial_opp = {
            "id": "00394502000144-1-000001/2026",
            "orgao": "Órgão Teste",
            "objeto": "Laudo técnico",
            "localidade": "Rio de Janeiro/RJ",
            "valor": "R$ 10,000.00",
            "prazo": "2026-12-10",
            "link": "https://pncp.gov.br/app/editais/00394502000144-1-000001%2F2026",
            "keywords": ["laudo"],
        }
        with patch.object(sys, "argv", ["pncp_radar.py", "--uf", "RJ"]), patch.object(
            pncp_radar,
            "fetch_pncp_opportunities",
            return_value=([partial_opp], ["mod=6 p=2: limite global de 150s atingido"], 50),
        ), patch("sys.stdout", buf_partial):
            rc_partial = pncp_radar.main()
        self.assertEqual(rc_partial, 0)
        self.assertIn("Avisos parciais", buf_partial.getvalue())

    def test_parallel_workers_collects_both_modalities_and_isolates_single_failure(self):
        import threading

        seen_timeouts = []
        lock = threading.Lock()

        def fake_opener(req, timeout=None, context=None):
            with lock:
                seen_timeouts.append(timeout)
            if "codigoModalidadeContratacao=8" in req.full_url:
                raise TimeoutError("The read operation timed out")
            payload = {
                "totalPaginas": 1,
                "data": [
                    {
                        "numeroControlePNCP": "00394502000144-1-000099/2026",
                        "objetoCompra": "Manutenção de chiller e PMOC",
                        "orgaoEntidade": {"razaoSocial": "Órgão Paralelo"},
                        "unidadeOrgao": {"ufSigla": "RJ", "municipioNome": "Niterói"},
                        "valorTotalEstimado": 42000.0,
                        "dataEncerramentoProposta": "2099-12-12T10:00:00",
                    }
                ],
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        results, errors, scanned = pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=2,
            timeout=60,
            retries=1,
            opener=fake_opener,
            sleep_fn=lambda _: None,
            max_total_seconds=200.0,
            workers=2,
        )
        self.assertEqual(scanned, 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], "00394502000144-1-000099/2026")
        self.assertEqual(len(errors), 1)
        self.assertIn("mod=8 p=1", errors[0])
        self.assertTrue(all(t == 60.0 for t in seen_timeouts))

    def test_main_defaults_pass_60s_timeout_and_2_workers(self):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["pncp_radar.py", "--uf", "RJ"]), patch.object(
            pncp_radar,
            "fetch_pncp_opportunities",
            return_value=([], ["mod=8 p=1: err", "mod=6 p=1: err"], 0),
        ) as mock_fetch, patch("sys.stdout", buf):
            rc = pncp_radar.main()
        self.assertEqual(rc, 1)
        kwargs = mock_fetch.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 60)
        self.assertEqual(kwargs["workers"], 2)
        self.assertEqual(kwargs["max_total_seconds"], 200.0)
        self.assertIn("mod=8 p=1: err | mod=6 p=1: err", buf.getvalue())

    def test_excludes_medical_false_positives_and_expired_deadlines(self):
        self.assertEqual(
            pncp_radar.is_engineering_opportunity(
                pncp_radar.normalize_text("CONTRATAÇÃO DE JUNTA MÉDICA PARA LAUDO E PERÍCIA")
            ),
            [],
        )
        self.assertIn(
            "climatizacao",
            pncp_radar.is_engineering_opportunity(
                pncp_radar.normalize_text("Manutenção de Climatização e PMOC")
            ),
        )
        self.assertTrue(pncp_radar.is_deadline_expired("2026-12-15", datetime.date(2026, 12, 22)))
        self.assertFalse(pncp_radar.is_deadline_expired("2026-12-30", datetime.date(2026, 12, 22)))

    def test_tls_verification_is_enabled_in_fetch_pncp_opportunities(self):
        seen_contexts = []

        def fake_opener(req, timeout=None, context=None):
            seen_contexts.append(context)
            return _FakeResp(json.dumps({"totalPaginas": 1, "data": []}).encode("utf-8"))

        pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=1,
            timeout=5,
            retries=1,
            opener=fake_opener,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(seen_contexts)
        for ctx in seen_contexts:
            self.assertIsInstance(ctx, ssl.SSLContext)
            self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ctx.check_hostname)

    def test_clinic_hvac_pmoc_tender_not_falsely_excluded(self):
        matched = pncp_radar.is_engineering_opportunity(
            pncp_radar.normalize_text("Manutenção de chiller e PMOC para Clínica Médica Municipal")
        )
        self.assertIn("chiller", matched)
        self.assertIn("pmoc", matched)

        pure_medical = pncp_radar.is_engineering_opportunity(
            pncp_radar.normalize_text("Contratação de clínica médica para exame admissional e laudo médico")
        )
        self.assertEqual(pure_medical, [])

    def test_today_injection_is_deterministic(self):
        requested_urls = []

        def fake_opener(req, timeout=None, context=None):
            requested_urls.append(req.full_url)
            if "codigoModalidadeContratacao=8" in req.full_url:
                payload = {
                    "totalPaginas": 1,
                    "data": [
                        {
                            "numeroControlePNCP": "00394502000144-1-000010/2026",
                            "objetoCompra": "Manutenção de chiller e PMOC",
                            "dataEncerramentoProposta": "2026-05-09T10:00:00",
                        },
                        {
                            "numeroControlePNCP": "00394502000144-1-000011/2026",
                            "objetoCompra": "Manutenção de chiller e PMOC",
                            "dataEncerramentoProposta": "2026-05-15T10:00:00",
                        },
                    ],
                }
            else:
                payload = {"totalPaginas": 1, "data": []}
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        results, errors, scanned = pncp_radar.fetch_pncp_opportunities(
            days=7,
            uf="RJ",
            max_pages=1,
            timeout=5,
            retries=1,
            opener=fake_opener,
            sleep_fn=lambda _: None,
            today=datetime.date(2026, 5, 10),
        )
        self.assertEqual(errors, [])
        self.assertEqual(scanned, 2)
        self.assertTrue(requested_urls)
        for url in requested_urls:
            self.assertIn("dataInicial=20260503", url)
            self.assertIn("dataFinal=20260510", url)
        self.assertEqual([r["id"] for r in results], ["00394502000144-1-000011/2026"])


if __name__ == "__main__":
    unittest.main()
