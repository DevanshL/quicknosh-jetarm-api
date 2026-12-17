#!/usr/bin/env python3
"""
QuickNosh Express — Cloud-Hosted Salesforce & JetArm Fulfillment API
Ultra-Clean, Minimalist Status Page Edition with Full Raw JSON Logging

Salesforce-facing API is unchanged (POST /oauth/token, POST /api/pick -> ACCEPTED, PACKED callback).
Behind it, each pick job is forwarded to the JetArm (Jetson Orin NX, jetarm_shelf/service/server.py) through
its ngrok tunnel, and the callback carries the arm's real per-item results.

Render environment settings:
  JETSON_URL          https://<name>.ngrok-free.app  (the Jetson's fixed ngrok address)
  JETSON_SHARED_KEY   same value as QUICKNOSH_SHARED_KEY in the Jetson's ~/jetarm_shelf/.env
Optional request field "testMode": true -> the arm picks, but NO callback is sent to Salesforce
(for Postman tests); the result is in GET /api/picks/last.
"""

import os
import queue
import sys
import time
import json
import secrets
import base64
from urllib.parse import parse_qs
import threading
import logging
from collections import deque
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import requests

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger("QuickNoshCloudAPI")

# ==============================================================================
# 1. CLOUD CONFIGURATION & CREDENTIALS
# ==============================================================================
PORT = int(os.environ.get("PORT", 8080))
JETSON_CLIENT_ID     = os.environ.get("JETSON_CLIENT_ID", "jetarm_quicknosh_client")
JETSON_CLIENT_SECRET = os.environ.get("JETSON_CLIENT_SECRET", "jetarm_quicknosh_2026")

SALESFORCE_INSTANCE_URL  = "https://infycommerceorg.my.salesforce.com"
SALESFORCE_AUTH_URL      = os.environ.get("SALESFORCE_AUTH_URL", f"{SALESFORCE_INSTANCE_URL}/services/oauth2/token")
SALESFORCE_REST_CALLBACK = os.environ.get("SALESFORCE_REST_CALLBACK", f"{SALESFORCE_INSTANCE_URL}/services/apexrest/RoboticStatusCallback")
SALESFORCE_CLIENT_ID     = os.environ.get("SALESFORCE_CLIENT_ID", "YOUR_SALESFORCE_CONNECTED_APP_CONSUMER_KEY")
SALESFORCE_CLIENT_SECRET = os.environ.get("SALESFORCE_CLIENT_SECRET", "YOUR_SALESFORCE_CONNECTED_APP_CONSUMER_SECRET")

JETSON_URL        = os.environ.get("JETSON_URL", "").strip().rstrip("/")      # strip: a pasted space/newline breaks the request
JETSON_SHARED_KEY = os.environ.get("JETSON_SHARED_KEY", "").strip()
JETSON_TIMEOUT_S  = 90       # one request to the Jetson (POST /job runs a readiness check first, up to ~60 s)
POLL_EVERY_S      = 5        # ask the Jetson for job progress this often
STATUS_EVERY_S    = 180      # status page check only (orders never wait for it): ngrok free allows 20,000 requests a month, this uses ~14,400 (+1 after each order)
PER_UNIT_S        = 240      # give up on a job after this per unit (+ margin): matches the Jetson's pick timeout
EST_PER_UNIT_S    = 60       # estimatedCompletionSeconds per unit in the ACCEPTED reply (same as the JetArm's est_unit_s)
BETWEEN_UNITS_S   = 2        # pause between units on the JetArm (same as its between_units_s)

active_tokens = {}
last_order_no = 0
order_no_lock = threading.Lock()
order_line = queue.Queue()   # accepted orders, first come first served: one customer's whole order at a time
jobs_by_key = {}             # idempotencyKey -> record: a Salesforce retry never starts a second pick
jetson_status = {"ready": None, "reason": "not checked yet", "checkedAtUtc": None}

# Last raw pick requests received (in-memory; cleared on service restart)
recent_picks = deque(maxlen=10)

# ==============================================================================
# 2. ULTRA-CLEAN MINIMAL STATUS PAGE (GET /)
# ==============================================================================
HTML_DASHBOARD = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="refresh" content="30">
  <title>QuickNosh Express — JetArm Fulfillment API</title>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@500&display=swap" rel="stylesheet">
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Inter', sans-serif;
      background-color: #0b0f19;
      color: #f3f4f6;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .card {
      background: #111827;
      border: 1px solid #1f293d;
      border-radius: 16px;
      padding: 40px;
      max-width: 520px;
      width: 100%;
      text-align: center;
      box-shadow: 0 10px 40px rgba(0,0,0,0.5);
    }
    .success-icon {
      width: 64px;
      height: 64px;
      background: rgba(16, 185, 129, 0.15);
      border: 2px solid #10b981;
      color: #10b981;
      border-radius: 50%;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 32px;
      margin: 0 auto 20px;
    }
    h1 {
      font-size: 1.6rem;
      font-weight: 700;
      color: #ffffff;
      margin-bottom: 8px;
    }
    .status-text {
      color: #10b981;
      font-weight: 600;
      font-size: 1rem;
      margin-bottom: 24px;
      letter-spacing: 0.05em;
    }
    .info-box {
      background: #090e1a;
      border: 1px solid #1f2937;
      border-radius: 10px;
      padding: 16px;
      text-align: left;
      font-size: 0.9rem;
      margin-bottom: 20px;
    }
    .info-row {
      display: flex;
      justify-content: space-between;
      padding: 8px 0;
      border-bottom: 1px solid #161f30;
    }
    .info-row:last-child { border-bottom: none; }
    .label { color: #94a3b8; }
    .val { color: #60a5fa; font-family: 'JetBrains Mono', monospace; font-size: 0.85rem; }
    .footer {
      color: #64748b;
      font-size: 0.8rem;
    }
  </style>
</head>
<body>
  <div class="card">
    <div class="success-icon">&#10003;</div>
    <h1>QuickNosh JetArm API</h1>
    <div class="status-text">&#9679; CLOUD API ONLINE</div>

    <div class="info-box">
      <div class="info-row">
        <span class="label">Cloud API</span>
        <span class="val" style="color: #10b981;">&#9679; ONLINE</span>
      </div>
      <div class="info-row">
        <span class="label">JetArm (Jetson)</span>
        <span class="val" style="color: %%ARM_COLOR%%;">%%ARM_TEXT%%</span>
      </div>
      <div class="info-row">
        <span class="label">Arm check</span>
        <span class="val">%%ARM_DETAIL%%</span>
      </div>
      <div class="info-row">
        <span class="label">Last pick</span>
        <span class="val">%%LAST_PICK%%</span>
      </div>
      <div class="info-row">
        <span class="label">Target Org</span>
        <span class="val">infycommerceorg</span>
      </div>
      <div class="info-row">
        <span class="label">Token API</span>
        <span class="val">POST /oauth/token</span>
      </div>
      <div class="info-row">
        <span class="label">Pick API</span>
        <span class="val">POST /api/pick</span>
      </div>
      <div class="info-row">
        <span class="label">Status Callback</span>
        <span class="val">/RoboticStatusCallback</span>
      </div>
    </div>

    <div class="footer">
      Connected to Salesforce D2C Commerce &middot; arm status refreshes every 30 s
    </div>
  </div>
</body>
</html>
"""

# ==============================================================================
# 3. OAUTH 2.0 TOKEN HANDLER
# ==============================================================================
def generate_bearer_token():
    return "jarm_token_" + secrets.token_hex(24)

def validate_bearer_token(auth_header):
    if not auth_header or not auth_header.startswith("Bearer "):
        return False
    token = auth_header.split("Bearer ")[1].strip()
    if token in active_tokens and time.time() < active_tokens[token]:
        return True
    return False

def token_request_fields(headers, body):
    """client_id / client_secret from a JSON body, a form body (standard OAuth client credentials,
    e.g. a Salesforce Named Credential) or an HTTP Basic Authorization header."""
    data = {}
    text = body.decode('utf-8', 'replace')
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            data = {}
    except ValueError:
        data = {k: v[0] for k, v in parse_qs(text).items()}
    auth = headers.get('Authorization') or ''
    if auth.startswith('Basic ') and not data.get('client_id'):
        try:
            cid, _, csec = base64.b64decode(auth[6:].strip()).decode('utf-8').partition(':')
            data['client_id'], data['client_secret'] = cid, csec
        except Exception:
            pass
    return data


def cart_problem(cart_items):
    """Why this cart cannot be picked (None = fine)."""
    if not isinstance(cart_items, list) or not cart_items:
        return "cartItems is empty"
    for i, item in enumerate(cart_items):
        if not isinstance(item, dict):
            return "cartItems[%d] is not an object" % i
        try:
            q = int(item.get('quantity', 1))
        except (TypeError, ValueError):
            return "cartItems[%d].quantity is not a whole number" % i
        if q < 1:
            return "cartItems[%d].quantity must be at least 1" % i
        if not (item.get('sku') or item.get('productName')):
            return "cartItems[%d] has no sku or productName" % i
    return None

# ==============================================================================
# 4. SALESFORCE APEX REST CALLBACK CLIENT
# ==============================================================================
def send_packed_callback_to_salesforce(cart_id, packing_request_id, idempotency_key, external_ref, bin_number, packed_items):
    """Posts the PACKED callback to Salesforce Apex. Returns a result dict for /api/picks/recent."""
    logger.info(f"[SALESFORCE CALLBACK] Sending PackedNotification for RequestID: {packing_request_id} to {SALESFORCE_REST_CALLBACK}")

    # Callback Payload Schema (Sample_JSON_Payloads/3_callback_to_salesforce_request.json)
    callback_payload = {
        "cartId": cart_id,
        "externalRef": external_ref,
        "status": "PACKED",
        "binNumber": bin_number,
        "packedAtUtc": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        "packedItems": packed_items
    }
    result = {"payload": callback_payload, "authStatus": None, "authError": None,
              "callbackHttpStatus": None, "callbackResponse": None, "attempts": 0, "success": False}

    # LOG THE EXACT RAW JSON GOING TO SALESFORCE
    logger.info(f"[OUTGOING CALLBACK PAYLOAD TO SALESFORCE]:\n{json.dumps(callback_payload, indent=2)}")

    sf_token = None
    try:
        auth_data = {
            "grant_type": "client_credentials",
            "client_id": SALESFORCE_CLIENT_ID,
            "client_secret": SALESFORCE_CLIENT_SECRET
        }
        res = requests.post(SALESFORCE_AUTH_URL, data=auth_data, timeout=10.0)
        result["authStatus"] = res.status_code
        if res.status_code == 200:
            sf_token = res.json().get("access_token")
            logger.info("[AUTH SUCCESS] Obtained Salesforce Bearer token successfully!")
        else:
            result["authError"] = res.text
            logger.error(f"[AUTH FAILED] Salesforce OAuth returned {res.status_code}: {res.text}")
    except Exception as e:
        result["authError"] = str(e)
        logger.error(f"[AUTH FAILED] Could not reach Salesforce OAuth endpoint: {e}")

    if not sf_token:
        logger.error("[CALLBACK SKIPPED] No Salesforce token — order will NOT be updated in Salesforce")
        return result

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {sf_token}"
    }
    for attempt in range(1, 4):
        result["attempts"] = attempt
        try:
            res = requests.post(SALESFORCE_REST_CALLBACK, data=json.dumps(callback_payload), headers=headers, timeout=10.0)
            result["callbackHttpStatus"] = res.status_code
            try:
                result["callbackResponse"] = res.json()
            except ValueError:
                result["callbackResponse"] = res.text
            logger.info(f"[CALLBACK RESPONSE] Attempt {attempt} | HTTP {res.status_code} | Body: {res.text}")
            if 200 <= res.status_code < 300:
                result["success"] = True
                return result
            if res.status_code < 500:
                return result  # client error (bad payload / auth) — retrying won't help
        except Exception as e:
            result["callbackResponse"] = str(e)
            logger.error(f"[CALLBACK ERROR] Attempt {attempt} | Could not reach Salesforce endpoint: {e}")
        time.sleep(2 * attempt)
    return result

# ==============================================================================
# 5. JETARM (JETSON) CLIENT + PICK EXECUTION WORKER
# ==============================================================================
def jetson(method, path, body=None, timeout=JETSON_TIMEOUT_S):
    """(HTTP status, JSON) from the Jetson service, or (None, error text) if it cannot be reached."""
    if not JETSON_URL or not JETSON_SHARED_KEY:
        return None, "JETSON_URL / JETSON_SHARED_KEY not set on Render"
    try:
        res = requests.request(method, JETSON_URL + path, json=body, timeout=timeout,
                               headers={"X-JetArm-Key": JETSON_SHARED_KEY})
        try:
            return res.status_code, res.json()
        except ValueError:
            return res.status_code, {"error": res.text[:300]}
    except Exception as e:
        return None, "robot offline (%s)" % type(e).__name__


def refresh_jetson_status():
    code, data = jetson("GET", "/health", timeout=15)
    now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if code == 200:
        st = {"ready": bool(data.get("ready")), "busy": bool(data.get("busy")), "progress": data.get("progress"),
              "reason": data.get("reason"), "services": data.get("services"), "servos": data.get("servos"),
              "camera": data.get("camera"), "checkedAtUtc": now}
    elif code == 401:
        st = {"ready": False, "reason": "Jetson refused the key (JETSON_SHARED_KEY mismatch)", "checkedAtUtc": now}
    elif code is None:
        st = {"ready": False, "reason": data, "checkedAtUtc": now}
    else:
        st = {"ready": False, "reason": "Jetson answered HTTP %d" % code, "checkedAtUtc": now}
    jetson_status.clear()
    jetson_status.update(st)
    return st


def jetson_status_loop():
    while True:
        refresh_jetson_status()
        time.sleep(STATUS_EVERY_S)


def items_result(cart_items, reason, packed=None):
    """Callback items: what the arm packed (packed = Jetson packedItems) or nothing with a reason."""
    done = {p.get("cartItemId"): p for p in (packed or [])}
    out = []
    for idx, item in enumerate(cart_items):
        cid = item.get('cartItemId', f'0a9xx_item_{idx}')
        qty = int(item.get('quantity', 1))
        p = done.get(cid) or {}
        got = int(p.get("quantityPacked") or 0)
        out.append({
            "cartItemId": cid,
            "sku": item.get('sku', 'UNKNOWN'),
            "quantityRequested": qty,
            "quantityPacked": got,
            "PickupStaus": "Full" if got == qty else "Partial" if got > 0 else "None",
            "Reason": "Not Applicable" if got == qty else (p.get("Reason") or reason),
        })
    return out


def run_on_arm(job_data, record):
    """Send the cart to the Jetson and wait for its result. Returns the callback packedItems list."""
    cart_items = job_data['cartItems']
    body = {"cartId": job_data['cartId'], "idempotencyKey": job_data['idempotencyKey'], "cartItems": cart_items}
    units = sum(int(i.get('quantity', 1)) for i in cart_items)
    deadline = time.time() + PER_UNIT_S * max(units, 1) + 120

    while True:                                                      # submit (wait while the arm is busy)
        code, data = jetson("POST", "/job", body)
        record["jetson"] = {"submitHttpStatus": code, "submitResponse": data}
        if code in (200, 202):
            break
        if code == 409 and time.time() < deadline:
            logger.info(f"[JETARM] busy with job {data.get('job')}, retrying in 15 s")
            time.sleep(15)
            continue
        reason = (data.get("reason") if isinstance(data, dict) else data) or "robot not available"
        if code == 409:
            reason = "robot busy with another order"
        elif code == 401:
            reason = "robot refused the key"
        elif code == 503:
            reason = "robot not ready: %s" % reason
        logger.error(f"[JETARM] job not started (HTTP {code}): {reason}")
        return items_result(cart_items, reason)

    job_id = data.get("jobId")
    logger.info(f"[JETARM] job {job_id} accepted by the arm: {data.get('items')}")
    last = data if data.get("status") in ("PICKING", "DONE") else {}
    while last.get("status") != "DONE":                               # wait for the picks
        if time.time() > deadline:
            logger.error(f"[JETARM] job {job_id} did not finish in time")
            return items_result(cart_items, "robot did not finish in time", last.get("packedItems"))
        time.sleep(POLL_EVERY_S)
        code, st = jetson("GET", f"/job/{job_id}", timeout=20)
        if code == 200:
            if st.get("progress") != last.get("progress"):
                logger.info(f"[JETARM] job {job_id}: {st.get('progress')}")
            last = st
            record["jetson"]["job"] = st
            jetson_status.update(busy=True, progress=st.get("progress"))      # status page shows live progress
            record["jobStatus"] = "PICKING: %s" % st.get("progress")
        else:
            logger.warning(f"[JETARM] progress check failed ({code}): {st}")   # keep trying until the deadline
    jetson_status.update(busy=False, progress=None)
    return items_result(cart_items, "not picked", last.get("packedItems"))


def execute_fulfillment_job(job_data):
    cart_id            = job_data['cartId']
    packing_request_id = job_data['packingRequestId']
    idempotency_key    = job_data['idempotencyKey']
    external_ref       = job_data['externalRef']
    bin_number         = job_data.get('binNumber', 'BIN-A17-042')
    cart_items         = job_data.get('cartItems', [])
    record             = job_data['record']

    record["jobStatus"] = "PICKING"
    logger.info(f"[JOB STARTED] Cart {cart_id}: {len(cart_items)} item type(s) -> JetArm")
    try:
        packed_items_list = run_on_arm(job_data, record)
    except Exception as e:                                           # never leave Salesforce without an answer
        logger.exception("[JOB ERROR]")
        packed_items_list = items_result(cart_items, "robot error: %s" % e)
    record["packedItems"] = packed_items_list
    record["jobStatus"] = "PACKED"
    logger.info(f"[JOB COMPLETED] {[(i['sku'], i['quantityPacked'], i['quantityRequested'], i['PickupStaus']) for i in packed_items_list]}")

    if job_data.get('testMode'):
        record["salesforceCallback"] = {"skipped": "testMode: no callback sent to Salesforce",
                                        "wouldSend": {"cartId": cart_id, "externalRef": external_ref, "status": "PACKED",
                                                      "binNumber": bin_number, "packedItems": packed_items_list}}
        logger.info("[TEST MODE] Salesforce callback NOT sent")
        return
    def callback():
        record["salesforceCallback"] = send_packed_callback_to_salesforce(
            cart_id, packing_request_id, idempotency_key, external_ref, bin_number, packed_items_list)
    threading.Thread(target=callback, daemon=True).start()           # a slow Salesforce never holds up the next order


def next_order_no():
    """The time in seconds, moved on by 1 if already used: two customers in the same second never share a reference."""
    global last_order_no
    with order_no_lock:
        last_order_no = max(int(time.time()), last_order_no + 1)
        return last_order_no


def order_loop():
    """The only place that sends orders to the arm: the next order starts when the one before is finished."""
    while True:
        job = order_line.get()
        try:
            execute_fulfillment_job(job)
        except Exception:                                            # one bad order never stops the line
            logger.exception("[ORDER LINE ERROR]")
        try:
            refresh_jetson_status()                                  # status page up to date right after every order
        except Exception:
            logger.exception("[STATUS CHECK ERROR]")


def dashboard_html():
    st = dict(jetson_status)
    if st.get("ready") is None:
        color, text = "#94a3b8", "&#9679; CHECKING..."
    elif st.get("busy"):
        color, text = "#f59e0b", "&#9679; PICKING"
    elif st.get("ready"):
        color, text = "#10b981", "&#9679; READY"
    else:
        color, text = "#ef4444", "&#9679; OFFLINE / NOT READY"
    if st.get("busy"):
        detail = st.get("progress") or "picking"
    elif st.get("ready"):
        detail = "services, servos, camera OK"
    else:
        detail = st.get("reason") or "-"
    esc = lambda t: str(t)[:120].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    last = recent_picks[0] if recent_picks else None
    last_txt = "%s &middot; %s" % (esc(last["receivedAtUtc"]), esc(last["jobStatus"])) if last else "none since restart"
    return (HTML_DASHBOARD.replace("%%ARM_COLOR%%", color).replace("%%ARM_TEXT%%", text)
            .replace("%%ARM_DETAIL%%", esc(detail)).replace("%%LAST_PICK%%", last_txt))

# ==============================================================================
# 6. REST API SERVER (CLOUD HTTP HANDLER)
# ==============================================================================
class CloudIntegrationHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args): pass

    def do_GET(self):
        # ----------------------------------------------------------------------
        # GET /api/picks/last  -> exact JSON of the most recent pick request
        # GET /api/picks/recent -> last 10 pick requests (newest first)
        # ----------------------------------------------------------------------
        if self.path in ('/api/picks/last', '/api/picks/recent'):
            if not validate_bearer_token(self.headers.get('Authorization')):
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"error": "unauthorized", "message": "Missing or invalid Bearer access token"}).encode('utf-8'))
                return
            if self.path == '/api/picks/last':
                if not recent_picks:
                    self.send_response(404)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "not_found", "message": "No pick requests received since last restart"}).encode('utf-8'))
                    return
                resp = recent_picks[0]
            else:
                resp = list(recent_picks)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(resp, indent=2).encode('utf-8'))
            return

        accept_header = self.headers.get('Accept', '')
        if 'application/json' in accept_header:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            health_resp = {
                "service": "QuickNosh JetArm Robotic Fulfillment Cloud API",
                "status": "ONLINE",
                "jetarm": dict(jetson_status),
                "target_salesforce": SALESFORCE_INSTANCE_URL,
                "endpoints": {
                    "token": "POST /oauth/token",
                    "pick": "POST /api/pick",
                    "last_pick": "GET /api/picks/last",
                    "recent_picks": "GET /api/picks/recent"
                }
            }
            self.wfile.write(json.dumps(health_resp, indent=2).encode('utf-8'))
        else:
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.end_headers()
            self.wfile.write(dashboard_html().encode('utf-8'))

    def do_POST(self):
        content_len = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_len)

        # ----------------------------------------------------------------------
        # ENDPOINT 1: POST /oauth/token
        # ----------------------------------------------------------------------
        if self.path == '/oauth/token':
            data = token_request_fields(self.headers, body)
            if data.get('client_id') == JETSON_CLIENT_ID and data.get('client_secret') == JETSON_CLIENT_SECRET:
                token = generate_bearer_token()
                active_tokens[token] = time.time() + 3600
                resp = {"access_token": token, "token_type": "Bearer", "expires_in": 3600}
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode('utf-8'))
                logger.info(f"[OAUTH TOKEN ISSUED] Generated: {token[:20]}...")
            else:
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"error": "invalid_client", "message": "Invalid client_id or client_secret"}).encode('utf-8'))
            return

        # ----------------------------------------------------------------------
        # ENDPOINT 2: POST /api/pick
        # ----------------------------------------------------------------------
        elif self.path == '/api/pick':
            if not validate_bearer_token(self.headers.get('Authorization')):
                self.send_response(401)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"error": "unauthorized", "message": "Missing or invalid Bearer access token"}).encode('utf-8'))
                return

            try:
                event_data = json.loads(body.decode('utf-8'))
            except Exception as e:
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"error": "Invalid JSON format", "details": str(e)}).encode('utf-8'))
                return

            # PRINT THE ENTIRE RAW INCOMING JSON BODY DIRECTLY TO LOGS
            logger.info(f"\n=======================================================\n[INCOMING PICK JSON FROM SALESFORCE]:\n{json.dumps(event_data, indent=2)}\n=======================================================")
            order_no           = next_order_no()
            cart_id            = event_data.get('cartId', f'0a6xx{order_no}')
            packing_request_id = event_data.get('packingRequestId', cart_id)
            idempotency_key    = event_data.get('idempotencyKey', f'{cart_id}-{order_no}')

            seen = jobs_by_key.get(idempotency_key)
            if seen is not None:                    # Salesforce retried: same answer, no second pick
                logger.info(f"[DUPLICATE] idempotencyKey {idempotency_key} already accepted, not picking again")
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(seen["acceptedResponse"]).encode('utf-8'))
                return

            record = {
                "receivedAtUtc": datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                "request": event_data,
                "jobStatus": "WAITING",
                "salesforceCallback": None
            }
            recent_picks.appendleft(record)
            external_ref       = f"PACK-2026-{order_no}"
            
            cart_items = event_data.get('cartItems', [])
            if not cart_items and 'SKU' in event_data:
                cart_items = [{
                    "cartItemId": "0a9xx0000004GfKAAU",
                    "sku": event_data['SKU'],
                    "quantity": int(event_data.get('Quantity', 1))
                }]

            problem = cart_problem(cart_items)
            if problem:                             # nothing accepted: Salesforce sees the reason at once
                recent_picks.remove(record)
                logger.error(f"[REJECTED] {problem}")
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"error": "bad_request", "message": problem}).encode('utf-8'))
                return

            bin_number = event_data.get('binNumber', event_data.get('Bin_Location__c', 'BIN-A17-042'))
            units = max(1, sum(int(i.get('quantity', 1)) for i in cart_items))
            est_seconds = EST_PER_UNIT_S * units + BETWEEN_UNITS_S * (units - 1)

            accepted_resp = {
                "status": "ACCEPTED",
                "externalRef": external_ref,
                "estimatedCompletionSeconds": est_seconds
            }
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(accepted_resp).encode('utf-8'))
            record["acceptedResponse"] = accepted_resp
            jobs_by_key[idempotency_key] = record

            job = {
                'cartId': cart_id,
                'packingRequestId': packing_request_id,
                'idempotencyKey': idempotency_key,
                'externalRef': external_ref,
                'binNumber': bin_number,
                'cartItems': cart_items,
                'record': record,
                'testMode': bool(event_data.get('testMode'))
            }
            order_line.put(job)
            return

        else:
            self.send_response(404)
            self.end_headers()

if __name__ == "__main__":
    logger.info(f"Starting QuickNosh Cloud API Service on Port {PORT}... (JetArm: {JETSON_URL or 'JETSON_URL not set'})")
    threading.Thread(target=jetson_status_loop, daemon=True).start()
    threading.Thread(target=order_loop, daemon=True).start()
    server = ThreadingHTTPServer(('0.0.0.0', PORT), CloudIntegrationHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping Cloud API Service...")
