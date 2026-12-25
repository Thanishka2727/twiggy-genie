r"""Small interactive terminal client to chat with Twiggy Genie via POST /chat (SSE).

Usage:
  1. Start the backend server:
       cd backend
       .\.venv\Scripts\uvicorn.exe main:app --reload
  2. In another terminal, run:
       cd backend
       .\.venv\Scripts\python.exe -m agent.cli
"""

import json
import os
import sys

import httpx

DEFAULT_API_URL = "http://127.0.0.1:8000"


def _get_or_create_token(client: httpx.Client, base_url: str) -> str:
    env_token = os.getenv("TWIGGY_TOKEN", "").strip()
    if env_token:
        return env_token

    print("No TWIGGY_TOKEN set. Press Enter to create a quick test user token,")
    choice = input("or paste an existing Bearer token: ").strip()
    if choice:
        return choice

    diet = input("Diet [veg/jain/eggetarian/nonveg] (default veg): ").strip() or "veg"
    allergens_raw = input("Allergens comma-separated (default none): ").strip()
    allergens = [a.strip() for a in allergens_raw.split(",") if a.strip()]
    city = input("City (default Bengaluru): ").strip() or "Bengaluru"
    budget_raw = input("Budget in Rs (default 500): ").strip() or "500"

    res = client.post(
        f"{base_url}/api/eval/token",
        json={
            "diet": diet,
            "allergens": allergens,
            "city": city,
            "budget": int(budget_raw),
        },
    )
    res.raise_for_status()
    token = res.json()["token"]
    print("Created test user token.\n")
    return token


def _stream_turn(
    client: httpx.Client,
    base_url: str,
    token: str,
    message: str,
    thread_id: str | None,
) -> str | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "text/event-stream",
    }
    payload = {"message": message}
    if thread_id:
        payload["thread_id"] = thread_id

    current_event = "message"
    with client.stream(
        "POST",
        f"{base_url}/chat",
        headers=headers,
        json=payload,
        timeout=120.0,
    ) as resp:
        if resp.status_code != 200:
            print(f"[HTTP {resp.status_code}] {resp.read().decode('utf-8', errors='replace')}")
            return thread_id

        for line in resp.iter_lines():
            if not line:
                continue
            if line.startswith("event:"):
                current_event = line.split(":", 1)[1].strip()
                continue
            if not line.startswith("data:"):
                continue
            data_str = line.split(":", 1)[1].strip()
            try:
                data = json.loads(data_str)
            except json.JSONDecodeError:
                data = {"content": data_str}

            if current_event == "thread":
                thread_id = data.get("thread_id", thread_id)
            elif current_event == "tool_call":
                print(f"  [tool ->] {data.get('name')}({json.dumps(data.get('args', {}))})")
            elif current_event == "tool_result":
                snippet = str(data.get("content", ""))
                if len(snippet) > 160:
                    snippet = snippet[:160] + "..."
                print(f"  [<- tool] {data.get('name')}: {snippet}")
            elif current_event == "interrupt":
                print(f"\n[CONFIRMATION REQUIRED: {data.get('type')}]")
            elif current_event == "message":
                print(f"\nGenie: {data.get('content', '')}\n")
            elif current_event == "error":
                print(f"\n[ERROR] {data.get('message', '')}\n")

    return thread_id


def main() -> None:
    base_url = os.getenv("TWIGGY_API_URL", DEFAULT_API_URL).rstrip("/")
    print(f"Twiggy Genie Terminal Chat ({base_url})")
    print("Type 'exit' or 'quit' to stop.\n")

    with httpx.Client(timeout=120.0) as client:
        try:
            token = _get_or_create_token(client, base_url)
        except Exception as exc:
            print(f"Could not connect or create token: {exc}", file=sys.stderr)
            sys.exit(1)

        thread_id: str | None = None
        while True:
            try:
                user_msg = input("You: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nBye!")
                break
            if not user_msg:
                continue
            if user_msg.lower() in {"exit", "quit"}:
                print("Bye!")
                break
            thread_id = _stream_turn(client, base_url, token, user_msg, thread_id)


if __name__ == "__main__":
    main()
