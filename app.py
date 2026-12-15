from flask import Flask, render_template, jsonify
import threading, time, traceback
from scanner import scan_market

app = Flask(__name__)
state = {"running": False, "updated": None, "results": [], "message": "尚未运行扫描", "error": None}
lock = threading.Lock()

def run_scan():
    with lock:
        if state["running"]:
            return
        state["running"] = True
        state["message"] = "扫描中：获取行情与技术指标…"
        state["error"] = None
    try:
        rows = scan_market()
        with lock:
            state["results"] = rows
            state["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
            state["message"] = f"扫描完成，筛选出 {len(rows)} 只候选股（仅供研究）"
    except Exception as e:
        with lock:
            state["error"] = str(e)
            state["message"] = "扫描失败，请查看终端日志"
        traceback.print_exc()
    finally:
        with lock:
            state["running"] = False

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/status")
def status():
    return jsonify(state)

@app.route("/api/scan", methods=["POST"])
def scan():
    threading.Thread(target=run_scan, daemon=True).start()
    return jsonify({"ok": True, "message": "扫描任务已启动"})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
