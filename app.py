import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


BASE_DIR = Path(__file__).resolve().parent
DATABASE = BASE_DIR / "fpl_data.sqlite"
PAGE = BASE_DIR / "index.html"
PORT = 8000

METRICS = {
    "total_points": "Total points",
    "minutes": "Minutes",
    "goals_scored": "Goals",
    "assists": "Assists",
    "clean_sheets": "Clean sheets",
    "goals_conceded": "Goals conceded",
    "own_goals": "Own goals",
    "penalties_saved": "Penalties saved",
    "penalties_missed": "Penalties missed",
    "yellow_cards": "Yellow cards",
    "red_cards": "Red cards",
    "saves": "Saves",
    "bonus": "Bonus points",
    "bps": "BPS",
    "influence": "Influence",
    "creativity": "Creativity",
    "threat": "Threat",
    "ict_index": "ICT index",
    "clearances_blocks_interceptions": "Clearances, blocks & interceptions",
    "recoveries": "Recoveries",
    "tackles": "Tackles",
    "defensive_contribution": "Defensive contribution",
    "starts": "Starts",
    "expected_goals": "Expected goals",
    "expected_assists": "Expected assists",
    "goals_plus_assists": "Goals + Assists",
    "xg_plus_xa": "xG + xA",
    "expected_goal_involvements": "Expected goal involvements",
    "expected_goals_conceded": "Expected goals conceded",
}

METRIC_EXPRESSIONS = {
    "goals_plus_assists": "(CAST(e.goals_scored AS REAL) + CAST(e.assists AS REAL))",
    "xg_plus_xa": "(CAST(e.expected_goals AS REAL) + CAST(e.expected_assists AS REAL))",
}


class AppHandler(BaseHTTPRequestHandler):
    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        request = urlparse(self.path)
        if request.path == "/":
            try:
                body = PAGE.read_bytes()
            except OSError:
                self.send_error(500, "Could not read index.html")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if request.path == "/api/teams":
            try:
                with sqlite3.connect(DATABASE) as db:
                    teams = [
                        {"id": row[0], "name": row[1], "short_name": row[2]}
                        for row in db.execute("SELECT id, name, short_name FROM teams ORDER BY name")
                    ]
            except sqlite3.Error as error:
                self.send_json({"error": f"Database query failed: {error}"}, 500)
                return
            self.send_json({"teams": teams})
            return

        if request.path != "/api/players":
            self.send_error(404)
            return

        query = parse_qs(request.query)
        metric = query.get("metric", ["total_points"])[0]
        if metric not in METRICS:
            self.send_json({"error": "Unknown metric"}, 400)
            return

        position = query.get("position", ["all"])[0]
        if position not in {"all", "1", "2", "3", "4"}:
            self.send_json({"error": "Unknown position"}, 400)
            return

        direction = query.get("direction", ["desc"])[0]
        if direction not in {"asc", "desc"}:
            self.send_json({"error": "Unknown sort direction"}, 400)
            return

        try:
            limit = int(query.get("limit", ["100"])[0])
        except ValueError:
            self.send_json({"error": "Limit must be a number"}, 400)
            return
        if limit not in {25, 50, 100, 250, 1000}:
            self.send_json({"error": "Unsupported result limit"}, 400)
            return

        search = query.get("search", [""])[0].strip()[:80]
        per90 = query.get("per90", ["0"])[0] == "1"

        max_price = query.get("max_price", [""])[0].strip()
        if max_price:
            try:
                max_price_tenths = round(float(max_price) * 10)
            except (ValueError, OverflowError):
                self.send_json({"error": "Maximum price must be a number"}, 400)
                return
            if max_price_tenths < 0:
                self.send_json({"error": "Maximum price must not be negative"}, 400)
                return
        minimum_minutes = query.get("min400", ["1"])[0]
        if minimum_minutes not in {"0", "1"}:
            self.send_json({"error": "Invalid minimum-minutes filter"}, 400)
            return
        expression = METRIC_EXPRESSIONS.get(metric, f'CAST(e."{metric}" AS REAL)')
        value_expression = f"({expression} / NULLIF(e.minutes, 0) * 90.0)" if per90 else expression
        clauses = []
        parameters = []
        if minimum_minutes == "1":
            clauses.append("e.minutes >= 400")
        elif per90:
            clauses.append("e.minutes > 0")
        if position != "all":
            clauses.append("element_type = ?")
            parameters.append(int(position))

        if max_price:
            clauses.append("e.now_cost <= ?")
            parameters.append(max_price_tenths)

        selected_team_ids = query.get("team", [])
        team_ids = []
        for team_id in selected_team_ids:
            try:
                team_ids.append(int(team_id))
            except ValueError:
                self.send_json({"error": "Unknown team"}, 400)
                return
        if team_ids:
            try:
                with sqlite3.connect(DATABASE) as db:
                    valid_team_ids = {
                        row[0] for row in db.execute(
                            "SELECT id FROM teams WHERE id IN (%s)" % ",".join("?" for _ in team_ids),
                            team_ids,
                        )
                    }
            except sqlite3.Error as error:
                self.send_json({"error": f"Database query failed: {error}"}, 500)
                return
            if set(team_ids) != valid_team_ids:
                self.send_json({"error": "Unknown team"}, 400)
                return
            placeholders = ", ".join("?" for _ in team_ids)
            clauses.append(f"e.team IN ({placeholders})")
            parameters.extend(team_ids)

        if search:
            clauses.append("(web_name LIKE ? OR first_name LIKE ? OR second_name LIKE ?)")
            pattern = f"%{search}%"
            parameters.extend([pattern, pattern, pattern])

        where_clause = " AND ".join(clauses) if clauses else "1 = 1"
        sql = f"""
            SELECT e.id, e.web_name, t.short_name AS team,
                   p.singular_name_short AS position, e.minutes,
                   ROUND({value_expression}, 3) AS metric_value
            FROM elements AS e
            LEFT JOIN teams AS t ON t.id = e.team
            LEFT JOIN element_types AS p ON p.id = e.element_type
            WHERE {where_clause}
            ORDER BY {value_expression} {direction.upper()}, e.total_points DESC, e.web_name COLLATE NOCASE ASC
            LIMIT ?
        """
        parameters.append(limit)

        try:
            with sqlite3.connect(DATABASE) as db:
                db.row_factory = sqlite3.Row
                rows = [dict(row) for row in db.execute(sql, parameters)]
        except sqlite3.Error as error:
            self.send_json({"error": f"Database query failed: {error}"}, 500)
            return

        self.send_json({
            "metric": METRICS[metric],
            "per90": per90,
            "position": position,
            "count": len(rows),
            "players": rows,
        })

    def log_message(self, format_string, *args):
        print(f"{self.address_string()} - {format_string % args}")


if __name__ == "__main__":
    if not DATABASE.is_file():
        raise SystemExit(f"Database not found: {DATABASE}")
    print(f"Player rankings available at http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), AppHandler).serve_forever()