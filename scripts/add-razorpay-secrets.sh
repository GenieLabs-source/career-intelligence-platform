#!/usr/bin/env bash
# Add the Razorpay credentials to the production application secret.
#
# put-secret-value REPLACES the whole secret string, so writing the three new
# keys naively would delete LLM_API_KEY, ANTHROPIC_API_KEY and the rest, taking
# brain-api and career-dna down. This reads the current value, merges the new
# keys into it, and writes the result back.
#
# Values are read from the terminal without echo and never printed, never
# written to disk, and never passed on the command line where ps could see them.
#
#   ./scripts/add-razorpay-secrets.sh
#
# Afterwards the keys still have to be wired into the task definition: add
# RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET and RAZORPAY_WEBHOOK_SECRET to
# application_secret_keys["brain-api"] in iac/locals.tf, then terraform apply and
# force a new deployment. Do not apply that before this script has run: ECS kills
# a task whose valueFrom cannot be resolved.
set -euo pipefail

SECRET_ID="arn:aws:secretsmanager:ap-south-1:849076101268:secret:starity-production/providers-S9XvV2"
REGION="ap-south-1"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export AWS_SDK_LOAD_CONFIG=1
export AWS_PROFILE="${AWS_PROFILE:-starity-deployer}"
export AWS_CONFIG_FILE="${AWS_CONFIG_FILE:-$REPO_ROOT/iac/.aws/config}"
export AWS_SHARED_CREDENTIALS_FILE="${AWS_SHARED_CREDENTIALS_FILE:-$REPO_ROOT/iac/.aws/credentials}"
export AWS_REGION="$REGION"

echo "Account: $(aws sts get-caller-identity --query Account --output text)"
echo "Secret : ${SECRET_ID##*:secret:}"
echo

read -rsp "RAZORPAY_KEY_ID       : " RZP_ID;     echo
read -rsp "RAZORPAY_KEY_SECRET   : " RZP_SECRET; echo
read -rsp "RAZORPAY_WEBHOOK_SECRET: " RZP_HOOK;  echo
echo

if [ -z "$RZP_ID" ] || [ -z "$RZP_SECRET" ]; then
  echo "Key id and key secret are both required. Nothing was written." >&2
  exit 1
fi

CURRENT="$(aws secretsmanager get-secret-value \
  --secret-id "$SECRET_ID" --query SecretString --output text)"

MERGED="$(
  RZP_ID="$RZP_ID" RZP_SECRET="$RZP_SECRET" RZP_HOOK="$RZP_HOOK" \
  CURRENT="$CURRENT" python3 - <<'PY'
import json, os, sys

blob = json.loads(os.environ["CURRENT"])
before = set(blob)
blob["RAZORPAY_KEY_ID"] = os.environ["RZP_ID"]
blob["RAZORPAY_KEY_SECRET"] = os.environ["RZP_SECRET"]
if os.environ.get("RZP_HOOK"):
    blob["RAZORPAY_WEBHOOK_SECRET"] = os.environ["RZP_HOOK"]

# Refuse to write if anything that was there would be lost.
lost = before - set(blob)
if lost:
    print(f"refusing to write: would drop {sorted(lost)}", file=sys.stderr)
    raise SystemExit(1)

print(json.dumps(blob))
PY
)"

aws secretsmanager put-secret-value \
  --secret-id "$SECRET_ID" \
  --secret-string "$MERGED" \
  --query 'VersionId' --output text >/dev/null

unset RZP_ID RZP_SECRET RZP_HOOK MERGED CURRENT

echo "Written. Keys now in the secret (names only):"
aws secretsmanager get-secret-value --secret-id "$SECRET_ID" \
  --query SecretString --output text \
  | python3 -c "import json,sys; print(' ', ', '.join(sorted(json.load(sys.stdin))))"
echo
echo "The running containers will not see these until they restart with the"
echo "task definition updated to inject them."
