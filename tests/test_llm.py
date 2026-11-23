import os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from flask import Flask, jsonify
from leadgen import personalize as P
from leadgen.config import DEFAULTS
app = Flask("mock"); replies = ["\"Northwind ships same-day freight across 40 Indian cities from its Pune hub.\"",
                                "This is an amazing and impressive company?"]
@app.post("/v1/chat/completions")
def chat():
    return jsonify(choices=[{"message": {"content": replies[0]}}])
threading.Thread(target=lambda: app.run(port=8099), daemon=True).start(); time.sleep(1)
pcfg = dict(DEFAULTS["personalization"], base_url="http://127.0.0.1:8099/v1")
line = P._clean(P.llm_line(pcfg, "Northwind", "text"))
assert P._valid(line) and not line.startswith('"'), line; print("LLM line:", line)
assert not P._valid(P._clean(replies[1])); print("flattery/question output rejected")
P.website_text = lambda url, limit=2500: "Northwind logistics " * 20
lead = {"website": "northwind.test", "domain": "northwind.test", "company": "Northwind", "first_name": "a"}
class R(dict):
    def keys(self): return super().keys()
print(P.personalize(pcfg, R(lead)))
pcfg2 = dict(pcfg, base_url="http://127.0.0.1:1/v1")
try: P.personalize(pcfg2, R(lead)); print("FAIL")
except P.TransientError as e: print("LLM down -> TransientError (engine retries/falls back)")
print("LLM TESTS PASSED")
