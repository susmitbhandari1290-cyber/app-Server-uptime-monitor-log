"""
app.py
Flask web server and REST API for SERVER UPTIME MONITOR LOG.
Connects the SQLite persistence layer (database.py) and the Python
monitoring engine (monitor.py) to the futuristic web dashboard.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import re
import sqlite3
from typing import Any, Dict

from flask import Flask, Response, jsonify, render_template, request

import database
from monitor import monitor_engine

app = Flask(__name__)

# Ensure SQLite schema and initial seed data exist when app loads
database.init_db()

HOSTNAME_PATTERN = re.compile(
    r"^(?=.{1,253}$)(?!-)[A-Za-z0-9-]{1,63}(?<!-)(\.(?!-)[A-Za-z0-9-]{1,63}(?<!-))*$"
)


def _is_valid_ip_or_host(value: str) -> bool:
    candidate = value.strip()
    if not candidate:
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return bool(HOSTNAME_PATTERN.match(candidate))


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify({"status": "ok", "simulated": True})


@app.route("/api/state", methods=["GET"])
def api_state():
    """Return full live dashboard snapshot from SQLite and the monitoring engine."""
    analytics_limit = min(max(request.args.get("analytics_limit", 40, type=int), 10), 100)
    return jsonify(
        {
            "simulated_notice": "All ping requests and latency metrics are simulated via Python random.randint().",
            "stats": database.get_dashboard_stats(),
            "engine": monitor_engine.get_status(),
            "servers": database.get_servers(),
            "analytics": database.get_analytics_data(limit=analytics_limit),
            "alerts": database.get_failure_events(limit=25, unacknowledged_only=False),
            "unacknowledged_alerts": database.get_failure_events(
                limit=10, unacknowledged_only=True
            ),
            "sessions": database.get_sessions(limit=10),
        }
    )


# ---------------------------------------------------------------------------
# Server Management Endpoints
# ---------------------------------------------------------------------------

@app.route("/api/servers", methods=["GET"])
def api_list_servers():
    return jsonify({"servers": database.get_servers()})


@app.route("/api/servers", methods=["POST"])
def api_add_server():
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    ip_address = str(payload.get("ip_address", "")).strip()
    region = str(payload.get("region", "Global")).strip() or "Global"

    if not name or len(name) < 2 or len(name) > 60:
        return (
            jsonify({"error": "Server name must be between 2 and 60 characters."}),
            400,
        )

    if not _is_valid_ip_or_host(ip_address):
        return (
            jsonify({"error": "Enter a valid IPv4/IPv6 address or hostname."}),
            400,
        )

    try:
        server = database.add_server(name=name, ip_address=ip_address, region=region)
    except sqlite3.IntegrityError:
        return (
            jsonify({"error": f"A server named '{name}' already exists."}),
            409,
        )

    return jsonify({"message": f"Server '{name}' added.", "server": server}), 201


@app.route("/api/servers/<int:server_id>", methods=["DELETE"])
def api_delete_server(server_id: int):
    existing = database.get_server_by_id(server_id)
    if not existing:
        return jsonify({"error": "Server not found."}), 404

    deleted = database.delete_server(server_id)
    if not deleted:
        return jsonify({"error": "Failed to remove server."}), 500

    # If no active servers remain and monitoring is running, stop cleanly
    if not database.get_servers(active_only=True) and monitor_engine.get_status()["is_running"]:
        monitor_engine.stop(reason="All servers removed")

    return jsonify({"message": f"Server '{existing['name']}' removed."})


# ---------------------------------------------------------------------------
# Monitoring Control Endpoints
# ---------------------------------------------------------------------------

@app.route("/api/monitor/start", methods=["POST"])
def api_monitor_start():
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    speed_ms = payload.get("speed_ms")
    profile = payload.get("simulation_profile")
    result = monitor_engine.start(
        speed_ms=int(speed_ms) if speed_ms is not None else None,
        simulation_profile=profile,
    )
    status_code = 200 if result.get("started") or result["state"]["is_running"] else 400
    return jsonify(result), status_code


@app.route("/api/monitor/pause", methods=["POST"])
def api_monitor_pause():
    result = monitor_engine.pause()
    return jsonify(result), (200 if result.get("paused") else 400)


@app.route("/api/monitor/resume", methods=["POST"])
def api_monitor_resume():
    result = monitor_engine.resume()
    return jsonify(result), (200 if result.get("resumed") else 400)


@app.route("/api/monitor/stop", methods=["POST"])
def api_monitor_stop():
    result = monitor_engine.stop()
    return jsonify(result)


@app.route("/api/monitor/restart", methods=["POST"])
def api_monitor_restart():
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    speed_ms = payload.get("speed_ms")
    profile = payload.get("simulation_profile")
    result = monitor_engine.restart(
        speed_ms=int(speed_ms) if speed_ms is not None else None,
        simulation_profile=profile,
    )
    status_code = 200 if result.get("started") else 400
    return jsonify(result), status_code


@app.route("/api/monitor/reset", methods=["POST"])
def api_monitor_reset():
    result = monitor_engine.reset()
    return jsonify(result)


@app.route("/api/monitor/speed", methods=["POST"])
def api_monitor_speed():
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    if "speed_ms" not in payload:
        return jsonify({"error": "speed_ms is required."}), 400
    try:
        speed = int(payload["speed_ms"])
    except (TypeError, ValueError):
        return jsonify({"error": "speed_ms must be an integer."}), 400

    updated = monitor_engine.set_speed(speed)
    return jsonify({"speed_ms": updated, "state": monitor_engine.get_status()})


@app.route("/api/monitor/profile", methods=["POST"])
def api_monitor_profile():
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    profile = str(payload.get("simulation_profile", "realistic"))
    updated = monitor_engine.set_profile(profile)
    return jsonify({"simulation_profile": updated, "state": monitor_engine.get_status()})


# ---------------------------------------------------------------------------
# Monitoring Logs & CSV Export Endpoints
# ---------------------------------------------------------------------------

@app.route("/api/logs", methods=["GET"])
def api_logs():
    search = request.args.get("search", "", type=str)
    status_filter = request.args.get("status", "all", type=str)
    server_id = request.args.get("server_id", default=None, type=int)
    sort_by = request.args.get("sort_by", "id", type=str)
    sort_dir = request.args.get("sort_dir", "desc", type=str)
    limit = min(max(request.args.get("limit", 100, type=int), 1), 500)
    offset = max(request.args.get("offset", 0, type=int), 0)

    result = database.query_ping_logs(
        search=search,
        status_filter=status_filter,
        server_id=server_id,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=limit,
        offset=offset,
    )
    return jsonify(result)


@app.route("/api/logs/export", methods=["GET"])
def api_export_logs_csv():
    search = request.args.get("search", "", type=str)
    status_filter = request.args.get("status", "all", type=str)
    server_id = request.args.get("server_id", default=None, type=int)
    sort_by = request.args.get("sort_by", "id", type=str)
    sort_dir = request.args.get("sort_dir", "desc", type=str)

    result = database.query_ping_logs(
        search=search,
        status_filter=status_filter,
        server_id=server_id,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=100000,
        offset=0,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "Ping ID",
            "Session ID",
            "Server Name",
            "IP Address",
            "Response Time (ms)",
            "Status",
            "Timestamp (UTC)",
            "Action Taken",
            "Data Type",
        ]
    )
    for row in result["logs"]:
        writer.writerow(
            [
                row["ping_uid"],
                row["session_id"],
                row["server_name"],
                row["server_ip"],
                row["response_time_ms"],
                row["status"],
                row["timestamp"],
                row["action_taken"],
                "SIMULATED" if row.get("is_simulated", 1) else "LIVE",
            ]
        )

    csv_data = output.getvalue()
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": "attachment; filename=server_uptime_monitor_simulated_logs.csv"
        },
    )


# ---------------------------------------------------------------------------
# Notifications / Alerts Endpoints
# ---------------------------------------------------------------------------

@app.route("/api/alerts", methods=["GET"])
def api_alerts():
    return jsonify(
        {
            "alerts": database.get_failure_events(limit=30),
            "unacknowledged_alerts": database.get_failure_events(
                limit=15, unacknowledged_only=True
            ),
        }
    )


@app.route("/api/alerts/acknowledge", methods=["POST"])
def api_acknowledge_alerts():
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    event_id = payload.get("event_id")
    database.acknowledge_failure_event(
        int(event_id) if event_id is not None else None
    )
    return jsonify({"acknowledged": True})


@app.errorhandler(404)
def handle_404(_err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "API endpoint not found."}), 404
    return render_template("index.html"), 404


@app.errorhandler(500)
def handle_500(_err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Internal server error."}), 500
    return "Internal Server Error", 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True, use_reloader=False)
