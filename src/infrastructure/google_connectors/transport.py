"""Send Google API requests over one HTTP/1.1 connection whose address is checked as public before connecting."""

import asyncio
import contextlib
import ipaddress
import logging
import ssl

import httpcore
import httpx

from src.application.services.web_fetch_policy import WebFetchError, public_answers
from src.infrastructure.google_connectors.policy import PINNED_HOSTS, GoogleApiError
from src.infrastructure.public_https import system_lookup, system_tls_context

logger = logging.getLogger(__name__)
DNS_SECONDS = 3
QUIET_LOGGER = "httpcore"


def quiet_httpcore_traces():
    """Keep httpcore DEBUG traces, which carry response headers such as file names, out of the logs.

    Raised on the "httpcore" parent logger, so child loggers left at NOTSET inherit it; an operator
    who sets an httpcore child logger to DEBUG explicitly still gets its traces.
    """
    quiet = logging.getLogger(QUIET_LOGGER)
    if quiet.level < logging.WARNING:
        quiet.setLevel(logging.WARNING)


@contextlib.contextmanager
def mapped_errors():
    """Translate httpcore, TLS and socket failures into finite codes without their messages."""
    try:
        yield
    except GoogleApiError:
        raise
    except (httpcore.TimeoutException, TimeoutError):
        raise GoogleApiError("google_timeout") from None
    except ssl.SSLError:
        raise GoogleApiError("google_tls_failed") from None
    except httpcore.ConnectError as exc:
        cause = exc.__cause__ or exc.__context__
        code = (
            "google_tls_failed"
            if isinstance(cause, ssl.SSLError)
            else "google_transport_failed"
        )
        raise GoogleApiError(code) from None
    except Exception:
        raise GoogleApiError("google_transport_failed") from None


class PinnedBackend(httpcore.AsyncNetworkBackend):
    """Open TCP only to a pinned Google host on port 443, after every DNS answer is a public address."""

    def __init__(self, *, resolver=None, backend=None):
        """Bind the resolver and the real socket backend without resolving or connecting."""
        self._resolver = resolver if resolver is not None else system_lookup
        self._backend = backend if backend is not None else httpcore.AnyIOBackend()

    async def resolve(self, host, timeout):
        """Resolve within the connect budget and require every answer to be public unicast."""
        try:
            async with asyncio.timeout(timeout if timeout is not None else DNS_SECONDS):
                answers = await self._resolver(host)
            return public_answers(answers)[0]
        except WebFetchError:
            logger.info("google_transport_address_denied")
            raise GoogleApiError("google_address_denied") from None
        except TimeoutError:
            raise GoogleApiError("google_timeout") from None
        except OSError:
            raise GoogleApiError("google_transport_failed") from None

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        """Connect to the checked numeric address and confirm the socket peer is that address."""
        if host not in PINNED_HOSTS or port != 443 or local_address is not None:
            logger.info("google_transport_destination_refused")
            raise GoogleApiError("google_address_denied")
        pin = await self.resolve(host, timeout)
        stream = await self._backend.connect_tcp(
            pin, 443, timeout=timeout, socket_options=socket_options
        )
        peer = stream.get_extra_info("server_addr")
        try:
            same = (
                type(peer) is tuple
                and len(peer) >= 2
                and ipaddress.ip_address(peer[0]) == ipaddress.ip_address(pin)
                and peer[1] == 443
            )
        except ValueError:
            same = False
        if not same:
            await stream.aclose()
            logger.info("google_transport_peer_mismatch")
            raise GoogleApiError("google_address_denied")
        logger.info("google_transport_connected")
        return stream

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        """Refuse local sockets; Google is reached over public TCP only."""
        raise GoogleApiError("google_address_denied")

    async def sleep(self, seconds):
        """Delegate pool backoff sleeps to the real backend."""
        await self._backend.sleep(seconds)


class PinnedResponseStream(httpx.AsyncByteStream):
    """Expose an httpcore body stream to httpx with failures mapped to finite codes."""

    def __init__(self, stream):
        """Bind the httpcore stream without reading from it."""
        self._stream = stream

    async def __aiter__(self):
        """Yield raw body parts as they arrive."""
        with mapped_errors():
            async for part in self._stream:
                yield part

    async def aclose(self):
        """Release the connection even when the body was not read."""
        with mapped_errors():
            if hasattr(self._stream, "aclose"):
                await self._stream.aclose()


class PinnedGoogleTransport(httpx.AsyncBaseTransport):
    """An httpx transport with one HTTP/1.1 connection, system trust and the pinned-address backend."""

    def __init__(self, *, resolver=None, backend=None, ssl_context=None):
        """Build the connection pool without opening a socket."""
        quiet_httpcore_traces()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context
            if ssl_context is not None
            else system_tls_context(),
            max_connections=1,
            max_keepalive_connections=1,
            keepalive_expiry=5,
            http1=True,
            http2=False,
            retries=0,
            network_backend=PinnedBackend(resolver=resolver, backend=backend),
        )

    async def handle_async_request(self, request):
        """Forward only HTTPS requests to a pinned host; caller extensions such as SNI overrides are dropped."""
        url = request.url
        if (
            url.scheme != "https"
            or url.host not in PINNED_HOSTS
            or url.port not in (None, 443)
            or url.userinfo
        ):
            logger.info("google_transport_destination_refused")
            raise GoogleApiError("google_address_denied")
        timeout = request.extensions.get("timeout")
        core = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=url.raw_scheme, host=url.raw_host, port=443, target=url.raw_path
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions={"timeout": timeout} if type(timeout) is dict else {},
        )
        with mapped_errors():
            response = await self._pool.handle_async_request(core)
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=PinnedResponseStream(response.stream),
            extensions={"http_version": response.extensions.get("http_version")},
        )

    async def aclose(self):
        """Close the pooled connection."""
        with mapped_errors():
            await self._pool.aclose()
