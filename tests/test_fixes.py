"""Regression tests for the TM-engine accuracy, retrieval, reliability, and local-API security fixes."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import unittest

from bs4 import BeautifulSoup
from starlette.testclient import TestClient

from app.main import app
from app.models import PatentDocument, normalize_pub_date
from app.patent_sources import (
    _extract_section_in_language,
    _is_substantive_patent_doc,
    _recent_pd_thresholds,
    detect_text_language,
    text_matches_language,
)
from app.store import JobManager, _payload_is_final
from app.tm_engine import SKELETON_MATCH_MIN_WORDS, RollingTMEngine, _normalize_skeleton, run_rolling_simulation

EN_TEXT = (
    "The present invention relates to a pharmaceutical composition and to a method for the preparation of the "
    "composition. The composition comprises an active agent which is dispersed in a carrier, and the carrier is "
    "selected from the group consisting of polymers. In one embodiment, the agent is present in an amount of from "
    "1 to 10 percent by weight of the composition, wherein the composition is suitable for oral administration. "
    "It is an object of the invention to provide a stable formulation that can be stored for a long period."
)
DE_TEXT = (
    "Die vorliegende Erfindung betrifft eine pharmazeutische Zusammensetzung und ein Verfahren zur Herstellung der "
    "Zusammensetzung. Die Zusammensetzung umfasst einen Wirkstoff, der in einem Träger dispergiert ist, und der "
    "Träger wird aus der Gruppe der Polymere ausgewählt. In einer Ausführungsform ist der Wirkstoff in einer Menge "
    "von 1 bis 10 Gewichtsprozent der Zusammensetzung vorhanden, wobei die Zusammensetzung für die orale Verabreichung "
    "geeignet ist. Es ist eine Aufgabe der Erfindung, eine stabile Formulierung bereitzustellen, die sich lange "
    "lagern lässt und die nicht zerfällt, auch wenn sie mit Wasser in Kontakt kommt oder auf eine Oberfläche wird."
)


class TMEngineAccuracyTests(unittest.TestCase):
    def test_best_match_not_crowded_out_by_long_candidates(self) -> None:
        engine = RollingTMEngine()
        filler = " ".join(f"word{i}" for i in range(60))
        for i in range(100):
            engine._add_segment_to_tm(
                f"The pharmaceutical composition comprises the compound and a carrier {filler} item{i}."
            )
        engine._add_segment_to_tm("The pharmaceutical composition comprises the compound and an excipient.")
        q = "The pharmaceutical composition comprises the compound and a carrier."
        score = engine._best_fuzzy_score(q, _normalize_skeleton(q))
        self.assertGreaterEqual(score, 75)  # previously 0: genuine match was pruned before the length filter

    def test_one_word_change_scores_like_trados_not_character_level(self) -> None:
        engine = RollingTMEngine()
        engine._add_segment_to_tm("The compound of claim 1, wherein R1 is methyl and R2 is hydrogen.")
        q = "The compound of claim 1, wherein R1 is ethyl and R2 is hydrogen."
        score = engine._best_fuzzy_score(q, _normalize_skeleton(q))
        # Character-level ratio gave 99 (95-99% band); word-level puts it in the 85-94% band
        self.assertTrue(85 <= score <= 94, score)

    def test_unrelated_sentence_is_no_match(self) -> None:
        engine = RollingTMEngine()
        engine._add_segment_to_tm("The device further comprises a sensor configured to detect pressure.")
        q = "Heating was continued overnight until the starting material had been consumed entirely."
        self.assertLess(engine._best_fuzzy_score(q, _normalize_skeleton(q)), 50)

    def test_cjk_fuzzy_scoring_uses_characters(self) -> None:
        engine = RollingTMEngine()
        engine._add_segment_to_tm("本発明は医薬組成物に関するものであり、その製造方法を提供する。")
        q = "本発明は医薬組成物に関するものであり、その使用方法を提供する。"
        self.assertGreaterEqual(engine._best_fuzzy_score(q, _normalize_skeleton(q)), 85)

    def test_paragraph_tags_treated_consistently_in_first_and_later_patents(self) -> None:
        self.assertEqual(SKELETON_MATCH_MIN_WORDS, 1)

        def doc(n: str, date: str, start: int) -> PatentDocument:
            body = "\n".join(
                f"[{i:04d}] Unique sentence {n} number {i} with distinct words alpha{n}{i} beta{n}{i}."
                for i in range(start, start + 5)
            )
            return PatentDocument(pub_number=n, family_id=n, pub_date=date, description_text=body)

        rows, _ = run_rolling_simulation([doc("A", "2024-01-01", 1), doc("B", "2024-02-01", 20)])
        # Patent A: first tag is No Match, the other 4 tags are internal 98% skeleton matches.
        # Patent B: all 5 tags are 98% TM skeleton matches. Previously A's tags were all No Match.
        self.assertGreaterEqual(rows[0].match_95_99, 4)
        self.assertGreaterEqual(rows[1].match_95_99, 5)


class DateNormalisationTests(unittest.TestCase):
    def test_formats_normalised(self) -> None:
        self.assertEqual(normalize_pub_date("20240105"), "2024-01-05")
        self.assertEqual(normalize_pub_date("2024-1-5"), "2024-01-05")
        self.assertEqual(normalize_pub_date("05.01.2024"), "2024-01-05")
        self.assertEqual(normalize_pub_date("2024-01-05T00:00:00Z"), "2024-01-05")
        self.assertEqual(normalize_pub_date(""), "")

    def test_mixed_source_formats_sort_chronologically(self) -> None:
        docs = [
            PatentDocument(pub_number="DEC", family_id="1", pub_date="2024-12-01", description_text="x " * 50),
            PatentDocument(pub_number="JAN", family_id="2", pub_date="20240105", description_text="y " * 50),
        ]
        self.assertEqual(docs[1].pub_date, "2024-01-05")
        rows, _ = run_rolling_simulation(docs)
        self.assertEqual([r.file_ref for r in rows], ["JAN", "DEC"])

    def test_recent_windows_widen_from_three_months(self) -> None:
        thresholds = _recent_pd_thresholds(dt.date(2026, 12, 11))
        self.assertEqual(thresholds[0], "20260911")
        self.assertEqual(thresholds, sorted(thresholds, reverse=True))
        self.assertTrue(all(len(t) == 8 and t.isdigit() for t in thresholds))


class LanguageFilterTests(unittest.TestCase):
    def test_detects_languages(self) -> None:
        self.assertEqual(detect_text_language(EN_TEXT), "EN")
        self.assertEqual(detect_text_language(DE_TEXT), "DE")
        self.assertEqual(detect_text_language("본 발명은 의약 조성물에 관한 것이다. " * 5), "KO")
        self.assertEqual(detect_text_language("本発明は医薬組成物に関するものである。" * 5), "JA")
        self.assertEqual(detect_text_language("Short text."), "")  # too little to judge
        self.assertTrue(text_matches_language("Short text.", "DE"))  # benefit of the doubt

    def test_epo_section_never_falls_back_to_other_language(self) -> None:
        xml = (
            "<root><description lang='de'><p>" + DE_TEXT + "</p></description></root>"
        )
        txt, cells = _extract_section_in_language(BeautifulSoup(xml, "xml"), "description", "en")
        self.assertEqual((txt, cells), ("", []))

        xml_both = (
            "<root><claims lang='de'><p>" + DE_TEXT + "</p></claims>"
            "<claims lang='en'><p>" + EN_TEXT + "</p></claims></root>"
        )
        txt, _ = _extract_section_in_language(BeautifulSoup(xml_both, "xml"), "claims", "en")
        self.assertIn("pharmaceutical composition", txt)

        xml_untagged = "<root><description><p>" + EN_TEXT + "</p></description></root>"
        txt, _ = _extract_section_in_language(BeautifulSoup(xml_untagged, "xml"), "description", "en")
        self.assertIn("pharmaceutical composition", txt)

    def test_wrong_language_document_rejected(self) -> None:
        long_de = (DE_TEXT + "\n") * 4
        long_en = (EN_TEXT + "\n") * 4
        de_doc = PatentDocument(pub_number="EP1A1", family_id="1", language="EN", description_text=long_de)
        en_doc = PatentDocument(pub_number="EP2A1", family_id="2", language="EN", description_text=long_en)
        self.assertFalse(_is_substantive_patent_doc(de_doc))
        self.assertTrue(_is_substantive_patent_doc(en_doc))


class ReliabilityTests(unittest.TestCase):
    def test_final_status_detection_parses_json(self) -> None:
        self.assertTrue(_payload_is_final(json.dumps({"status": "completed"})))
        self.assertTrue(_payload_is_final(json.dumps({"status": "failed"})))
        # A title containing the status text must not end the stream
        self.assertFalse(_payload_is_final(json.dumps({"status": "analyzing", "title": '"status":"completed"'})))

    def test_full_queue_still_receives_final_snapshot(self) -> None:
        async def scenario() -> str:
            jm = JobManager()
            q: asyncio.Queue[str] = asyncio.Queue(maxsize=3)
            from app.models import AnalysisJob

            job = AnalysisJob(id="qtest", client_name="Q", status="analyzing")
            jm._subscribers[job.id] = {q}
            for _ in range(10):
                jm._broadcast(job)
            job.status = "completed"
            jm._broadcast(job)
            last = ""
            while not q.empty():
                last = q.get_nowait()
            return last

        self.assertTrue(_payload_is_final(asyncio.run(scenario())))

    def test_spawned_tasks_are_strongly_referenced(self) -> None:
        async def scenario() -> tuple[int, int]:
            jm = JobManager()
            gate = asyncio.Event()

            async def work() -> None:
                await gate.wait()

            task = jm._spawn(work())
            during = len(jm._tasks)
            gate.set()
            await task
            await asyncio.sleep(0)
            return during, len(jm._tasks)

        during, after = asyncio.run(scenario())
        self.assertEqual((during, after), (1, 0))


class LocalApiSecurityTests(unittest.TestCase):
    def test_cross_site_post_blocked_same_origin_allowed(self) -> None:
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            body = json.dumps({"raw_text": "EP4200317A1"})
            evil = client.post(
                "/api/patents/parse",
                content=body,
                headers={"Origin": "https://evil.example", "Content-Type": "text/plain"},
            )
            self.assertEqual(evil.status_code, 403)
            ok = client.post("/api/patents/parse", content=body, headers={"Origin": "http://127.0.0.1:8765"})
            self.assertEqual(ok.status_code, 200)
            no_origin = client.post("/api/patents/parse", content=body)
            self.assertEqual(no_origin.status_code, 200)

    def test_rebound_host_blocked(self) -> None:
        with TestClient(app, base_url="http://attacker.example") as client:
            self.assertEqual(client.get("/api/jobs").status_code, 403)


if __name__ == "__main__":
    unittest.main()
