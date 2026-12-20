import unittest

from weekly_intel import (
    article_fingerprint,
    build_demo_inputs,
    build_deterministic_summary,
    compute_weekly_diff,
    render_html_report,
    render_markdown_report,
    verify_item_citations,
)


class TestWeeklyIntelBot(unittest.TestCase):
    def test_stateful_diff_suppresses_seen_articles_and_flags_alerts(self) -> None:
        config = {
            "alert_move_pct": 4.0,
            "trigger_keywords": ["acquisition", "guidance", "förvärv"],
        }
        shared_headline = "Hexagon AB posts solid quarterly cash flow - Reuters"
        new_ma_headline = "Hexagon AB announces acquisition of metrology SaaS startup - FT"

        # Run 1: empty snapshot baseline
        obs1 = [
            {
                "name": "Hexagon AB",
                "ticker": "HEXA-B.ST",
                "sector": "Measurement",
                "market": {"price": 100.0, "currency": "SEK", "move_5d_pct": 0.5},
                "articles": [{"title": shared_headline, "link": "https://ex.com/1", "source": "Reuters"}],
            }
        ]
        diff1 = compute_weekly_diff(obs1, {"last_run_utc": None, "prices": {}, "seen_articles": []}, config)
        self.assertEqual(len(diff1["new_items"]), 1)
        self.assertEqual(diff1["suppressed_seen_count"], 0)
        self.assertIn(article_fingerprint(shared_headline), diff1["next_state"]["seen_articles"])

        # Run 2: same shared headline + new acquisition headline + +5.5% price jump
        obs2 = [
            {
                "name": "Hexagon AB",
                "ticker": "HEXA-B.ST",
                "sector": "Measurement",
                "market": {"price": 105.5, "currency": "SEK", "move_5d_pct": 5.5},
                "articles": [
                    {"title": shared_headline, "link": "https://ex.com/1", "source": "Reuters"},
                    {"title": new_ma_headline, "link": "https://ex.com/2", "source": "FT"},
                ],
            }
        ]
        diff2 = compute_weekly_diff(obs2, diff1["next_state"], config)
        self.assertEqual(diff2["suppressed_seen_count"], 1)
        self.assertEqual(len(diff2["new_items"]), 1)
        self.assertEqual(diff2["new_items"][0]["title"], new_ma_headline)
        self.assertIn("acquisition", diff2["new_items"][0]["triggers"])
        self.assertAlmostEqual(diff2["market_rows"][0]["delta_since_last_run_pct"] or 0.0, 5.5, places=2)
        alert_kinds = {a["kind"] for a in diff2["alerts"]}
        self.assertEqual(alert_kinds, {"PRICE_MOVE", "MA_TRIGGER"})

    def test_citation_verifier_catches_hallucinated_item_id(self) -> None:
        ok, cited, invalid = verify_item_citations("Hexagon made a deal [Item 1].", {1, 2})
        self.assertTrue(ok)
        self.assertEqual(cited, {1})
        self.assertEqual(invalid, set())

        bad_ok, _, bad_invalid = verify_item_citations("Imagined claim [Item 9].", {1, 2})
        self.assertFalse(bad_ok)
        self.assertEqual(bad_invalid, {9})

    def test_demo_end_to_end_renders_markdown_and_html(self) -> None:
        config = {
            "alert_move_pct": 4.0,
            "trigger_keywords": ["acquisition", "guidance", "förvärv"],
        }
        raw_obs, prev_state = build_demo_inputs()
        diff = compute_weekly_diff(raw_obs, prev_state, config, run_utc="2026-12-20 22:00 UTC")
        self.assertEqual(diff["suppressed_seen_count"], 2)
        self.assertEqual(len(diff["new_items"]), 3)
        self.assertGreaterEqual(len(diff["alerts"]), 3)

        summary = build_deterministic_summary(diff)
        valid_ids = {int(it["item_id"]) for it in diff["new_items"]}
        passed, _, _ = verify_item_citations(summary, valid_ids)
        self.assertTrue(passed)

        md = render_markdown_report(diff, summary, "PASS", "demo")
        html_doc = render_html_report(diff, summary, "PASS", "demo")
        self.assertIn("Weekly M&A & Market Intelligence Delta Brief", md)
        self.assertIn("[Item 1]", md)
        self.assertIn("Hexagon AB", html_doc)
        self.assertIn("cf-strong-pos", html_doc)
        self.assertIn("Item 1", html_doc)


if __name__ == "__main__":
    unittest.main()
