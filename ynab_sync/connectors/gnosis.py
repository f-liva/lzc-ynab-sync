import logging
from datetime import datetime, timezone
from decimal import Decimal

import httpx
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
        return True  # login happens inside fetch_transactions

    def fetch_transactions(self, since: datetime) -> list[SyncTransaction]:
        with httpx.Client(timeout=httpx.Timeout(30.0)) as cl:
            # 1. Nonce
            r = cl.get(f"{GP_API}/api/v1/auth/nonce")
            if r.status_code != 200:
                raise RuntimeError(f"Gnosis nonce {r.status_code}: {r.text[:500]}")
            nonce = r.text.strip()

            # 2. SIWE message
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

            # 3. Challenge
            r2 = cl.post(
                f"{GP_API}/api/v1/auth/challenge",
                json={
                    "message": msg,
                    "signature": "0x" + signed.signature.hex(),
                    "ttlInSeconds": 3600,
                },
            )
            if r2.status_code != 200:
                raise RuntimeError(f"Gnosis challenge {r2.status_code}: {r2.text[:500]}")
            token = r2.json()["token"]

            # 4. Fetch transactions (same client, preserves cookies)
            headers = {"Authorization": f"Bearer {token}"}

            for url in [
                f"{GP_API}/api/v1/cards/transactions?limit=1000",
                f"{GP_API}/api/v1/transactions?limit=1000",
            ]:
                r3 = cl.get(url, headers=headers)
                if r3.status_code != 200:
                    logger.warning("%s returned %d, trying fallback", url, r3.status_code)
                    continue

                data = r3.json()
                entries = data if isinstance(data, list) else data.get("results", [])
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
                logger.info("Gnosis: fetched %d transactions since %s", len(result), since)
                return result

            raise RuntimeError(f"Gnosis API {r3.status_code} {r3.url.path}: {r3.text[:1000]}")

    def close(self):
        pass
