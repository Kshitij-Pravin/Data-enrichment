from urllib import response
from fastapi import FastAPI, HTTPException
import requests
import json
import os
import time
from dotenv import load_dotenv
from urllib3.util import Retry
from requests.adapters import HTTPAdapter
from requests.exceptions import SSLError, RequestException

from Building_transactiondetails_to_feed import build_transaction_details

load_dotenv()

# Path to CA bundle used for requests verification. Can be overridden via env var REQUESTS_CA_BUNDLE
from pathlib import Path
VERIFY_CERT = os.getenv("REQUESTS_CA_BUNDLE", r"C:\Users\gurra\Documents\Data enrichment\Impar CA.cer")
if not Path(VERIFY_CERT).exists():
    raise FileNotFoundError(f"Certificate bundle not found at {VERIFY_CERT}. Set REQUESTS_CA_BUNDLE env var or place the cert there.")

# # AUTH_BASE_URL = os.getenv("AUTH_BASE_URL")
# REALM = os.getenv("AUTH_REALM")
CLIENT_ID = "fe-login-client"
CLIENT_SECRET = "XEGoG8BASHk2Lr0atSfIEA6tGb6W5FDJ"
AUTH_USERNAME = "impaidev"
AUTH_PASSWORD = "n9Pf70fyt6oerCJ5d1d1b4pC"
app = FastAPI()

# Shared session with retry support (uses urllib3 Retry)
session = requests.Session()
retries = Retry(total=5, backoff_factor=0.5, status_forcelist=[502,503,504], allowed_methods=frozenset(['GET','POST']))
adapter = HTTPAdapter(max_retries=retries)
session.mount('https://', adapter)
session.mount('http://', adapter)

def get_access_token():
    url = "https://impaidev.im-par.net/apigateway/api/auth/realms/impaidev/login"

    payload = {
        "grant_type": "password",
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "username": AUTH_USERNAME,
        "password": AUTH_PASSWORD
    }

    headers = {
        "Content-Type": "application/x-www-form-urlencoded"
    }

    # Log auth request with sensitive fields masked
    masked_payload = payload.copy()
    if 'password' in masked_payload:
        masked_payload['password'] = '***'
    if 'client_secret' in masked_payload:
        masked_payload['client_secret'] = '***'
    print(f"Auth POST to {url} with payload: {masked_payload}")

    response = requests.post(url, data=payload, headers=headers, verify=r"C:\Users\gurra\Documents\Data enrichment\Impar CA.cer")

    if response.status_code != 200:
        raise Exception(f"Auth failed: {response.text}")

    return response.json()["access_token"]

def call_protected_api(iid: str):
    token = get_access_token()


    url = f"https://impaidev.im-par.net/apigateway/api/common/v1/get-transactions?processedAtFrom=2026-01-30T00:00%7CAsia/Calcutta&processedAtTo=2026-02-02T23:59%7CAsia/Calcutta&internalId={iid}&pageSize=18&currentPage=1&module=sct_inst"

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json"
    }


    response = requests.get(url, headers=headers, verify=VERIFY_CERT)

    if response.status_code != 200:
        raise Exception(response.text)

    return response.json()

def call_details_api (iid: str):
    token = get_access_token()
    response = call_protected_api(iid)
    uuid = response["results"][0]["Id"]
    url = f"https://impaidev.im-par.net/impai/api/common/v1/get-transaction-detail/{uuid}?module=sct_inst"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json"
    }
    response = requests.get(url, headers=headers, verify=VERIFY_CERT)

    if response.status_code != 200:
        raise Exception(response.text)
    
     

    return build_transaction_details(response.json())

@app.post("/enrich-transaction")
def enrich_transaction(input_data: dict):
    print(f"Received input_data: {input_data!r}")

    iid = input_data.get("iid")
    user_prompt = input_data.get("user_prompt")

    # Validate required fields
    if not iid:
        raise HTTPException(status_code=400, detail="Missing 'iid'")

    # Safely parse `user_prompt` which may be a JSON string, a plain string, or already a dict
    if isinstance(user_prompt, str):
        s = user_prompt.strip()
        if not s:
            raise HTTPException(status_code=400, detail="'user_prompt' is empty")
        try:
            user_prompt = json.loads(s)
        except json.JSONDecodeError:
            # Keep plain string if it's not JSON
            user_prompt = s

    if user_prompt is None:
        raise HTTPException(status_code=400, detail="Missing 'user_prompt'")

    # Normalize `user_prompt` to a simple string
    def normalize_user_prompt(up):
        if isinstance(up, str):
            return up
        if isinstance(up, dict):
            for k in ("prompt", "User_prompt", "text", "message"):
                if k in up:
                    v = up[k]
                    if isinstance(v, str):
                        return v
                    return json.dumps(v, ensure_ascii=False)
            if len(up) == 1:
                v = next(iter(up.values()))
                if isinstance(v, str):
                    return v
                return json.dumps(v, ensure_ascii=False)
            return json.dumps(up, ensure_ascii=False)
        return str(up)

    user_prompt_text = normalize_user_prompt(user_prompt)

    data = call_details_api(iid)
    print(f"Data: {data}")

    # Ensure `Transaction_details` is a string so payload contains only two simple values
    if isinstance(data, str):
        transaction_details_text = data
    else:
        try:
            transaction_details_text = json.dumps(data, ensure_ascii=False)
        except Exception:
            transaction_details_text = str(data)

    payload = {
        "User_prompt": user_prompt_text,
        "Transaction_details": transaction_details_text,
    }
    url = "https://unissuable-inward-ryder.ngrok-free.dev/call-llm"

    # Log outgoing LLM request (payload and URL)
    try:
        pretty_payload = json.dumps(payload, ensure_ascii=False, indent=2)
    except TypeError:
        pretty_payload = str(payload)
    print(f"Posting to {url}\nPayload:\n{pretty_payload}")

    # Determine verify behavior from env for debugging (default: True)
    llm_verify_env = os.getenv("LLM_VERIFY", "true").lower()
    if llm_verify_env in ("false", "0", "no"):
        verify_flag = False
    elif llm_verify_env in ("true", "1", "yes"):
        verify_flag = True
    else:
        # Allow path to CA bundle as env var value
        verify_flag = llm_verify_env

    try:
        # Make the LLM POST; `verify_flag` can be bool or a path to a CA bundle
        response = requests.post(url, json=payload, timeout=1000, verify=verify_flag)
    except requests.exceptions.SSLError as e:
        # TLS/SSL handshake errors frequently indicate network/proxy issues or a bad server cert
        print(f"SSL error posting to {url}: {e}")
        raise HTTPException(status_code=502, detail="SSL/TLS error contacting LLM endpoint. Check server certificate, local network/proxy, or set LLM_VERIFY=false for debugging")
    except requests.exceptions.RequestException as e:
        # Generic requests error (network, timeouts, etc.)
        print(f"Error posting to {url}: {e}")
        raise HTTPException(status_code=502, detail=f"Error contacting LLM endpoint: {e}")

    print(f"LLM POST {url} returned status {response.status_code}. Response body:\n{response.text}")

    if response.status_code != 200:
        raise Exception(f"LLM call failed: {response.status_code} - {response.text}")

    try:
        llm_json = response.json()
    except ValueError:
        raise Exception(f"LLM returned non-JSON response: {response.text}")

    if "response" not in llm_json:
        raise Exception(f"Unexpected LLM response format: {llm_json}")

    return {
    "LLM_response": llm_json["response"]
}


    
    





