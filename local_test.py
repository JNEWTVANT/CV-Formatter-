"""Quick local smoke test. Run AFTER setting env vars locally:

    export ANTHROPIC_API_KEY=sk-ant-...
    export SERVICE_API_KEY=anything
    pip install -r requirements.txt
    uvicorn main:app --reload &
    python local_test.py path/to/sample_cv.pdf "Java Developer" "Immediate"
"""
import os
import sys
import requests

SERVICE_URL = os.environ.get("SERVICE_URL", "http://127.0.0.1:8000")
API_KEY = os.environ["SERVICE_API_KEY"]


def main():
    if len(sys.argv) < 3:
        print("Usage: python local_test.py <cv_file> <target_role> [availability]")
        sys.exit(1)

    cv_file = sys.argv[1]
    target_role = sys.argv[2]
    availability = sys.argv[3] if len(sys.argv) > 3 else "Immediate"

    with open(cv_file, "rb") as f:
        files = {"file": (os.path.basename(cv_file), f.read())}

    data = {"target_role": target_role, "availability": availability}
    headers = {"X-API-Key": API_KEY}

    print(f"POST {SERVICE_URL}/format ...")
    r = requests.post(
        f"{SERVICE_URL}/format", files=files, data=data, headers=headers, timeout=120
    )
    print(f"Status: {r.status_code}")

    if r.status_code != 200:
        print("Body:", r.text)
        sys.exit(1)

    out = "formatted_cv.docx"
    with open(out, "wb") as f:
        f.write(r.content)
    print(f"Wrote {out} ({len(r.content)} bytes)")


if __name__ == "__main__":
    main()
