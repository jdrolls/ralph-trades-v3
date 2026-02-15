"""Quick test: authenticate with Tradovate demo, place a market buy on MES, then flatten.

Reads credentials from engine/.env (TRADOVATE_* variables).
"""
import httpx
import json
import os
import sys
import time
from pathlib import Path

# Load .env from engine directory
env_path = Path(__file__).resolve().parent.parent / "engine" / ".env"
if env_path.exists():
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())

# Read config from environment
TRADOVATE_ENV = os.environ.get("TRADOVATE_ENVIRONMENT", "demo")
BASE = f"https://{'demo' if TRADOVATE_ENV == 'demo' else 'live'}.tradovateapi.com/v1"

USERNAME = os.environ.get("TRADOVATE_USERNAME")
PASSWORD = os.environ.get("TRADOVATE_PASSWORD")
CID = os.environ.get("TRADOVATE_CID")
SECRET = os.environ.get("TRADOVATE_SECRET")
APP_ID = os.environ.get("TRADOVATE_APP_ID", "RalphV4")
APP_VERSION = os.environ.get("TRADOVATE_APP_VERSION", "1.0.0")

if not all([USERNAME, PASSWORD, CID, SECRET]):
    print("ERROR: Missing Tradovate credentials. Set TRADOVATE_USERNAME, TRADOVATE_PASSWORD, TRADOVATE_CID, TRADOVATE_SECRET in engine/.env")
    sys.exit(1)

# Auth
print("1. Authenticating...")
r = httpx.post(f"{BASE}/auth/accesstokenrequest", json={
    "name": USERNAME,
    "password": PASSWORD,
    "appId": APP_ID,
    "appVersion": APP_VERSION,
    "cid": int(CID),
    "sec": SECRET,
})
auth = r.json()
if "accessToken" not in auth:
    print(f"Auth failed: {auth}")
    sys.exit(1)

token = auth["accessToken"]
headers = {"Authorization": f"Bearer {token}"}
print(f"   OK - userId={auth['userId']}, expires={auth['expirationTime']}")

# Get accounts
print("2. Getting accounts...")
accounts = httpx.get(f"{BASE}/account/list", headers=headers).json()
account = accounts[0]
account_id = account["id"]
print(f"   Account: {account['name']} (id={account_id})")

# Find MES front-month contract
print("3. Finding MES contract...")
for symbol in ["MESH6", "MESM6", "MESH5", "MESM5"]:
    contract = httpx.get(f"{BASE}/contract/find?name={symbol}", headers=headers).json()
    if contract and "id" in contract:
        print(f"   Found {symbol}")
        break
else:
    print("   Named contracts not found, trying suggest...")
    suggestions = httpx.get(f"{BASE}/contract/suggest?t=MES&l=5", headers=headers).json()
    print(f"   Suggestions: {json.dumps(suggestions[:3], indent=2)}")
    contract = suggestions[0] if suggestions else {}

contract_id = contract.get("id")
contract_name = contract.get("name", "unknown")
print(f"   Contract: {contract_name} (id={contract_id})")

if not contract_id:
    print("FAILED: Could not find contract")
    sys.exit(1)

# Place a market buy for 1 MES
print("4. Placing market BUY 1 MES...")
order = httpx.post(f"{BASE}/order/placeorder", headers=headers, json={
    "accountSpec": account["name"],
    "accountId": account_id,
    "action": "Buy",
    "symbol": contract_name,
    "orderQty": 1,
    "orderType": "Market",
    "isAutomated": True,
})
order_result = order.json()
print(f"   Order result: {json.dumps(order_result, indent=2)}")

# Wait for fill
print("5. Waiting 3s for fill...")
time.sleep(3)

# Check position
print("6. Checking position...")
positions = httpx.get(f"{BASE}/position/list", headers=headers).json()
for pos in positions:
    if pos.get("contractId") == contract_id:
        print(f"   Position: {pos.get('netPos')} @ avg {pos.get('netPrice')}")

# Flatten
print("7. Flattening position...")
flatten = httpx.post(f"{BASE}/order/placeorder", headers=headers, json={
    "accountSpec": account["name"],
    "accountId": account_id,
    "action": "Sell",
    "symbol": contract_name,
    "orderQty": 1,
    "orderType": "Market",
    "isAutomated": True,
})
flatten_result = flatten.json()
print(f"   Flatten result: {json.dumps(flatten_result, indent=2)}")

print("\nDONE - Trade execution test complete!")
