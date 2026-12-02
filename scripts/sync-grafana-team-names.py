#!/usr/bin/env python3
"""Refresh team_name labels in sandbox-creation alert rules from PostgreSQL."""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RULE_UIDS = (
    "e2b-sbx-create-499",
    "e2b-sbx-create-4xx",
    "e2b-sbx-create-5xx",
)
TEAM_QUERY = (
    "SELECT id::text AS team_id, name AS team_name "
    "FROM public.teams WHERE deleted_at IS NULL ORDER BY id"
)


def load_config() -> dict[str, str]:
    env_file = ROOT / ".env"
    config: dict[str, str] = {}
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                config[key.strip()] = value.strip()
    for key in ("GRAFANA_URL", "GRAFANA_TOKEN", "GRAFANA_USER", "GRAFANA_PASS",
                "TEAM_POSTGRES_DS_UID"):
        if key in os.environ:
            config[key] = os.environ[key]
    return config


class GrafanaClient:
    def __init__(self, config: dict[str, str]):
        self.base_url = config["GRAFANA_URL"].rstrip("/")
        self.token = config.get("GRAFANA_TOKEN", "")
        self.user = config.get("GRAFANA_USER", "")
        self.password = config.get("GRAFANA_PASS", "")
        if not self.token and not (self.user and self.password):
            raise ValueError("Set GRAFANA_TOKEN or both GRAFANA_USER and GRAFANA_PASS")

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        else:
            import base64

            credentials = f"{self.user}:{self.password}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(credentials).decode()
        if body is not None:
            headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        req = urllib.request.Request(
            self.base_url + path, data=payload, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            details = error.read().decode(errors="replace")
            raise RuntimeError(
                f"Grafana API {method} {path} failed: HTTP {error.code}: {details}"
            ) from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Grafana API {method} {path} failed: {error}") from error


def fetch_teams(client: GrafanaClient, datasource_uid: str) -> list[tuple[str, str]]:
    response = client.request(
        "POST",
        "/api/ds/query",
        {
            "queries": [
                {
                    "refId": "A",
                    "datasource": {
                        "type": "grafana-postgresql-datasource",
                        "uid": datasource_uid,
                    },
                    "rawSql": TEAM_QUERY,
                    "format": "table",
                    "editorMode": "code",
                    "intervalMs": 1000,
                    "maxDataPoints": 2000,
                }
            ],
            "from": "now-1h",
            "to": "now",
        },
    )
    result = response.get("results", {}).get("A", {})
    if result.get("error"):
        raise RuntimeError(f"PostgreSQL team query failed: {result['error']}")

    teams: dict[str, str] = {}
    for frame in result.get("frames", []):
        fields = frame.get("schema", {}).get("fields", [])
        names = [field.get("name") for field in fields]
        try:
            id_index = names.index("team_id")
            name_index = names.index("team_name")
        except ValueError as error:
            raise RuntimeError(
                "PostgreSQL result must contain team_id and team_name columns"
            ) from error

        columns = frame.get("data", {}).get("values", [])
        if len(columns) <= max(id_index, name_index):
            raise RuntimeError("PostgreSQL team query returned malformed data")
        if len(columns[id_index]) != len(columns[name_index]):
            raise RuntimeError("PostgreSQL team query returned mismatched column lengths")
        for team_id, team_name in zip(columns[id_index], columns[name_index]):
            try:
                normalized_id = str(uuid.UUID(str(team_id)))
            except (ValueError, AttributeError, TypeError) as error:
                raise RuntimeError(f"Invalid team ID returned by PostgreSQL: {team_id!r}") from error
            if not isinstance(team_name, str) or not team_name:
                raise RuntimeError(f"Empty or invalid team name for team {normalized_id}")
            if normalized_id in teams:
                raise RuntimeError(f"Duplicate team ID returned by PostgreSQL: {normalized_id}")
            teams[normalized_id] = team_name

    if not teams:
        raise RuntimeError("PostgreSQL team query returned no active teams; refusing to update")
    return sorted(teams.items())


def _call_arguments(expression: str) -> list[str] | None:
    text = expression.strip()
    prefix = "label_replace("
    if not text.startswith(prefix):
        return None

    depth = 0
    quote: str | None = None
    escaped = False
    end = -1
    for index in range(len(prefix) - 1, len(text)):
        char = text[index]
        if quote:
            if quote != "`" and escaped:
                escaped = False
            elif quote != "`" and char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ('"', "`"):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                end = index
                break

    if end != len(text) - 1:
        raise ValueError("Malformed label_replace expression")

    args_text = text[len(prefix):end]
    args: list[str] = []
    start = 0
    parens = brackets = braces = 0
    quote = None
    escaped = False
    for index, char in enumerate(args_text):
        if quote:
            if quote != "`" and escaped:
                escaped = False
            elif quote != "`" and char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ('"', "`"):
            quote = char
        elif char == "(":
            parens += 1
        elif char == ")":
            parens -= 1
        elif char == "[":
            brackets += 1
        elif char == "]":
            brackets -= 1
        elif char == "{":
            braces += 1
        elif char == "}":
            braces -= 1
        elif char == "," and parens == brackets == braces == 0:
            args.append(args_text[start:index].strip())
            start = index + 1
    args.append(args_text[start:].strip())
    return args


def _promql_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def refresh_expression(expression: str, teams: list[tuple[str, str]]) -> str:
    base = expression
    wrappers = 0
    while True:
        args = _call_arguments(base)
        if args is None or len(args) != 5:
            break
        try:
            destination = json.loads(args[1])
            source = json.loads(args[3])
        except json.JSONDecodeError:
            break
        if destination != "team_name" or source not in ("team_id", "team_name"):
            break
        base = args[0]
        wrappers += 1

    if not wrappers:
        raise ValueError("Expected existing team_name label_replace wrappers in alert expression")

    for team_id, team_name in teams:
        exact_id = f"^{team_id}$"
        base = (
            f"label_replace({base}, \"team_name\", {_promql_string(team_name.replace('$', '$$'))}, "
            f"\"team_id\", {_promql_string(exact_id)})"
        )
    return f'label_replace({base}, "team_name", "(未知team)", "team_name", "^$")'


def prepare_rule(rule: dict[str, Any], teams: list[tuple[str, str]]) -> dict[str, Any]:
    updated = copy.deepcopy(rule)
    queries = [
        item for item in updated.get("data", [])
        if item.get("refId") == "A" and isinstance(item.get("model"), dict)
    ]
    if len(queries) != 1 or not isinstance(queries[0]["model"].get("expr"), str):
        raise ValueError(f"Alert {rule.get('uid')} has no unique Loki query expression")
    queries[0]["model"]["expr"] = refresh_expression(queries[0]["model"]["expr"], teams)
    for server_field in (
        "id", "orgID", "updated", "provenance", "notification_settings", "record"
    ):
        updated.pop(server_field, None)
    return updated


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="show changes without updating alerts")
    args = parser.parse_args()

    config = load_config()
    missing = [key for key in ("GRAFANA_URL", "TEAM_POSTGRES_DS_UID") if not config.get(key)]
    if missing:
        print(f"Missing configuration: {', '.join(missing)}", file=sys.stderr)
        return 2

    try:
        client = GrafanaClient(config)
        teams = fetch_teams(client, config["TEAM_POSTGRES_DS_UID"])
        print(f"Loaded {len(teams)} active teams from PostgreSQL")

        prepared: list[tuple[str, dict[str, Any], bool]] = []
        for uid in RULE_UIDS:
            path = f"/api/v1/provisioning/alert-rules/{urllib.parse.quote(uid, safe='')}"
            live_rule = client.request("GET", path)
            updated_rule = prepare_rule(live_rule, teams)
            current_expr = next(
                item["model"]["expr"] for item in live_rule["data"] if item.get("refId") == "A"
            )
            updated_expr = next(
                item["model"]["expr"] for item in updated_rule["data"] if item.get("refId") == "A"
            )
            prepared.append((uid, updated_rule, current_expr != updated_expr))

        changes = sum(changed for _, _, changed in prepared)
        if args.dry_run:
            for uid, _, changed in prepared:
                print(f"DRY_RUN {'would update' if changed else 'unchanged':12} {uid}")
            print(f"{changes} alert rules would be updated")
            return 0

        for uid, rule, changed in prepared:
            if not changed:
                print(f"unchanged     {uid}")
                continue
            path = f"/api/v1/provisioning/alert-rules/{urllib.parse.quote(uid, safe='')}"
            client.request("PUT", path, rule)
            print(f"updated       {uid}")
        print(f"Team-name mapping refreshed for {len(teams)} active teams")
        return 0
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"Team-name sync failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
