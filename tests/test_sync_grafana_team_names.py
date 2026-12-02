import json
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts/sync-grafana-team-names.py"
SPEC = importlib.util.spec_from_file_location("sync_grafana_team_names", SCRIPT_PATH)
SYNC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SYNC)
fetch_teams = SYNC.fetch_teams
refresh_expression = SYNC.refresh_expression


class FakeGrafana:
    def __init__(self, response):
        self.response = response
        self.request_args = None

    def request(self, method, path, body=None):
        self.request_args = (method, path, body)
        return self.response


class FetchTeamsTests(unittest.TestCase):
    def test_reads_team_ids_and_names_from_grafana_data_frame(self):
        client = FakeGrafana({
            "results": {
                "A": {
                    "frames": [{
                        "schema": {"fields": [
                            {"name": "team_id"},
                            {"name": "team_name"},
                        ]},
                        "data": {"values": [
                            ["44f8227f-730d-4276-8837-8a997d1b309a"],
                            ["Test Team"],
                        ]},
                    }]
                }
            }
        })

        teams = fetch_teams(client, "postgres-uid")

        self.assertEqual(teams, [("44f8227f-730d-4276-8837-8a997d1b309a", "Test Team")])
        self.assertEqual(client.request_args[0:2], ("POST", "/api/ds/query"))
        self.assertIn("public.teams", client.request_args[2]["queries"][0]["rawSql"])

    def test_refuses_empty_team_table(self):
        client = FakeGrafana({"results": {"A": {"frames": []}}})

        with self.assertRaisesRegex(RuntimeError, "no active teams"):
            fetch_teams(client, "postgres-uid")


class RefreshExpressionTests(unittest.TestCase):
    def test_refreshes_exported_sandbox_creation_rule_expressions(self):
        rules = json.loads(
            (ROOT / "grafana/alerts/provisioning/alert-rules.json").read_text(encoding="utf-8")
        )
        teams = [("44f8227f-730d-4276-8837-8a997d1b309a", 'Team "A"')]

        for uid in ("e2b-sbx-create-499", "e2b-sbx-create-4xx", "e2b-sbx-create-5xx"):
            with self.subTest(uid=uid):
                rule = next(rule for rule in rules if rule["uid"] == uid)
                expression = next(item["model"]["expr"] for item in rule["data"]
                                  if item.get("refId") == "A")
                refreshed = refresh_expression(expression, teams)
                self.assertIn('"Team \\"A\\""', refreshed)
                self.assertIn("sum by (team_id", refreshed)
                self.assertTrue(refreshed.endswith(
                    '"team_name", "(未知team)", "team_name", "^$")'
                ))
                self.assertNotIn("默默's Default Team", refreshed)

    def test_escapes_dollar_in_team_name_replacement(self):
        expression = (
            'label_replace(sum by (team_id) (vector(1)), "team_name", "old", '
            '"team_id", "old-id")'
        )

        refreshed = refresh_expression(
            expression, [("44f8227f-730d-4276-8837-8a997d1b309a", "Team $1")]
        )

        self.assertIn('"Team $$1"', refreshed)

    def test_requires_existing_team_name_wrappers(self):
        with self.assertRaisesRegex(ValueError, "existing team_name"):
            refresh_expression('sum by (team_id) (vector(1))', [])


if __name__ == "__main__":
    unittest.main()
