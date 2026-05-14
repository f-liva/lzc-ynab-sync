import json
import logging
import os
import base64

import httpx
from flask import Flask, render_template, Response, jsonify
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session as SASession

from .connectors.gnosis import GnosisConnector
from .models import SyncLog
from .sync_worker import run_sync
from .ynab_client import YNABClient

logger = logging.getLogger(__name__)


def create_app(db_path: str) -> Flask:
    app = Flask(__name__)
    app.config["db_path"] = db_path

    @app.route("/")
    def index():
        engine = create_engine(f"sqlite:///{db_path}")
        with SASession(engine) as session:
            logs = (
                session.query(SyncLog)
                .order_by(SyncLog.id.desc())
                .limit(50)
                .all()
            )
        return render_template("log.html", logs=[l.to_dict() for l in logs])

    @app.route("/health")
    def health():
        engine = create_engine(f"sqlite:///{db_path}")
        try:
            with SASession(engine) as session:
                session.execute(text("SELECT 1"))
            return Response("OK", status=200)
        except Exception:
            return Response("DB error", status=500)

    @app.route("/sync")
    def trigger_sync():
        """Manually trigger a sync and return the last log entry."""
        try:
            pk = os.environ["YNAB_SYNC_GNOSIS_PK"]
            address = os.environ["YNAB_SYNC_GNOSIS_ADDRESS"]
            api_key = os.environ["YNAB_SYNC_API_KEY"]
            budget_id = os.environ["YNAB_SYNC_BUDGET_ID"]
            account_name = os.environ.get("YNAB_SYNC_ACCOUNT_NAME", "Gnosis")

            connector = GnosisConnector(pk, address)
            ynab = YNABClient(api_key, budget_id, account_name)
            try:
                run_sync(connector, ynab, db_path)
            finally:
                connector.close()
                ynab.close()
        except Exception as e:
            logger.error("Manual sync failed", exc_info=True)
            return jsonify({"error": f"{type(e).__name__}: {e}"}), 500

        # Return the last sync log
        engine = create_engine(f"sqlite:///{db_path}")
        with SASession(engine) as session:
            last = session.query(SyncLog).order_by(SyncLog.id.desc()).first()
            if last:
                return jsonify(last.to_dict())
            return jsonify({"status": "no logs"})

    @app.route("/debug")
    def debug():
        results = {}

        # 1. DNS resolution
        try:
            import socket
            ip = socket.getaddrinfo("api.gnosispay.com", 443)[0][4][0]
            results["dns"] = f"api.gnosispay.com -> {ip}"
        except Exception as e:
            results["dns"] = f"DNS failed: {e}"

        # 2. Direct HTTP check
        try:
            r = httpx.get("https://api.gnosispay.com/health", timeout=10)
            results["health"] = f"status={r.status_code}"
        except Exception as e:
            results["health"] = f"health failed: {e}"

        # 3. Auth test
        pk = os.environ.get("YNAB_SYNC_GNOSIS_PK", "<not set>")[:8] + "..."
        addr = os.environ.get("YNAB_SYNC_GNOSIS_ADDRESS", "<not set>")
        results["env"] = f"address={addr}"

        try:
            with httpx.Client() as client:
                r = client.get("https://api.gnosispay.com/api/v1/auth/nonce", timeout=10)
                results["nonce"] = f"status={r.status_code} body={r.text[:50]}"

                if r.status_code == 200:
                    from eth_account.messages import encode_defunct
                    from eth_account import Account
                    from datetime import datetime, timezone

                    nonce = r.text.strip()
                    msg = f"app.gnosispay.com wants you to sign in with your Ethereum account:\n{addr}\n\nSign in to Gnosis Pay\n\nURI: https://app.gnosispay.com/login\nVersion: 1\nChain ID: 100\nNonce: {nonce}\nIssued At: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
                    signed = Account.sign_message(encode_defunct(text=msg), os.environ["YNAB_SYNC_GNOSIS_PK"])

                    r2 = client.post("https://api.gnosispay.com/api/v1/auth/challenge", json={"message": msg, "signature": "0x" + signed.signature.hex(), "ttlInSeconds": 3600}, timeout=10)
                    results["challenge"] = f"status={r2.status_code} body={r2.text[:100]}"

                    if r2.status_code == 200:
                        token = r2.json()["token"]
                        payload_b64 = token.split(".")[1]
                        payload_b64 += "=" * (4 - len(payload_b64) % 4)
                        payload = json.loads(base64.b64decode(payload_b64))
                        results["jwt"] = f"userId={payload.get('userId')} signer={payload.get('signerAddress')}"

                        r3 = client.get("https://api.gnosispay.com/api/v1/transactions", params={"limit": 3}, headers={"Authorization": f"Bearer {token}"}, timeout=10)
                        results["transactions"] = f"status={r3.status_code} body={r3.text[:200]}"
        except Exception as e:
            results["error"] = str(e)

        return jsonify(results)

    return app
