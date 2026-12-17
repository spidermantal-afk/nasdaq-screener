"""Flask dashboard for the screener.  Run: python app.py  → http://<server>:5055"""
import json
import threading
from pathlib import Path

from flask import Flask, jsonify, render_template

import scanner

BASE = Path(__file__).parent
RESULTS = BASE / "results.json"
app = Flask(__name__)
state = {"running": False, "error": None}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/results")
def results():
    if not RESULTS.exists():
        return jsonify({"results": [], "generated": None, "running": state["running"]})
    data = json.load(open(RESULTS, encoding="utf-8"))
    data.update(running=state["running"], error=state["error"])
    return jsonify(data)


@app.route("/api/scan", methods=["POST"])
def scan():
    if state["running"]:
        return jsonify(ok=False, msg="סריקה כבר רצה")

    def job():
        state.update(running=True, error=None)
        try:
            scanner.run()
        except Exception as e:
            state["error"] = str(e)
        finally:
            state["running"] = False

    threading.Thread(target=job, daemon=True).start()
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5055)
