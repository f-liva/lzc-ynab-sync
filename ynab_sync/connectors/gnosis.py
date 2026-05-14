import logging
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from eth_account import Account
from eth_account.messages import encode_defunct

from .base import SyncConnector, SyncTransaction

logger = logging.getLogger(__name__)

SIWE_DOMAIN = "app.gnosispay.com"
GP_API = "https://api.gnosispay.com"


class GnosisConnector(SyncConnector):
    def __init__(self, private_key: str, safe_address: str):
        self._pk = private_key
        self._safe_address = safe_address.lower()
        self._jwt: str | None = None
        self._client = httpx.Client()

    @property
    def name(self) -> str:
        return "gnosis"

    def _raise_with_body(self, resp: httpx.Response):
        raise RuntimeError(f"Gnosis API {resp.status_code} {resp.url.path}: {resp.text[:1000]}")

    def _siwe_login(self) -> str:
        nonce_resp = self._client.get(f"{GP_API}/api/v1/auth/nonce")
        if nonce_resp.status_code != 200:
            self._raise_with_body(nonce_resp)
        nonce = nonce_resp.text.strip()

        message = (
            f"{SIWE_DOMAIN} wants you to sign in with your Ethereum account:\n"
            f"{self._safe_address}\n\n"
            f"Sign in to Gnosis Pay\n\n"
            f"URI: https://{SIWE_DOMAIN}/login\n"
            f"Version: 1\n"
            f"Chain ID: 100\n"
            f"Nonce: {nonce}\n"
            f"Issued At: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
        )

        signed = Account.sign_message(encode_defunct(text=message), self._pk)

        challenge_resp = self._client.post(
            f"{GP_API}/api/v1/auth/challenge",
            json={
                "message": message,
                "signature": "0x" + signed.signature.hex(),
                "ttlInSeconds": 3600,
            },
        )
        if challenge_resp.status_code != 200:
            self._raise_with_body(challenge_resp)
        token = challenge_resp.json()["token"]
        logger.info("Gnosis SIWE auth successful")
        return token

    def authenticate(self) -> bool:
        try:
            self._jwt = self._siwe_login()
            return True
        except Exception as e:
            logger.error("Gnosis auth failed: %s", e)
            raise

    def fetch_transactions(self, since: datetime) -> list[SyncTransaction]:
        if not self._jwt:
            self.authenticate()

        headers = {"Authorization": f"Bearer {self._jwt}"}
        params = {"limit": 1000}

        for url in [
            f"{GP_API}/api/v1/cards/transactions",
            f"{GP_API}/api/v1/transactions",
        ]:
            resp = self._client.get(url, params=params, headers=headers)
            if resp.status_code == 401:
                logger.warning("Token expired on %s, re-auth", url)
                self._jwt = self._siwe_login()
                headers["Authorization"] = f"Bearer {self._jwt}"
                resp = self._client.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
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

            logger.warning("%s returned %d, trying fallback", url, resp.status_code)

        self._raise_with_body(resp)

    def close(self):
        self._client.close()
