import json
import logging
import subprocess
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal

from eth_account import Account
from eth_account.messages import encode_defunct

from .base import SyncConnector, SyncTransaction

logger = logging.getLogger(__name__)

GP_API = "https://api.gnosispay.com"


class GnosisConnector(SyncConnector):
    def __init__(self, private_key: str, safe_address: str):
        self._pk = private_key
        self._safe_address = safe_address.lower()

    @property
    def name(self) -> str:
        return "gnosis"

    def authenticate(self) -> bool:
        return True

    def fetch_transactions(self, since: datetime) -> list[SyncTransaction]:
        # 1. Nonce via curl
        r = subprocess.run(
            ["curl", "-s", f"{GP_API}/api/v1/auth/nonce"],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0 or r.stdout.strip() == "":
            raise RuntimeError(f"Gnosis nonce failed: {r.stderr or r.stdout[:200]}")
        nonce = r.stdout.strip()

        # 2. Sign SIWE message
        msg = (
            "app.gnosispay.com wants you to sign in with your Ethereum account:\n"
            f"{self._safe_address}\n\n"
            "Sign in to Gnosis Pay\n\n"
            "URI: https://app.gnosispay.com/login\n"
            "Version: 1\n"
            "Chain ID: 100\n"
            f"Nonce: {nonce}\n"
            f"Issued At: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
        )
        signed = Account.sign_message(encode_defunct(text=msg), self._pk)
        sig = "0x" + signed.signature.hex()
        payload = json.dumps({"message": msg, "signature": sig, "ttlInSeconds": 3600})

        # 3. Challenge via curl (save cookies)
        cj = "/tmp/gnosis_cookies.txt"
        r2 = subprocess.run(
            ["curl", "-s", "-w", "\n%{http_code}", "-X", "POST", f"{GP_API}/api/v1/auth/challenge",
             "-H", "Content-Type: application/json",
             "-d", payload, "--cookie-jar", cj],
            capture_output=True, text=True, timeout=30,
        )
        if r2.returncode != 0:
            raise RuntimeError(f"Gnosis challenge curl failed: {r2.stderr[:500]}")
        *body_parts, http_code = r2.stdout.strip().rsplit("\n", 1)
        body = "\n".join(body_parts)
        if http_code != "200":
            raise RuntimeError(f"Gnosis challenge {http_code}: {body[:500]}")
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            raise RuntimeError(f"Gnosis challenge non-JSON: {body[:500]}")
        token = data["token"]

        # Log what cookies were saved
        try:
            cj_content = open(cj).read()
            logger.info("Challenge cookies: %s", cj_content[:500])
        except Exception:
            pass

        # 4. Transactions via curl (with cookies)
        def _parse_txns(stdout: str) -> list[SyncTransaction] | None:
            try:
                data = json.loads(stdout)
            except json.JSONDecodeError:
                return None
            if isinstance(data, dict):
                if "error" in data:
                    return None
                entries = data.get("results", [])
            elif isinstance(data, list):
                entries = data
            else:
                return None
            result = []
            for event in entries:
                if event.get("kind") == "Reversal":
                    continue
                kind = event.get("kind", "")
                date_str = event.get("createdAt", "")
                parsed_date = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                billing_amount = Decimal(event.get("billingAmount", "0"))
                is_refund = kind == "Refund"
                amount = billing_amount if not is_refund else -billing_amount
                if amount > 0 and not is_refund:
                    amount = -amount
                merchant = event.get("merchant", {})
                merchant_name = merchant.get("name", "Unknown")
                city = merchant.get("city", "")
                memo_parts = [f"Gnosis: {city}"] if city else ["Gnosis"]
                memo_parts.append(f"thread:{event.get('threadId', '')}")
                result.append(SyncTransaction(
                    source_id=event.get("threadId", ""),
                    date=parsed_date,
                    amount=amount,
                    payee=merchant_name,
                    memo=" | ".join(memo_parts),
                    currency=event.get("billingCurrency", {}).get("code", "EUR"),
                    is_pending=event.get("isPending", False),
                ))
            return result

        last_err = ""
        for url in [
            f"{GP_API}/api/v1/cards/transactions?limit=1000",
            f"{GP_API}/api/v1/transactions?limit=1000",
        ]:
            logger.info("Fetching %s with token %s...%s", url, token[:12], token[-8:])
            r3 = subprocess.run(
                ["curl", "-s", "-w", "\n%{http_code}", url,
                 "-H", f"Authorization: Bearer {token}",
                 "--cookie", cj],
                capture_output=True, text=True, timeout=30,
            )
            if r3.returncode != 0:
                last_err = f"curl {url} failed: {r3.stderr[:200]}"
                logger.warning(last_err)
                continue
            # Split on last newline to separate body from status code
            *body_parts, http_code = r3.stdout.strip().rsplit("\n", 1)
            body = "\n".join(body_parts)
            logger.info("HTTP %s from %s: body=%s", http_code, url, body[:200])
            if http_code == "200":
                parsed = _parse_txns(body)
                if parsed is not None:
                    logger.info("Gnosis: fetched %d transactions since %s", len(parsed), since)
                    return parsed
                last_err = f"parse failed: {body[:300]}"
            else:
                last_err = f"HTTP {http_code}: {body[:300]}"
            logger.warning(last_err)

        raise RuntimeError(f"Gnosis transactions failed: {last_err}")

    def close(self):
        pass
