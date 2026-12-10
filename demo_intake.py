"""Run the upstream offline extraction gate on one fabricated donation message."""
import argparse
import json
from dataclasses import asdict

from safeslack.ai import rule_extract, to_donation, validate

SAMPLES = {
    "ambiguous": "在样例区有30份餐食，下午2点后可取，今晚之前交接。",
    "explicit": "在样例区有30份餐食，下午2点后可取，下午4点前交接。",
}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("sample", choices=SAMPLES, default="ambiguous", nargs="?")
    args = p.parse_args()
    message = SAMPLES[args.sample]
    candidate = rule_extract(message)
    problems = validate(candidate)
    result = {"input": message, "source": "synthetic demo", "mode": "offline_rules",
              "candidate": candidate, "review_required": True, "issues_to_review": problems}
    if not problems:
        result["pending_donation"] = asdict(to_donation(candidate, "DEMO01", loc="P0", day_start="08:00"))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
