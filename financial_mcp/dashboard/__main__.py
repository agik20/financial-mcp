"""Launch the local operations dashboard as a separate HTTP process."""

import ipaddress
import os
import socket

import uvicorn


def validate_bind_host(host: str) -> str:
    if host.lower() == "localhost":
        try:
            addresses = {
                ipaddress.ip_address(result[4][0])
                for result in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            }
        except (OSError, ValueError) as exc:
            raise ValueError(
                "dashboard bind host must resolve only to loopback addresses"
            ) from exc
        if not addresses or not all(address.is_loopback for address in addresses):
            raise ValueError(
                "dashboard bind host must resolve only to loopback addresses"
            )
        return host
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "dashboard bind host must be localhost or a loopback IP address"
        ) from exc
    if not address.is_loopback:
        raise ValueError(
            "dashboard refuses non-loopback bind addresses until authentication "
            "is implemented"
        )
    return host


def main() -> None:
    try:
        host = validate_bind_host(
            os.getenv("FINANCIAL_MCP_DASHBOARD_HOST", "127.0.0.1")
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    port = int(os.getenv("FINANCIAL_MCP_DASHBOARD_PORT", "8765"))
    uvicorn.run(
        "financial_mcp.dashboard.app:app",
        host=host,
        port=port,
        workers=1,
        reload=False,
        access_log=False,
    )


if __name__ == "__main__":
    main()
