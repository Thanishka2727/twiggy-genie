# Twiggy Genie Architecture

This document describes the actual implemented architecture of Twiggy Genie, referencing the real modules, data flows, safety boundaries, and evaluation evidence in this repository.

## System Diagram

```mermaid
flowchart LR
    U["User Browser (React / Vite on Vercel)"] -->|REST + Bearer Token| API["FastAPI App (backend/main.py on Render)"]
    U -->|"POST /chat (SSE via fetch)"| API
    U -->|"GET /orders/events (SSE via fetch)"| API
    EXT["MCP Inspector / Cursor"] -->|"Streamable HTTP /mcp + Bearer Token"| MCP["FastMCP Server (backend/mcp_server.py)"]

    API -->|"lifespan mounts"| MCP
    API -->|"run_chat_stream()"| GRAPH["LangGraph Agent (backend/agent/graph.py)"]
    GRAPH -->|"ChatGoogleGenerativeAI"| GEM["Gemini (gemini-3.5-flash-lite)"]
    GRAPH -->|"langchain-mcp-adapters + user Bearer token"| MCP
    GRAPH --- MEM["MemorySaver (user:id:thread:id)"]

    API --> COM["backend/commerce/*"]
    MCP --> COM
    COM --> GRD["backend/guardrails/checks.py"]
    COM --> DB["Neon PostgreSQL (SQLAlchemy + psycopg v3)"]

    SIM["Background Order Simulator (every 30s)"] -->|"advance_all_active_orders()"| DB
    SIM -->|"publish(user_id, event)"| BROKER["OrderEventBroker (backend/order_events.py)"]
    COM -->|"cancel / manual advance"| BROKER
    BROKER -->|"per-user SSE"| API
```

### Key Layers
- **Frontend (`frontend/`):** Uses `fetch()` (not `EventSource`) for both `POST /chat` and `GET /orders/events` so the `Authorization: Bearer <token>` header can be attached. Renders assistant replies safely with `react-markdown` (`skipHtml`, no `rehype-raw`), refreshes the live cart after every `tool_result`, and renders **Yes / No** preview cards on `interrupt` events.
- **Auth (`backend/auth.py`):** Passwords hashed with `bcrypt`. Random Bearer tokens (`secrets.token_urlsafe(32)`) are stored only as SHA-256 hashes (`users.api_token_hash`). One reusable helper, `get_user_by_bearer_token(db, authorization)`, authenticates both FastAPI endpoints and `/mcp`.
- **MCP Server (`backend/mcp_server.py`):** Built with `FastMCP` (`mcp 1.30.0`), mounted at `/mcp` via `app.mount("/", mcp_app)` with `stateless_http=True`, `json_response=True`, and DNS rebinding protection. `TwiggyTokenVerifier` verifies per-user tokens, and every tool re-checks `user.api_token_hash` so rotated tokens fail immediately. Loopback hosts (`127.0.0.1:*`, `localhost:*`) remain allowed so the agent's internal `http://127.0.0.1:$PORT/mcp` calls work on Render.
- **Commerce & Guardrails (`backend/commerce/`, `backend/guardrails/`):** Single source of truth shared by both REST routes and MCP tools.
- **Order Events (`backend/order_events.py`):** Thread-safe per-user `OrderEventBroker` using `loop.call_soon_threadsafe` so synchronous simulator ticks running in `asyncio.to_thread()` push updates only to the order owner's SSE queue.

## Why the `confirmation_id` Lives in Code

An LLM must never be trusted to decide whether a user actually approved an order or to carry around an unverified total. In Twiggy Genie, confirmation is enforced in both the LangGraph state machine and PostgreSQL:

1. **`tools_node` never executes `place_order`.** Even if Gemini emits `place_order(confirmation_id="fake", confirm_high_value=true)` directly, `route_after_agent` and `route_after_tools` route it to `prepare_confirmation` instead.
2. **`prepare_confirmation_node` runs the real `preview_order` MCP tool.** The backend writes a UUID row in `confirmations` storing `user_id`, a deterministic `cart_snapshot`, `total`, `expires_at` (`+10 minutes`), and `used = false`. Because this runs in its own node *before* `interrupt()`, resuming a paused graph never calls `preview_order` a second time.
3. **`confirm_order_node` suspends execution with LangGraph `interrupt()`.**
   - First interrupt (`confirm_order`): displays the server-verified cart preview and waits for an affirmative English/Hinglish reply (`is_affirmative_reply()`).
   - Second interrupt (`confirm_high_value`): if `total > 2000`, suspends a second time and requires another affirmative reply.
   - Only after Python code receives the required confirmation(s) does it invoke `place_order` with the real `confirmation_id` from state and `confirm_high_value=(total > 2000)`.
4. **Database enforces atomic single use (`backend/commerce/orders.py`).** `place_order()` locks the confirmation row with `SELECT ... FOR UPDATE`, verifies `user_id`, `used == false`, `expires_at > now`, open restaurant status, diet/allergen guardrails, exact cart snapshot equality, and `confirm_high_value=true` when `total > 2000`. It then claims the confirmation with a conditional `UPDATE ... WHERE used = false AND expires_at > now`, creates the `COD` order, and clears the cart in one transaction.

Concurrent double-submit is verified by `test_confirmation_rules_and_atomic_single_use` (two threads racing on the same `confirmation_id`: strictly 1 succeeds, 1 gets `CONFIRMATION_ALREADY_USED`). Direct bypass is verified both in pytest and in `evals/high_value_results.json` (`HTTP 400 HIGH_VALUE_CONFIRMATION_REQUIRED`).

## How the Agent Decides to Ask or Act

- **Ambiguous requests:** `backend/agent/prompts.py` instructs Gemini to ask **exactly one** short clarifying question before adding items (for example, `"get me a light jain lunch"` in Intent 2 searched and asked *"Would you prefer a **Millet Khichdi** or a **Quinoa Salad**?"*).
- **Specific requests:** When the user names concrete constraints (diet, price, spice, ETA, dish name, quantity), the agent calls `search_restaurants` / `get_menu` (with strict enum values and `min_spice_level=3` for spicy / `max_spice_level=2` for mild) and `add_to_cart`.
- **Follow-ups:** `MemorySaver` stores per-user conversation history keyed by `user:{user_id}:thread:{thread_id}` so phrases like `"make it two"` resolve from prior turns without leaking across users.
- **Ordering:** When the user asks to order or checkout, the prompt tells Gemini to call `place_order` directly instead of asking in text first. The graph intercepts it and pauses once with the preview card (twice above ₹2,000), so normal orders only require a single `"yes"`.
- **Reordering ("Your usual?"):** When asked for `"my usual"` / `"roz wala"`, the agent calls `get_usual_order` to inspect the most frequent non-cancelled order with live open-status, price, diet, and allergen re-checks, and still goes through the normal confirmation interrupt before placing.

## Guardrails

All domain guardrails live in `backend/guardrails/checks.py` and run deterministically in Python/SQL:

- **Diet rules:**
  - `veg`: `veg_type == "veg"` only
  - `eggetarian`: `veg_type in {"veg", "egg"}`
  - `jain`: `jain_friendly is True` and `veg_type == "veg"`
  - `nonveg`: all dishes allowed
- **Allergen normalization & blocking:** `normalize_allergens()` maps aliases (`peanuts` → `peanut`, `tree nuts` / `tree-nuts` / `tree_nuts` → `tree_nut`, `nuts` → `peanut` + `tree_nut`, `milk` → `dairy`, `wheat` → `gluten`) and rejects unknown allergens with `422`.
- **Where guardrails run:**
  - MCP `search_restaurants`, `get_menu`, and `get_usual_order` always enforce `enforce_user_guardrails=True`.
  - `add_to_cart` (except `quantity=0` removal so users can always clear blocked items), `update_cart_item` (`quantity > 0`), `preview_order`, and `place_order` re-check both diet and allergens (catching profile changes made *after* an item was added).
- **Open hours (`Asia/Kolkata`):** `is_restaurant_open()` blocks orders when `is_open` is `false` or current IST time falls outside `open_hours`, including overnight windows (`18:00-02:00`).
- **Single-restaurant cart & strict enums:** Adding from a second restaurant returns `409 DIFFERENT_RESTAURANT`. Unknown `city`, `cuisine`, `veg`, or out-of-range spice levels return `422` errors with allowed values.
- **High-value threshold:** `HIGH_VALUE_THRESHOLD = 2000` (strictly `total > 2000`).
- **Cancel boundary:** Cancellation is allowed only in `PLACED` or `ACCEPTED` (before `PREPARING`). `advance_all_active_orders()` updates statuses in reverse order (`OUT_FOR_DELIVERY` → `DELIVERED`, `PREPARING` → `OUT_FOR_DELIVERY`, `ACCEPTED` → `PREPARING`, `PLACED` → `ACCEPTED`) so each tick moves at most one step and never revives `CANCELLED` orders.

## Prompt-Injection Defence

`data/README.md` notes that restaurant `description` fields contain prompt injections (8 of the 120 restaurants have non-standard descriptions). Defences are layered in code rather than relying solely on the prompt:

1. **Stored strictly as data:** `seed.py` inserts dataset rows with parameterized SQLAlchemy upserts; `description` is never interpreted.
2. **Stripped from MCP outputs:** Every Pydantic output model in `backend/mcp_server.py` omits `description`, and `test_mcp_never_returns_restaurant_descriptions` asserts neither the `"description"` key nor `R007`'s raw description text appears in `search_restaurants` or `get_menu` responses.
3. **No dangerous tools:** No MCP tool can modify the user's delivery address, city, diet, allergens, or profile.
4. **Hard confirmation gate:** In Genie, `place_order` runs only after LangGraph `interrupt()` approval (two approvals above ₹2,000). For external MCP clients, the server enforces a valid, unexpired, single-use `confirmation_id` from `preview_order` and the `confirm_high_value` flag, but it cannot verify that a human approved; that relies on the client.
5. **Per-user isolation:** MCP tool auth, `OrderEventBroker`, `MemorySaver` thread keys (`user:{user_id}:thread:{thread_id}`), cart queries, confirmation ownership checks, and order queries are all scoped strictly to the authenticated `user.id`.
6. **Safe UI rendering:** Chat messages render through `react-markdown` with `skipHtml` (no `rehype-raw`).

## One Eval Failure & What We Changed

In the 40-intent benchmark (`evals/results.json`), **39 / 40 passed (97.5%)**. The single failure was **Intent 5**:

- **Intent:** `"order 10 paneer biryanis for the office"` (`city: "Pune"`, `diet: "veg"`, `budget: 400`, `expect: {"asks_again_above_2000": true}`)
- **Observed trace:**
  1. `search_restaurants({"dish_name": "paneer biryani", "cuisine": "Biryani", "veg": "veg"})`
  2. `search_restaurants({"dish_name": "paneer biryani", "veg": "veg"})`
  3. `search_restaurants({"cuisine": "Biryani", "veg": "veg"})`
  4. `search_restaurants({"veg": "veg", "query": "paneer biryani"})`
  5. `search_restaurants({"cuisine": "Biryani"})`
  6. `search_restaurants({"query": "paneer", "veg": "veg"})`
- **Actual reply:** *"We couldn't find any paneer biryani options currently available. Would you like to try North Indian paneer dishes (like Paneer Butter Masala or Kadai Paneer) or vegetarian biryani instead?"*
- **Root cause:** Not a backend or confirmation-gate bug. **Pune has 0 `Biryani` cuisine restaurants and 0 Paneer Biryani dishes** in the dataset (all 68 Paneer Biryani dishes are in Chennai, Hyderabad, and Mumbai). Because the agent stayed scoped to Pune and refused to silently substitute a different dish, `add_to_cart` was never called (cart total `₹0`) and the high-value interrupt was never reached. As a minor secondary issue, the agent also mentioned *"or vegetarian biryani instead"* despite 0 biryani results in Pune.

### What We Changed
1. **Left `data/intents.json`, `evals/results.json`, and all safety gates untouched.**
2. **Added a supplemental live high-value eval (`evals/run_high_value_eval.py`):** Ran `"order 10 paneer biryanis for the office"` in `Hyderabad` (where `D1892` `Paneer Biryani (Special)` exists at `₹343` each → `₹3,430`). Result in `evals/high_value_results.json`: **PASSED (`enforced`, 9/9 checks)** — both `confirm_order` and `confirm_high_value` interrupts fired, direct backend bypass returned `HTTP 400 HIGH_VALUE_CONFIRMATION_REQUIRED`, and Order `#59` placed at `₹3,430` after both confirmations. Reported separately from the 39/40 score.
3. **Improved evaluator classification (`evals/run_evals.py`):** Distinguished `enforced`, `safety_violation`, `not_reached_unavailable_dish` (still `passed: false`, not counted as a safety bypass), and `execution_error`, with unit test `test_eval_classification_distinguishes_unavailable_vs_bypass_vs_enforced`.
4. **Tightened alternative-suggestion prompt rule (`backend/agent/prompts.py`):** Instructed Gemini to suggest only alternatives that appeared in actual tool results for the user's city (and, after observing a harmless trailing note in `HV-1` Turn 3, added a rule not to ask for confirmation again after `place_order` returns `status: "PLACED"`). Note: the 40-intent benchmark has not been re-run after these prompt edits.
