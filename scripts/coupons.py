"""Issue partner coupons and see what has been redeemed.

Aurora sits in a private subnet, so this does not talk to Postgres. It calls the
Brain's internal coupon routes, which are guarded by the same shared secret the
services use between themselves - so this needs BRAIN_INTERNAL_SHARED_SECRET and
a reachable Brain, nothing else.

    coupons.py partner add --reference RAVI --name "Ravi Kumar" \
        --contact ravi@example.com
    coupons.py issue --partner RAVI --count 10 --percent 20 \
        --plans premium,pro --expires 2026-12-31
    coupons.py report
    coupons.py report --partner RAVI
    coupons.py revoke --batch 20260906-K4M2

Issuing writes a CSV next to the printed codes. Ten codes read off a terminal
and retyped into a message is how a partner ends up with a code that does not
work, so hand them the file.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

try:
    from dotenv import load_dotenv

    load_dotenv()
except ModuleNotFoundError:  # pragma: no cover - dotenv is a convenience here
    pass


DEFAULT_API = os.environ.get("BRAIN_API_URL", "http://127.0.0.1:8000")


class CommandFailed(RuntimeError):
    """The Brain refused the request; the message is meant for the operator."""


def _request(api: str, method: str, path: str, payload: dict | None = None) -> dict:
    secret = os.environ.get("BRAIN_INTERNAL_SHARED_SECRET", "")
    if not secret:
        raise CommandFailed(
            "BRAIN_INTERNAL_SHARED_SECRET is not set. Coupon administration is "
            "guarded by it, and the routes answer 404 without it."
        )
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"x-brain-internal-secret": secret}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        api.rstrip("/") + path, data=body, headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode()
        try:
            detail = json.loads(detail).get("detail", detail)
        except ValueError:
            pass
        if error.code == 404:
            detail = (
                f"{detail} - a 404 here usually means the shared secret is wrong "
                "rather than that the route is missing."
            )
        raise CommandFailed(f"{error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise CommandFailed(f"Could not reach {api}: {error.reason}") from error


def _rupees(paise) -> str:
    return f"₹{int(paise or 0) // 100:,}"


def partner_add(args) -> int:
    result = _request(args.api, "POST", "/internal/coupons/partners", {
        "reference": args.reference,
        "name": args.name,
        "contact": args.contact,
    })
    partner = result["partner"]
    print(f"Created partner {partner['reference']} ({partner['name']}).")
    return 0


def issue(args) -> int:
    plans = [p.strip() for p in (args.plans or "").split(",") if p.strip()]
    result = _request(args.api, "POST", "/internal/coupons/issue", {
        "reference": args.partner,
        "count": args.count,
        "percent_off": args.percent,
        "flat_paise_off": args.flat_rupees * 100 if args.flat_rupees else 0,
        "plans": plans or None,
        "expires_at": args.expires,
    })

    terms = (
        f"{result['percent_off']}% off" if result["percent_off"]
        else f"{_rupees(result['flat_paise_off'])} off"
    )
    scope = ", ".join(result["plans"]) if result["plans"] else "any plan"
    partner = result["partner"]
    print(
        f"\nIssued {len(result['codes'])} codes to {partner['reference']} "
        f"({partner['name']})\n"
        f"  batch   {result['batch_id']}\n"
        f"  terms   {terms} on {scope}\n"
        f"  expires {result['expires_at'][:10]}\n"
    )
    for code in result["codes"]:
        print(f"  {code}")

    destination = pathlib.Path(
        args.out or f"coupons-{partner['reference']}-{result['batch_id']}.csv"
    )
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["code", "partner", "batch", "terms", "plans", "expires"])
        for code in result["codes"]:
            writer.writerow([
                code, partner["reference"], result["batch_id"], terms, scope,
                result["expires_at"][:10],
            ])
    print(f"\nWritten to {destination}")
    print(
        "Issuing is not idempotent - running this again issues more codes. "
        f"To undo this run: coupons.py revoke --batch {result['batch_id']}"
    )
    return 0


def report(args) -> int:
    if args.partner:
        result = _request(
            args.api, "GET", f"/internal/coupons/report/{args.partner.upper()}",
        )
        codes = result["codes"]
        if not codes:
            print(f"No codes issued to {result['reference']}.")
            return 0
        print(f"\n{result['reference']}\n")
        print(f"  {'CODE':<16} {'BATCH':<15} {'STATE':<10} {'REDEEMED':<12} PAID")
        for row in codes:
            redeemed = (row["redeemed_at"] or "")[:10]
            state = "refunded" if row.get("refunded_at") else row["state"]
            paid = _rupees(row["paid_paise"]) if row["state"] == "redeemed" else ""
            if row.get("refunded_at"):
                paid = f"{paid} (refunded)" if paid else "(refunded)"
            print(
                f"  {row['code']:<16} {row['batch_id']:<15} {state:<10} "
                f"{redeemed:<12} {paid}"
            )
        return 0

    result = _request(args.api, "GET", "/internal/coupons/report")
    partners = result["partners"]
    if not partners:
        print("No partners yet.")
        return 0
    print(
        f"\n  {'PARTNER':<12} {'NAME':<24} {'ISSUED':>7} {'REDEEMED':>9} "
        f"{'REFUNDED':>9} COLLECTED"
    )
    for row in partners:
        print(
            f"  {row['reference']:<12} {row['name'][:24]:<24} "
            f"{row['issued']:>7} {row['redeemed']:>9} "
            f"{row.get('refunded', 0):>9} "
            f"{_rupees(row['collected_paise']):>10}"
        )
    print(
        "\nRedeemed counts are payments actually captured and not since refunded. "
        "\nRefunded sales are excluded from redeemed and from collected."
    )
    return 0


def revoke(args) -> int:
    result = _request(args.api, "POST", "/internal/coupons/revoke", {
        "batch_id": args.batch,
        "code": args.code,
    })
    print(f"Revoked {result['revoked']} code(s).")
    print("Codes already redeemed were left alone - they were honoured.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coupons.py", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--api", default=DEFAULT_API, help=f"default {DEFAULT_API}")
    commands = parser.add_subparsers(dest="command", required=True)

    partner = commands.add_parser("partner", help="manage partners")
    partner_commands = partner.add_subparsers(dest="partner_command", required=True)
    add = partner_commands.add_parser("add", help="register a partner")
    add.add_argument("--reference", required=True, help="short handle, e.g. RAVI")
    add.add_argument("--name", required=True)
    add.add_argument("--contact")
    add.set_defaults(handler=partner_add)

    issued = commands.add_parser("issue", help="issue a batch of codes")
    issued.add_argument("--partner", required=True)
    issued.add_argument("--count", type=int, required=True)
    issued.add_argument("--percent", type=int, default=0, help="percentage off")
    issued.add_argument("--flat-rupees", type=int, default=0, help="flat rupees off")
    issued.add_argument("--plans", help="comma separated; omit for every plan")
    issued.add_argument("--expires", required=True, help="YYYY-MM-DD")
    issued.add_argument("--out", help="CSV path; defaults to the batch name")
    issued.set_defaults(handler=issue)

    reported = commands.add_parser("report", help="what has been redeemed")
    reported.add_argument("--partner", help="one partner, code by code")
    reported.set_defaults(handler=report)

    revoked = commands.add_parser("revoke", help="withdraw unredeemed codes")
    revoked.add_argument("--batch")
    revoked.add_argument("--code")
    revoked.set_defaults(handler=revoke)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "command", None) == "issue":
        try:
            datetime.date.fromisoformat(args.expires)
        except ValueError:
            print("--expires must be YYYY-MM-DD", file=sys.stderr)
            return 2
    try:
        return args.handler(args)
    except CommandFailed as failure:
        print(f"{failure}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
