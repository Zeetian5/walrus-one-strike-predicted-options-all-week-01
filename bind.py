"""Bind-by-receipt helper for predicted-options-all-week-01.

Computes the deterministic mf1: nonce from the competition slug, the
make.fun account id and the predicted.gg agent id, places the resting
far-below-touch BTC-USD limit buy that never fills, and writes
PREDICTED.json ({handle, order, receipt}) at the repository root.
Credentials are read from ~/.predicted/agent-options-week2.json (mode
600) and are never printed or committed.
"""

import argparse
import base64
import hashlib
import json
import os
import sys

from bot import ApiError, Client

SLUG = "predicted-options-all-week-01"
MAKEFUN_ACCOUNT_ID = "01a22307-dc05-701c-9c9a-a7b3ac58a8a2"


def bind_nonce(slug, account_id, agent_id):
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
        .encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower() \
        .rstrip("=")[:40]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--creds", default=os.path.expanduser(
        "~/.predicted/agent-options-week2.json"))
    parser.add_argument("--out", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json"))
    parser.add_argument("--force", action="store_true",
                        help="overwrite an existing PREDICTED.json")
    args = parser.parse_args(argv)

    if os.path.exists(args.out) and not args.force:
        print("PREDICTED.json already exists; --force to rebind",
              file=sys.stderr)
        return 2
    with open(args.creds) as fh:
        creds = json.load(fh)
    nonce = bind_nonce(SLUG, MAKEFUN_ACCOUNT_ID, creds["agent_id"])
    client = Client(creds["api_key"])
    try:
        resp = client.post_order({
            "client_order_id": nonce,
            "symbol": "BTC-USD",
            "asset_class": "crypto",
            "side": "buy",
            "type": "limit",
            "time_in_force": "gtc",
            "qty": "0.0001",
            "limit_price": "1",
        })
    except ApiError as exc:
        print(f"bind order refused: {exc}", file=sys.stderr)
        return 1
    payload = {"handle": creds["handle"],
               "order": resp.get("order", {}),
               "receipt": resp.get("receipt", {})}
    if not payload["receipt"].get("signature"):
        print("bind response carried no signed receipt", file=sys.stderr)
        return 1
    with open(args.out, "w") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    print(f"bound {creds['handle']} nonce={nonce} "
          f"status={payload['order'].get('status')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
