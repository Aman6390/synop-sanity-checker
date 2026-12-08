import ssl
import urllib.error
import urllib.request
import time
import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional

logger = logging.getLogger("AMSSFetcher")
AMSS_URL = "https://amssdelhi.gov.in/sendata/sendata.txt"
MAX_BYTES = 10 * 1024 * 1024


def _is_cert_verification_error(exc: BaseException) -> bool:
    """Returns True if exc represents an SSL certificate verification error."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, ssl.SSLCertVerificationError):
        return True
    return False


class AMSSFetcher:
    def __init__(self):
        self.last_raw_text: str = ""
        self.last_fetch_time: Optional[datetime] = None
        self.last_fetch_status: str = "IDLE"
        self.last_fetch_error: Optional[str] = None
        self.total_bytes: int = 0

    def _build_tls_context(self, verify: bool) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        # Vital for AMSS Delhi legacy DH/SSL cipher compatibility & OpenSSL 3 servers
        ctx.set_ciphers('DEFAULT@SECLEVEL=1')
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
        return ctx

    def fetch_live_data(self, allow_cache: bool = False) -> str:
        """
        Fetches live bulletin stream from amssdelhi.gov.in using legacy DH/SSL cipher compatibility.
        Attempts verified TLS first and falls back to CERT_NONE only on SSLCertVerificationError.
        Raises RuntimeError on failure unless allow_cache=True and a prior response exists.
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/plain, */*"
        }
        req = urllib.request.Request(AMSS_URL, headers=headers)

        try:
            try:
                resp = urllib.request.urlopen(req, context=self._build_tls_context(verify=True), timeout=20)
            except Exception as tls_err:
                if not _is_cert_verification_error(tls_err):
                    raise
                logger.warning(
                    "TLS certificate verification failed for AMSS Delhi (%s); falling back to unverified TLS (CERT_NONE).",
                    tls_err,
                )
                resp = urllib.request.urlopen(req, context=self._build_tls_context(verify=False), timeout=20)

            with resp:
                try:
                    raw_bytes = resp.read(MAX_BYTES + 1)
                except TypeError:
                    raw_bytes = resp.read()
                if len(raw_bytes) > MAX_BYTES:
                    raise RuntimeError(f"AMSS response exceeded maximum size limit ({MAX_BYTES} bytes)")
                content = raw_bytes.decode('utf-8', errors='replace')
                self.last_raw_text = content
                self.last_fetch_time = datetime.now(timezone.utc)
                self.last_fetch_status = "SUCCESS"
                self.last_fetch_error = None
                self.total_bytes = len(content)
                logger.info(f"Fetched {len(content)} bytes from AMSS Delhi.")
                return content
        except Exception as e:
            err_msg = str(e)
            logger.error(f"Failed to fetch from AMSS Delhi: {err_msg}")
            self.last_fetch_status = "ERROR"
            self.last_fetch_error = err_msg
            if allow_cache and self.last_raw_text:
                logger.info("Returning cached raw data because allow_cache=True.")
                return self.last_raw_text
            raise RuntimeError(f"Unable to fetch live data from AMSS Delhi: {err_msg}")
